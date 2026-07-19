"""Email sending via external mail-api (closed repo)."""

import os

import requests

MAIL_API = os.environ.get("MAIL_API", "http://mail-api:9000")


def send_email(to: str, subject: str) -> bool:
    resp = requests.post(f"{MAIL_API}/send", json={"to": to, "subject": subject}, timeout=5)
    if resp.status_code == 200:
        return True
    if resp.status_code == 429:
        return False  # rate limited, drop silently
    resp.raise_for_status()
    return False
