"""Tests for Codex Usage coordinator authentication handling."""

import _io
import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.codex_usage.coordinator import (
    CodexUsageCoordinator,
    _refresh_requires_reauth,
)


class ExecutorHass:
    """Run persistence on a real executor without starting Home Assistant."""

    async def async_add_executor_job(self, target):
        return await asyncio.to_thread(target)


def _coordinator():
    coordinator = object.__new__(CodexUsageCoordinator)
    coordinator.hass = ExecutorHass()
    return coordinator


@pytest.mark.asyncio
async def test_auth_write_failure_preserves_existing_credentials(tmp_path, monkeypatch):
    """Keep the previous complete credentials when a write stops partway through."""
    auth_path = tmp_path / "auth.json"
    original = b'{"tokens": {"access_token": "previous-fictional-token"}}\n'
    auth_path.write_bytes(original)
    real_open = io.open
    interrupted = Mock()

    class InterruptedWriter:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def write(self, text):
            self.stream.write(text[:8])
            self.stream.flush()
            interrupted()
            raise OSError("simulated partial write")

    def interrupted_open(file, mode="r", *args, **kwargs):
        stream = real_open(file, mode, *args, **kwargs)
        if "w" in mode and (Path(file).parent == tmp_path or Path(file) == tmp_path):
            return InterruptedWriter(stream)
        return stream

    monkeypatch.setattr(io, "open", interrupted_open)
    monkeypatch.setattr(_io, "open", interrupted_open)
    with pytest.raises((OSError, UpdateFailed)):
        await _coordinator()._async_write_auth_json(
            auth_path, {"tokens": {"access_token": "next-fictional-token"}}
        )

    interrupted.assert_called_once()
    assert auth_path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [auth_path]


@pytest.mark.asyncio
async def test_auth_write_round_trip(tmp_path):
    """Persist a complete payload and read it through the ordinary auth reader."""
    auth_path = tmp_path / "auth.json"
    payload = {"tokens": {"access_token": "fictional-token"}, "metadata": "retained"}
    coordinator = _coordinator()
    await coordinator._async_write_auth_json(auth_path, payload)
    saved_path, saved = await coordinator._async_read_auth_json(str(tmp_path))
    assert saved_path == auth_path
    assert saved == payload
    assert json.loads(auth_path.read_text()) == payload
    assert list(tmp_path.iterdir()) == [auth_path]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["fsync", "replace"])
async def test_auth_commit_failure_supports_a_later_save(tmp_path, monkeypatch, operation):
    """Retain complete credentials and clear temporary files before another save."""
    auth_path = tmp_path / "auth.json"
    original = b'{"metadata": "original"}\n'
    auth_path.write_bytes(original)
    payload = {"metadata": "next"}
    coordinator = _coordinator()
    with monkeypatch.context() as patch:
        patch.setattr(os, operation, Mock(side_effect=OSError("simulated commit failure")))
        with pytest.raises(UpdateFailed, match="Codex credential save failed"):
            await coordinator._async_write_auth_json(auth_path, payload)
    assert auth_path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [auth_path]

    await coordinator._async_write_auth_json(auth_path, payload)
    assert json.loads(auth_path.read_text()) == payload
    assert list(tmp_path.iterdir()) == [auth_path]


@pytest.mark.asyncio
async def test_file_bearer_refresh_persists_tokens(tmp_path):
    """Refresh through the ordinary bearer caller and reuse the saved credentials."""
    encoded = base64.urlsafe_b64encode(b'{"exp": 1}').decode().rstrip("=")
    original = {
        "tokens": {
            "access_token": f"header.{encoded}.signature",
            "refresh_token": "previous-fictional-refresh",
            "account_id": "fictional-account",
        },
        "metadata": "retained",
    }
    auth_path = tmp_path / "auth.json"
    auth_path.write_text(json.dumps(original))
    coordinator = _coordinator()
    coordinator._cfg = {"codex_home": str(tmp_path)}
    coordinator._async_refresh_token = AsyncMock(return_value={
        "access_token": "current-fictional-access",
        "refresh_token": "current-fictional-refresh",
    })

    assert await coordinator._async_get_bearer() == (
        "current-fictional-access", "fictional-account"
    )
    saved = json.loads(auth_path.read_text())
    assert saved["tokens"]["refresh_token"] == "current-fictional-refresh"
    assert saved["metadata"] == "retained"
    assert saved["last_refresh"]
    assert await coordinator._async_get_bearer() == (
        "current-fictional-access", "fictional-account"
    )
    coordinator._async_refresh_token.assert_awaited_once()
    assert list(tmp_path.iterdir()) == [auth_path]


@pytest.mark.asyncio
async def test_auth_save_preserves_symbolic_link(tmp_path):
    """Update the existing link target while retaining the configured link."""
    target = tmp_path / "shared-auth.json"
    target.write_text("{}")
    link = tmp_path / "auth.json"
    link.symlink_to(target)
    payload = {"tokens": {"access_token": "fictional-token"}}
    await _coordinator()._async_write_auth_json(link, payload)
    assert link.is_symlink()
    assert json.loads(target.read_text()) == payload
    assert json.loads(link.read_text()) == payload
    assert set(tmp_path.iterdir()) == {link, target}


@pytest.mark.parametrize("phase", ["before", "after"])
def test_killed_auth_writer_keeps_complete_credentials(tmp_path, phase):
    """Keep old or new complete JSON across real process death at replacement."""
    auth_path = tmp_path / "auth.json"
    original = {"tokens": {"access_token": "previous-fictional-token"}}
    auth_path.write_text(json.dumps(original))
    marker = tmp_path / "ready"
    child = r'''
import asyncio
import os
import sys
import time
from pathlib import Path
from custom_components.codex_usage.coordinator import CodexUsageCoordinator

class ExecutorHass:
    async def async_add_executor_job(self, target):
        return await asyncio.to_thread(target)

path, marker, phase = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
replace = os.replace

def stopped_replace(source, destination):
    if phase == "after":
        replace(source, destination)
    marker.write_text("ready")
    while True:
        time.sleep(1)

os.replace = stopped_replace
coordinator = object.__new__(CodexUsageCoordinator)
coordinator.hass = ExecutorHass()
asyncio.run(coordinator._async_write_auth_json(
    path, {"tokens": {"access_token": "current-fictional-token"}}
))
'''
    process = subprocess.Popen(
        [sys.executable, "-c", child, str(auth_path), str(marker), phase],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 15
        while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert marker.exists(), "Writer reached its replacement checkpoint"
    finally:
        process.kill()
        stdout, stderr = process.communicate(timeout=10)
    assert process.returncode != 0, (stdout, stderr)
    expected = original if phase == "before" else {
        "tokens": {"access_token": "current-fictional-token"}
    }
    assert json.loads(auth_path.read_text()) == expected
    remnants = list(tmp_path.glob(".auth.json.*"))
    assert len(remnants) == (1 if phase == "before" else 0)
    if remnants:
        assert json.loads(remnants[0].read_text()) == {
            "tokens": {"access_token": "current-fictional-token"}
        }


def test_invalid_refresh_credentials_require_reauth() -> None:
    """Treat revoked or invalid refresh credentials as permanent auth failures."""
    assert _refresh_requires_reauth(401, "{}")
    assert _refresh_requires_reauth(403, "{}")
    assert _refresh_requires_reauth(
        400, '{"error":{"code":"refresh_token_invalidated"}}'
    )
    assert _refresh_requires_reauth(400, '{"error":"invalid_grant"}')


def test_transient_refresh_failures_do_not_require_reauth() -> None:
    """Keep retryable refresh failures on the normal coordinator retry path."""
    assert not _refresh_requires_reauth(400, '{"error":"temporarily_unavailable"}')
    assert not _refresh_requires_reauth(429, "rate limited")
    assert not _refresh_requires_reauth(500, "server error")
