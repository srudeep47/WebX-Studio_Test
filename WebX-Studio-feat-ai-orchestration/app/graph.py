from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
from typing import Any, Awaitable, Callable, TypedDict, TypeVar

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel

from app import prompts
from app.adapters.build_provider import BuildProvider, StaticBuildProvider
from app.checkpoints import RunCheckpointStore, compute_source_hash
from app.policy import validate_candidate_paths, validate_dependency_manifest
from app.schemas import (
    ArchitectureContract,
    CodeBundle,
    QualityReview,
    SupervisorOutput,
    TestAgentOutput,
)

ProgressCallback = Callable[
    [str, str, str, str, dict[str, str | int | bool] | None], Awaitable[None]
]
_PROGRESS_INTERVAL_SECONDS = 10
_OutputT = TypeVar("_OutputT", bound=BaseModel)
_PATH_MENTION_RE = re.compile(r"\b(?:frontend|backend|tests)/[A-Za-z0-9_./-]+\b")


class AgentState(TypedDict, total=False):
    run_id: str
    project_id: str
    base_revision: str
    prompt: str
    stack: str
    status: str
    supervisor_summary: str
    clarifying_questions: list[str]
    plan: dict[str, Any]
    plan_approved: bool
    plan_revise: bool
    candidate: list[dict[str, str]]
    source_hash: str
    verification: dict[str, Any]
    manual_checks: list[dict[str, str]]
    quality_review: dict[str, Any]
    repair_count: int
    seen_source_hashes: list[str]
    seen_error_signatures: list[str]
    loop_detected: bool
    # --- Daytona Live Preview (populated automatically before candidate review) ---
    preview_url: str
    preview_status: str
    preview_sandbox_id: str
    preview_expires_at: str
    review_approved: bool
    review_revise: bool
    feedback: str
    error_category: str
    export_eligible: bool


async def _emit(
    callback: ProgressCallback,
    state: AgentState,
    stage: str,
    status: str,
    message: str,
    metadata: dict[str, str | int | bool] | None = None,
) -> None:
    await callback(state["run_id"], stage, status, message, metadata)


def _supports_coding_flag(model: Any) -> bool:
    try:
        sig = inspect.signature(model.generate)
        return "use_coding_llm" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        return False


async def _generate_with_progress(
    model: Any,
    callback: ProgressCallback,
    state: AgentState,
    stage: str,
    status: str,
    message: str,
    role: str,
    instructions: str,
    context: str,
    schema: type[_OutputT],
    *,
    use_coding_llm: bool = False,
) -> _OutputT:
    stop_event = asyncio.Event()

    async def report_progress() -> None:
        try:
            while not stop_event.is_set():
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=_PROGRESS_INTERVAL_SECONDS)
                    return
                except asyncio.TimeoutError:
                    if not stop_event.is_set():
                        await _emit(callback, state, stage, status, message)
        except asyncio.CancelledError:
            return
        except Exception:
            return

    heartbeat = asyncio.create_task(report_progress())
    try:
        if _supports_coding_flag(model):
            return await model.generate(
                role, instructions, context, schema, use_coding_llm=use_coding_llm
            )
        return await model.generate(role, instructions, context, schema)
    finally:
        stop_event.set()
        heartbeat.cancel()
        try:
            await heartbeat
        except (asyncio.CancelledError, Exception):
            pass


def _json_context(value: Any) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), default=str)


def _merge_candidate(
    existing: list[dict[str, str]],
    patches: list[dict[str, str]],
) -> list[dict[str, str]]:
    by_path = {item["path"]: item for item in existing}
    for patch in patches:
        by_path[patch["path"]] = patch
    return sorted(by_path.values(), key=lambda item: item["path"])


def _validate_bundle(bundle: CodeBundle) -> list[dict[str, str]]:
    paths = [patch.path for patch in bundle.files]
    validate_candidate_paths(paths)
    for patch in bundle.files:
        validate_dependency_manifest(patch.path, patch.content)
    return [{"path": patch.path, "content": patch.content} for patch in bundle.files]


def _error_signature(
    failed_checks: list[dict[str, Any]],
    blocking_findings: list[dict[str, Any]],
) -> str:
    """Create a stable fingerprint of active failures to detect stuck repair loops."""
    items: list[str] = []
    for check in sorted(failed_checks, key=lambda c: str(c.get("name", ""))):
        name = str(check.get("name", ""))
        detail = re.sub(r"\s+", " ", str(check.get("detail", ""))).strip()[:240]
        items.append(f"check:{name}:{detail}")
    for finding in sorted(
        blocking_findings,
        key=lambda f: (str(f.get("path", "")), int(f.get("line", 0)), str(f.get("finding", ""))),
    ):
        path = str(finding.get("path", ""))
        msg = re.sub(r"\s+", " ", str(finding.get("finding", ""))).strip()[:200]
        items.append(f"quality:{path}:{msg}")
    raw = "|".join(items)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16] if raw else ""


def _select_failing_files(
    candidate: list[dict[str, str]],
    failed_checks: list[dict[str, Any]],
    blocking_findings: list[dict[str, Any]],
) -> list[dict[str, str]]:
    """Send only files implicated by errors so Debugger does not rewrite passing files."""
    by_path = {item["path"]: item["content"] for item in candidate}
    selected: set[str] = set()

    for finding in blocking_findings:
        path = finding.get("path")
        if isinstance(path, str) and path in by_path:
            selected.add(path)

    for check in failed_checks:
        name = str(check.get("name", ""))
        detail = str(check.get("detail", ""))
        if name.startswith("dependencies:"):
            target = name.split(":", 1)[1]
            if target in by_path:
                selected.add(target)
        elif name in {"preview_safety", "preview_quality"} and "frontend/preview.html" in by_path:
            selected.add("frontend/preview.html")
        elif name == "vue_target" and "frontend/package.json" in by_path:
            selected.add("frontend/package.json")
        for match in _PATH_MENTION_RE.findall(detail):
            if match in by_path:
                selected.add(match)

    # If a failure didn't name specific files (e.g. missing required_files), include a compact subset.
    if not selected:
        for fallback in ("frontend/package.json", "backend/requirements.txt", "backend/app/main.py"):
            if fallback in by_path:
                selected.add(fallback)
    return [{"path": path, "content": by_path[path]} for path in sorted(selected)]


def _save_checkpoint(
    checkpoints: RunCheckpointStore | None,
    model: Any,
    state: AgentState,
    stage: str,
    status: str,
    *,
    resume_from: str | None = None,
    updates: dict[str, Any] | None = None,
    pause_reason: str = "",
) -> None:
    if checkpoints is None:
        return
    checkpoints.record_stage(
        state["run_id"],
        stage,
        status,
        resume_from=resume_from,
        updates=updates,
        model_provider=str(getattr(model, "last_provider", "") or ""),
        model_name=str(getattr(model, "last_model_name", "") or ""),
        pause_reason=pause_reason,
    )


def build_graph(
    model: Any,
    progress: ProgressCallback,
    max_repairs: int,
    checkpointer: Any,
    *,
    build_provider: BuildProvider | None = None,
    checkpoints: RunCheckpointStore | None = None,
    auto_start_preview: bool = True,
    require_daytona_sandbox: bool = False,
) -> Any:
    """Build the bounded six-agent LangGraph pipeline with anti-loop guards, checkpoints & Daytona preview."""
    active_build_provider = build_provider or StaticBuildProvider()

    async def supervisor(state: AgentState) -> dict[str, Any]:
        adapter_mode = getattr(model, "mode", "custom")
        await _emit(
            progress,
            state,
            "supervisor",
            "planning",
            "Supervisor is reviewing the request (Groq).",
            {"adapter": str(adapter_mode)},
        )
        result = await _generate_with_progress(
            model,
            progress,
            state,
            "supervisor",
            "planning",
            "Supervisor is still reviewing the request.",
            "supervisor",
            prompts.SUPERVISOR,
            state["prompt"],
            SupervisorOutput,
            use_coding_llm=False,
        )
        updates = {
            "supervisor_summary": result.summary,
            "clarifying_questions": result.clarifying_questions,
            "status": "planning",
        }
        _save_checkpoint(
            checkpoints, model, state, "supervisor", "planning", resume_from="architect", updates=updates
        )
        return updates

    async def architect(state: AgentState) -> dict[str, Any]:
        is_revision = bool(state.get("plan_revise"))
        await _emit(
            progress,
            state,
            "architecture",
            "planning",
            "Refining architecture contract with your additional requirements."
            if is_revision
            else "Architecture contract is being prepared (Groq).",
        )
        plan_context: dict[str, Any] = {
            "prompt": state["prompt"],
            "supervisor_summary": state.get("supervisor_summary", ""),
            "clarifying_questions": state.get("clarifying_questions", []),
            "target": state["stack"],
        }
        if is_revision and state.get("plan"):
            plan_context["previous_plan"] = state["plan"]
            plan_context["plan_feedback"] = state.get("feedback", "")
        plan = await _generate_with_progress(
            model,
            progress,
            state,
            "architecture",
            "planning",
            "Architecture agent is still preparing the contract.",
            "architecture",
            prompts.ARCHITECT,
            _json_context(plan_context),
            ArchitectureContract,
            use_coding_llm=False,
        )
        plan_data = plan.model_dump(mode="json")
        if not is_revision and state.get("clarifying_questions"):
            plan_data["clarifying_questions"] = list(
                dict.fromkeys(
                    plan_data["clarifying_questions"] + state["clarifying_questions"]
                )
            )[:6]
        updates = {
            "plan": plan_data,
            "status": "awaiting_plan",
            "plan_revise": False,
            "feedback": "",
        }
        _save_checkpoint(
            checkpoints, model, state, "architect", "awaiting_plan", resume_from="plan_approval", updates=updates
        )
        await _emit(
            progress,
            state,
            "plan_approval",
            "awaiting_plan",
            "Updated plan is ready for human review."
            if is_revision
            else "Plan is ready for human review.",
        )
        return updates

    async def plan_approval(state: AgentState) -> dict[str, Any]:
        decision = interrupt({"kind": "plan_approval", "plan": state["plan"]})
        feedback = (decision.get("feedback") or "").strip()
        if decision.get("revise"):
            await _emit(
                progress,
                state,
                "plan_approval",
                "planning",
                "Refining architecture plan with your additional requirements.",
            )
            return {
                "plan_approved": False,
                "plan_revise": True,
                "feedback": feedback,
                "status": "planning",
            }
        if not decision.get("approved", False):
            await _emit(
                progress,
                state,
                "plan_approval",
                "rejected",
                "Plan was rejected by the reviewer.",
            )
            return {
                "plan_approved": False,
                "plan_revise": False,
                "feedback": feedback,
                "status": "rejected",
            }
        edited_plan = decision.get("edited_plan")
        plan = (
            ArchitectureContract.model_validate(edited_plan).model_dump(mode="json")
            if edited_plan
            else state["plan"]
        )
        updates = {
            "plan": plan,
            "plan_approved": True,
            "plan_revise": False,
            "feedback": feedback,
            "status": "generating",
        }
        _save_checkpoint(
            checkpoints, model, state, "plan_approval", "generating", resume_from="generator", updates=updates
        )
        await _emit(
            progress,
            state,
            "plan_approval",
            "generating",
            "Plan approved; candidate generation started (Gemini).",
        )
        return updates

    async def generator(state: AgentState) -> dict[str, Any]:
        has_previous = bool(state.get("candidate"))
        await _emit(
            progress,
            state,
            "code_generation",
            "generating",
            "Applying your requested changes to project files and live preview."
            if has_previous and state.get("feedback")
            else "Code-generation agent is preparing project files and live preview (Gemini).",
        )
        # Mark checkpoint BEFORE calling Gemini so a rate-limit pause knows exactly where to resume.
        _save_checkpoint(
            checkpoints,
            model,
            state,
            "pre_generation",
            "generating",
            resume_from="generator",
            pause_reason="",
        )
        bundle = await _generate_with_progress(
            model,
            progress,
            state,
            "code_generation",
            "generating",
            "Code-generation agent is still preparing project files.",
            "code_generation",
            prompts.GENERATOR,
            _json_context(
                {
                    "prompt": state["prompt"],
                    "contract": state["plan"],
                    "previous_candidate": state.get("candidate", []),
                    "review_feedback": state.get("feedback", ""),
                    "return_only_changed_files": has_previous,
                }
            ),
            CodeBundle,
            use_coding_llm=True,
        )
        candidate = _merge_candidate(state.get("candidate", []), _validate_bundle(bundle))
        validate_candidate_paths([file["path"] for file in candidate])
        source_hash = compute_source_hash(candidate)
        updates = {
            "candidate": candidate,
            "source_hash": source_hash,
            "seen_source_hashes": [source_hash],
            "seen_error_signatures": [],
            "loop_detected": False,
            "status": "verifying",
            "feedback": "",
            "review_revise": False,
        }
        _save_checkpoint(
            checkpoints,
            model,
            state,
            "generator",
            "verifying",
            resume_from="tester",
            updates=updates,
        )
        return updates

    async def tester(state: AgentState) -> dict[str, Any]:
        candidate = state.get("candidate", [])
        source_hash = compute_source_hash(candidate) if candidate else ""
        await _emit(
            progress,
            state,
            "testing",
            "verifying",
            f"Testing agent running verification via {active_build_provider.name}.",
            {"build_provider": active_build_provider.name},
        )
        if require_daytona_sandbox and active_build_provider.name != "daytona":
            verification = {
                "profile": "daytona_required",
                "provider": active_build_provider.name,
                "passed": False,
                "runtime_build": "infrastructure_failure",
                "failure_category": "infrastructure_failure",
                "checks": [
                    {
                        "name": "runtime_infrastructure",
                        "passed": False,
                        "detail": "Compulsory Daytona sandbox is required (set BUILD_PROVIDER=http, BUILD_SERVICE_URL, and BUILD_SERVICE_INTERNAL_KEY).",
                    }
                ],
                "acceptance_checks": state["plan"]["acceptance_checks"],
                "warning": "Daytona sandbox is compulsory for verification and live preview.",
            }
        else:
            verification = await active_build_provider.verify_and_build(
                project_id=state.get("project_id", "local"),
                run_id=state["run_id"],
                revision_id=state.get("base_revision", "local"),
                files=candidate,
                acceptance_checks=state["plan"]["acceptance_checks"],
            )

        # Save quota: only invoke Tester LLM for manual checks when verification passed
        # (or when no repair attempts remain). Skip wasting an LLM call mid-repair loop!
        failed_checks = [c for c in verification.get("checks", []) if not c.get("passed")]
        manual_checks = list(state.get("manual_checks") or [])
        infra_failure = verification.get("failure_category") == "infrastructure_failure"

        if not infra_failure and (verification.get("passed") or state.get("repair_count", 0) >= max_repairs):
            test_plan = await _generate_with_progress(
                model,
                progress,
                state,
                "testing",
                "verifying",
                "Testing agent is preparing manual verification checks (Groq).",
                "testing",
                prompts.TESTER,
                _json_context(
                    {
                        "failed_static_checks": failed_checks,
                        "candidate_paths": [file["path"] for file in candidate],
                    }
                ),
                TestAgentOutput,
                use_coding_llm=False,
            )
            manual_checks = [check.model_dump(mode="json") for check in test_plan.manual_checks]

        # Track error signature to detect repeated identical failures (anti-loop).
        seen_sigs = list(state.get("seen_error_signatures") or [])
        loop_detected = False
        if failed_checks and not infra_failure:
            sig = _error_signature(failed_checks, [])
            if sig and sig in seen_sigs:
                loop_detected = True
            elif sig:
                seen_sigs.append(sig)

        if infra_failure:
            next_status = "failed"
        elif verification.get("passed"):
            next_status = "quality_review"
        elif loop_detected or state.get("repair_count", 0) >= max_repairs:
            next_status = "failed"
        else:
            next_status = "repairing"

        updates: dict[str, Any] = {
            "verification": verification,
            "source_hash": source_hash,
            "manual_checks": manual_checks,
            "seen_error_signatures": seen_sigs,
            "loop_detected": loop_detected,
            "status": next_status,
        }
        if infra_failure:
            updates["error_category"] = "infrastructure_failure"
        elif loop_detected:
            updates["error_category"] = "repair_loop_detected"

        _save_checkpoint(
            checkpoints,
            model,
            state,
            "tester",
            next_status,
            resume_from="quality" if verification.get("passed") else "debugger",
            updates=updates,
            pause_reason=(
                "infrastructure_failure"
                if infra_failure
                else ("loop_detected" if loop_detected else "")
            ),
        )
        await _emit(
            progress,
            state,
            "testing",
            next_status,
            "Infrastructure failure in Daytona build-service; candidate preserved without wasting repairs."
            if infra_failure
            else (
                "Repeated identical verification failure detected; stopped loop and preserved checkpoint."
                if loop_detected
                else (
                    "Verification passed; proceeding to quality review."
                    if verification.get("passed")
                    else f"Verification found {len(failed_checks)} failing check(s)."
                )
            ),
            {
                "passed": bool(verification.get("passed")),
                "repair_count": state.get("repair_count", 0),
                "loop_detected": loop_detected,
            },
        )
        return updates

    async def debugger(state: AgentState) -> dict[str, Any]:
        next_attempt = state.get("repair_count", 0) + 1
        # Use Gemini for code repair patches (much more reliable than strict JSON mode on large code).
        use_gemini = True
        await _emit(
            progress,
            state,
            "debugging",
            "repairing",
            f"Debugging agent applying targeted fix (attempt {next_attempt}/{max_repairs}, Gemini).",
            {"repair_count": next_attempt, "escalated": use_gemini},
        )
        candidate = state.get("candidate", [])
        failed_checks = [
            check for check in state.get("verification", {}).get("checks", [])
            if not check.get("passed")
        ]
        blocking_findings = [
            finding for finding in state.get("quality_review", {}).get("findings", [])
            if finding.get("severity") == "blocking"
        ]
        sig = _error_signature(failed_checks, blocking_findings)
        # Only pass the implicated files so the model makes minimal targeted edits.
        targeted_files = _select_failing_files(candidate, failed_checks, blocking_findings)

        context = {
            "attempt": next_attempt,
            "failed_static_checks": failed_checks,
            "blocking_quality_findings": blocking_findings,
            "candidate_files": targeted_files,
            "all_candidate_paths": [file["path"] for file in candidate],
        }
        bundle = await _generate_with_progress(
            model,
            progress,
            state,
            "debugging",
            "repairing",
            "Debugging agent is still preparing targeted patch.",
            "debugging",
            prompts.DEBUGGER,
            _json_context(context),
            CodeBundle,
            use_coding_llm=use_gemini,
        )
        patched_files = _validate_bundle(bundle)
        changed_paths = [f["path"] for f in patched_files]
        merged = _merge_candidate(candidate, patched_files)
        new_hash = compute_source_hash(merged)
        seen_hashes = list(state.get("seen_source_hashes") or [])
        no_progress = new_hash in seen_hashes
        if not no_progress:
            seen_hashes.append(new_hash)

        if checkpoints is not None:
            checkpoints.record_repair_attempt(
                state["run_id"],
                attempt=next_attempt,
                error_signature=sig,
                source_hash=new_hash,
                changed_paths=changed_paths,
                outcome="no_progress_loop" if no_progress else "patched",
            )

        updates: dict[str, Any] = {
            "candidate": merged,
            "source_hash": new_hash,
            "repair_count": next_attempt,
            "seen_source_hashes": seen_hashes,
            "loop_detected": no_progress,
            "quality_review": {},
            "status": "failed" if no_progress else "verifying",
        }
        if no_progress:
            updates["error_category"] = "repair_loop_detected"
            await _emit(
                progress,
                state,
                "debugging",
                "failed",
                "Debugger produced an identical candidate hash (no progress); stopped loop and preserved checkpoint.",
                {"repair_count": next_attempt, "loop_detected": True},
            )
        _save_checkpoint(
            checkpoints,
            model,
            state,
            "debugger",
            updates["status"],
            resume_from="debugger" if no_progress else "tester",
            updates=updates,
            pause_reason="no_progress_loop" if no_progress else "",
        )
        return updates

    async def quality(state: AgentState) -> dict[str, Any]:
        await _emit(
            progress,
            state,
            "code_quality",
            "quality_review",
            "Code quality agent is reviewing the candidate (Groq).",
        )
        # Keep payload well under Groq free-tier 8,000 TPM limit:
        # send key source excerpts and a compact verification summary (no giant install logs).
        priority_limits = {
            "frontend/src/App.jsx": 2500,
            "backend/app/main.py": 2500,
            "backend/app/schemas.py": 1200,
            "frontend/package.json": 600,
            "backend/requirements.txt": 400,
        }
        compact_files = [
            {
                "path": f["path"],
                "content": (
                    f["content"][: priority_limits[f["path"]]]
                    if f["path"] in priority_limits
                    else f["content"][:400]
                ),
            }
            for f in state.get("candidate", [])
        ]
        plan = state.get("plan") or {}
        compact_contract = {
            "title": plan.get("title", ""),
            "entities": plan.get("entities", []),
            "api_operations": plan.get("api_operations", []),
        }
        verif = state.get("verification") or {}
        compact_verif = {
            "passed": verif.get("passed"),
            "checks": [
                {"name": c.get("name"), "passed": c.get("passed")}
                for c in verif.get("checks", [])
            ],
        }
        response = await _generate_with_progress(
            model,
            progress,
            state,
            "code_quality",
            "quality_review",
            "Code quality agent is still reviewing the candidate.",
            "code_quality",
            prompts.QUALITY,
            _json_context(
                {
                    "contract": compact_contract,
                    "candidate_files": compact_files,
                    "static_verification": compact_verif,
                }
            ),
            QualityReview,
            use_coding_llm=False,
        )
        known_paths = {file["path"] for file in state.get("candidate", [])}
        verification_passed = bool(state.get("verification", {}).get("passed"))
        findings = []
        for finding in response.findings:
            if finding.path not in known_paths:
                continue
            item = finding.model_dump(mode="json")
            # If Daytona already built & verified the app, never waste tokens looping back to Debugger.
            if verification_passed and item.get("severity") == "blocking":
                item["severity"] = "warning"
            findings.append(item)
        review = {"summary": response.summary, "findings": findings}
        blocking_findings = [item for item in findings if item["severity"] == "blocking"]
        seen_sigs = list(state.get("seen_error_signatures") or [])
        loop_detected = False
        if blocking_findings:
            sig = _error_signature([], blocking_findings)
            if sig and sig in seen_sigs:
                loop_detected = True
            elif sig:
                seen_sigs.append(sig)

        if not blocking_findings:
            next_status = "awaiting_review"
        elif loop_detected or state.get("repair_count", 0) >= max_repairs:
            next_status = "failed"
        else:
            next_status = "repairing"

        updates: dict[str, Any] = {
            "quality_review": review,
            "seen_error_signatures": seen_sigs,
            "loop_detected": loop_detected,
            "status": next_status,
        }
        if loop_detected:
            updates["error_category"] = "repair_loop_detected"

        if not blocking_findings and auto_start_preview and active_build_provider.name == "daytona":
            candidate_files = state.get("candidate", [])
            source_hash = compute_source_hash(candidate_files) if candidate_files else ""
            await _emit(
                progress,
                state,
                "live_preview",
                "starting_preview",
                "Starting live React + FastAPI app inside Daytona sandbox...",
            )
            try:
                meta = await active_build_provider.start_preview(
                    project_id=state.get("project_id", "local"),
                    run_id=state["run_id"],
                    candidate_id=f"{state['run_id']}-{source_hash[:12]}",
                    files=candidate_files,
                )
                url_resp = await active_build_provider.preview_url(state["run_id"])
                preview_url = str(url_resp.get("preview_url") or "")
                updates["preview_url"] = preview_url
                updates["preview_status"] = str(meta.get("status") or "running")
                updates["preview_sandbox_id"] = str(meta.get("sandbox_id") or "")
                updates["preview_expires_at"] = str(meta.get("expires_at") or "")
                await _emit(
                    progress,
                    state,
                    "live_preview",
                    "awaiting_review",
                    f"Live Daytona preview is running: {preview_url}",
                    {"preview_url": preview_url, "sandbox_id": updates["preview_sandbox_id"]},
                )
            except Exception as exc:
                updates["preview_status"] = "failed"
                updates["preview_url"] = ""
                await _emit(
                    progress,
                    state,
                    "live_preview",
                    "awaiting_review",
                    f"Preview startup failed ({type(exc).__name__}): {str(exc)[:240]}. You can retry POST /v1/runs/{state['run_id']}/preview/start.",
                )

        _save_checkpoint(
            checkpoints,
            model,
            state,
            "quality",
            next_status,
            resume_from="candidate_review" if not blocking_findings else "debugger",
            updates=updates,
            pause_reason="loop_detected" if loop_detected else "",
        )
        if not blocking_findings:
            await _emit(
                progress,
                state,
                "human_review",
                "awaiting_review",
                "Verified candidate is ready for human review and Daytona live preview.",
            )
        return updates

    async def candidate_review(state: AgentState) -> dict[str, Any]:
        decision = interrupt(
            {
                "kind": "candidate_review",
                "candidate_files": [file["path"] for file in state.get("candidate", [])],
                "source_hash": state.get("source_hash", ""),
                "verification": state.get("verification", {}),
                "quality_review": state.get("quality_review", {}),
            }
        )
        feedback = (decision.get("feedback") or "").strip()
        if decision.get("request_changes"):
            await _emit(
                progress,
                state,
                "human_review",
                "generating",
                "Applying requested changes and regenerating candidate.",
            )
            updates = {
                "review_approved": False,
                "review_revise": True,
                "feedback": feedback,
                "repair_count": 0,
                "seen_source_hashes": [],
                "seen_error_signatures": [],
                "loop_detected": False,
                "quality_review": {},
                "status": "generating",
                "export_eligible": False,
            }
            _save_checkpoint(
                checkpoints, model, state, "candidate_review_revise", "generating", resume_from="generator", updates=updates
            )
            return updates
        approved = bool(decision.get("approved", False))
        next_status = "approved" if approved else "rejected"
        await _emit(
            progress,
            state,
            "human_review",
            next_status,
            "Candidate approved and ready for ZIP export or deployment."
            if approved
            else "Candidate was rejected by the reviewer.",
        )
        export_eligible = bool(
            approved
            and state.get("verification", {}).get("passed", False)
            and state.get("verification", {}).get("runtime_build") == "passed"
        )
        updates = {
            "review_approved": approved,
            "review_revise": False,
            "feedback": feedback,
            "status": next_status,
            "export_eligible": export_eligible,
        }
        _save_checkpoint(
            checkpoints, model, state, "candidate_review", next_status, resume_from="done", updates=updates
        )
        return updates

    async def stop_failed(state: AgentState) -> dict[str, Any]:
        category = state.get("error_category") or "verification_failed"
        if category == "infrastructure_failure":
            msg = "Stopped due to build-service/Daytona infrastructure failure. Candidate checkpoint saved."
        elif category == "repair_loop_detected":
            msg = "Stopped to prevent an infinite repair loop (identical error or patch). Candidate checkpoint saved; use /resume to retry with fresh budget."
        else:
            msg = "Stopped after reaching the bounded repair budget. All generated files are preserved in checkpoint; use /resume to continue."
        await _emit(
            progress,
            state,
            "run",
            "failed",
            msg,
            {"repair_count": state.get("repair_count", 0), "error_category": category},
        )
        _save_checkpoint(
            checkpoints,
            model,
            state,
            "stop_failed",
            "failed",
            resume_from="debugger" if state.get("candidate") else "generator",
            pause_reason=category,
        )
        return {"status": "failed", "error_category": category}

    builder = StateGraph(AgentState)
    builder.add_node("supervisor", supervisor)
    builder.add_node("architect", architect)
    builder.add_node("plan_approval", plan_approval)
    builder.add_node("generator", generator)
    builder.add_node("tester", tester)
    builder.add_node("debugger", debugger)
    builder.add_node("quality", quality)
    builder.add_node("candidate_review", candidate_review)
    builder.add_node("stop_failed", stop_failed)

    builder.add_edge(START, "supervisor")
    builder.add_edge("supervisor", "architect")
    builder.add_edge("architect", "plan_approval")

    def route_plan_approval(state: AgentState) -> str:
        if state.get("plan_revise"):
            return "revise"
        return "generate" if state.get("plan_approved") else "stop"

    builder.add_conditional_edges(
        "plan_approval",
        route_plan_approval,
        {"generate": "generator", "revise": "architect", "stop": END},
    )
    builder.add_edge("generator", "tester")

    def route_verification(state: AgentState) -> str:
        verification = state.get("verification", {})
        if verification.get("failure_category") == "infrastructure_failure":
            return "stop"
        if verification.get("passed"):
            return "quality"
        if state.get("loop_detected"):
            return "stop"
        if state.get("repair_count", 0) < max_repairs:
            return "debug"
        return "stop"

    builder.add_conditional_edges(
        "tester",
        route_verification,
        {"quality": "quality", "debug": "debugger", "stop": "stop_failed"},
    )

    def route_quality(state: AgentState) -> str:
        blocking = any(
            finding["severity"] == "blocking"
            for finding in state.get("quality_review", {}).get("findings", [])
        )
        if not blocking:
            return "review"
        if state.get("loop_detected"):
            return "stop"
        if state.get("repair_count", 0) < max_repairs:
            return "debug"
        return "stop"

    builder.add_conditional_edges(
        "quality",
        route_quality,
        {"review": "candidate_review", "debug": "debugger", "stop": "stop_failed"},
    )
    builder.add_conditional_edges(
        "debugger",
        lambda state: "stop" if state.get("loop_detected") or state.get("status") == "failed" else "tester",
        {"tester": "tester", "stop": "stop_failed"},
    )
    builder.add_conditional_edges(
        "candidate_review",
        lambda state: "revise" if state.get("review_revise") else "stop",
        {"revise": "generator", "stop": END},
    )
    builder.add_edge("stop_failed", END)
    return builder.compile(checkpointer=checkpointer)


async def resume_graph(graph: Any, run_id: str, decision: dict[str, Any]) -> dict[str, Any]:
    return await graph.ainvoke(
        Command(resume=decision),
        config={"configurable": {"thread_id": run_id}},
    )
