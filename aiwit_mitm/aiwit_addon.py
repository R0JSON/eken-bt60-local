"""mitmproxy addon: readable JSONL log of AIWIT/Kemo Pro traffic.

Usage:
    AIWIT_LOG=/tmp/aiwit_mitm/flows.jsonl \
    mitmdump --mode transparent --listen-port 8443 -s aiwit_addon.py

The log is intentionally line-oriented (JSONL) so it can be tailed while the
camera is running and later filtered with jq.
"""

from __future__ import annotations

import json
import os
import time

from mitmproxy import http

LOG_PATH = os.environ.get("AIWIT_LOG", "/tmp/aiwit_mitm/flows.jsonl")
MAX_BODY = int(os.environ.get("AIWIT_MAX_BODY", "65536"))

SECRET_HEADERS = {
    "authorization",
    "cookie",
    "set-cookie",
    "x-token",
    "token",
    "password",
    "passwd",
    "pwd",
    "secret",
    "access-key",
    "x-oss-security-token",
    "x-auth-token",
}

SECRET_QUERY = {
    "password",
    "passwd",
    "pwd",
    "token",
    "access_token",
    "secret",
    "signature",
    "sign",
}


def _redact_headers(headers) -> dict[str, str]:
    redacted: dict[str, str] = {}
    for key, value in headers.items():
        if key.lower() in SECRET_HEADERS:
            redacted[key] = "<redacted>"
        else:
            redacted[key] = value
    return redacted


def _redact_url(url: str) -> str:
    """Redact common secret query parameters without decoding/re-encoding."""
    if "?" not in url:
        return url
    base, query = url.split("?", 1)
    parts = []
    for item in query.split("&"):
        if "=" in item:
            key, _ = item.split("=", 1)
            if key.lower() in SECRET_QUERY:
                parts.append(f"{key}=<redacted>")
                continue
        parts.append(item)
    return base + "?" + "&".join(parts)


def _body(message) -> str | None:
    if message is None or message.content is None:
        return None
    raw = message.content
    if len(raw) > MAX_BODY:
        text = raw[:MAX_BODY].decode("utf-8", "replace")
        return text + f"\n... [truncated {len(raw) - MAX_BODY} bytes]"
    return raw.decode("utf-8", "replace")


def _write(record: dict) -> None:
    record.setdefault("ts", time.time())
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


class AiwitLogger:
    def request(self, flow: http.HTTPFlow) -> None:
        _write(
            {
                "kind": "request",
                "client": flow.client_conn.peername,
                "method": flow.request.method,
                "scheme": flow.request.scheme,
                "host": flow.request.host,
                "port": flow.request.port,
                "path": _redact_url(flow.request.path),
                "url": _redact_url(flow.request.pretty_url),
                "http_version": flow.request.http_version,
                "headers": _redact_headers(flow.request.headers),
                "body": _body(flow.request),
            }
        )

    def response(self, flow: http.HTTPFlow) -> None:
        response = flow.response
        if response is None:
            return
        _write(
            {
                "kind": "response",
                "client": flow.client_conn.peername,
                "method": flow.request.method,
                "url": _redact_url(flow.request.pretty_url),
                "status_code": response.status_code,
                "reason": response.reason,
                "headers": _redact_headers(response.headers),
                "body": _body(response),
                "duration_ms": int(
                    (response.timestamp_end - flow.request.timestamp_start) * 1000
                )
                if response.timestamp_end and flow.request.timestamp_start
                else None,
            }
        )

    def error(self, flow: http.HTTPFlow) -> None:
        _write(
            {
                "kind": "error",
                "client": flow.client_conn.peername,
                "url": _redact_url(flow.request.pretty_url),
                "error": str(flow.error) if flow.error else "unknown",
            }
        )


addons = [AiwitLogger()]
