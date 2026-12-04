"""Send email through your own Gmail account.

Sign-in lives in google_auth.py. In this project the only email Coldbrew sends
is the digest, to DIGEST_TO (your own address). Outreach to companies is never
sent: create_draft() puts it in your Drafts folder, and you send it yourself.

Docs: https://developers.google.com/workspace/gmail/api/guides/sending
      https://developers.google.com/workspace/gmail/api/guides/drafts
"""

import base64
from email.message import EmailMessage

from googleapiclient.discovery import build

from coldbrew.google_auth import DRAFTS_TOKEN_PATH, GMAIL_COMPOSE, GMAIL_SEND, load_credentials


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
        service = build("gmail", "v1", credentials=load_credentials(GMAIL_SEND), cache_discovery=False)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    result = service.users().messages().send(userId="me", body={"raw": raw}).execute()
    return result["id"]


def build_draft(to: str | None, subject: str, html: str, text: str) -> EmailMessage:
    """An outreach email. "To" is left empty when no address was found
    published: you add it in Gmail, rather than Coldbrew guessing one."""
    message = EmailMessage()
    if to:
        message["To"] = to
    message["Subject"] = subject
    message.set_content(text)
    message.add_alternative(html, subtype="html")
    return message


def create_draft(message: EmailMessage, service=None) -> str:
    """Save to your Gmail Drafts folder and return the draft's id. This is the
    only Gmail call outreach ever makes: drafts.create, never send."""
    if service is None:
        creds = load_credentials(GMAIL_COMPOSE, token_path=DRAFTS_TOKEN_PATH)
        service = build("gmail", "v1", credentials=creds, cache_discovery=False)
    raw = base64.urlsafe_b64encode(message.as_bytes()).decode()
    result = service.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
    return result["id"]
