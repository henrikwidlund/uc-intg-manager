"""Firmware update status endpoint error handling."""

import asyncio
import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from unfurled.helpers.exceptions import HTTPError, UnfurledError

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import web_server as ws

REMOTE_ID = "firmware_status_remote"


@pytest.fixture
def client(monkeypatch):
    remote = SimpleNamespace(
        system=SimpleNamespace(get_update_status=AsyncMock(), update_info=None),
        api=SimpleNamespace(get_system_update=AsyncMock()),
        disconnect_websocket=AsyncMock(),
    )
    monkeypatch.setattr(ws, "get_active_remote_id", lambda: REMOTE_ID)
    monkeypatch.setitem(ws._remote_clients, REMOTE_ID, remote)
    monkeypatch.setitem(ws._system_update_cache, REMOTE_ID, {"installed_version": "1"})
    return remote


def _call_status() -> tuple[int, dict]:
    async def run():
        async with ws.app.app_context():
            result = await ws.api_v1_system_update_status()
            response, status = result if isinstance(result, tuple) else (result, 200)
            return status, await response.get_json()

    return asyncio.run(run())


def test_status_404_is_reported_as_done(client):
    client.system.get_update_status.side_effect = HTTPError(404, "not found")
    status, body = _call_status()
    assert status == 200
    assert body["data"]["state"] == "DONE"


@pytest.mark.parametrize(
    "error", [HTTPError(500, "boom"), UnfurledError("unreachable")]
)
def test_status_failure_is_502_and_logged(client, caplog, error):
    client.system.get_update_status.side_effect = error
    with caplog.at_level(logging.WARNING, logger="web_server"):
        status, body = _call_status()
    assert status == 502
    assert body["error"]["code"] == "firmware_status_failed"
    assert any(
        r.levelno == logging.WARNING and "Firmware update status failed" in r.message
        for r in caplog.records
    )
