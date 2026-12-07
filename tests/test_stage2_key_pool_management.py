import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from types import SimpleNamespace

import config
from dashboard.gemini_pool import ClientPool, RequestLimiter
from modules.core import key_pool_manager as key_pool


class FakeQuotaManager:
    def __init__(self):
        self.rows = []
        self.successes = []
        self.failures = []

    def get_quota_snapshot(self):
        return list(self.rows)

    def record_success(self, provider, model, key_index):
        self.successes.append((provider, model, key_index))
        self.rows.append({
            "provider": provider,
            "model": model,
            "key_index": key_index,
            "requests": 1,
            "errors": 0,
            "status": "ready",
            "cooldown_remaining_s": 0,
        })

    def record_failure(self, provider, model, key_index, error_text, status_code=None):
        status = {401: "invalid_401", 429: "cooldown_minute"}.get(status_code, "cooldown_minute")
        self.failures.append((provider, model, key_index, error_text, status_code))
        self.rows.append({
            "provider": provider,
            "model": model,
            "key_index": key_index,
            "requests": 1,
            "errors": 1,
            "status": status,
            "cooldown_remaining_s": -1 if status_code == 401 else 45,
            "last_error": error_text,
        })
        return SimpleNamespace(value=status)


def _patch_pools(monkeypatch, gemini=None, openrouter=None):
    pools = {"gemini": list(gemini or []), "openrouter": list(openrouter or [])}
    stored = {}

    def set_secret(name, value):
        provider = "gemini" if name == "GEMINI_API_KEYS" else "openrouter"
        stored[name] = value
        if value == "__EMPTY_POOL__":
            pools[provider] = []
        else:
            pools[provider] = value.split(",")
        return True

    monkeypatch.setattr(key_pool, "get_api_keys", lambda: list(pools["gemini"]))
    monkeypatch.setattr(key_pool, "get_openrouter_api_keys", lambda: list(pools["openrouter"]))
    monkeypatch.setattr(key_pool.secret_store, "set_secret", set_secret)
    monkeypatch.setattr(key_pool.secret_store, "is_writable", lambda: True)
    monkeypatch.setattr(key_pool, "_refresh_runtime_pools", lambda _provider: None)
    quota = FakeQuotaManager()
    monkeypatch.setattr(key_pool, "_get_quota_manager", lambda: quota)
    return pools, stored, quota


def test_secret_store_lazily_loads_keyring(monkeypatch):
    import secret_store

    calls = []

    class FakeKeyring:
        @staticmethod
        def get_keyring():
            return SimpleNamespace(priority=1)

        @staticmethod
        def get_password(service, name):
            return f"{service}:{name}"

        @staticmethod
        def set_password(service, name, value):
            calls.append((service, name, value))

    monkeypatch.setattr(secret_store, "keyring", None)
    monkeypatch.setattr(secret_store.importlib, "import_module", lambda name: FakeKeyring if name == "keyring" else None)

    assert secret_store.is_writable() is True
    assert secret_store.get("TOKEN") == "Jarvis:TOKEN"
    assert secret_store.set_secret("TOKEN", "value") is True
    assert calls == [("Jarvis", "TOKEN", "value")]


def test_add_remove_keys_and_status_are_masked(monkeypatch):
    pools, stored, quota = _patch_pools(monkeypatch)
    gemini_primary = "AIzaStageTwoGeminiKey001"
    gemini_secondary = "AQ.StageTwoSecondGeminiKey"
    openrouter_key = "sk-or-stage-two-openrouter-key"
    quota.rows = [
        {"provider": "Gemini", "model": "fast-a", "key_index": 0, "requests": 7, "errors": 1, "status": "cooldown_minute", "cooldown_remaining_s": 30, "last_error": gemini_primary},
        {"provider": "Gemini", "model": "task-b", "key_index": 0, "requests": 3, "errors": 2, "status": "invalid_401", "cooldown_remaining_s": -1},
        {"provider": "OpenRouter", "model": "or-model", "key_index": 0, "requests": 5, "errors": 0, "status": "ready", "cooldown_remaining_s": 0},
    ]

    assert key_pool.add_provider_key("gemini", gemini_primary)["ok"]
    assert key_pool.add_provider_key("gemini", gemini_secondary)["ok"]
    assert key_pool.add_provider_key("openrouter", openrouter_key)["ok"]
    assert not key_pool.add_provider_key("gemini", "AIza short")["ok"]
    assert not key_pool.add_provider_key("openrouter", "sk-or-invalid")["ok"]
    status = key_pool.list_key_pool_status()
    encoded = json.dumps(status)

    assert status["gemini"][0]["requests"] == 10
    assert status["gemini"][0]["errors"] == 3
    assert status["gemini"][0]["status"] == "invalid_401"
    assert status["gemini"][0]["cooldown_remaining_s"] == -1
    assert status["gemini"][0]["role_hint"] == "Live Voice Primary + Fallback"
    assert status["gemini"][1]["role_hint"] == "Task Planner Priority"
    assert status["openrouter"][0]["role_hint"] == "Routine & Approved Emergency"
    assert all(raw not in encoded for raw in (gemini_primary, gemini_secondary, openrouter_key))
    assert key_pool.mask_key(gemini_primary) not in gemini_primary
    assert key_pool.key_id_for(gemini_primary) == status["gemini"][0]["key_id"]

    assert key_pool.remove_provider_key("gemini", key_pool.key_id_for(gemini_primary))["ok"]
    assert pools["gemini"] == [gemini_secondary]
    assert key_pool.remove_provider_key("gemini", key_pool.key_id_for(gemini_secondary))["ok"]
    assert pools["gemini"] == []
    assert stored["GEMINI_API_KEYS"] == "__EMPTY_POOL__"
    assert key_pool.remove_provider_key("openrouter", key_pool.key_id_for(openrouter_key))["ok"]
    assert pools["openrouter"] == []
    assert stored["OPENROUTER_API_KEYS"] == "__EMPTY_POOL__"


def test_empty_pool_sentinel_overrides_environment_fallback(monkeypatch):
    values = {
        "GEMINI_API_KEYS": "__EMPTY_POOL__",
        "GEMINI_API_KEY": "AIzaEnvironmentGeminiKey",
        "OPENROUTER_API_KEYS": "__EMPTY_POOL__",
        "OPENROUTER_API_KEY": "sk-or-environment-openrouter-key",
    }
    monkeypatch.setattr("secret_store.get", lambda name: values.get(name))
    assert config.get_api_keys() == []
    assert config.get_openrouter_api_keys() == []

    values["GEMINI_API_KEYS"] = None
    values["OPENROUTER_API_KEYS"] = None
    assert config.get_api_keys() == ["AIzaEnvironmentGeminiKey"]
    assert config.get_openrouter_api_keys() == ["sk-or-environment-openrouter-key"]
    values["GEMINI_API_KEYS"] = "AIzaShort,AQ.ValidCredentialKey001,AIzaInvalid Key"
    values["OPENROUTER_API_KEYS"] = "sk-or-short,sk-or-validcredentialkey001"
    assert config.get_api_keys() == ["AQ.ValidCredentialKey001"]
    assert config.get_openrouter_api_keys() == ["sk-or-validcredentialkey001"]


def test_gemini_dashboard_pool_reloads_keys_and_resets_state(monkeypatch):
    pool = ClientPool(["AIzaOldGeminiKey000"])
    pool.failures[0] = 2
    pool.cooldown_until[0] = 123.0
    pool.reload_keys(["AQ.NewGeminiKey001", "AIzaNewGeminiKey002"])
    assert pool.keys == ["AQ.NewGeminiKey001", "AIzaNewGeminiKey002"]
    assert pool.clients == [None, None]
    assert pool.failures == [0, 0]
    assert pool.cooldown_until == [0.0, 0.0]
    assert pool.health()["total"] == 2


def test_provider_key_checks_update_quota_and_redact_errors(monkeypatch):
    raw_key = "AIzaStageTwoPrivateKey"
    _, _, quota = _patch_pools(monkeypatch, gemini=[raw_key])
    modes = ["success", 429, 401]

    class FakeClient:
        class Models:
            def generate_content(self, **_kwargs):
                mode = modes.pop(0)
                if mode != "success":
                    exc = RuntimeError(f"request failed for {raw_key}")
                    exc.response = SimpleNamespace(status_code=mode)
                    raise exc

        models = Models()

    monkeypatch.setattr(key_pool.genai, "Client", lambda **_kwargs: FakeClient())
    key_id = key_pool.key_id_for(raw_key)

    assert key_pool.test_provider_key("gemini", key_id)["ok"]
    rate_limit = key_pool.test_provider_key("gemini", key_id)
    unauthorized = key_pool.test_provider_key("gemini", key_id)
    assert rate_limit["status"] == "cooldown_minute"
    assert unauthorized["status"] == "invalid_401"
    assert len(quota.successes) == 1
    assert [failure[-1] for failure in quota.failures] == [429, 401]
    assert all(raw_key not in failure[3] for failure in quota.failures)
    assert raw_key not in json.dumps([rate_limit, unauthorized, quota.rows])


def test_key_pool_routes_require_local_panel_session():
    from dashboard.routes import make_handler

    handler = make_handler("unused", ClientPool([]), "unused", RequestLimiter(1))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        connection.request("GET", "/api/key-pool")
        response = connection.getresponse()
        assert response.status == 403
        response.read()
        connection.close()

        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        connection.request(
            "POST",
            "/api/key-pool/add",
            body="{}",
            headers={"Origin": f"http://127.0.0.1:{server.server_port}"},
        )
        response = connection.getresponse()
        assert response.status == 403
        response.read()
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_settings_controls_and_model_tool_schema_exclude_key_management():
    from pathlib import Path

    from tools import TOOL_DECLARATIONS

    html = (Path(__file__).resolve().parents[1] / "desktop_pc_next.html").read_text(encoding="utf-8")
    names = {
        declaration["name"]
        for group in TOOL_DECLARATIONS
        for declaration in group.get("function_declarations", [])
    }
    assert {"approve_api_key_add", "approve_api_key_remove", "manage_api_keys"}.isdisjoint(names)
    for control in (
        'id="refreshKeyPool"',
        'id="newApiKeyProvider"',
        'id="newApiKeyValue"',
        'id="addApiKeyButton"',
        'id="geminiKeyPoolList"',
        'id="openrouterKeyPoolList"',
        "data-test-key",
        "data-remove-key",
        "X-Jarvis-Session-Token",
        "loadKeyPool()",
    ):
        assert control in html
