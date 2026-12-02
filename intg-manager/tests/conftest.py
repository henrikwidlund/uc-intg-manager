"""Shared test fixtures."""

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import device as device_module  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_web_server_lock(monkeypatch):
    """Give each test its own lock; an asyncio.Lock binds to one event loop."""
    monkeypatch.setattr(device_module, "_web_server_lock", asyncio.Lock())


@pytest.fixture(autouse=True)
def fresh_web_server_state(monkeypatch):
    """Reset the module-level web server state for each test."""
    monkeypatch.setattr(device_module, "_web_server_instance", None)
    monkeypatch.setattr(device_module, "_web_server_wanted", False)
