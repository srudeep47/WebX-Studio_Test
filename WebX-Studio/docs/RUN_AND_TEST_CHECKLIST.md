# WebX Studio — Step-by-Step Run & Test Checklist (Windows PowerShell)

Follow these steps **in exact order** to launch all services locally, verify every AI agent is working, test checkpoint/resume, and open the live Daytona website preview.

---

## Step 0: Fill in Your `.env` Files (One-Time Setup)

Copy each `.env.example` file and fill in your API keys. **Generate one random shared secret** for `BUILD_SERVICE_INTERNAL_KEY` and paste the **exact same value** in both Build Service and AI Orchestrator.

```powershell
# Quick helper to generate a random internal key
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

| Order | Copy From → To | Required Values to Fill |
| --- | --- | --- |
| 1 | `WebX-Studio\backend\build-service\.env.example` → `.env` | `DAYTONA_API_KEY`, `BUILD_SERVICE_INTERNAL_KEY` |
| 2 | `WebX-Studio-feat-ai-orchestration\.env.example` → `.env` | `GROQ_API_KEY`, `GEMINI_API_KEY`, `BUILD_SERVICE_INTERNAL_KEY` (same value as above), `BUILD_PROVIDER=http`, `REQUIRE_DAYTONA_SANDBOX=true`, `AUTO_START_PREVIEW=true`, `BUILD_SERVICE_URL=http://127.0.0.1:8002` |
| 3 | `WebX-Studio\backend\workspace-service\.env.example` → `.env` | Only needed if running the full database-backed Workspace Service (`RUNTIME_DATABASE_DSN`, `AUTH_DATABASE_DSN`, `SESSION_SECRET`, `INTERNAL_SERVICE_KEY`, `AGENT_SERVICE_URL=http://127.0.0.1:8001`) |
| 4 | `WebX-Studio\frontend\.env.example` → `.env.local` | `WORKSPACE_PROXY_URL=http://127.0.0.1:8000`, `NEXT_PUBLIC_ORCHESTRATOR_URL=http://127.0.0.1:8001` |

> **Testing without Daytona/API keys?**
> In `WebX-Studio-feat-ai-orchestration\.env`, temporarily set `USE_TEMPLATE_PREVIEW=true`, `BUILD_PROVIDER=static`, `REQUIRE_DAYTONA_SANDBOX=false`, and `AUTO_START_PREVIEW=false`. (Normally Daytona is **compulsory**.)

---

## Step 1: Start Service 1 — Build Service / Daytona (Terminal 1, Port 8002)

```powershell
cd C:\Users\User\Desktop\PROJECTS\Webx-studio\WebX-Studio\backend\build-service
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env    # skip if you already created .env
python -m uvicorn app.main:app --host 127.0.0.1 --port 8002 --reload
```

**Verify Terminal 1 is healthy** (open a separate PowerShell tab or browser):
```powershell
Invoke-RestMethod http://127.0.0.1:8002/health
```
Expected: `status: ok`, `service: build-service`.

---

## Step 2: Start Service 2 — AI Orchestrator / 6 Agents (Terminal 2, Port 8001)

```powershell
cd C:\Users\User\Desktop\PROJECTS\Webx-studio\WebX-Studio-feat-ai-orchestration
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env    # skip if you already created .env
python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 --reload
```

**Verify Terminal 2 is healthy:**
```powershell
Invoke-RestMethod http://127.0.0.1:8001/health | ConvertTo-Json -Depth 5
```
Expected checklist:
- `"status": "ok"`
- `"model_mode": "hybrid_groq_gemini"`
- `"groq_configured": true`
- `"gemini_configured": true`
- `"build_provider": { "status": "ok", "provider": "daytona", "sandbox_enabled": true }`

You can also open the interactive API docs in your browser:
- `http://127.0.0.1:8001/docs`

---

## Step 3: Start Service 3 — Frontend Website (Terminal 3, Port 3000)

```powershell
cd C:\Users\User\Desktop\PROJECTS\Webx-studio\WebX-Studio\frontend
copy .env.example .env.local   # skip if you already created .env.local
npm install
npm run dev
```

Open **`http://localhost:3000`** in your browser to verify the WebX Studio frontend loads.

*(Optional — if running the full Workspace Service with PostgreSQL, start it via Docker Compose instead:)*
```powershell
cd C:\Users\User\Desktop\PROJECTS\Webx-studio\WebX-Studio
docker compose up -d --build
```

---

## Step 4: Run Automated Tests (Verify Code, Checkpoints & Anti-Loop Guards)

Open a new PowerShell window:

```powershell
cd C:\Users\User\Desktop\PROJECTS\Webx-studio\WebX-Studio-feat-ai-orchestration
.\.venv\Scripts\Activate.ps1
python -m unittest discover -s tests -v
```

Expected: All tests in `test_orchestration.py` and `test_upgrades.py` pass (`OK`).

This confirms:
- Prompt CO-STAR structure & dependency allowlists
- Checkpoint save/load/hash roundtrip
- Rate-limit pause (`paused_rate_limit`) & resume without losing generated files
- Stuck debugger loop stops immediately on identical hash
- Daytona preview proxy endpoints (`start`, `status`, `url`, `stop`)

---

## Step 5: Live End-to-End Agent Test (Verify Groq + Gemini + Daytona)

Run these commands one by one in PowerShell to test every single agent in sequence:

### 5.1 Check agent routing metadata
```powershell
Invoke-RestMethod http://127.0.0.1:8001/v1/meta | ConvertTo-Json -Depth 5
```
Confirm each agent's provider:
- `supervisor` → `groq`
- `architecture` → `groq`
- `code_generation` → `gemini`
- `testing` → `groq+daytona`
- `debugging` → `groq->gemini`
- `code_quality` → `groq`

### 5.2 Start a generation run
```powershell
$headers = @{ "Idempotency-Key" = "test-run-$(Get-Random)"; "Content-Type" = "application/json" }
$body = @{
  project_id = "demo-catalog"
  base_revision = "local"
  prompt = "Build a product catalog with name, price, category filter, search, and clean light UI."
} | ConvertTo-Json

$run = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs" -Headers $headers -Body $body
$RUN_ID = $run.run_id
Write-Host "RUN_ID = $RUN_ID"
```

### 5.3 Poll status until `awaiting_plan` (Supervisor + Architect ran on Groq)
```powershell
Invoke-RestMethod "http://127.0.0.1:8001/v1/runs/$RUN_ID" | Select-Object run_id, status
```

### 5.4 Inspect saved checkpoint (verify progress is preserved on disk)
```powershell
Invoke-RestMethod "http://127.0.0.1:8001/v1/runs/$RUN_ID/checkpoint" | ConvertTo-Json -Depth 5
```
You should see `completed_stages` containing `"supervisor"` and `"architect"`.

### 5.5 Approve plan (triggers Gemini Generator → Daytona Tester → Groq Quality)
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/$RUN_ID/plan-approval" `
  -ContentType "application/json" `
  -Body '{"approved":true,"feedback":"Use Deep Slate Dark theme."}'
```

### 5.6 Monitor status until `awaiting_review`
```powershell
Invoke-RestMethod "http://127.0.0.1:8001/v1/runs/$RUN_ID" | Select-Object run_id, status
```
Check if it paused on Gemini rate limit:
- If `status` is **`paused_rate_limit`**: wait for quota reset, then resume **without losing any earlier work**:
  ```powershell
  Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/$RUN_ID/resume" `
    -ContentType "application/json" `
    -Body '{"reset_repairs":true}'
  ```
- If `status` is **`failed`** with `repair_loop_detected`: inspect checkpoint (`GET .../checkpoint`) and resume with `reset_repairs: true`.

### 5.7 Open the Auto-Started Daytona Live Preview (React + Tailwind + FastAPI)
Because `AUTO_START_PREVIEW=true`, the orchestrator **automatically starts the Daytona sandbox and fetches the live preview URL before entering `awaiting_review`**. Read it straight from the run state:
```powershell
$runState = Invoke-RestMethod "http://127.0.0.1:8001/v1/runs/$RUN_ID"
Write-Host "PREVIEW STATUS:   $($runState.state.preview_status)"
Write-Host "LIVE WEBSITE URL: $($runState.state.preview_url)"
```
Open the printed `https://5173-...proxy.daytona.work/` URL in your browser!

*(Only if preview startup failed or expired, retry manually:)*
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/$RUN_ID/preview/start" | ConvertTo-Json -Depth 5
$preview = Invoke-RestMethod -Uri "http://127.0.0.1:8001/v1/runs/$RUN_ID/preview/url"
Write-Host "LIVE WEBSITE URL: $($preview.preview_url)"
```

### 5.8 (Optional) Request changes to verify user feedback updates files
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/$RUN_ID/review" `
  -ContentType "application/json" `
  -Body '{"approved":false,"request_changes":true,"feedback":"Add a Reset Filters button and sort by price."}'
```

### 5.9 Approve candidate, export ZIP & stop Daytona sandbox
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/$RUN_ID/review" `
  -ContentType "application/json" `
  -Body '{"approved":true}'

Invoke-WebRequest -Uri "http://127.0.0.1:8001/v1/runs/$RUN_ID/export.zip" -OutFile "generated-app.zip"
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8001/v1/runs/$RUN_ID/preview/stop"
```

---

## Step 6: Quick Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `status: "paused_rate_limit"` | Gemini free-tier quota hit | Wait for reset & call `POST /v1/runs/$RUN_ID/resume`, OR set `GEMINI_FALLBACK_TO_GROQ=true` in `.env` |
| `error_category: "repair_loop_detected"` | Debugger returned same code hash or exact same error repeated | Checkpoint saved — inspect `GET .../checkpoint` and resume or give explicit feedback |
| `build_provider.status: "unreachable"` | Build Service (8002) isn't running or wrong URL | Start Terminal 1 (`8002`) and check `BUILD_SERVICE_URL=http://127.0.0.1:8002` |
| `HTTP 401` on Daytona preview/build | `BUILD_SERVICE_INTERNAL_KEY` mismatch | Make it identical in both `.env` files (Build Service and AI Orchestrator) |
| `GROQ_API_KEY is not configured` | Missing key in `.env` | Add your Groq key from `https://console.groq.com/keys` and restart Terminal 2 |
| `ModuleNotFoundError: fastapi` | Running global Python instead of `.venv` | Run `.\.venv\Scripts\Activate.ps1` inside the service folder first |
| Azure deploy fails on startup | `APP_ENV=production` without `API_KEY` | Set a strong `API_KEY` in `.env.mvp.ai` and run `docker compose -f compose.azure.yaml up -d --build` |
