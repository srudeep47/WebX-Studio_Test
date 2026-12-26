from __future__ import annotations

import uuid
from typing import Any, Protocol

import httpx

from app.checkpoints import compute_source_hash
from app.settings import Settings
from app.verification import verify_candidate


class BuildProviderError(RuntimeError):
    """Raised when the configured build/preview sandbox provider fails."""


class BuildProvider(Protocol):
    name: str

    async def verify_and_build(
        self,
        *,
        project_id: str,
        run_id: str,
        revision_id: str,
        files: list[dict[str, str]],
        acceptance_checks: list[str],
    ) -> dict[str, Any]: ...

    async def start_preview(
        self,
        *,
        project_id: str,
        run_id: str,
        candidate_id: str,
        files: list[dict[str, str]],
    ) -> dict[str, Any]: ...

    async def preview_status(self, run_id: str) -> dict[str, Any]: ...

    async def preview_url(self, run_id: str) -> dict[str, Any]: ...

    async def stop_preview(self, run_id: str) -> dict[str, Any]: ...

    async def healthcheck(self) -> dict[str, Any]: ...


class StaticBuildProvider:
    """Local static-only verification provider (no container/sandbox execution)."""

    name = "static"

    async def verify_and_build(
        self,
        *,
        project_id: str,
        run_id: str,
        revision_id: str,
        files: list[dict[str, str]],
        acceptance_checks: list[str],
    ) -> dict[str, Any]:
        result = verify_candidate(files, acceptance_checks)
        result["provider"] = "static"
        result["source_hash"] = compute_source_hash(files)
        return result

    async def start_preview(
        self,
        *,
        project_id: str,
        run_id: str,
        candidate_id: str,
        files: list[dict[str, str]],
    ) -> dict[str, Any]:
        raise BuildProviderError(
            "Daytona live preview is not enabled. Set BUILD_PROVIDER=http, BUILD_SERVICE_URL, "
            "and BUILD_SERVICE_INTERNAL_KEY to connect to the Daytona build-service."
        )

    async def preview_status(self, run_id: str) -> dict[str, Any]:
        return {"status": "not_configured", "provider": "static", "run_id": run_id}

    async def preview_url(self, run_id: str) -> dict[str, Any]:
        raise BuildProviderError(
            "Daytona live preview URL requires BUILD_PROVIDER=http connected to build-service."
        )

    async def stop_preview(self, run_id: str) -> dict[str, Any]:
        return {"status": "stopped", "provider": "static", "run_id": run_id}

    async def healthcheck(self) -> dict[str, Any]:
        return {"status": "ok", "provider": "static", "sandbox_enabled": False}


class HttpBuildServiceClient:
    """HTTP client talking to WebX-Studio/backend/build-service (Daytona sandbox).

    Runs static checks locally first (fast, free) and then submits the candidate
    to the isolated Daytona build-service for real `npm install`, `npm run build`,
    `python -c "import app.main"`, and `pytest` verification plus signed live
    preview URLs.
    """

    name = "daytona"

    def __init__(self, base_url: str, internal_key: str, timeout_seconds: float = 240.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.internal_key = internal_key
        self.timeout_seconds = timeout_seconds

    def _headers(self, *, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.internal_key:
            headers["X-Internal-Service-Key"] = self.internal_key
            headers["X-API-Key"] = self.internal_key
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    async def verify_and_build(
        self,
        *,
        project_id: str,
        run_id: str,
        revision_id: str,
        files: list[dict[str, str]],
        acceptance_checks: list[str],
    ) -> dict[str, Any]:
        # Always run fast deterministic static verification first so we never
        # spin up a Daytona sandbox for a candidate with missing files or syntax errors.
        static = verify_candidate(files, acceptance_checks)
        source_hash = compute_source_hash(files)
        static["source_hash"] = source_hash
        if not static["passed"]:
            static["provider"] = "static+daytona_skipped"
            return static

        payload = {
            "project_id": project_id,
            "run_id": run_id,
            "revision_id": revision_id,
            "source_hash": source_hash,
            "files": files,
            "acceptance_checks": acceptance_checks,
            "test_profile": "daytona_frontend_build",
        }
        idem_key = f"build-{run_id[:20]}-{source_hash[:16]}"
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds, follow_redirects=False
            ) as client:
                response = await client.post(
                    f"{self.base_url}/builds",
                    json=payload,
                    headers=self._headers(idempotency_key=idem_key),
                )
        except httpx.HTTPError as exc:
            # Treat connectivity errors as infrastructure_failure so Debugger does NOT waste repairs.
            return {
                **static,
                "provider": "daytona",
                "passed": False,
                "runtime_build": "infrastructure_failure",
                "failure_category": "infrastructure_failure",
                "warning": f"Daytona build-service unreachable ({type(exc).__name__}).",
                "checks": [
                    *static["checks"],
                    {
                        "name": "runtime_infrastructure",
                        "passed": False,
                        "detail": f"Could not reach build-service at {self.base_url}: {type(exc).__name__}",
                    },
                ],
            }

        if response.status_code >= 400:
            detail = response.text[:300]
            return {
                **static,
                "provider": "daytona",
                "passed": False,
                "runtime_build": "infrastructure_failure",
                "failure_category": "infrastructure_failure",
                "warning": f"build-service returned HTTP {response.status_code}: {detail}",
                "checks": [
                    *static["checks"],
                    {
                        "name": "runtime_infrastructure",
                        "passed": False,
                        "detail": f"build-service HTTP {response.status_code}: {detail}",
                    },
                ],
            }

        remote = response.json()
        # Handle async 202 response gracefully
        if response.status_code == 202 and remote.get("result") is None:
            return {
                **static,
                "provider": "daytona",
                "runtime_build": "running",
                "build_operation_id": remote.get("operation_id"),
                "warning": "Daytona build is running asynchronously.",
            }

        result_body = remote.get("result") if response.status_code == 202 else remote
        remote_checks = list(result_body.get("checks") or [])
        merged_checks = [*static["checks"], *remote_checks]
        failure_category = result_body.get("warning") or result_body.get("failure_category") or ""
        passed = bool(static["passed"] and result_body.get("passed"))
        return {
            "profile": result_body.get("profile", "daytona_frontend_build"),
            "provider": "daytona",
            "build_id": result_body.get("build_id", ""),
            "source_hash": source_hash,
            "passed": passed,
            "checks": merged_checks,
            "acceptance_checks": acceptance_checks,
            "runtime_build": result_body.get("runtime_build", "not_run"),
            "database_persistence": result_body.get("database_persistence", "not_run"),
            "failure_category": failure_category,
            "diagnostics": result_body.get("diagnostics", []),
            "warning": result_body.get("warning", ""),
        }

    async def start_preview(
        self,
        *,
        project_id: str,
        run_id: str,
        candidate_id: str,
        files: list[dict[str, str]],
    ) -> dict[str, Any]:
        source_hash = compute_source_hash(files)
        idem_key = f"prev-{run_id[:20]}-{source_hash[:12]}-{uuid.uuid4().hex[:6]}"
        payload = {
            "project_id": project_id,
            "run_id": run_id,
            "candidate_id": candidate_id,
            "source_hash": source_hash,
            "files": files,
        }
        async with httpx.AsyncClient(
            timeout=self.timeout_seconds, follow_redirects=False
        ) as client:
            response = await client.post(
                f"{self.base_url}/preview/start",
                json=payload,
                headers=self._headers(idempotency_key=idem_key),
            )
        if response.status_code >= 400:
            raise BuildProviderError(
                f"Daytona preview start failed (HTTP {response.status_code}): {response.text[:300]}"
            )
        return response.json()

    async def preview_status(self, run_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            response = await client.get(
                f"{self.base_url}/preview/status",
                params={"run_id": run_id},
                headers=self._headers(),
            )
        if response.status_code >= 400:
            raise BuildProviderError(
                f"Daytona preview status failed (HTTP {response.status_code}): {response.text[:300]}"
            )
        return response.json()

    async def preview_url(self, run_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            response = await client.get(
                f"{self.base_url}/preview/url",
                params={"run_id": run_id},
                headers=self._headers(),
            )
        if response.status_code >= 400:
            raise BuildProviderError(
                f"Daytona preview URL failed (HTTP {response.status_code}): {response.text[:300]}"
            )
        return response.json()

    async def stop_preview(self, run_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
            response = await client.post(
                f"{self.base_url}/preview/stop",
                json={"run_id": run_id},
                headers=self._headers(),
            )
        if response.status_code >= 400:
            raise BuildProviderError(
                f"Daytona preview stop failed (HTTP {response.status_code}): {response.text[:300]}"
            )
        return response.json()

    async def healthcheck(self) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
                response = await client.get(f"{self.base_url}/health")
            return {
                "status": "ok" if response.status_code == 200 else "degraded",
                "provider": "daytona",
                "sandbox_enabled": True,
                "build_service_url": self.base_url,
                "http_status": response.status_code,
            }
        except httpx.HTTPError as exc:
            return {
                "status": "unreachable",
                "provider": "daytona",
                "sandbox_enabled": True,
                "build_service_url": self.base_url,
                "error": type(exc).__name__,
            }


def create_build_provider(settings: Settings) -> BuildProvider:
    if settings.build_provider in {"http", "daytona"} and settings.build_service_url:
        return HttpBuildServiceClient(
            base_url=settings.build_service_url,
            internal_key=settings.build_service_internal_key,
            timeout_seconds=settings.build_service_timeout_seconds,
        )
    return StaticBuildProvider()
