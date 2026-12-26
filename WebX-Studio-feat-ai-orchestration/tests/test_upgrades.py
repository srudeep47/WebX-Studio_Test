from __future__ import annotations

import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.adapters.build_provider import StaticBuildProvider
from app.checkpoints import RunCheckpointStore, compute_source_hash
from app.graph import _error_signature, _select_failing_files
from app.llm_router import HybridLLMRouter, RateLimitQuotaError, is_daily_quota_error
from app.main import create_app
from app.model import LocalPreviewModel
from app.schemas import CodeBundle, SupervisorOutput
from app.settings import Settings


class _RateLimitingModel(LocalPreviewModel):
    """Fails once with Gemini daily quota on code_generation, then succeeds on resume."""

    def __init__(self) -> None:
        self.gen_calls = 0

    async def generate(
        self,
        role: str,
        instructions: str,
        context: str,
        schema: type[Any],
        *,
        use_coding_llm: bool = False,
    ) -> Any:
        if role == "code_generation":
            self.gen_calls += 1
            if self.gen_calls == 1:
                raise RateLimitQuotaError(
                    "Gemini daily quota exhausted",
                    provider="gemini",
                    daily_quota=True,
                    retry_after_seconds=60.0,
                )
        return await super().generate(
            role, instructions, context, schema, use_coding_llm=use_coding_llm
        )


class _FakeDaytonaBuildProvider(StaticBuildProvider):
    name = "daytona"

    async def start_preview(self, *, project_id: str, run_id: str, candidate_id: str, files: list[dict[str, str]]) -> dict[str, Any]:
        return {"status": "running", "sandbox_id": "sbx-test-123", "port": 5173, "expires_at": "2099-01-01T00:00:00+00:00"}

    async def preview_status(self, run_id: str) -> dict[str, Any]:
        return {"status": "running", "sandbox_id": "sbx-test-123", "port": 5173}

    async def preview_url(self, run_id: str) -> dict[str, Any]:
        return {"preview_url": "https://5173-sbx-test-123.proxy.daytona.work/"}

    async def stop_preview(self, run_id: str) -> dict[str, Any]:
        return {"status": "stopped", "run_id": run_id}


class _StuckLoopModel(LocalPreviewModel):
    """Always returns the exact same broken patch during debugging."""

    def __init__(self) -> None:
        self.debug_calls = 0

    async def generate(
        self,
        role: str,
        instructions: str,
        context: str,
        schema: type[Any],
        *,
        use_coding_llm: bool = False,
    ) -> Any:
        if role == "code_generation":
            # Missing required files triggers static failure -> debugger
            return CodeBundle.model_validate(
                {
                    "summary": "Broken initial candidate",
                    "files": [
                        {
                            "path": "frontend/package.json",
                            "operation": "upsert",
                            "content": '{"name":"broken","dependencies":{"vue":"^3.5.0"}}',
                        }
                    ],
                }
            )
        if role == "debugging":
            self.debug_calls += 1
            return CodeBundle.model_validate(
                {
                    "summary": "Unchanged patch (simulates stuck loop)",
                    "files": [
                        {
                            "path": "frontend/package.json",
                            "operation": "upsert",
                            "content": '{"name":"broken","dependencies":{"vue":"^3.5.0"}}',
                        }
                    ],
                }
            )
        return await super().generate(
            role, instructions, context, schema, use_coding_llm=use_coding_llm
        )


class CheckpointAndAntiLoopTests(unittest.TestCase):
    def test_checkpoint_store_roundtrip_and_hash(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = RunCheckpointStore(Path(directory) / "checkpoints")
            store.initialize("run-1", "proj-1", "Build a catalog", "vue-fastapi-postgres")
            files = [{"path": "frontend/package.json", "content": '{"name":"demo"}'}]
            store.record_stage(
                "run-1",
                "generator",
                "verifying",
                resume_from="tester",
                updates={"candidate": files},
                model_provider="gemini",
                model_name="gemini-2.5-flash",
            )
            store.record_repair_attempt(
                "run-1", 1, "sig-abc", compute_source_hash(files), ["frontend/package.json"], "patched"
            )
            summary = store.summary("run-1")
            assert summary is not None
            self.assertEqual(summary["resume_from"], "tester")
            self.assertEqual(summary["candidate_file_count"], 1)
            self.assertEqual(summary["source_hash"], compute_source_hash(files))
            self.assertEqual(summary["last_model_provider"], "gemini")
            self.assertEqual(len(summary["repair_history"]), 1)

    def test_error_signature_and_targeted_file_selection(self) -> None:
        failed = [{"name": "python_syntax", "detail": "backend/app/main.py:12: invalid syntax"}]
        sig1 = _error_signature(failed, [])
        sig2 = _error_signature(failed, [])
        self.assertEqual(sig1, sig2)

        candidate = [
            {"path": "backend/app/main.py", "content": "def broken(:\n"},
            {"path": "frontend/src/App.vue", "content": "<template><div/></template>"},
        ]
        selected = _select_failing_files(candidate, failed, [])
        self.assertEqual([f["path"] for f in selected], ["backend/app/main.py"])

    def test_daily_quota_detection_and_router_mode(self) -> None:
        self.assertTrue(is_daily_quota_error("Quota exceeded for metric: requestsPerDay"))
        self.assertTrue(is_daily_quota_error("RESOURCE_EXHAUSTED daily limit"))
        self.assertFalse(is_daily_quota_error("Too many requests per minute, retry in 4s"))

        router = HybridLLMRouter(
            Settings(groq_api_key="gsk_test", gemini_api_key="AIza_test")
        )
        self.assertEqual(router.mode, "hybrid_groq_gemini")
        self.assertEqual(router.status()["groq_model"], "openai/gpt-oss-120b")

        groq_only = HybridLLMRouter(Settings(groq_api_key="gsk_test", gemini_api_key=""))
        self.assertEqual(groq_only.mode, "groq_only")


class RateLimitResumeAndDaytonaTests(unittest.TestCase):
    def _wait_for(self, client: TestClient, run_id: str, expected: str, timeout_s: float = 10.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            res = client.get(f"/v1/runs/{run_id}").json()
            if res["status"] == expected:
                return res
            time.sleep(0.05)
        self.fail(f"Timed out waiting for {expected}, got {client.get(f'/v1/runs/{run_id}').json()['status']}")

    def test_rate_limit_pauses_with_checkpoint_and_resumes_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            model = _RateLimitingModel()
            app = create_app(
                Settings(state_dir=Path(directory), max_repairs=2),
                model=model,
                build_provider=_FakeDaytonaBuildProvider(),
            )
            with TestClient(app) as client:
                created = client.post(
                    "/v1/runs",
                    headers={"Idempotency-Key": "rate-limit-test-1"},
                    json={"project_id": "proj", "base_revision": "local", "prompt": "Build a task tracker app."},
                )
                self.assertEqual(created.status_code, 202)
                run_id = created.json()["run_id"]
                self._wait_for(client, run_id, "awaiting_plan")

                client.post(f"/v1/runs/{run_id}/plan-approval", json={"approved": True})
                paused = self._wait_for(client, run_id, "paused_rate_limit")
                self.assertEqual(paused["state"]["error_category"], "rate_limit_paused")

                # Checkpoint preserved plan and supervisor summary!
                cp = client.get(f"/v1/runs/{run_id}/checkpoint")
                self.assertEqual(cp.status_code, 200)
                self.assertIn("architect", cp.json()["completed_stages"])

                # Resume after quota reset -> finishes generation, auto-starts Daytona preview & moves to awaiting_review!
                resumed = client.post(f"/v1/runs/{run_id}/resume", json={"reset_repairs": False})
                self.assertEqual(resumed.status_code, 200)
                review_run = self._wait_for(client, run_id, "awaiting_review")
                self.assertEqual(review_run["state"].get("preview_status"), "running")
                self.assertIn("proxy.daytona.work", review_run["state"].get("preview_url", ""))

                # Daytona preview proxy works end-to-end
                start = client.post(f"/v1/runs/{run_id}/preview/start")
                self.assertEqual(start.status_code, 200)
                self.assertEqual(start.json()["sandbox_id"], "sbx-test-123")
                url = client.get(f"/v1/runs/{run_id}/preview/url")
                self.assertEqual(url.status_code, 200)
                self.assertIn("proxy.daytona.work", url.json()["preview_url"])
                stop = client.post(f"/v1/runs/{run_id}/preview/stop")
                self.assertEqual(stop.status_code, 200)

    def test_stuck_debugger_loop_stops_immediately_on_identical_hash(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            model = _StuckLoopModel()
            app = create_app(
                Settings(
                    state_dir=Path(directory),
                    max_repairs=3,
                    require_daytona_sandbox=False,
                    auto_start_preview=False,
                ),
                model=model,
                build_provider=StaticBuildProvider(),
            )
            with TestClient(app) as client:
                created = client.post(
                    "/v1/runs",
                    headers={"Idempotency-Key": "loop-guard-test-1"},
                    json={"project_id": "proj", "base_revision": "local", "prompt": "Build an expense tracker app."},
                )
                self.assertEqual(created.status_code, 202)
                run_id = created.json()["run_id"]
                self._wait_for(client, run_id, "awaiting_plan")

                client.post(f"/v1/runs/{run_id}/plan-approval", json={"approved": True})
                failed = self._wait_for(client, run_id, "failed")
                self.assertEqual(failed["state"]["error_category"], "repair_loop_detected")
                # Even though max_repairs=3, it stopped after attempt 1 because the patch hash didn't change!
                self.assertEqual(model.debug_calls, 1)


if __name__ == "__main__":
    unittest.main()
