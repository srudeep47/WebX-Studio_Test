from __future__ import annotations

import asyncio
import json
import re
from typing import Any, TypeVar

from pydantic import BaseModel

from app.preview_templates import build_architecture_contract, build_candidate_bundle
from app.schemas import (
    ArchitectureContract,
    CodeBundle,
    QualityReview,
    TestAgentOutput,
)
from app.settings import Settings

T = TypeVar("T", bound=BaseModel)
_FENCE_RE = re.compile(r"^```(?:json)?\s*([\s\S]*?)\s*```$", re.IGNORECASE)


class ModelServiceError(RuntimeError):
    """Raised when the configured model cannot return a valid structured result."""


def strip_markdown_fences(raw: str) -> str:
    """Remove accidental triple-backtick fences sometimes emitted by LLMs."""
    trimmed = raw.strip()
    match = _FENCE_RE.match(trimmed)
    if match:
        return match.group(1).strip()
    start = trimmed.find("{")
    end = trimmed.rfind("}")
    if start != -1 and end > start:
        return trimmed[start : end + 1]
    return trimmed


class LocalPreviewModel:
    """Built-in offline template adapter for UI/workflow testing without API keys."""

    mode = "preview_adapter"
    model_name = "preview-adapter (set GROQ_API_KEY and GEMINI_API_KEY for live AI)"
    last_provider = "preview_adapter"
    last_model_name = "template-preview"

    async def generate(
        self,
        role: str,
        instructions: str,
        context: str,
        schema: type[T],
        *,
        use_coding_llm: bool = False,
    ) -> T:
        await asyncio.sleep(0.05)
        if schema.__name__ == "SupervisorOutput":
            prompt = context.strip()
            snippet = prompt[:140] + ("..." if len(prompt) > 140 else "")
            return schema.model_validate(
                {
                    "summary": (
                        f'Scoped request for the fixed Vue.js 3 + FastAPI + PostgreSQL stack: "{snippet}". '
                        "Ready for architecture planning with responsive CRUD UI and sandboxed live preview."
                    ),
                    "clarifying_questions": [],
                }
            )
        if schema is ArchitectureContract:
            prompt = context
            plan_feedback = ""
            try:
                parsed: dict[str, Any] = json.loads(context)
                if isinstance(parsed.get("prompt"), str):
                    prompt = parsed["prompt"]
                if isinstance(parsed.get("plan_feedback"), str):
                    plan_feedback = parsed["plan_feedback"].strip()
            except json.JSONDecodeError:
                pass
            contract = build_architecture_contract(prompt)
            if plan_feedback:
                contract["summary"] = f"{contract['summary']} Updated with reviewer notes: {plan_feedback[:180]}"
                contract["assumptions"].append(f"Reviewer requirement incorporated: {plan_feedback[:240]}")
            return schema.model_validate(contract)
        if schema is CodeBundle:
            prompt = ""
            contract = None
            try:
                parsed = json.loads(context)
                contract = parsed.get("contract")
                prompt = parsed.get("prompt") or (
                    f"{(contract or {}).get('title', '')} {(contract or {}).get('summary', '')}"
                )
            except json.JSONDecodeError:
                prompt = context
            return schema.model_validate(build_candidate_bundle(prompt, contract))
        if schema is TestAgentOutput:
            return schema.model_validate(
                {
                    "manual_checks": [
                        {
                            "action": "Open the Daytona live preview (or frontend/preview.html) and create, edit, filter, and delete a record.",
                            "expected_result": "All CRUD flows, search filtering, and inline validation work without console errors.",
                        },
                        {
                            "action": "Run pytest inside the isolated Daytona sandbox with PostgreSQL enabled.",
                            "expected_result": "GET /healthz returns 200 and invalid payloads return HTTP 422 without inserting rows.",
                        },
                    ]
                }
            )
        if schema is QualityReview:
            return schema.model_validate(
                {
                    "summary": (
                        "Template preview mode (USE_TEMPLATE_PREVIEW=true): this candidate was built from "
                        "built-in starter templates, not reviewed by Groq."
                    ),
                    "findings": [
                        {
                            "severity": "info",
                            "path": "backend/app/main.py",
                            "line": 14,
                            "finding": "Set GROQ_API_KEY and GEMINI_API_KEY in .env for real Groq + Gemini AI generation and review.",
                        }
                    ],
                }
            )
        raise ModelServiceError(f"Unsupported output schema: {schema.__name__}")


def create_model(settings: Settings) -> Any:
    """Create the active LLM adapter.

    Always uses HybridLLMRouter (Groq for 5 agents + Gemini for coding) unless
    USE_TEMPLATE_PREVIEW=true is explicitly set for offline template testing.
    """
    if settings.use_template_preview:
        return LocalPreviewModel()
    from app.llm_router import HybridLLMRouter

    if not settings.groq_api_key and not settings.gemini_api_key:
        raise ModelServiceError(
            "No LLM API keys configured. Set GROQ_API_KEY (replaces local qwen2.5-coder) "
            "and GEMINI_API_KEY in .env, or set USE_TEMPLATE_PREVIEW=true for offline testing."
        )
    return HybridLLMRouter(settings)
