# WebX Studio — AI Orchestration Upgrade Guide

**Groq + Gemini Hybrid Routing • Anti-Loop Protection • Checkpoint & Resume • Daytona Live Preview**

---

## 1. Summary of Changes

All five issues have been addressed across the sibling folders (`WebX-Studio-feat-ai-orchestration` and `WebX-Studio`):

| Problem | Root Cause | Fix Implemented |
| --- | --- | --- |
| **Local `qwen2.5-coder:7b` dependency** | `app/model.py` only called local Ollama. | Replaced completely with **Groq API** (`HybridLLMRouter` in `app/llm_router.py`). Primary model: **`llama-3.3-70b-versatile`** with fallback **`llama-3.1-8b-instant`**. |
| **Gemini free-tier 429 rate limits & wasted API output** | No cooldown gate, no daily-quota detection, no durable checkpointing. | Added serialized Gemini cooldown gate (`GEMINI_MIN_INTERVAL_SECONDS`), Retry-After + jittered backoff, `GEMINI_FALLBACK_MODEL` chain, optional Groq fallback (`GEMINI_FALLBACK_TO_GROQ`), and **`paused_rate_limit`** pause state preserving 100% of generated files in `state/checkpoints/<run_id>.json`. |
| **Stuck infinite loops in Tester / Debugger** | Debugger received all files, no progress/hash checks, Tester wasted LLM calls mid-loop. | Added `_error_signature()` + `seen_source_hashes` anti-loop detection (stops immediately as `repair_loop_detected` if a patch makes no progress or the exact error repeats), `_select_failing_files()` (sends only implicated files), and skipped Tester LLM calls mid-repair. |
| **No Daytona live preview / runtime testing** | Orchestrator was disconnected from `WebX-Studio/backend/build-service`. | Added `app/adapters/build_provider.py` (`HttpBuildServiceClient`) connecting Orchestrator → Build Service → **Daytona sandbox** for builds (`POST /builds`) and signed HTTPS live previews (`POST /v1/runs/{id}/preview/start`, `status`, `url`, `stop`). |
| **User changes & cross-folder wiring** | `compose.yaml` pointed at an old path (`../Temp_Push/AI_Web`). | Updated `compose.yaml` and `compose.azure.yaml` to point to `../WebX-Studio-feat-ai-orchestration` and added CORS + `.env.example` files for localhost & Azure. |

---

## 2. Generated Stack & Agent-to-Model Routing Matrix

**Generated Stack (Option B — 9 streamlined files, compulsory Daytona sandbox):**
- **Frontend:** React 19 (Vite, JSX) + Tailwind CSS v4 + `lucide-react` icons
- **Backend:** FastAPI + SQLAlchemy 2.x (SQLite inside Daytona sandbox, PostgreSQL via `DATABASE_URL` in production)
- **Live Preview:** Compulsory — automatically built, verified, and launched inside Daytona before `awaiting_review` (`AUTO_START_PREVIEW=true`, `REQUIRE_DAYTONA_SANDBOX=true`).

| Agent Role | Provider | Default Model | Fallback / Escalation |
| --- | --- | --- | --- |
| **Supervisor** | Groq API | `llama-3.3-70b-versatile` | `llama-3.1-8b-instant` |
| **Architect** | Groq API | `llama-3.3-70b-versatile` | `llama-3.1-8b-instant` |
| **Code Generator** | Gemini API | `gemini-2.5-flash` | `gemini-2.0-flash` → pause with checkpoint (or Groq if `GEMINI_FALLBACK_TO_GROQ=true`) |
| **Testing** | Static + Daytona + Groq | `llama-3.3-70b-versatile` | Skips LLM call mid-repair to save quota |
| **Debugger (Attempt 1)** | Groq API | `llama-3.3-70b-versatile` | Targeted failing files only |
| **Debugger (Attempt 2+)** | Gemini API | `gemini-2.5-flash` | Escalates to Gemini only if attempt 1 didn't resolve |
| **Code Quality** | Groq API | `llama-3.3-70b-versatile` | Compact file excerpts to fit token limits |

> **Why `llama-3.3-70b-versatile`?**
> On Groq, `llama-3.3-70b-versatile` offers the best combination of speed, strong instruction/schema adherence for JSON mode (`response_format: { type: "json_object" }`), and code reasoning quality for planning, debugging first-pass fixes, and quality review—at a fraction of the latency of local Ollama `qwen2.5-coder:7b`. Both `GROQ_MODEL` and `GROQ_FALLBACK_MODEL` are configurable via `.env`.

---

## 3. Files Created / Modified

### `WebX-Studio-feat-ai-orchestration/`
- **Added** `app/checkpoints.py` — Durable JSON checkpoint store (`RunCheckpointStore`) and deterministic `compute_source_hash()` matching `build-service` byte-for-byte.
- **Added** `app/llm_router.py` — `HybridLLMRouter` (Groq + Gemini), `RateLimitQuotaError`, cooldown gate, daily-quota detection, and JSON schema-repair retry.
- **Added** `app/adapters/__init__.py` & `app/adapters/build_provider.py` — `StaticBuildProvider` and `HttpBuildServiceClient` connected to `WebX-Studio/backend/build-service` (Daytona).
- **Updated** `app/settings.py` — Replaced Ollama settings with Groq, Gemini, Daytona `BUILD_PROVIDER`, CORS, and checkpoint settings.
- **Updated** `app/model.py` — Delegates live generation to `HybridLLMRouter`; keeps `LocalPreviewModel` solely for offline `USE_TEMPLATE_PREVIEW=true` testing.
- **Updated** `app/graph.py` — Added anti-loop guards (`_error_signature`, `seen_source_hashes`, `_select_failing_files`), infrastructure-failure protection (never consumes code repairs), checkpointing on every stage, and `use_coding_llm` escalation.
- **Updated** `app/main.py` — Added `CORSMiddleware`, `paused_rate_limit` handler, and endpoints:
  - `GET /v1/runs/{run_id}/checkpoint`
  - `POST /v1/runs/{run_id}/resume` (`{"reset_repairs": true|false, "feedback": "..."}`)
  - `POST /v1/runs/{run_id}/preview/start`
  - `GET /v1/runs/{run_id}/preview/status`
  - `GET /v1/runs/{run_id}/preview/url`
  - `POST /v1/runs/{run_id}/preview/stop`
- **Added** `.env.example` — Complete configuration template for localhost & Azure.
- **Added** `tests/test_upgrades.py` — Automated tests for checkpoints, anti-loop guard, rate-limit pause/resume, and Daytona preview proxy.

### `WebX-Studio/`
- **Updated** `compose.yaml` & `compose.azure.yaml` — Connected `ai` service context to `../WebX-Studio-feat-ai-orchestration` and exposed local port `18001` in `compose.yaml`.
- **Added** `frontend/.env.example` — Frontend proxy & API URL template.
- **Added** `docs/ORCHESTRATION_UPGRADE_GUIDE.md` — This guide.

---

## 4. Environment Setup (`.env.example` Locations)

Copy each `.env.example` to `.env` (or `.env.local` for Next.js) and fill in your values:

| Service | Template File | Target File | Required Keys |
| --- | --- | --- | --- |
| **AI Orchestrator (8001)** | `WebX-Studio-feat-ai-orchestration/.env.example` | `.env` | `GROQ_API_KEY`, `GEMINI_API_KEY`, `BUILD_PROVIDER=http`, `BUILD_SERVICE_URL=http://127.0.0.1:8002`, `BUILD_SERVICE_INTERNAL_KEY` |
| **Build Service / Daytona (8002)** | `WebX-Studio/backend/build-service/.env.example` | `.env` | `DAYTONA_API_KEY`, `BUILD_SERVICE_INTERNAL_KEY` (must match Orchestrator!), `DAYTONA_PREVIEW_DOMAIN=proxy.daytona.work` |
| **Workspace Service (8000)** | `WebX-Studio/backend/workspace-service/.env.example` | `.env` | `RUNTIME_DATABASE_DSN`, `AUTH_DATABASE_DSN`, `SESSION_SECRET`, `INTERNAL_SERVICE_KEY`, `AGENT_SERVICE_URL=http://127.0.0.1:8001` |
| **Frontend (3000)** | `WebX-Studio/frontend/.env.example` | `.env.local` | `WORKSPACE_PROXY_URL=http://127.0.0.1:8000` |

> **Never commit `.env` files containing real API keys.**

---

## 5. How to Run & Test Locally (Windows PowerShell)

### Terminal 1 — Build Service (Daytona Sandbox, port 8002)
```powershell
cd WebX-Studio\backend\build-service
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env   # Fill in DAYTONA_API_KEY and BUILD_SERVICE_INTERNAL_KEY
python -m uvicorn app.main:app --host 127.0.0.1 --port 8002 --reload
```

### Terminal 2 — AI Orchestrator (Groq + Gemini, port 8001)
```powershell
cd WebX-Studio-feat-ai-orchestration
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env   # Fill in GROQ_API_KEY, GEMINI_API_KEY, BUILD_SERVICE_INTERNAL_KEY
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 --reload
```
Verify health: open `http://127.0.0.1:8001/health` — confirm:
- `"groq_configured": true`
- `"gemini_configured": true`
- `"build_provider": { "provider": "daytona", "status": "ok" }`

### Terminal 3 — Frontend (Next.js, port 3000)
```powershell
cd WebX-Studio\frontend
copy .env.example .env.local
npm install
npm run dev
```

### Run Automated Orchestration Tests
```powershell
cd WebX-Studio-feat-ai-orchestration
.\.venv\Scripts\Activate.ps1
python -m unittest discover -s tests -v
```

---

## 6. How to Test Rate-Limit Pause, Resume & Daytona Preview

1. **Create a run**:
```powershell
$body = '{"project_id":"demo","base_revision":"local","prompt":"Build a product catalog with name, price, category filter, and search."}'
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs" `
  -Headers @{ "Idempotency-Key" = "demo-run-0001"; "Content-Type" = "application/json" } `
  -Body $body
```
2. **Inspect checkpoint at any time**:
```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8001/v1/runs/<RUN_ID>/checkpoint"
```
3. **Approve plan (or request plan revision)**:
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/<RUN_ID>/plan-approval" `
  -ContentType "application/json" `
  -Body '{"approved":true,"feedback":"Use Deep Slate Dark theme."}'
```
4. **If Gemini hits rate limit (`status == "paused_rate_limit"`) or repairs stop**:
   Wait for quota reset, then resume without losing ANY previous output:
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/<RUN_ID>/resume" `
  -ContentType "application/json" `
  -Body '{"reset_repairs":true}'
```
5. **Launch Daytona Live Preview & get signed URL**:
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/<RUN_ID>/preview/start"
Invoke-RestMethod -Uri "http://127.0.0.1:8001/v1/runs/<RUN_ID>/preview/url"
```
Open the returned `https://5173-<sandbox>.proxy.daytona.work/` URL in your browser to interact with the live running app! When finished:
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/<RUN_ID>/preview/stop"
```

---

## 7. Azure Deployment Checklist

1. Set `APP_ENV=production` and generate strong secrets for:
   - `API_KEY` (required in production by `Settings.validate()`)
   - `BUILD_SERVICE_INTERNAL_KEY` (identical on Orchestrator and Build Service)
   - `INTERNAL_SERVICE_KEY` (identical on Workspace and Orchestrator)
2. Set internal Docker DNS URLs in `.env.mvp.ai`:
   - `BUILD_SERVICE_URL=http://build:8002`
   - `WORKSPACE_SERVICE_URL=http://workspace:8000`
3. Set `CORS_ORIGINS` to your Azure HTTPS frontend origin (no wildcards).
4. Ensure persistent Docker volumes are mounted for:
   - `ai-state:/state` (stores SQLite DB, LangGraph checkpoints, and `state/checkpoints/*.json`)
   - `build-state:/state` (stores Daytona preview lifecycle state)
   - `postgres-data:/var/lib/postgresql/data`
5. Keep `DAYTONA_API_KEY`, `GROQ_API_KEY`, and `GEMINI_API_KEY` in Azure Key Vault / server-side `.env.mvp.*` files—never in frontend env vars.
6. Deploy with:
```bash
docker compose -f compose.azure.yaml up -d --build
```
