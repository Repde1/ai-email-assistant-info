"""Interactive first sign-in and renewal for one local, read-only Gmail inbox."""

import json
import logging
import os
import sqlite3
import sys
from contextlib import closing

import requests
from google.auth.transport.requests import AuthorizedSession, Request
from google_auth_oauthlib.flow import InstalledAppFlow

from gmail_session import SCOPES, connect_gmail
from mail_reliability import ROOT, atomic_write

__all__ = ["connect_gmail"]
PROFILE = "https://gmail.googleapis.com/gmail/v1/users/me/profile"


def known_account():
    database = ROOT / "mail_monitor.sqlite3"
    if not database.exists():
        return None
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=4)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        accounts = set()
        for table in ("mail", "catchup_state"):
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                accounts.update(row[0].casefold() for row in db.execute(
                    f"SELECT DISTINCT account FROM {table} LIMIT 2"
                ))
    if len(accounts) > 1:
        raise ValueError("Multiple mailboxes found")
    return next(iter(accounts), None)


def verify_and_save(creds, expected):
    if not creds.refresh_token or set(creds.granted_scopes or creds.scopes or ()) != set(SCOPES):
        return "scope"
    with requests.Session() as session:
        creds.refresh(Request(session=session))
    if not creds.valid or set(creds.granted_scopes or creds.scopes or ()) != set(SCOPES):
        return "scope"
    with AuthorizedSession(creds) as session:
        response = session.get(PROFILE, params={"fields": "emailAddress"}, timeout=15)
        response.raise_for_status()
        actual = response.json()["emailAddress"].casefold()
    if not actual or (expected and actual != expected) or expected != known_account():
        return "account"
    atomic_write(ROOT / "token.json", lambda out: out.write(creds.to_json()))
    return "connected"


def authorize():
    client = ROOT / "credentials.json"
    if not client.is_file() or client.is_symlink():
        print("Save your own Desktop app OAuth file as credentials.json in the project folder.")
        return 1
    client.chmod(0o600)
    config = json.loads(client.read_text(encoding="utf-8"))
    app = config.get("installed", {})
    if (
        "web" in config
        or app.get("auth_uri") not in ("https://accounts.google.com/o/oauth2/auth",
                                        "https://accounts.google.com/o/oauth2/v2/auth")
        or app.get("token_uri") != "https://oauth2.googleapis.com/token"
    ):
        print("Expected a Google Desktop app client. Check the downloaded configuration.")
        return 1
    expected = known_account()
    flow = InstalledAppFlow.from_client_config(config, SCOPES, autogenerate_code_verifier=True)
    print("Approve Gmail read-only access in your browser on this computer.", flush=True)
    creds = flow.run_local_server(
        host="127.0.0.1", port=0, timeout_seconds=600, prompt="consent",
        authorization_prompt_message=None,
        success_message="Return to the terminal to check the result. You can close this tab.",
    )
    status = verify_and_save(creds, expected)
    if status == "scope":
        print("Could not verify renewable read-only access. The existing login is unchanged.")
        return 1
    if status == "account":
        print("This mailbox does not match the cache. Use the original account or a fresh folder.")
        return 1
    print("Connected. Read-only access and token renewal verified.")
    return 0


if __name__ == "__main__":
    os.umask(0o077)
    logging.disable(logging.CRITICAL)
    try:
        sys.exit(authorize())
    except Exception as exc:
        print("Sign-in failed (" + type(exc).__name__ + "). Check the Gmail API, OAuth client and network.")
        sys.exit(1)
