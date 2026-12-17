"""SAML/OIDC browser login against the Akeyless Gateway (ARA product).

Mirrors claude-akeyless-connector ``browser-auth.ts`` and the CLI's
``pkceLoopbackFlow`` (PAR + form_post + PKCE on an ephemeral loopback port,
with automatic fallback only when an older gateway returns 404/405 for PAR).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import platform
import secrets
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse

AUTH_TIMEOUT_SECONDS = 120
EXCHANGE_TIMEOUT_SECONDS = 10
MAX_FORM_BODY_BYTES = 64 * 1024
AccessBrowserType = Literal["saml", "oidc"]


@dataclass
class BrowserAuthResult:
    token: str
    creds: dict | None = None
    expiration: str | None = None


def generate_pkce() -> tuple[str, str]:
    """Return ``(code_verifier, code_challenge)`` using 32 random bytes + S256."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def generate_state() -> str:
    """Return a 43-char base64url state token (32 random bytes)."""
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def build_login_path(access_type: AccessBrowserType) -> str:
    return "/api/saml-login" if access_type == "saml" else "/api/oidc-login"


def build_auth_url(
    auth_base_url: str,
    access_type: AccessBrowserType,
    access_id: str,
    redirect_uri: str,
    *,
    request_uri: str | None = None,
) -> str:
    base = auth_base_url.rstrip("/")
    path = build_login_path(access_type)
    if request_uri:
        params = {
            "access_id": access_id,
            "is_use_short_token": "true",
            "response_mode": "form_post",
            "request_uri": request_uri,
            "product": "ara",
        }
    else:
        params = {
            "access_id": access_id,
            "redirect_uri": redirect_uri,
            "is_use_short_token": "true",
            # Legacy fallback for older gateways without /api/auth/par.
            "response_mode": "auth_code",
            "product": "ara",
        }
    query = urllib.parse.urlencode(params)
    return f"{base}{path}?{query}"


def push_authorization_request(
    auth_base_url: str,
    *,
    access_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str,
    opener: Any | None = None,
) -> str | None:
    """POST ``/api/auth/par`` (RFC 9126) and return ``request_uri``.

    Returns ``None`` only on HTTP 404/405 so callers can fall back to the
    legacy ``auth_code`` flow against older gateways.
    """
    url = f"{auth_base_url.rstrip('/')}/api/auth/par"
    payload = {
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": state,
        "redirect_uri": redirect_uri,
        "access_id": access_id,
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    do_open = opener or urllib.request.urlopen
    try:
        with do_open(request, timeout=EXCHANGE_TIMEOUT_SECONDS) as response:
            out = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        if exc.code in (404, 405):
            return None
        raise RuntimeError(f"PAR request failed ({exc.code})") from exc
    request_uri = out.get("request_uri") if isinstance(out, dict) else None
    if not isinstance(request_uri, str) or not request_uri.strip():
        raise RuntimeError("PAR response did not include request_uri")
    return request_uri.strip()


def _parse_creds_param(creds: str) -> BrowserAuthResult:
    parsed = json.loads(creds)
    if not isinstance(parsed, dict):
        raise ValueError("Authentication response was not a JSON object")
    token = parsed.get("token")
    if not isinstance(token, str) or not token.strip():
        raise ValueError("Authentication response did not include a token")
    creds_obj = parsed.get("creds")
    expiration = parsed.get("expiration")
    return BrowserAuthResult(
        token=token.strip(),
        creds=creds_obj if isinstance(creds_obj, dict) else None,
        expiration=str(expiration) if expiration is not None else None,
    )


def exchange_auth_code(
    auth_base_url: str,
    auth_code: str,
    *,
    code_verifier: str | None = None,
    redirect_uri: str | None = None,
    opener: Any | None = None,
) -> BrowserAuthResult:
    """Exchange the callback's one-time auth code for a token through the gateway's
    ``/api/exchange-auth-code`` (Go: ``ExchangeAuthCodeViaGateway``)."""
    url = f"{auth_base_url.rstrip('/')}/api/exchange-auth-code"
    payload: dict[str, str] = {"auth_code": auth_code}
    if code_verifier is not None and redirect_uri is not None:
        payload["code_verifier"] = code_verifier
        payload["redirect_uri"] = redirect_uri
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    do_open = opener or urllib.request.urlopen
    try:
        with do_open(request, timeout=EXCHANGE_TIMEOUT_SECONDS) as response:
            out = json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Auth code exchange failed ({exc.code})") from exc
    token = out.get("token") if isinstance(out, dict) else None
    expires_at = out.get("expires_at") if isinstance(out, dict) else None
    if not isinstance(token, str) or not token.strip() or not expires_at:
        raise RuntimeError("Auth code exchange did not return a token")
    return BrowserAuthResult(token=token.strip(), expiration=str(int(expires_at) * 1000))


def _validate_browser_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme == "https" and parsed.netloc:
        return url
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost", "::1"):
        return url
    raise ValueError(f"Refusing to open non-HTTPS URL in browser: {parsed.scheme or 'missing scheme'}")


def _open_browser(url: str) -> None:
    safe_url = _validate_browser_url(url)
    system = platform.system().lower()
    try:
        if system == "darwin":
            subprocess.run(["open", safe_url], check=False)
            return
        if system == "windows":
            startfile = getattr(os, "startfile", None)
            if callable(startfile):
                startfile(safe_url)
            else:
                webbrowser.open(safe_url)
            return
        subprocess.run(["xdg-open", safe_url], check=False)
    except OSError:
        webbrowser.open(safe_url)


def authenticate_with_browser(
    *,
    access_type: AccessBrowserType,
    auth_base_url: str,
    access_id: str,
    port: int | None = None,
) -> BrowserAuthResult:
    clean_access_id = access_id.strip()
    if not clean_access_id:
        raise ValueError("Access ID is required for SAML/OIDC authentication")
    _validate_browser_url(auth_base_url)

    code_verifier, code_challenge = generate_pkce()
    expected_state = generate_state()
    listen_port = port if port is not None else 0

    result_box: dict[str, BrowserAuthResult | BaseException | None] = {"value": None}
    state_box: dict[str, Any] = {
        "handled": False,
        "legacy_fallback": False,
        "expected_host": "",
        "redirect_uri": "",
    }
    lock = threading.Lock()
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            return

        def _check_common(self) -> tuple[bool, Any]:
            parsed = urlparse(self.path)
            if parsed.path not in ("/", ""):
                self.send_response(404)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return False, parsed
            with lock:
                if state_box["handled"]:
                    self.send_response(410)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return False, parsed
            if self.headers.get("Host") != state_box["expected_host"]:
                self._write_html(400, "<p><strong>Authentication failed.</strong> Invalid host</p>")
                return False, parsed
            return True, parsed

        def do_POST(self) -> None:  # noqa: N802
            ok, parsed = self._check_common()
            if not ok:
                return
            if state_box["legacy_fallback"]:
                self.send_response(405)
                self.send_header("Allow", "GET")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return

            if "auth_code" in parse_qs(parsed.query):
                self._write_html(400, "<p><strong>Authentication failed.</strong> Invalid request</p>")
                return

            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._write_html(400, "<p><strong>Authentication failed.</strong> Invalid request</p>")
                return
            if content_length < 0 or content_length > MAX_FORM_BODY_BYTES:
                self.send_response(413)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return

            body = self.rfile.read(content_length).decode("utf-8", errors="replace")
            form = parse_qs(body)
            posted_state = (form.get("state") or [""])[0]
            if not posted_state or not hmac.compare_digest(posted_state, expected_state):
                self._write_html(400, "<p><strong>Authentication failed.</strong> Invalid state</p>")
                return

            with lock:
                if state_box["handled"]:
                    self.send_response(410)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                state_box["handled"] = True

            error = (form.get("error") or [None])[0]
            if error:
                self._write_html(
                    400,
                    f"<p><strong>Authentication failed.</strong> {html.escape(error)}</p>",
                )
                result_box["value"] = RuntimeError(f"Authentication failed: {error}")
                done.set()
                return

            auth_code = (form.get("auth_code") or [None])[0]
            if not auth_code:
                self._write_html(400, "<p><strong>Authentication failed.</strong> Invalid request</p>")
                result_box["value"] = RuntimeError("Authentication callback did not include auth_code")
                done.set()
                return

            try:
                result_box["value"] = exchange_auth_code(
                    auth_base_url,
                    auth_code,
                    code_verifier=code_verifier,
                    redirect_uri=state_box["redirect_uri"],
                )
                self._write_html(
                    200,
                    "<p><strong>Authentication succeeded.</strong> You may close this tab and return to the agent.</p>",
                )
            except Exception as exc:  # noqa: BLE001
                self._write_html(400, "<p><strong>Authentication failed.</strong> Invalid auth code</p>")
                result_box["value"] = RuntimeError(str(exc))
            done.set()

        def do_GET(self) -> None:  # noqa: N802
            ok, parsed = self._check_common()
            if not ok:
                return
            if not state_box["legacy_fallback"]:
                self.send_response(405)
                self.send_header("Allow", "POST")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return

            with lock:
                if state_box["handled"]:
                    self.send_response(410)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                state_box["handled"] = True

            params = parse_qs(parsed.query)
            error = (params.get("error") or [None])[0]
            if error:
                self._write_html(
                    400,
                    f"<p><strong>Authentication failed.</strong> {html.escape(error)}</p>",
                )
                result_box["value"] = RuntimeError(f"Authentication failed: {error}")
                done.set()
                return

            auth_code = (params.get("auth_code") or [None])[0]
            if auth_code:
                try:
                    result_box["value"] = exchange_auth_code(auth_base_url, auth_code)
                    self._write_html(
                        200,
                        "<p><strong>Authentication succeeded.</strong> You may close this tab and return to the agent.</p>",
                    )
                except Exception as exc:  # noqa: BLE001
                    self._write_html(400, "<p><strong>Authentication failed.</strong> Invalid auth code</p>")
                    result_box["value"] = RuntimeError(str(exc))
                done.set()
                return

            creds = (params.get("creds") or [None])[0]
            if not creds:
                self._write_html(400, "<p><strong>Authentication failed.</strong> Missing credentials in callback</p>")
                result_box["value"] = RuntimeError(
                    "Authentication callback did not include credentials"
                )
                done.set()
                return

            try:
                parsed_creds = _parse_creds_param(creds)
                self._write_html(
                    200,
                    "<p><strong>Authentication succeeded.</strong> You may close this tab and return to the agent.</p>",
                )
                result_box["value"] = parsed_creds
            except Exception as exc:  # noqa: BLE001
                message = str(exc)
                self._write_html(
                    400,
                    f"<p><strong>Authentication failed.</strong> {html.escape(message)}</p>",
                )
                result_box["value"] = RuntimeError(message)
            done.set()

        def _write_html(self, status: int, body: str) -> None:
            content = f"<html><body>{body}</body></html>".encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    # Bind synchronously on 127.0.0.1:<ephemeral> before PAR or browser launch so
    # any bind failure (e.g. EADDRINUSE) aborts before the browser is opened.
    server = HTTPServer(("127.0.0.1", listen_port), Handler)
    bound_port = server.server_address[1]
    state_box["expected_host"] = f"127.0.0.1:{bound_port}"
    state_box["redirect_uri"] = f"http://127.0.0.1:{bound_port}/"

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        request_uri = push_authorization_request(
            auth_base_url,
            access_id=clean_access_id,
            redirect_uri=state_box["redirect_uri"],
            code_challenge=code_challenge,
            state=expected_state,
        )
        if request_uri is None:
            state_box["legacy_fallback"] = True

        auth_url = _validate_browser_url(
            build_auth_url(
                auth_base_url,
                access_type,
                clean_access_id,
                state_box["redirect_uri"],
                request_uri=request_uri,
            )
        )

        print(
            f"[akeyless-agentcore-rta] Opening browser for {access_type.upper()} login...\n"
            f"[akeyless-agentcore-rta] {auth_url}",
            flush=True,
        )
        try:
            _open_browser(auth_url)
        except ValueError:
            raise
        except Exception:  # noqa: BLE001
            print(
                "[akeyless-agentcore-rta] Could not open a browser automatically. "
                "Open the URL above manually.",
                flush=True,
            )

        if not done.wait(timeout=AUTH_TIMEOUT_SECONDS):
            raise TimeoutError(
                f"{access_type} authentication timed out after {AUTH_TIMEOUT_SECONDS // 60} minutes"
            )
        value = result_box["value"]
        if isinstance(value, BaseException):
            raise value
        if not isinstance(value, BrowserAuthResult):
            raise RuntimeError("Authentication did not return a result")
        return value
    finally:
        server.shutdown()
        server.server_close()
