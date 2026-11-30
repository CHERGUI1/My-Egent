"""Cellular and VoIP Telephony bridge for Jarvis.

Supports direct PSTN / Cellular outbound calls to the user's phone via Twilio Voice API
with Amazon Polly Brian (British English) voice synthesis when Twilio credentials are provided.
"""

from __future__ import annotations

import os
from typing import Any
import httpx


def is_twilio_configured() -> bool:
    """Check if Twilio environment variables are populated."""
    sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    from_num = os.getenv("TWILIO_PHONE_NUMBER", "").strip()
    to_num = os.getenv("MY_PHONE_NUMBER", "") or os.getenv("USER_PHONE_NUMBER", "").strip()
    return bool(sid and token and from_num and to_num and not sid.startswith("replace_"))


def make_cellular_call(reason: str, opening_line: str, to_number: str | None = None) -> dict[str, Any] | None:
    """Place an actual cellular telephone call to the user's mobile device via Twilio."""
    if not is_twilio_configured():
        return None

    sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    auth_token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    from_num = os.getenv("TWILIO_PHONE_NUMBER", "").strip()
    target_num = (to_number or os.getenv("MY_PHONE_NUMBER") or os.getenv("USER_PHONE_NUMBER", "")).strip()

    if not target_num:
        return None

    clean_line = (
        opening_line.replace("&", " and ")
        .replace("<", " ")
        .replace(">", " ")
        .replace('"', "'")
    )
    # TwiML with Amazon Polly Brian (aristocratic British accent) and voice input gathering
    twiml = (
        f'<Response>'
        f'<Pause length="1"/>'
        f'<Say voice="Polly.Brian">{clean_line}</Say>'
        f'<Pause length="1"/>'
        f'<Gather input="speech" timeout="6" speechTimeout="auto">'
        f'<Say voice="Polly.Brian">I am listening, Sir. How would you like me to handle this?</Say>'
        f'</Gather>'
        f'<Say voice="Polly.Brian">Thank you, Sir. Jarvis out.</Say>'
        f'</Response>'
    )

    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json"
    data = {
        "To": target_num,
        "From": from_num,
        "Twiml": twiml,
    }

    try:
        resp = httpx.post(url, data=data, auth=(sid, auth_token), timeout=10.0)
        if resp.status_code in (200, 201):
            info = resp.json()
            return {
                "ok": True,
                "provider": "twilio",
                "call_sid": info.get("sid"),
                "to": target_num,
                "status": info.get("status"),
            }
        else:
            print(f"[telephony] Twilio call failed: {resp.status_code} - {resp.text}")
            return {"ok": False, "error": resp.text}
    except Exception as exc:
        print(f"[telephony] Error initiating cellular call: {exc}")
        return {"ok": False, "error": str(exc)}
