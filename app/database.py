"""
app/database.py
─────────────────────────────────────────────────────────────────────────────

DenseLess — Supabase Database Client
======================================
Initialises a Supabase client using credentials
loaded from environment variables.

Uses the service_role key, which bypasses all RLS policies freely.
This is intentional — all 15 tables have RESTRICTIVE / USING (false)
policies for anon and authenticated, meaning the service role is the
only key that can read or write anything.
 
Never to expose this key on the frontend.
"""

import os
from supabase import create_client, Client
from dotenv import load_dotenv

load_dotenv()

# ── Read credentials from .env ───────────────────────────────────
SUPABASE_URL: str = os.environ["SUPABASE_URL"]
SUPABASE_KEY: str = os.environ["SUPABASE_KEY"]

# ── Validate that credentials are present ────────────────────────
if not SUPABASE_URL or not SUPABASE_KEY:
    raise EnvironmentError(
        "Missing SUPABASE_URL or SUPABASE_KEY in your .env file. "
        "Please set them before starting the server."
    )

# ── Create and export the Supabase client ────────────────────────
supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
