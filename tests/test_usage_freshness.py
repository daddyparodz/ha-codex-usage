"""Offline regression fixtures for the real coordinator methods; no HA or account needed."""
import ast
import logging
import unittest
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

ROOT = Path(__file__).parents[1] / "custom_components" / "codex_usage"
def load(name):
    spec = spec_from_file_location(name, ROOT / (name + ".py"))
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

credits = load("reset_credits")
windows = load("usage_windows")
class UpdateFailed(Exception):
    pass


class ClientError(Exception):
    pass


class ConfigEntryAuthFailed(Exception):
    pass

def method(name, **extra):
    tree = ast.parse((ROOT / "coordinator.py").read_text())
    owner = next(
        node for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "CodexUsageCoordinator"
    )
    node = next(
        node for node in owner.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name
    )
    namespace = dict(globals(), normalize_reset_credits=credits.normalize_reset_credits,
                     classify_rate_limit_windows=windows.classify_rate_limit_windows,
                     window_used_percent=windows.window_used_percent,
                     window_reset_epoch=windows.window_reset_epoch,
                     RESET_CREDITS_SCAN_INTERVAL=60, _LOGGER=logging.getLogger(__name__),
                     CONF_BACKEND_URL="backend_url", DEFAULT_BACKEND_URL="fixture",
                     _format_reset_time=lambda value, **kw: value, **extra)
    exec(
        compile(ast.Module(body=[node], type_ignores=[]), str(ROOT / "coordinator.py"), "exec"),
        namespace,
    )
    return namespace[name]

class Response:
    status = 200
    def __init__(self, value): self.value = value
    async def __aenter__(self): return self
    async def __aexit__(self, *exc): pass
    async def json(self): return self.value

class FreshnessTests(unittest.IsolatedAsyncioTestCase):
    async def test_stale_banked_credits_are_unknown_until_refresh_succeeds(self):
        old = datetime.now(tz=UTC) - timedelta(minutes=5)
        expiry = (datetime.now(tz=UTC) + timedelta(days=1)).isoformat()
        c = SimpleNamespace(
            _reset_credits_payload={"available_count": 1, "credits": [{"expires_at": expiry}]},
            _reset_credits_last_fetch=old,
            _async_fetch_reset_credits=AsyncMock(
                side_effect=[UpdateFailed("offline"), {"available_count": 0, "credits": []}]
            ),
        )
        update = method("_async_get_reset_credits")
        stale = await update(c, "fixture", None)
        self.assertIsNone(stale["reset_credits_available"])
        self.assertEqual(stale["reset_credits"], [])
        self.assertIsNone(stale["reset_credits_next_expiration"])
        self.assertEqual(stale["reset_credits_last_update"], old.isoformat())
        self.assertTrue(stale["reset_credits_error"])
        recovered = await update(c, "fixture", None)
        self.assertEqual(recovered["reset_credits_available"], 0)
        self.assertIsNone(recovered["reset_credits_error"])

    async def test_missing_limit_status_is_unknown_not_ok(self):
        for raw, expected in [({}, None), ({"rate_limit": {"limit_reached": False}}, "OK"),
                              ({"rate_limit": {"limit_reached": True}}, "LIMIT_REACHED"),
                              ({"rate_limit_reached_type": {"kind":"weekly"}}, "weekly")]:
            with self.subTest(raw=raw):
                session = SimpleNamespace(get=lambda *args, raw=raw, **kw: Response(raw))
                client = SimpleNamespace(async_get_clientsession=lambda _, session=session: session)
                c = SimpleNamespace(
                    _cfg={}, hass=None, _async_get_bearer=AsyncMock(return_value=("fixture", None)),
                    _async_get_reset_credits=AsyncMock(return_value={}),
                )
                update = method("_async_update_data", aiohttp_client=client)
                result = await update(c)
                self.assertEqual(result["rate_limit_reached_type"], expected)

    async def test_missing_banked_credit_fields_never_invent_zero(self):
        with self.assertRaises(ValueError):
            credits.normalize_reset_credits({})
        self.assertEqual(
            credits.normalize_reset_credits({"credits": []})["reset_credits_available"], 0
        )
