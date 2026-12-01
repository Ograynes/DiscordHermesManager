"""Single-attempt, bot-token-only Discord API v10 transport."""

from __future__ import annotations

from http.client import HTTPConnection, HTTPException, HTTPSConnection
import json
import re
from typing import Any, Protocol


class SetupError(Exception):
    """An operator-facing failure; messages must not contain raw API data."""


class CallError(SetupError):
    def __init__(self, method: str, resource: str, status: int | None = None, *, code: int | None = None):
        self.status = status
        self.code = code
        details = {
            401: "bot token rejected",
            403: "bot lacks access or permission",
            404: "resource missing or hidden from the bot",
            429: "rate limited; wait before rerunning",
        }
        result = (f"HTTP {status} ({details[status]})" if status in details else
                  f"HTTP {status}" if status is not None else "unconfirmed response")
        super().__init__(f"Discord {method} {resource}: {result}")

    @property
    def rejected(self) -> bool:
        # These Discord responses explicitly reject the write. A timeout, 5xx,
        # malformed receipt or unexpected status cannot prove rejection.
        return self.status in {400, 401, 403, 404, 405, 429}


class API(Protocol):
    def request(self, method: str, path: str, payload: dict | None = None) -> Any: ...


class ConnectionFactory(Protocol):
    def __call__(self, host: str, port: int, *, timeout: float) -> HTTPConnection: ...


class DiscordAPI:
    def __init__(self, token: str, *, connection: ConnectionFactory = HTTPSConnection):
        # Don't include the token or untrusted wire bodies in errors or reprs.
        if not re.fullmatch(r"[A-Za-z0-9_.-]{20,512}", token):
            raise SetupError("Set DHM_DISCORD_BOT_TOKEN privately to the raw bot token (no Bot prefix).")
        self._token = token
        self._connection = connection

    def request(self, method: str, path: str, payload: dict | None = None) -> Any:
        return self._request(method, path, json.dumps(payload) if payload is not None else None,
                             "application/json", session=False)

    def session_request(self, method: str, path: str, body: bytes | None, content_type: str) -> Any:
        """Single attempt, including multipart projection and targeted readback."""
        return self._request(method, path, body, content_type, session=True)

    def _request(self, method: str, path: str, body: str | bytes | None, content_type: str, *, session: bool):
        headers = {
            "Authorization": f"Bot {self._token}",
            "User-Agent": "DiscordBot (https://github.com/Ograynes/DiscordHermesManager, 0.1.0)",
            "Accept": "application/json",
        }
        if body is not None:
            headers["Content-Type"] = content_type
            if not session:
                headers["X-Audit-Log-Reason"] = "DiscordHermesManager%20bootstrap"
        # No proxy environment, redirects, or transport retries. The injected
        # factory is for loopback tests; the CLI cannot redirect the credential.
        conn = self._connection("discord.com", 443, timeout=10)
        try:
            conn.request(method, "/api/v10" + path, body, headers)
            response = conn.getresponse()
            if session and response.status == 204 and method == 'DELETE':
                return None
            if response.status not in {200, 201}:
                code = None
                if session and method == 'GET' and response.status == 404:
                    error = response.read(4097)
                    try:
                        parsed = json.loads(error) if len(error) <= 4096 else None
                        if isinstance(parsed, dict) and type(parsed.get('code')) is int:
                            code = parsed['code']
                    except ValueError:
                        pass
                raise CallError(method, path, response.status, code=code)
            limit = 4 * 1024 * 1024
            body = response.read(limit + 1)
            if len(body) > limit:
                raise CallError(method, path)
            return json.loads(body)
        except (OSError, HTTPException, ValueError):
            raise CallError(method, path) from None
        finally:
            conn.close()


def snowflake(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", value) or int(value) >= 2**64:
        raise SetupError("Expected a Discord snowflake: canonical decimal digits, without spaces.")
    return value


def obj(value: Any) -> dict:
    if not isinstance(value, dict):
        raise SetupError("Discord returned an invalid object.")
    return value


def objects(value: Any) -> list[dict]:
    if not isinstance(value, list):
        raise SetupError("Discord returned an invalid list.")
    return [obj(item) for item in value]


def bitfield(value: Any) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,32}", value):
        raise SetupError("Discord returned an invalid permission bitfield.")
    return int(value)


def indexed(value: Any) -> dict[str, dict]:
    result = {}
    for item in objects(value):
        key = snowflake(item.get("id"))
        if key in result:
            raise SetupError("Discord returned a duplicate resource ID.")
        result[key] = item
    return result
