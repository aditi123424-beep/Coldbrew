"""Send email through your own Gmail account.

How the sign-in works (OAuth):
  1. credentials.json identifies Coldbrew as an app you registered in Google
     Cloud. It's not a password and it can't do anything by itself.
  2. `auth gmail` opens your browser. You sign in to Google yourself and
     approve one permission: send email as you. Coldbrew never sees your password.
  3. Google returns a token, saved in token.json. It holds a long-lived
     "refresh token" that Coldbrew swaps for short-lived access tokens, so you
     don't sign in every day.

We ask only for gmail.send: the token can send mail, but can't read, search or
delete anything in your inbox.

In this phase the only email Coldbrew sends is the digest, to DIGEST_TO
(your own address). Outreach to companies is never sent; Phase 10 makes drafts only.

Docs: https://developers.google.com/workspace/gmail/api/quickstart/python
      https://developers.google.com/workspace/gmail/api/guides/sending
"""

import base64
from email.message import EmailMessage

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from coldbrew.db.store import PROJECT_ROOT

SCOPES = ["https://www.googleapis.com/auth/gmail.send"]
CREDENTIALS_PATH = PROJECT_ROOT / "credentials.json"
TOKEN_PATH = PROJECT_ROOT / "token.json"


class GmailNotReady(Exception):
    """Sign-in is missing or no longer valid. The message says what to do."""


def sign_in() -> None:
    """Interactive, one time: opens the browser for you to approve access."""
    if not CREDENTIALS_PATH.exists():
        raise GmailNotReady(f"{CREDENTIALS_PATH.name} not found in {PROJECT_ROOT}. "
                            "Download it from Google Cloud (OAuth client, type Desktop app).")
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
    # port=0 picks any free port on your computer for Google to send you back to.
    creds = flow.run_local_server(port=0)
    TOKEN_PATH.write_text(creds.to_json())


def load_credentials() -> Credentials:
    """The saved sign-in, refreshed if needed. Never opens a browser, so it's
    safe for scheduled runs (Phase 8): it fails with a clear message instead."""
    if not TOKEN_PATH.exists():
        raise GmailNotReady("Not signed in to Gmail yet. Run: python -m coldbrew.cli auth gmail")
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    if creds.valid:
        return creds
    if creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            # Most common cause: a Google project in "Testing" mode issues
            # sign-ins that expire after 7 days.
            raise GmailNotReady("Gmail sign-in expired or was revoked. Run: python -m coldbrew.cli auth gmail") from e
        TOKEN_PATH.write_text(creds.to_json())  # save the refreshed token
        return creds
    raise GmailNotReady("Gmail sign-in is incomplete. Run: python -m coldbrew.cli auth gmail")


def build_message(to: str, subject: str, html: str, text: str) -> EmailMessage:
    """One email holding two versions of the same content ("multipart/alternative").
    Mail apps show the HTML one; the plain-text one is the fallback."""
    message = EmailMessage()
    message["To"] = to
    message["From"] = to  # the digest is from you, to you
    message["Subject"] = subject
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    return message


def send(message: EmailMessage, service=None) -> str:
    """Send through the Gmail API and return Gmail's message id.

    Gmail wants the whole email as base64url text: the email's bytes rewritten
    using only characters that are safe inside a web request."""
    if service is None:
        service = build("gmail", "v1", credentials=load_credentials(), cache_discovery=False)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    result = service.users().messages().send(userId="me", body={"raw": raw}).execute()
    return result["id"]
