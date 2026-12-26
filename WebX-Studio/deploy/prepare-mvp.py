"""Create ignored MVP configuration using existing provider credentials."""
import json
import secrets
from pathlib import Path

from dotenv import dotenv_values
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

root = Path(__file__).resolve().parents[1]
ai_root = Path(__import__("os").environ.get("AI_CONTEXT", str(root.parent / "WebX-Studio-feat-ai-orchestration")))
existing = dotenv_values(ai_root / ".env")
workspace = dotenv_values(root / "backend/workspace-service/.env")
build = dotenv_values(root / "backend/build-service/.env")


def write(service, values):
    path = root / (".env.mvp." + service)
    if path.exists():
        raise SystemExit("MVP config already exists. Preserve it or select a fresh checkout.")
    path.write_text("".join(k + "='" + str(v).replace("'", "\\'") + "'\n" for k, v in values.items()), encoding="utf-8")


private = workspace.get("DELEGATION_PRIVATE_KEY")
public = workspace.get("DELEGATION_PUBLIC_KEY")
if not private or not public:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode().replace("\n", "\\n")
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode().replace("\n", "\\n")
runtime_password, auth_password = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
internal = workspace.get("INTERNAL_SERVICE_KEY") or secrets.token_urlsafe(32)
build_key = build.get("BUILD_SERVICE_INTERNAL_KEY") or secrets.token_urlsafe(32)
write("postgres", dict(POSTGRES_DB="webx_mvp", POSTGRES_PASSWORD=secrets.token_urlsafe(32),
                      RUNTIME_PASSWORD=runtime_password, AUTH_PASSWORD=auth_password))
write("workspace", dict(RUNTIME_DATABASE_DSN=f"postgresql://site_studio_runtime:{runtime_password}@postgres/webx_mvp",
    AUTH_DATABASE_DSN=f"postgresql://site_studio_auth:{auth_password}@postgres/webx_mvp",
    SESSION_SECRET=workspace.get("SESSION_SECRET") or secrets.token_urlsafe(48),
    INTERNAL_SERVICE_KEY=internal, AGENT_SERVICE_URL="http://ai:8001",
    CORS_ORIGINS="http://localhost:13000,http://127.0.0.1:13000",
    DELEGATION_PRIVATE_KEY=private, DELEGATION_PUBLIC_KEY=public))
allowed = (
    "GROQ_API_KEY", "GROQ_BASE_URL", "GROQ_MODEL", "GROQ_FALLBACK_MODEL",
    "GEMINI_API_KEY", "GEMINI_BASE_URL", "GEMINI_MODEL", "GEMINI_FALLBACK_MODEL",
    "GEMINI_MIN_INTERVAL_SECONDS", "GEMINI_MAX_RETRIES", "GEMINI_FALLBACK_TO_GROQ",
    "MODEL_TIMEOUT_SECONDS", "MAX_REPAIRS", "MAX_RUNS_PER_PROCESS", "MAX_RUN_DURATION_SECONDS",
)
values = {k: existing[k] for k in allowed if existing.get(k)}
values.update(
    APP_ENV="production",
    API_KEY=existing.get("API_KEY") or secrets.token_urlsafe(32),
    CORS_ORIGINS=existing.get("CORS_ORIGINS") or "http://localhost:13000,http://127.0.0.1:13000",
    WORKSPACE_SERVICE_URL="http://workspace:8000",
    INTERNAL_SERVICE_KEY=internal,
    BUILD_PROVIDER="http",
    REQUIRE_DAYTONA_SANDBOX=existing.get("REQUIRE_DAYTONA_SANDBOX") or "true",
    AUTO_START_PREVIEW=existing.get("AUTO_START_PREVIEW") or "true",
    BUILD_SERVICE_URL="http://build:8002",
    BUILD_SERVICE_INTERNAL_KEY=build_key,
    SITE_STUDIO_STATE_DIR="/state",
)
write("ai", values)
write("build", dict(
    APP_ENV="production",
    BUILD_SERVICE_INTERNAL_KEY=build_key,
    DAYTONA_API_KEY=build.get("DAYTONA_API_KEY") or "",
    DAYTONA_PREVIEW_DOMAIN=build.get("DAYTONA_PREVIEW_DOMAIN") or "daytonaproxy01.net",
    SITE_STUDIO_STATE_DIR="/state",
))
print("Prepared ignored MVP configuration. Credential values withheld.")
