"""Send email through your own Gmail account.

Sign-in lives in google_auth.py. In this project the only email Coldbrew sends
is the digest, to DIGEST_TO (your own address). Outreach to companies is never
sent; Phase 10 makes drafts only.

Docs: https://developers.google.com/workspace/gmail/api/guides/sending
"""

import base64
from email.message import EmailMessage

from googleapiclient.discovery import build

from coldbrew.google_auth import GMAIL_SEND, load_credentials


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
