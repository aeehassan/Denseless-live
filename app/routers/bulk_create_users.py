"""
app/routers/bulk_create_users.py
─────────────────────────────────────────────────────────────────────────────
One-off admin script: bulk-create tester accounts from a spreadsheet.

Reads a .xlsx/.csv file with columns (case-insensitive, order doesn't matter):
    name | username | password | phone_number

For each row it:
    1. Hashes the password with the same bcrypt helper auth.py uses
       (app.core.security.hash_password), so these accounts can log in
       through the normal /auth/login flow.
    2. Inserts a `users` row with role hardcoded to 'tester'.
    3. Inserts a matching `learner_profiles` row with tokens_remaining = 500_000.
    4. Skips rows whose username already exists (logged, not overwritten).

This bypasses the /auth/signup endpoint entirely — it talks to Supabase
directly using the service role key, which is why it must be run from a
trusted machine (your own backend environment), never exposed as an API route.

Usage:
    python -m app.routers.bulk_create_users path/to/testers.xlsx
    python -m app.routers.bulk_create_users path/to/testers.xlsx --dry-run

Loads variables from a `.env` file in the current working directory (same
one your app already uses), so run this from your project root:
    SUPABASE_URL
    SUPABASE_SERVICE_ROLE_KEY   (NOT the anon key — RLS is restrictive for anon)

Also requires `pandas`, `openpyxl`, and `python-dotenv`:
    pip install pandas openpyxl python-dotenv
─────────────────────────────────────────────────────────────────────────────
"""

import os
import sys
import uuid
import logging
import argparse
from datetime import datetime, timezone

import pandas as pd
from dotenv import load_dotenv
from supabase import create_client, Client

# Must run BEFORE importing app.core.security — that module reads
# os.environ["JWT_SECRET_KEY"] etc. at import time, so the .env file
# needs to already be loaded by the time this import executes.
load_dotenv(".env")

from app.core.security import hash_password

logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
logger = logging.getLogger(__name__)

REQUIRED_COLUMNS = ["name", "username", "password", "phone_number"]
DEFAULT_TOKENS_REMAINING = 500_000

# ─── Setup ───────────────────────────────────────────────────────────────────


def get_supabase_client() -> Client:
    """Builds a Supabase client using the service role key.

    Raises:
        SystemExit: If SUPABASE_URL or SUPABASE_SERVICE_ROLE_KEY is missing.

    Returns:
        An authenticated Supabase client that bypasses RLS.
    """
    url = os.environ.get("SUPABASE_URL")
    key = os.environ["SUPABASE_KEY"]

    if not url or not key:
        logger.error(
            "Missing SUPABASE_URL or SUPABASE_KEY environment variables."
        )
        sys.exit(1)

    return create_client(url, key)


def load_rows(file_path: str) -> list[dict]:
    """Reads the spreadsheet and normalizes it into a list of row dicts.

    Accepts .xlsx or .csv. Column matching is case-insensitive and tolerant
    of surrounding whitespace (e.g. "Phone Number" -> "phone_number").

    Args:
        file_path: Path to the .xlsx or .csv file.

    Raises:
        SystemExit: If the file can't be read or is missing required columns.

    Returns:
        List of row dicts with keys: name, username, password, phone_number.
    """
    try:
        if file_path.lower().endswith(".csv"):
            df = pd.read_csv(file_path, dtype=str)
        else:
            df = pd.read_excel(file_path, dtype=str)
    except Exception as e:
        logger.error(f"Failed to read {file_path}: {e}")
        sys.exit(1)

    df.columns = [str(c).strip().lower().replace(" ", "_") for c in df.columns]

    missing = [c for c in REQUIRED_COLUMNS if c not in df.columns]
    if missing:
        logger.error(f"Spreadsheet is missing required column(s): {missing}")
        sys.exit(1)

    df = df[REQUIRED_COLUMNS].fillna("")
    rows = df.to_dict(orient="records")

    # Drop fully-blank rows (common at the end of exported spreadsheets)
    rows = [r for r in rows if r["username"].strip() and r["password"].strip()]

    return rows


# ─── Core logic ──────────────────────────────────────────────────────────────


def username_exists(supabase: Client, username: str) -> bool:
    """Checks whether a username already exists in `users` (any deletion state).

    Args:
        supabase: Supabase client.
        username: Username to check.

    Returns:
        True if a row with this username already exists.
    """
    result = (
        supabase.table("users").select("id").eq("username", username).execute()
    )
    return bool(result.data)


def create_user_and_profile(supabase: Client, row: dict) -> dict:
    """Inserts one `users` row and its matching `learner_profiles` row.

    Args:
        supabase: Supabase client.
        row: Dict with name, username, password, phone_number.

    Returns:
        A result dict: {"username", "status", "user_id", "error"}.
        status is one of "created", "skipped_duplicate", "failed".
    """
    username = row["username"].strip()
    user_id = str(uuid.uuid4())

    if username_exists(supabase, username):
        return {
            "username": username,
            "status": "skipped_duplicate",
            "user_id": None,
            "error": None,
        }

    user_row = {
        "id": user_id,
        "name": row["name"].strip(),
        "username": username,
        "password_hash": hash_password(row["password"]),
        "phone_number": row["phone_number"].strip() or None,
        "role": "tester",
    }

    try:
        supabase.table("users").insert(user_row).execute()
    except Exception as e:
        logger.error(f"Failed to insert user '{username}': {e}")
        return {
            "username": username,
            "status": "failed",
            "user_id": None,
            "error": str(e),
        }

    profile_row = {
        "id": str(uuid.uuid4()),
        "user_id": user_id,
        "learning_pace": "average",
        "tokens_remaining": DEFAULT_TOKENS_REMAINING,
        "tokens_used": 0,
        "strong_topics": [],
        "weak_topics": [],
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    try:
        supabase.table("learner_profiles").insert(profile_row).execute()
    except Exception as e:
        # User row exists but profile failed — flag it clearly so it can be
        # fixed manually rather than silently leaving an orphaned account.
        logger.error(
            f"User '{username}' created (id={user_id}) but learner_profile "
            f"insert failed: {e}"
        )
        return {
            "username": username,
            "status": "failed",
            "user_id": user_id,
            "error": f"user created, profile failed: {e}",
        }

    return {
        "username": username,
        "status": "created",
        "user_id": user_id,
        "error": None,
    }


# ─── Entry point ─────────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(
        description="Bulk-create tester accounts from a spreadsheet."
    )
    parser.add_argument("file_path", help="Path to the .xlsx or .csv file")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and validate the spreadsheet without writing to Supabase.",
    )
    args = parser.parse_args()

    rows = load_rows(args.file_path)
    logger.info(f"Loaded {len(rows)} row(s) from {args.file_path}.")

    if args.dry_run:
        for r in rows:
            logger.info(f"[DRY RUN] Would create: {r['username']}")
        logger.info("Dry run complete. No data was written.")
        return

    supabase = get_supabase_client()

    results = [create_user_and_profile(supabase, row) for row in rows]

    created = [r for r in results if r["status"] == "created"]
    skipped = [r for r in results if r["status"] == "skipped_duplicate"]
    failed = [r for r in results if r["status"] == "failed"]

    logger.info("─" * 60)
    logger.info(f"Created:  {len(created)}")
    logger.info(f"Skipped (duplicate username): {len(skipped)}")
    logger.info(f"Failed:   {len(failed)}")

    if skipped:
        logger.info(f"Duplicates: {[r['username'] for r in skipped]}")
    if failed:
        for r in failed:
            logger.info(f"  FAILED - {r['username']}: {r['error']}")


if __name__ == "__main__":
    main()