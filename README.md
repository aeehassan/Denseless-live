# DenseLess

> A student-centric, web-based Generative AI learning platform designed to improve comprehension and long-term retention through Cognitive Load Adaptation and Spaced Repetition.

## Future updates
The system as-is targets people who want to know. Instead, it should target people who want to study and pass exams. Adjust it to serve as a plugin with a School Management System for universities. There'd be 3 categories of users: Admin, lecturers and students. Lecturers would use it to give sample exam standard Qs and Notes to students then the AI would study the pattern and test students on those Qs and similar sets. This would make them be certain that if they don't use the app, they most certainly will not pass exams/tests and then, they'll not retain info better.

## Tech Stack

| Layer              | Technology                     |
|--------------------|--------------------------------|
| Frontend           | HTML5, CSS3, Jinja2, Vanilla JS |
| Backend            | Python, FastAPI                |
| AI Orchestration   | LangChain (Gemini / Ollama)    |
| Database & Auth    | Supabase (PostgreSQL)          |
| Hosting            | Vercel                         |

I enabled pgvector for vector usage in my supabase

## Quick Start

```bash
# 1. Create & activate a virtual environment
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # macOS / Linux

# 2. Install dependencies
pip install -r requirements.txt

# 3. Fill in your .env file with real credentials
check .env template below and fill in your own credentials

# 4. Run the development server
uvicorn app.main:app --reload
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000) in your browser.

## For testing purposes on live hosted server
username: demo
password: password

## Accessing & Updating the Production Server (Oracle Cloud)

**Server:** Oracle Cloud Always Free VM (Ampere A1, Ubuntu 24.04), region US East (Ashburn)
**Public IP:** 129.213.50.234 (reserved/static)
**Domain:** https://denseless.duckdns.org
**App runs as:** systemd service `denseless` (auto-starts on boot, auto-restarts on crash)

#### 1. Connect via SSH
From Windows PowerShell:
```powershell
ssh -i $HOME\.ssh\oracle_vm_key ubuntu@129.213.50.234
```

#### 2. Pull the latest code
The repo is private, so Git needs the deploy key explicitly unless `~/.ssh/config` is set up (see note below).
```bash
cd ~/Denseless-live
GIT_SSH_COMMAND="ssh -i ~/.ssh/deploy_key" git pull
```

#### 3. Install any new/updated dependencies
```bash
source venv/bin/activate
pip install -r requirements.txt
```

#### 4. Restart the app and confirm it's healthy
```bash
sudo systemctl restart denseless
sudo systemctl status denseless
```
Look for `active (running)` with a fresh "since" timestamp.

#### 5. Watch live logs while testing
In a second SSH window:
```bash
sudo journalctl -u denseless -f
```
Then test the live site (`https://denseless.duckdns.org`) and watch for errors in real time. `Ctrl+C` to stop watching (doesn't stop the app).

---

**One-time setup, if not already done:** to avoid typing `GIT_SSH_COMMAND=...` every time in step 2, add this once:
```bash
cat >> ~/.ssh/config << 'EOF'
Host github.com
  IdentityFile ~/.ssh/deploy_key
  IdentitiesOnly yes
EOF
```
After that, plain `git pull` works on its own.

**Why these steps, briefly:** the app runs as a systemd service (not a manually-run terminal command), so it survives SSH disconnects and VM reboots on its own — but it also means a code update doesn't take effect until you explicitly `restart` it. Git access uses a read-only deploy key (not your personal GitHub login) scoped to just this repo, which is why it needs pointing at explicitly unless configured globally as above.

## Environment Variables

Copy the block below into a new file named `.env` in the project root, then fill in each value. Never commit `.env` to git — it should already be in `.gitignore`.

```env
# ──────────────────────────────────────────────
# DenseLess — Environment Variables
# ──────────────────────────────────────────────

# --- Supabase ---
# Found in: Supabase Dashboard → Project Settings → API
SUPABASE_URL=https://your-project-ref.supabase.co
# Use the "service_role" key, not the "anon" key — this app needs elevated access.
SUPABASE_KEY=

# ── JWT ───────────────────────────────────────────────────────────────────────
# Generate a strong random secret, at least 32 characters.
# Run in terminal: openssl rand -hex 32
JWT_SECRET_KEY=
ALGORITHM="HS256"

# --- LLM Provider ---
# "ollama" = run a local model for development (no API key needed, see LLM_MODEL below)
# "gemini" = use Google's hosted Gemini via Vertex AI (production)
LLM_PROVIDER="gemini"
# If using Ollama, set this to the model tag you've pulled locally, e.g. "llama3"
# If using Gemini, this is unused — the model name is hardcoded in get_llm()
LLM_MODEL=

# --- Google Gemini (only needed when LLM_PROVIDER=gemini) ---
GOOGLE_API_KEY=
GCP_PROJECT_ID="denseless"
GCP_LOCATION="us-central1"

# Vertex AI authentication — pick ONE based on your environment:
#
# Local development:
#   Run `gcloud auth application-default login` once in your terminal.
#   It opens a browser, you sign in, and it saves credentials locally.
#   No env variable needed for this method — leave the line below unset/removed.
#
# Server / production deployment (no browser available):
#   Create a Service Account in GCP Console (IAM & Admin → Service Accounts)
#   with the "Vertex AI User" role, download its JSON key, upload it to the
#   server, and point this at its file path:
# GOOGLE_APPLICATION_CREDENTIALS=/path/to/your/service-account-key.json

# --- Unstructured API (used for document ingestion/parsing) ---
# Found in: unstructured.io dashboard, after creating an account
UNSTRUCT_API_KEY=
UNSTRUCT_API_URL=

# --- Vector store backend ---
# Determines whether retrieval runs against a local Chroma DB or Supabase's
# pgvector-backed store. Uncomment to override the default.
# VECTOR_STORE=chroma
```

## Project Structure

```
DenseLess/
├── app/
│   ├── main.py          # FastAPI entry point
│   ├── database.py      # Supabase client
│   ├── routers/         # API route modules
│   ├── chroma_db/         
│   ├── pdfs/            # All pdfs I can test app with         
│   ├── services/         
│   |   ├── quiz_router.py       
│   |   └── token_service.py
|   |       
│   ├── schemas/         # Pydantic models
│   └── agent/           # LangChain AI orchestration
│       ├── rag/
│       |   ├── chains/
│       |   ├── ingestion/         
│       |   |   ├── data_ingestion.py         
│       |   |   ├── embeddings.py         
│       |   │   └── vector_store.py           
│       |   ├── retrieval/                 
│       |   │   └── retriever.py           
│       |   └── prompts.py                    
│       └── llm.ipynb    # Notebook I used to test my RAG pipeline b4 building the scripts
| 
├── data/                # data that were stored for the local implementation
│   ├── chat_history/
│   ├── ltm/
│   ├── notes/
│   ├── profile/         
│   └── quizzes/           
| 
├── templates/           # Jinja2 HTML templates
│   └── base.html           
| 
├── static/              # CSS, JS, images
│   ├── css/         
│   └── js/           
| 
├── .env                 # Environment variables (not committed)
├── requirements.txt
├── vercel.json
└── README.md
```
