from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

_ROOT_DIR = Path(__file__).resolve().parent.parent
load_dotenv(_ROOT_DIR / ".env")


def _parse_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    """Environment-driven runtime configuration for Site Studio Orchestrator.

    Replaces local Ollama (qwen2.5-coder:7b) completely with Groq API for
    Supervisor, Architect, Tester, Debugger (attempt 1), and Quality agents,
    and uses Gemini API (with cooldown, fallback, and checkpointing) for
    Code Generation and Debugger escalation.
    """

    app_env: str = field(default_factory=lambda: os.getenv("APP_ENV", "development"))
    app_host: str = field(default_factory=lambda: os.getenv("APP_HOST", "127.0.0.1"))
    app_port: int = field(default_factory=lambda: int(os.getenv("APP_PORT", "8001")))
    api_key: str = field(default_factory=lambda: os.getenv("API_KEY", ""))
    cors_origins: str = field(
        default_factory=lambda: os.getenv(
            "CORS_ORIGINS", "http://localhost:3000,http://127.0.0.1:3000,http://127.0.0.1:13000"
        )
    )

    # Offline template preview (ONLY for UI testing without API keys)
    use_template_preview: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("USE_TEMPLATE_PREVIEW"), False)
    )

    # --- Groq API (replaces local qwen2.5-coder:7b for 5 orchestration agents) ---
    groq_api_key: str = field(default_factory=lambda: os.getenv("GROQ_API_KEY", "").strip())
    groq_base_url: str = field(
        default_factory=lambda: os.getenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1").strip().rstrip("/")
    )
    groq_model: str = field(
        default_factory=lambda: os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
    )
    groq_fallback_model: str = field(
        default_factory=lambda: os.getenv("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b").strip()
    )

    # --- Gemini API (coding agent + debugger escalation on retry >= 2) ---
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    gemini_base_url: str = field(
        default_factory=lambda: os.getenv(
            "GEMINI_BASE_URL", "https://generativelanguage.googleapis.com/v1beta"
        ).strip().rstrip("/")
    )
    gemini_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
    )
    gemini_fallback_model: str = field(
        default_factory=lambda: os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash").strip()
    )
    gemini_min_interval_seconds: float = field(
        default_factory=lambda: max(0.0, float(os.getenv("GEMINI_MIN_INTERVAL_SECONDS", "6.0")))
    )
    gemini_max_retries: int = field(
        default_factory=lambda: max(1, min(6, int(os.getenv("GEMINI_MAX_RETRIES", "3"))))
    )
    # When Gemini daily quota is exhausted:
    # - False (default): pause run cleanly as `paused_rate_limit` with full checkpoint saved.
    # - True: fall back to Groq so generation can continue immediately.
    gemini_fallback_to_groq: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("GEMINI_FALLBACK_TO_GROQ"), False)
    )

    model_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("MODEL_TIMEOUT_SECONDS", "120"))
    )

    # --- Daytona / Build Service sandbox integration (COMPULSORY by default) ---
    # "http"   = calls WebX-Studio/backend/build-service (Daytona sandbox builds + live preview)
    # "static" = ONLY for offline unit tests (rejected when REQUIRE_DAYTONA_SANDBOX=true)
    build_provider: str = field(
        default_factory=lambda: os.getenv("BUILD_PROVIDER", "http").strip().lower()
    )
    build_service_url: str = field(
        default_factory=lambda: os.getenv("BUILD_SERVICE_URL", "http://127.0.0.1:8002").strip().rstrip("/")
    )
    build_service_internal_key: str = field(
        default_factory=lambda: os.getenv("BUILD_SERVICE_INTERNAL_KEY", "").strip()
    )
    build_service_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("BUILD_SERVICE_TIMEOUT_SECONDS", "240"))
    )
    require_daytona_sandbox: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("REQUIRE_DAYTONA_SANDBOX"), True)
    )
    auto_start_preview: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("AUTO_START_PREVIEW"), True)
    )

    # --- Storage & bounded orchestration limits ---
    state_dir: Path = field(
        default_factory=lambda: Path(os.getenv("SITE_STUDIO_STATE_DIR", "./state")).resolve()
    )
    max_repairs: int = field(
        default_factory=lambda: min(4, max(0, int(os.getenv("MAX_REPAIRS", "2"))))
    )
    max_runs_per_process: int = field(
        default_factory=lambda: max(1, int(os.getenv("MAX_RUNS_PER_PROCESS", "4")))
    )
    max_run_duration_seconds: int = field(
        default_factory=lambda: max(1, int(os.getenv("MAX_RUN_DURATION_SECONDS", "900")))
    )

    # --- Azure / Workspace integration (optional for localhost, used in Azure) ---
    workspace_service_url: str = field(
        default_factory=lambda: os.getenv("WORKSPACE_SERVICE_URL", "http://127.0.0.1:8000").strip().rstrip("/")
    )
    internal_service_key: str = field(
        default_factory=lambda: os.getenv("INTERNAL_SERVICE_KEY", "").strip()
    )

    @property
    def database_path(self) -> Path:
        return self.state_dir / "orchestrator.sqlite3"

    @property
    def checkpoint_path(self) -> Path:
        return self.state_dir / "checkpoints.sqlite"

    @property
    def run_checkpoints_dir(self) -> Path:
        return self.state_dir / "checkpoints"

    def cors_origin_list(self) -> list[str]:
        return [item.strip() for item in self.cors_origins.split(",") if item.strip()]

    def validate(self) -> None:
        """Fail fast on unsafe production settings or invalid timeouts."""
        if self.app_env == "production" and not self.api_key:
            raise RuntimeError("API_KEY is required when APP_ENV=production")
        if self.model_timeout_seconds <= 0:
            raise RuntimeError("MODEL_TIMEOUT_SECONDS must be positive")
        if self.build_provider not in {"static", "http", "daytona"}:
            raise RuntimeError("BUILD_PROVIDER must be one of: static, http, daytona")
