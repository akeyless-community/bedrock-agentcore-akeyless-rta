import base64
import hashlib
import json
import urllib.error
import urllib.parse
import urllib.request

import pytest

from akeyless_agentcore_rta.auth import AuthSession, build_gateway_auth_header
from akeyless_agentcore_rta.browser_auth import (
    build_auth_url,
    exchange_auth_code,
    generate_pkce,
    generate_state,
    push_authorization_request,
)
from akeyless_agentcore_rta.config import config_from_env, validate_config


class TestOidcConfig:
    def test_accepts_oidc_access_type(self):
        cfg = config_from_env(
            gateway_input_url="https://gw.example.com:8000",
            access_type="oidc",
            access_id="p-test",
        )
        validate_config(cfg)
        assert cfg.access_type == "oidc"

    def test_accepts_saml_access_type(self):
        cfg = config_from_env(
            gateway_input_url="https://gw.example.com:8000",
            access_type="saml",
            access_id="p-test",
        )
        validate_config(cfg)
        assert cfg.access_type == "saml"


class TestPkceHelpers:
    def test_generates_s256_pkce_and_state(self):
        verifier, challenge = generate_pkce()
        state = generate_state()
        assert len(verifier) == 43
        assert len(challenge) == 43
        assert len(state) == 43
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        assert challenge == expected


class TestBuildAuthUrl:
    def test_par_form_post_url(self):
        url = build_auth_url(
            "https://gw.example.com:8000",
            "oidc",
            "p-abc123",
            "http://127.0.0.1:54321/",
            request_uri="urn:akeyless:par:abc123",
        )
        assert url.startswith("https://gw.example.com:8000/api/oidc-login?")
        assert "access_id=p-abc123" in url
        assert "product=ara" in url
        assert "is_use_short_token=true" in url
        assert "response_mode=form_post" in url
        assert "request_uri=urn%3Aakeyless%3Apar%3Aabc123" in url
        assert "redirect_uri=" not in url

    def test_legacy_oidc_url(self):
        url = build_auth_url(
            "https://gw.example.com:8000",
            "oidc",
            "p-abc123",
            "http://127.0.0.1:11137/",
        )
        assert url.startswith("https://gw.example.com:8000/api/oidc-login?")
        assert "access_id=p-abc123" in url
        assert "product=ara" in url
        assert "is_use_short_token=true" in url
        assert "response_mode=auth_code" in url
        assert "redirect_uri=http%3A%2F%2F127.0.0.1%3A11137%2F" in url


class TestGatewayAuthHeader:
    def test_token_bearer(self):
        header = build_gateway_auth_header(AuthSession(token="t-1", expires_at=0))
        assert header == {"Authorization": "Bearer t-1"}

    def test_creds_base64_json(self):
        creds = {"token": "t-1", "access_id": "p-x"}
        header = build_gateway_auth_header(
            AuthSession(token="t-1", expires_at=0, creds=creds)
        )
        raw = header["Authorization"].removeprefix("Bearer ")
        decoded = json.loads(base64.b64decode(raw).decode("utf-8"))
        assert decoded == creds


class _Resp:
    def __init__(self, payload: dict):
        self._data = json.dumps(payload).encode()

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestPushAuthorizationRequest:
    def test_posts_par_and_returns_request_uri(self):
        captured = {}

        def opener(request, timeout=None):
            captured["url"] = request.full_url
            captured["body"] = json.loads(request.data.decode())
            return _Resp({"request_uri": "urn:akeyless:par:xyz", "expires_in": 300})

        uri = push_authorization_request(
            "https://gw.example.com:8000/",
            access_id="p-test",
            redirect_uri="http://127.0.0.1:50000/",
            code_challenge="c" * 43,
            state="s" * 43,
            opener=opener,
        )
        assert uri == "urn:akeyless:par:xyz"
        assert captured["url"] == "https://gw.example.com:8000/api/auth/par"
        assert captured["body"] == {
            "code_challenge": "c" * 43,
            "code_challenge_method": "S256",
            "state": "s" * 43,
            "redirect_uri": "http://127.0.0.1:50000/",
            "access_id": "p-test",
        }

    def test_returns_none_on_404(self):
        def opener(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

        assert (
            push_authorization_request(
                "https://gw.example.com:8000",
                access_id="p-test",
                redirect_uri="http://127.0.0.1:50000/",
                code_challenge="c" * 43,
                state="s" * 43,
                opener=opener,
            )
            is None
        )

    def test_raises_on_400(self):
        def opener(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 400, "Bad Request", {}, None)

        with pytest.raises(RuntimeError, match=r"PAR request failed \(400\)"):
            push_authorization_request(
                "https://gw.example.com:8000",
                access_id="p-test",
                redirect_uri="http://127.0.0.1:50000/",
                code_challenge="c" * 43,
                state="s" * 43,
                opener=opener,
            )


class TestExchangeAuthCode:
    def test_posts_code_with_pkce_and_converts_expires_at_to_ms(self):
        captured = {}

        def opener(request, timeout=None):
            captured["url"] = request.full_url
            captured["body"] = json.loads(request.data.decode())
            return _Resp({"token": "t-short", "expires_at": 1_900_000_000})

        result = exchange_auth_code(
            "https://gw.example.com:8000/",
            "code-1",
            code_verifier="v" * 43,
            redirect_uri="http://127.0.0.1:54321/",
            opener=opener,
        )
        assert captured["url"] == "https://gw.example.com:8000/api/exchange-auth-code"
        assert captured["body"] == {
            "auth_code": "code-1",
            "code_verifier": "v" * 43,
            "redirect_uri": "http://127.0.0.1:54321/",
        }
        assert result.token == "t-short"
        assert result.expiration == "1900000000000"

    def test_rejected_code(self):
        def opener(request, timeout=None):
            raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", {}, None)

        with pytest.raises(RuntimeError, match=r"Auth code exchange failed \(401\)"):
            exchange_auth_code("https://gw.example.com:8000", "bad", opener=opener)


class TestCallbackAuthCode:
    """Runs the real callback server and tests PAR form_post + legacy fallback."""

    def test_par_form_post_enforces_method_state_pkce_and_single_use(self, monkeypatch):
        from akeyless_agentcore_rta import browser_auth
        from akeyless_agentcore_rta.browser_auth import BrowserAuthResult

        par_seen: dict = {}
        exchange_calls: list = []
        http_seen: dict = {}

        def fake_par(auth_base_url, *, access_id, redirect_uri, code_challenge, state, opener=None):
            par_seen.update(
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                state=state,
                access_id=access_id,
            )
            return "urn:akeyless:par:test"

        def fake_exchange(base, code, *, code_verifier=None, redirect_uri=None, opener=None):
            exchange_calls.append((base, code, code_verifier, redirect_uri))
            return BrowserAuthResult(token="t-pkce", expiration="1900000000000")

        def fake_browser(url):
            assert "response_mode=form_post" in url
            assert "request_uri=urn%3Aakeyless%3Apar%3Atest" in url
            cb = par_seen["redirect_uri"]

            # 1. GET must be rejected with 405
            with pytest.raises(urllib.error.HTTPError) as exc_get:
                urllib.request.urlopen(f"{cb}?auth_code=stolen", timeout=5)
            http_seen["get_status"] = exc_get.value.code

            # 2. POST with wrong state returns 400 and does NOT abort login
            bad_req = urllib.request.Request(
                cb,
                data=urllib.parse.urlencode({"auth_code": "attacker", "state": "wrong"}).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with pytest.raises(urllib.error.HTTPError) as exc_bad:
                urllib.request.urlopen(bad_req, timeout=5)
            http_seen["bad_state_status"] = exc_bad.value.code

            # 3. Valid POST succeeds
            ok_req = urllib.request.Request(
                cb,
                data=urllib.parse.urlencode({"auth_code": "code-1", "state": par_seen["state"]}).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urllib.request.urlopen(ok_req, timeout=5) as resp:
                http_seen["ok_status"] = resp.status
                http_seen["cache_control"] = resp.headers.get("Cache-Control")
                http_seen["body"] = resp.read().decode()

            # 4. Replay gets 410 Gone
            with pytest.raises(urllib.error.HTTPError) as exc_replay:
                urllib.request.urlopen(ok_req, timeout=5)
            http_seen["replay_status"] = exc_replay.value.code

        monkeypatch.setattr(browser_auth, "push_authorization_request", fake_par)
        monkeypatch.setattr(browser_auth, "exchange_auth_code", fake_exchange)
        monkeypatch.setattr(browser_auth, "_open_browser", fake_browser)

        result = browser_auth.authenticate_with_browser(
            access_type="oidc",
            auth_base_url="https://gw.example.com:8000",
            access_id="p-test",
        )
        assert result.token == "t-pkce"
        assert http_seen["get_status"] == 405
        assert http_seen["bad_state_status"] == 400
        assert http_seen["ok_status"] == 200
        assert http_seen["cache_control"] == "no-store"
        assert http_seen["replay_status"] == 410
        assert len(exchange_calls) == 1
        assert exchange_calls[0][1] == "code-1"
        assert exchange_calls[0][2] and len(exchange_calls[0][2]) == 43
        assert exchange_calls[0][3] == par_seen["redirect_uri"]

    def _legacy_login(self, monkeypatch, query: str, exchange):
        from akeyless_agentcore_rta import browser_auth

        seen: dict = {}

        def fake_par(*args, **kwargs):
            return None  # simulate older gateway (404 on /api/auth/par)

        def fake_browser(url):
            parsed = urllib.parse.urlparse(url)
            cb = urllib.parse.parse_qs(parsed.query)["redirect_uri"][0]
            try:
                with urllib.request.urlopen(f"{cb}?{query}", timeout=5) as resp:
                    seen["status"], seen["body"] = resp.status, resp.read().decode()
                    seen["cache_control"] = resp.headers.get("Cache-Control")
            except urllib.error.HTTPError as exc:
                seen["status"], seen["body"] = exc.code, exc.read().decode()
                seen["cache_control"] = exc.headers.get("Cache-Control")

        monkeypatch.setattr(browser_auth, "push_authorization_request", fake_par)
        monkeypatch.setattr(browser_auth, "_open_browser", fake_browser)
        monkeypatch.setattr(browser_auth, "exchange_auth_code", exchange)
        try:
            return browser_auth.authenticate_with_browser(
                access_type="oidc",
                auth_base_url="https://gw.example.com:8000",
                access_id="p-test",
            ), seen
        except Exception as exc:  # noqa: BLE001
            return exc, seen

    def test_legacy_auth_code_success(self, monkeypatch):
        from akeyless_agentcore_rta.browser_auth import BrowserAuthResult

        calls = []

        def exchange(base, code):
            calls.append((base, code))
            return BrowserAuthResult(token="t-short", expiration="1900000000000")

        result, seen = self._legacy_login(monkeypatch, "auth_code=code-1", exchange)
        assert calls == [("https://gw.example.com:8000", "code-1")]
        assert result.token == "t-short"
        assert seen["status"] == 200
        assert seen["cache_control"] == "no-store"
        assert "Authentication succeeded" in seen["body"]

    def test_legacy_auth_code_rejected(self, monkeypatch):
        def exchange(base, code):
            raise RuntimeError("Auth code exchange failed (401)")

        result, seen = self._legacy_login(monkeypatch, "auth_code=bad", exchange)
        assert isinstance(result, RuntimeError)
        assert str(result) == "Auth code exchange failed (401)"
        assert seen["status"] == 400
        assert "Invalid auth code" in seen["body"]

    def test_error_param_is_html_escaped(self, monkeypatch):
        def exchange(base, code):
            raise AssertionError("should not exchange on error callback")

        result, seen = self._legacy_login(
            monkeypatch, "error=%3Cscript%3Ealert(1)%3C%2Fscript%3E", exchange
        )
        assert isinstance(result, RuntimeError)
        assert seen["status"] == 400
        assert seen["cache_control"] == "no-store"
        assert "<script>" not in seen["body"]
        assert "&lt;script&gt;" in seen["body"]


class TestOpenBrowserValidation:
    def test_rejects_non_https_remote_url(self):
        from akeyless_agentcore_rta.browser_auth import _validate_browser_url

        with pytest.raises(ValueError, match="non-HTTPS"):
            _validate_browser_url("http://evil.example.com/login")
        with pytest.raises(ValueError, match="non-HTTPS"):
            _validate_browser_url("file:///etc/passwd")
        assert _validate_browser_url("https://gw.example.com/api/oidc-login") == "https://gw.example.com/api/oidc-login"

    def test_allows_loopback_http_urls(self):
        from akeyless_agentcore_rta.browser_auth import _validate_browser_url

        for url in (
            "http://127.0.0.1:8000/api/oidc-login",
            "http://localhost:8000/api/oidc-login",
            "http://[::1]:8000/api/oidc-login",
        ):
            assert _validate_browser_url(url) == url

    def test_windows_uses_startfile_with_webbrowser_fallback(self, monkeypatch):
        from akeyless_agentcore_rta import browser_auth

        opened = []
        monkeypatch.setattr(browser_auth.platform, "system", lambda: "Windows")
        monkeypatch.setattr(browser_auth.os, "startfile", lambda url: opened.append(("startfile", url)), raising=False)
        browser_auth._open_browser("https://gw.example.com/login")
        assert opened == [("startfile", "https://gw.example.com/login")]

        def failing_startfile(url):
            raise OSError("no handler")

        monkeypatch.setattr(browser_auth.os, "startfile", failing_startfile, raising=False)
        monkeypatch.setattr(browser_auth.webbrowser, "open", lambda url: opened.append(("webbrowser", url)))
        browser_auth._open_browser("https://gw.example.com/login")
        assert opened[-1] == ("webbrowser", "https://gw.example.com/login")

    def test_authenticate_with_browser_fails_fast_on_non_https_url(self):
        from akeyless_agentcore_rta.browser_auth import authenticate_with_browser

        with pytest.raises(ValueError, match="non-HTTPS"):
            authenticate_with_browser(
                access_type="oidc",
                auth_base_url="http://evil.example.com:8000",
                access_id="p-test",
            )
