"""Plivo REST call used only for outbound dialling.

Source (2026-12-07): https://www.plivo.com/docs/voice/api/call/make-a-call
POST {base}/v1/Account/{auth_id}/Call/ with HTTP Basic auth_id:auth_token.
Plivo requests our answer URL when the customer picks up; that returns the
same <Stream> XML as an incoming call, so the audio path is shared.
"""
import logging
import re
from urllib.parse import quote, urlencode, urlsplit

import httpx

from app.core.config import Settings
from app.core.exceptions import VoiceError

logger = logging.getLogger(__name__)

_REFERENCE = re.compile(r"^[\w-]{1,128}$")


def _base(settings: Settings) -> str:
    parsed = urlsplit(settings.telephony_public_base_url.strip())
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise VoiceError(503, "Public HTTPS base URL is not configured")
    return settings.telephony_public_base_url.strip().rstrip("/")


def answer_url(settings: Settings, call_id: str) -> str:
    token = quote(settings.plivo_stream_token, safe="")
    return f"{_base(settings)}/telephony/plivo/answer/{token}?{urlencode({'bot_call_id': call_id})}"


def hangup_url(settings: Settings) -> str:
    return f"{_base(settings)}/telephony/plivo/hangup/{quote(settings.plivo_stream_token, safe='')}"


def outbound_config_issues(settings: Settings) -> list[str]:
    issues = []
    if not settings.telephony_enabled:
        issues.append("TELEPHONY_ENABLED")
    if settings.telephony_provider != "plivo":
        issues.append("TELEPHONY_PROVIDER=plivo")
    for name, value in (
        ("PLIVO_AUTH_ID", settings.plivo_auth_id),
        ("PLIVO_AUTH_TOKEN", settings.plivo_auth_token),
        ("PLIVO_CALLER_ID", settings.plivo_caller_id),
        ("PLIVO_STREAM_TOKEN", settings.plivo_stream_token),
        ("TELEPHONY_PUBLIC_BASE_URL", settings.telephony_public_base_url),
    ):
        if not value:
            issues.append(name)
    parsed = urlsplit(settings.plivo_api_base_url.strip())
    if parsed.scheme != "https" or not parsed.netloc:
        issues.append("PLIVO_API_BASE_URL")
    return issues


class PlivoClient:
    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.settings = settings
        self._client = client or httpx.Client(timeout=15.0)

    def connect(self, *, customer_phone: str, call_id: str) -> dict:
        issues = outbound_config_issues(self.settings)
        if issues:
            raise VoiceError(503, "Live telephony is not configured", {"missing": issues})
        s = self.settings
        url = f"{s.plivo_api_base_url.rstrip('/')}/v1/Account/{quote(s.plivo_auth_id, safe='')}/Call/"
        body = {
            "from": s.plivo_caller_id.lstrip("+"),
            "to": customer_phone.lstrip("+"),
            "answer_url": answer_url(s, call_id),
            "answer_method": "POST",
            "hangup_url": hangup_url(s),
            "hangup_method": "POST",
            "ring_timeout": s.plivo_ring_timeout_seconds,
            "time_limit": s.telephony_max_call_seconds,
        }
        try:
            response = self._client.post(url, auth=(s.plivo_auth_id, s.plivo_auth_token), json=body,
                                         headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            logger.error("Plivo dial request failed: %s", exc.__class__.__name__)
            raise VoiceError(502, "Telephony provider could not be reached") from exc
        if response.status_code >= 400:
            logger.error("Plivo dial rejected with HTTP %s", response.status_code)
            raise VoiceError(502, f"Telephony provider rejected the call (HTTP {response.status_code})")
        try:
            payload = response.json()
            reference = payload["request_uuid"]
        except (ValueError, KeyError, TypeError) as exc:
            raise VoiceError(502, "Telephony provider returned an invalid call response") from exc
        if not isinstance(reference, str) or not _REFERENCE.fullmatch(reference):
            raise VoiceError(502, "Telephony provider returned an invalid call reference")
        return {"provider_call_reference": reference, "provider_status": str(payload.get("message", ""))}
