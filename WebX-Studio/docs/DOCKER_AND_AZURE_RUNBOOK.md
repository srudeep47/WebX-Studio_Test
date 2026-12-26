# WebX Studio — Complete Docker, Live Website & Azure Guide

This guide walks you from a **fresh clone** (on your machine, a teammate's laptop, or an Azure VM) to running the full stack in **Docker Compose** and seeing your generated React + Tailwind + FastAPI apps live inside the **Daytona preview iframe** in the website UI.

---

## 1. Architecture & Ports (Docker Compose)

| Service | Folder | Internal Port | Host Port (`compose.yaml`) | Purpose |
| --- | --- | --- | --- | --- |
| **frontend** | `WebX-Studio/frontend` | `3000` | `127.0.0.1:13000` | Next.js WebX Studio UI (auto-opens Daytona preview iframe) |
| **workspace** | `WebX-Studio/backend/workspace-service` | `8000` | `127.0.0.1:18000` | Auth, projects, snapshots, delegation, preview proxy |
| **ai** | `WebX-Studio-feat-ai-orchestration` | `8001` | `127.0.0.1:18001` | 6-agent LangGraph orchestrator (Groq + Gemini) & Studio UI |
| **build** | `WebX-Studio/backend/build-service` | `8002` | *(internal only)* | Daytona sandbox builder, tester, and signed preview URLs |
| **postgres** | `postgres:16` | `5432` | *(internal only)* | Workspace & auth database |

---

## 2. Fresh-Laptop Setup (Before `docker compose up`)

### Step 1: Clone the repo & check `.gitignore`
The root `.gitignore` excludes all `.env`, `.env.mvp.*`, `.venv/`, `node_modules/`, and `state/` files so no secrets are ever pushed to GitHub.

### Step 2: Create the 3 source `.env` files from `.env.example`

Generate a shared internal key first (run once in PowerShell or bash):
```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

1. **`WebX-Studio-feat-ai-orchestration\.env`** (copy from `.env.example`):
   - `GROQ_API_KEY=<your-groq-key>`
   - `GROQ_MODEL=openai/gpt-oss-120b`
   - `GROQ_FALLBACK_MODEL=openai/gpt-oss-20b`
   - `GEMINI_API_KEY=<your-gemini-key>`
   - `GEMINI_MODEL=gemini-3.5-flash-lite`
   - `GEMINI_FALLBACK_MODEL=gemini-3.5-flash`
   - `BUILD_PROVIDER=http`
   - `REQUIRE_DAYTONA_SANDBOX=true`
   - `AUTO_START_PREVIEW=true`
   - `BUILD_SERVICE_INTERNAL_KEY=<paste-shared-key>`

2. **`WebX-Studio\backend\build-service\.env`** (copy from `.env.example`):
   - `DAYTONA_API_KEY=<your-daytona-key>`
   - `DAYTONA_PREVIEW_DOMAIN=daytonaproxy01.net` *(match the domain your Daytona account returns)*
   - `BUILD_SERVICE_INTERNAL_KEY=<same-shared-key>`

3. **`WebX-Studio\backend\workspace-service\.env`** (copy from `.env.example`):
   - Leave `DELEGATION_PRIVATE_KEY` / `DELEGATION_PUBLIC_KEY` empty — `prepare-mvp.py` generates the RSA keypair automatically!

### Step 3: Generate Docker `.env.mvp.*` files
```powershell
cd WebX-Studio
pip install cryptography python-dotenv
python deploy\prepare-mvp.py
```
This creates `.env.mvp.postgres`, `.env.mvp.workspace`, `.env.mvp.ai`, and `.env.mvp.build` (all git-ignored).

> **Note:** If you ever change an API key later, update the `.env.mvp.*` file (or delete `.env.mvp.*` and re-run `python deploy\prepare-mvp.py`) and recreate the container.

---

## 3. Start Everything in Docker Compose

```powershell
cd WebX-Studio
docker compose up -d --build
```

Check all 5 containers are running & healthy:
```powershell
docker compose ps
```

Verify AI Orchestrator + Daytona connection:
```powershell
Invoke-RestMethod http://127.0.0.1:18001/health | ConvertTo-Json -Depth 5
```
Expected:
- `"status": "ok"`
- `"groq_configured": true`
- `"gemini_configured": true`
- `"build_provider": { "status": "ok", "provider": "daytona", "sandbox_enabled": true }`

---

## 4. Test the Full Website End-to-End

### Option A: Standalone AI Studio UI (`http://localhost:18001/`)
1. Open **`http://localhost:18001/`** in your browser.
2. Enter a prompt (e.g., *"Build a product catalog with name, price, category filter, and search."*) and click **Generate**.
3. Wait for Supervisor + Architect (Groq) → review & click **Approve Plan**.
4. Gemini generates the **9-file React + Tailwind + Lucide + FastAPI** app → Daytona builds & verifies it → Daytona starts the live preview automatically.
5. The **Preview** tab opens automatically with the live Daytona URL (`https://5173-...daytonaproxy01.net/`) running inside the iframe!

### Option B: Full WebX Studio Next.js App (`http://localhost:13000/`)
1. Open **`http://localhost:13000/`**.
2. Click **Start a project** → **Create an account** → **Sign in**.
3. Create a workspace and submit a project brief.
4. Approve the plan when it pauses at `awaiting_plan`.
5. When the candidate is ready for review, the UI **automatically switches to the Preview view**, starts the Daytona sandbox if not already running, displays the `https://5173-...daytonaproxy01.net/` URL in the address bar, and renders the live app inside the iframe!
6. Click **Approve this revision** or **Download ZIP** when satisfied.

---

## 5. Deploying to Azure (`compose.azure.yaml`)

1. On your Azure VM, create the 3 persistent Docker volumes once:
   ```bash
   docker volume create webx_postgres_data
   docker volume create webx_ai_state
   docker volume create webx_build_state
   ```
2. Export the volume names (or put them in `WebX-Studio/.env`):
   ```bash
   export AZURE_POSTGRES_VOLUME=webx_postgres_data
   export AZURE_AI_VOLUME=webx_ai_state
   export AZURE_BUILD_VOLUME=webx_build_state
   ```
3. In `.env.mvp.ai` and `.env.mvp.workspace`, set `CORS_ORIGINS` to your Azure HTTPS domain (e.g., `https://studio.yourdomain.com`).
4. Ensure `APP_ENV=production` and `API_KEY` is set in `.env.mvp.ai` (generated automatically by `prepare-mvp.py`).
5. Launch production stack behind Nginx/HTTPS (`deploy/nginx-https.conf.example`):
   ```bash
   cd WebX-Studio
   docker compose -f compose.azure.yaml up -d --build
   ```

---

## 6. Useful Docker Troubleshooting Commands

```powershell
# View logs for a specific service
docker compose logs -f ai
docker compose logs -f build
docker compose logs -f workspace
docker compose logs -f frontend

# Rebuild a single service after code changes
docker compose up -d --build ai

# Stop everything (preserves volumes)
docker compose down
```
