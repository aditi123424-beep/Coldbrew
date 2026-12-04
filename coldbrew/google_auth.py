"""One Google sign-in for everything Coldbrew does with Google.

How it works (OAuth):
  1. credentials.json identifies Coldbrew as an app you registered in Google
     Cloud. It's not a password and it can't do anything by itself.
  2. `auth google` opens your browser. You sign in to Google yourself and
     approve the permissions below. Coldbrew never sees your password.
  3. Google returns a token, saved in token.json. It holds a long-lived
     "refresh token" that Coldbrew swaps for short-lived access tokens, so you
     don't sign in every day.

Permissions ("scopes"), each the narrowest that does the job:
  gmail.send  send email as you (the digest, to yourself). Can't read your inbox.
  drive.file  only files Coldbrew itself creates (your tracker sheet). It can't
              see any other file in your Drive. Google rates it non-sensitive.

A sign-in covers only the permissions approved at the time. Adding one (as
Phase 7 does) means running `auth google` once more.

Docs: https://developers.google.com/workspace/gmail/api/quickstart/python
      https://developers.google.com/workspace/sheets/api/scopes
"""

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from coldbrew.db.store import PROJECT_ROOT

GMAIL_SEND = "https://www.googleapis.com/auth/gmail.send"
DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
SCOPES = [GMAIL_SEND, DRIVE_FILE]

CREDENTIALS_PATH = PROJECT_ROOT / "credentials.json"
TOKEN_PATH = PROJECT_ROOT / "token.json"
SIGN_IN = "Run: python -m coldbrew.cli auth google"


class GoogleNotReady(Exception):
    """Sign-in is missing, expired, or lacks a permission. The message says what to do."""


def sign_in() -> None:
    """Interactive, one time: opens the browser for you to approve access."""
    if not CREDENTIALS_PATH.exists():
        raise GoogleNotReady(f"{CREDENTIALS_PATH.name} not found in {PROJECT_ROOT}. "
                             "Download it from Google Cloud (OAuth client, type Desktop app).")
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
    # port=0 picks any free port on your computer for Google to send you back to.
    creds = flow.run_local_server(port=0)
    TOKEN_PATH.write_text(creds.to_json())


def load_credentials(needs: str) -> Credentials:
    """The saved sign-in, refreshed if needed, checked for the permission
    `needs`. Never opens a browser, so it's safe for scheduled runs (Phase 8):
    it fails with a clear message instead."""
    if not TOKEN_PATH.exists():
        raise GoogleNotReady(f"Not signed in to Google yet. {SIGN_IN}")
    # No scopes argument: load exactly what you approved, so we can check it.
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH))
    if not creds.has_scopes([needs]):
        # e.g. signed in during Phase 6 (email only), before Sheets existed.
        raise GoogleNotReady(f"Your Google sign-in doesn't include this permission yet. {SIGN_IN}")
    if creds.valid:
        return creds
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            # Most common cause: a Google project in "Testing" mode issues
            # sign-ins that expire after 7 days.
            raise GoogleNotReady(f"Google sign-in expired or was revoked. {SIGN_IN}") from e
        TOKEN_PATH.write_text(creds.to_json())  # save the refreshed token
        return creds
    raise GoogleNotReady(f"Google sign-in is incomplete. {SIGN_IN}")
