# DenseLess

> A student-centric, web-based Generative AI learning platform designed to improve comprehension and long-term retention through Cognitive Load Adaptation and Spaced Repetition.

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
ACCESS_TOKEN_EXPIRE_MINUTES=1440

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
