"""
app/main.py
─────────────────────────────────────────────────────────────────────────────

DenseLess — FastAPI Application Entry Point
=============================================
Sets up the FastAPI app, mounts static files,
configures Jinja2 templating, and includes routers.

Run locally:
    uvicorn app.main:app --reload
 
Swagger UI:    http://127.0.0.1:8000/docs
ReDoc:         http://127.0.0.1:8000/redoc
─────────────────────────────────────────────────────────────────────────────
"""

import os
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from dotenv import load_dotenv

from app.routers import auth, library, workspace, quizzes, analytics, dashboard

# ── Load environment variables from .env ─────────────────────────
load_dotenv()

# ── Resolve project paths ────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent.parent  # project root
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

# ── Create the FastAPI application ───────────────────────────────
app = FastAPI(
    title="Denseless API",
    description=(
        "AI-powered study assistant. "
        "Authenticate via `/auth/login`, copy the `access_token`, "
        "click **Authorize** (top right), paste it in. "
        "All protected endpoints will work from that point."
    ),
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

# ── Mount static files (CSS, JS, images) ────────────────────────
# app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# ── Set up Jinja2 template engine ────────────────────────────────
# templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

# ─── CORS ────────────────────────────────────────────────────────────────────
# Tighten allow_origins in production to your actual frontend domain.
# This is to allow only specific frontends to make requests to my API
 
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── Routers ─────────────────────────────────────────────────────────────────
# Each UI screen gets its own router registered here as we build them out.
 
app.include_router(auth.router)
app.include_router(library.router) 
app.include_router(workspace.router)
app.include_router(quizzes.router)
app.include_router(analytics.router)
app.include_router(dashboard.router)
 
# Coming next (added per UI screen):
# app.include_router(qa.router)
# app.include_router(eval.router)
# app.include_router(profile.router)



# ── Health-check / landing route ─────────────────────────────────
@app.get("/", tags=["Health"], summary="API health check")
async def root():
    return {"status": "ok", "service": "Denseless API"}
