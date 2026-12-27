from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from app.checkpoints import compute_source_hash

logger = logging.getLogger("site_studio_orchestrator.internal_bridge")

_ALLOWED_PHASES = {
    "queued",
    "planning",
    "awaiting_plan",
    "generating",
    "verifying",
    "repairing",
    "quality_review",
    "awaiting_user_approval",
    "approved",
    "rejected",
    "failed",
    "cancelled",
}

_PHASE_MAP = {
    "awaiting_review": "awaiting_user_approval",
    "paused_rate_limit": "failed",
    "starting_preview": "quality_review",
}

_PREVIEW_STATES = {
    "not_started",
    "starting",
    "running",
    "stopping",
    "stopped",
    "expired",
    "failed",
}


class InternalDispatchBody(BaseModel):
    run_id: str
    project_id: str
    base_revision: str
    prompt: str
    run_authorization_grant: str


class InternalViewBody(BaseModel):
    project_id: str
    base_revision: str
    after: int = 0
    limit: int = 100


class InternalCommandBody(BaseModel):
    command_id: str
    stop_authorization: str | None = None


class InternalCommandStatusBody(BaseModel):
    project_id: str | None = None
    base_revision: str | None = None


class InternalPreviewBody(BaseModel):
    project_id: str
    base_revision: str
    candidate_id: str
    source_hash: str


def _digest(body: Any) -> str:
    return hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _map_phase(status: str) -> str:
    mapped = _PHASE_MAP.get(status, status)
    return mapped if mapped in _ALLOWED_PHASES else "running"


def register_internal_routes(
    app: Any,
    config: Any,
    runtime: dict[str, Any],
    execute_graph: Any,
    launch: Any,
    launch_resume: Any,
    progress: Any,
) -> None:
    """Mount /internal/runs/* routes required by WebX-Studio workspace-service."""

    runtime.setdefault("grants", {})
    runtime.setdefault("workspace_bindings", {})
    runtime.setdefault("commands", {})

    async def verify_internal(
        x_internal_service_key: str | None = Header(default=None),
    ) -> None:
        expected = config.internal_service_key
        if not expected or not hmac.compare_digest(x_internal_service_key or "", expected):
            raise HTTPException(status_code=401, detail="Unauthorized")

    def _ws_headers(delegation: str | None = None) -> dict[str, str]:
        headers = {
            "X-Internal-Service-Key": config.internal_service_key,
            "Content-Type": "application/json",
        }
        if delegation:
            headers["X-Delegation"] = delegation
        return headers

    async def sync_run_to_workspace(run_id: str, status: str, state: dict[str, Any]) -> None:
        grant = runtime["grants"].get(run_id)
        if not grant or not config.workspace_service_url or not config.internal_service_key:
            return
        ws_url = config.workspace_service_url.rstrip("/")
        binding = runtime["workspace_bindings"].setdefault(run_id, {})

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
            if status == "awaiting_review":
                files = state.get("candidate") or []
                if files:
                    source_hash = compute_source_hash(files)
                    if binding.get("source_hash") != source_hash or not binding.get("candidate_id"):
                        del_resp = await client.post(
                            f"{ws_url}/internal/delegations/issue",
                            headers=_ws_headers(),
                            json={
                                "run_id": run_id,
                                "run_authorization_grant": grant,
                                "scope": "project.candidates.write",
                            },
                        )
                        del_resp.raise_for_status()
                        token = del_resp.json()["token"]
                        cand_resp = await client.post(
                            f"{ws_url}/projects/{state['project_id']}/candidates",
                            headers=_ws_headers(delegation=token),
                            json={
                                "project_id": state["project_id"],
                                "run_id": run_id,
                                "base_revision": state["base_revision"],
                                "source_hash": source_hash,
                                "files": [
                                    {"path": f["path"], "content": f["content"]} for f in files
                                ],
                            },
                        )
                        cand_resp.raise_for_status()
                        cand_data = cand_resp.json()
                        binding["candidate_id"] = cand_data["candidate_id"]
                        binding["source_hash"] = source_hash

                await client.post(
                    f"{ws_url}/internal/runs/{run_id}/state",
                    headers=_ws_headers(),
                    json={
                        "run_authorization_grant": grant,
                        "status": "awaiting_user_approval",
                        "candidate_id": binding.get("candidate_id"),
                        "source_hash": binding.get("source_hash"),
                    },
                )
            elif status in {"planning", "awaiting_plan", "generating", "verifying", "repairing", "quality_review"}:
                if not binding.get("marked_running"):
                    resp = await client.post(
                        f"{ws_url}/internal/runs/{run_id}/state",
                        headers=_ws_headers(),
                        json={
                            "run_authorization_grant": grant,
                            "status": "running",
                        },
                    )
                    if resp.status_code < 400:
                        binding["marked_running"] = True
            elif status in {"failed", "cancelled", "rejected"}:
                await client.post(
                    f"{ws_url}/internal/runs/{run_id}/state",
                    headers=_ws_headers(),
                    json={
                        "run_authorization_grant": grant,
                        "status": status,
                    },
                )

    runtime["sync_workspace"] = sync_run_to_workspace

    router = APIRouter(prefix="/internal/runs", dependencies=[Depends(verify_internal)])

    @router.post("", status_code=202)
    async def internal_dispatch(payload: InternalDispatchBody) -> dict[str, str]:
        runtime["grants"][payload.run_id] = payload.run_authorization_grant
        existing = runtime["store"].get_run(payload.run_id)
        if existing is not None:
            if existing["status"] in {"paused_rate_limit", "failed"}:
                overrides = {
                    "status": "verifying",
                    "loop_detected": False,
                    "repair_count": 0,
                    "seen_error_signatures": [],
                    "seen_source_hashes": [],
                    "error_category": "",
                    "error_detail": "",
                }
                await progress(
                    payload.run_id,
                    "run",
                    "verifying",
                    "Resuming run from saved checkpoint without discarding previous output.",
                )
                launch(
                    payload.run_id,
                    lambda: execute_graph(payload.run_id, recover=True, state_override=overrides),
                )
                asyncio.create_task(sync_run_to_workspace(payload.run_id, "running", existing.get("state") or {}))
                return {"run_id": payload.run_id, "status": "resuming"}
            asyncio.create_task(
                sync_run_to_workspace(payload.run_id, existing["status"], existing.get("state") or {})
            )
            return {"run_id": payload.run_id, "status": existing["status"]}

        initial_state = {
            "run_id": payload.run_id,
            "project_id": payload.project_id,
            "base_revision": payload.base_revision,
            "prompt": payload.prompt,
            "stack": "react-fastapi-postgres",
            "status": "queued",
            "repair_count": 0,
            "seen_source_hashes": [],
            "seen_error_signatures": [],
            "loop_detected": False,
            "plan_approved": False,
            "review_approved": False,
            "export_eligible": False,
        }
        runtime["store"].create_run(
            payload.run_id,
            payload.project_id,
            payload.base_revision,
            {
                "project_id": payload.project_id,
                "base_revision": payload.base_revision,
                "prompt": payload.prompt,
            },
            initial_state,
            f"ws-{payload.run_id}",
        )
        runtime["checkpoints"].initialize(
            payload.run_id, payload.project_id, payload.prompt, "react-fastapi-postgres"
        )
        launch(
            payload.run_id,
            lambda: execute_graph(payload.run_id, initial_state=initial_state),
        )
        asyncio.create_task(sync_run_to_workspace(payload.run_id, "planning", initial_state))
        return {"run_id": payload.run_id, "status": "queued"}

    @router.post("/{run_id}/view")
    async def internal_view(run_id: str, payload: InternalViewBody) -> dict[str, Any]:
        run = runtime["store"].get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        state = run.get("state") or {}
        plan = state.get("plan")
        plan_hash = _digest(plan) if plan is not None else None
        binding = runtime["workspace_bindings"].get(run_id, {})

        raw_events = runtime["store"].get_events(run_id, payload.after)[: payload.limit]
        events = []
        next_after = payload.after
        for ev in raw_events:
            next_after = max(next_after, int(ev["sequence"]))
            events.append(
                {
                    "run_id": run_id,
                    "sequence": int(ev["sequence"]),
                    "stage": ev["stage"],
                    "state": _map_phase(ev["state"]),
                    "timestamp": ev["timestamp"],
                }
            )
        return {
            "project_id": run["project_id"],
            "base_revision": run["base_revision"],
            "phase": _map_phase(run["status"]),
            "plan": plan,
            "plan_hash": plan_hash,
            "candidate_id": binding.get("candidate_id"),
            "source_hash": binding.get("source_hash"),
            "events": events,
            "next_after": next_after,
        }

    async def _execute_command(run_id: str, body: InternalCommandBody) -> None:
        cmd_state = runtime["commands"][(run_id, body.command_id)]
        ws_url = config.workspace_service_url.rstrip("/")
        proof: dict[str, str]
        if body.stop_authorization:
            proof = {"stop_authorization": body.stop_authorization}
        else:
            grant = runtime["grants"].get(run_id)
            if not grant:
                cmd_state["status"] = "failed"
                return
            proof = {"run_authorization_grant": grant}

        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                resp = await client.post(
                    f"{ws_url}/internal/runs/{run_id}/commands/{body.command_id}/verify",
                    headers=_ws_headers(),
                    json=proof,
                )
                resp.raise_for_status()
                verified = resp.json()

            kind = verified["kind"]
            cmd_payload = verified.get("payload") or {}

            if kind == "plan_approval":
                await launch_resume(
                    run_id,
                    {
                        "approved": bool(cmd_payload.get("approved")),
                        "revise": bool(cmd_payload.get("revise")),
                        "feedback": cmd_payload.get("feedback"),
                        "edited_plan": cmd_payload.get("edited_plan"),
                    },
                )
                cmd_state["status"] = "applied"
                cmd_state["cleanup_status"] = "complete"
            elif kind == "preview_start":
                # Fast-path: if AUTO_START_PREVIEW already booted a running Daytona preview for this run,
                # reuse it immediately instead of tearing it down and waiting 60s for a second sandbox.
                try:
                    existing_prev = await runtime["build_provider"].preview_status(run_id)
                except Exception:
                    existing_prev = {}
                if existing_prev.get("status") != "running":
                    run = runtime["store"].get_run(run_id)
                    files = (run.get("state") or {}).get("candidate") or [] if run else []
                    binding = runtime["workspace_bindings"].get(run_id, {})
                    await runtime["build_provider"].start_preview(
                        project_id=verified["project_id"],
                        run_id=run_id,
                        candidate_id=binding.get("candidate_id") or str(cmd_payload.get("candidate_id", run_id)),
                        files=files,
                    )
                cmd_state["status"] = "applied"
                cmd_state["cleanup_status"] = "complete"
            elif kind == "preview_stop":
                await runtime["build_provider"].stop_preview(run_id)
                cmd_state["status"] = "applied"
                cmd_state["cleanup_status"] = "complete"
            elif kind == "cancel":
                task = runtime["tasks"].get(run_id)
                if task and not task.done():
                    task.cancel()
                else:
                    await progress(run_id, "run", "cancelled", "Run cancelled.")
                try:
                    await runtime["build_provider"].stop_preview(run_id)
                except Exception:
                    pass
                cmd_state["status"] = "applied"
                cmd_state["cleanup_status"] = "complete"
            else:
                cmd_state["status"] = "failed"
        except Exception as exc:
            logger.warning("Command %s (%s) failed: %s", body.command_id, run_id, exc)
            cmd_state["status"] = "failed"

    @router.post("/{run_id}/commands", status_code=202)
    async def internal_command(run_id: str, body: InternalCommandBody) -> dict[str, str]:
        key = (run_id, body.command_id)
        if key not in runtime["commands"]:
            runtime["commands"][key] = {
                "command_id": body.command_id,
                "run_id": run_id,
                "status": "pending",
                "cleanup_status": "pending",
            }
            asyncio.create_task(_execute_command(run_id, body))
        return {
            "command_id": body.command_id,
            "run_id": run_id,
            "status": "accepted",
        }

    @router.post("/{run_id}/commands/{command_id}/status")
    async def internal_command_status(
        run_id: str, command_id: str, _: InternalCommandStatusBody | None = None
    ) -> dict[str, str]:
        entry = runtime["commands"].get((run_id, command_id))
        if entry is None:
            raise HTTPException(status_code=404, detail="Command not found")
        return entry

    @router.post("/{run_id}/preview/{action}")
    async def internal_preview(
        run_id: str, action: str, payload: InternalPreviewBody
    ) -> dict[str, Any]:
        if action == "url":
            return await runtime["build_provider"].preview_url(run_id)
        if action == "status":
            raw = await runtime["build_provider"].preview_status(run_id)
            raw_status = str(raw.get("status", "not_started"))
            if raw_status == "not_configured":
                raw_status = "not_started"
            if raw_status not in _PREVIEW_STATES:
                raw_status = "failed"
            return {
                "run_id": run_id,
                "candidate_id": payload.candidate_id,
                "source_hash": payload.source_hash,
                "status": raw_status,
                "expires_at": raw.get("expires_at"),
                "error_code": None,
            }
        raise HTTPException(status_code=404, detail="Unknown preview action")

    @router.post("/{run_id}/approval")
    async def internal_approval(run_id: str) -> dict[str, str]:
        run = runtime["store"].get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Run not found")
        if run["status"] == "awaiting_review":
            await launch_resume(run_id, {"approved": True})
        return {"run_id": run_id, "status": "approved"}

    app.include_router(router)
