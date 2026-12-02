"""Tests for web server start, stop, restart and health checks."""

import asyncio
import logging
import os
import sys
import threading
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import device as device_module  # noqa: E402
import driver as driver_module  # noqa: E402
import web_server as ws  # noqa: E402
from const import RemoteConfig  # noqa: E402


class FakeServer:
    """Stand-in for WebServer that records stop calls."""

    instances: list["FakeServer"] = []

    def __init__(self, remote_configs=None):
        self.remote_configs = remote_configs
        self.port = 9999
        self.is_running = False
        self.stop = Mock(side_effect=self._stop)
        self.run_on_server_loop = AsyncMock()
        FakeServer.instances.append(self)

    def start(self):
        self.is_running = True

    def _stop(self):
        self.is_running = False

    def check_all_remote_connectivity(self):
        return None


@pytest.fixture
def fake_server(monkeypatch):
    FakeServer.instances = []
    monkeypatch.setattr(device_module, "WebServer", FakeServer)
    monkeypatch.setattr(device_module, "_async_port_in_use", AsyncMock(return_value=False))
    return FakeServer


def test_replace_requires_the_lock(fake_server):
    with pytest.raises(AssertionError):
        asyncio.run(device_module.replace_web_server_locked(None))


def test_replace_stops_old_and_publishes_new(fake_server, monkeypatch):
    monkeypatch.setattr(
        device_module, "_wait_for_web_server_ready", AsyncMock(return_value=True)
    )
    old = FakeServer()
    old.is_running = True
    device_module._web_server_instance = old

    async def run():
        async with device_module._web_server_lock:
            return await device_module.replace_web_server_locked(old)

    new = asyncio.run(run())
    old.stop.assert_called_once()
    assert new is not old and new.is_running
    assert device_module._web_server_instance is new


def test_replace_does_not_start_while_port_is_held(fake_server, monkeypatch):
    monkeypatch.setattr(device_module, "_wait_for_port_free", AsyncMock(return_value=False))

    async def run():
        async with device_module._web_server_lock:
            return await device_module.replace_web_server_locked(None)

    assert asyncio.run(run()) is None
    assert fake_server.instances == []
    assert device_module._web_server_instance is None


def test_replace_stops_server_that_failed_to_get_ready(fake_server, monkeypatch):
    monkeypatch.setattr(
        device_module, "_wait_for_web_server_ready", AsyncMock(return_value=False)
    )

    async def run():
        async with device_module._web_server_lock:
            return await device_module.replace_web_server_locked(None)

    assert asyncio.run(run()) is None
    (new,) = fake_server.instances
    new.stop.assert_called_once()
    assert device_module._web_server_instance is None


def test_cancel_while_waiting_for_ready_stops_new_server(fake_server, monkeypatch):
    async def run():
        started = asyncio.Event()

        async def never_ready(_ws):
            started.set()
            await asyncio.Future()

        monkeypatch.setattr(device_module, "_wait_for_web_server_ready", never_ready)

        async def replace():
            async with device_module._web_server_lock:
                return await device_module.replace_web_server_locked(None)

        task = asyncio.create_task(replace())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    (new,) = fake_server.instances
    new.stop.assert_called_once()
    assert device_module._web_server_instance is None


def test_watchdog_skips_restart_when_another_path_published(fake_server, monkeypatch):
    monkeypatch.setattr(
        driver_module,
        "_all_remote_configs",
        [RemoteConfig(identifier="r1", name="Remote", address="192.0.2.1")],
    )
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)
    stale = FakeServer()
    device_module._web_server_instance = stale

    class SignalLock(asyncio.Lock):
        """Lock that sets an event when a caller waits for it."""

        def __init__(self):
            super().__init__()
            self.contended = asyncio.Event()

        async def acquire(self):
            if self.locked():
                self.contended.set()
            return await super().acquire()

    reachable = AsyncMock(return_value=False)
    monkeypatch.setattr(device_module, "web_server_reachable", reachable)

    async def run():
        lock = SignalLock()
        monkeypatch.setattr(device_module, "_web_server_lock", lock)
        probed_fresh = asyncio.Event()
        fresh = FakeServer()
        fresh.is_running = True
        fresh.run_on_server_loop.side_effect = lambda _op: probed_fresh.set()
        async with lock:
            watchdog = asyncio.create_task(driver_module._web_server_watchdog(interval=60))
            await asyncio.wait_for(lock.contended.wait(), timeout=5)
            # Another path publishes while the watchdog waits for the lock.
            device_module._web_server_instance = fresh
        await asyncio.wait_for(probed_fresh.wait(), timeout=5)
        watchdog.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watchdog
        return fresh

    fresh = asyncio.run(run())
    replace.assert_not_awaited()
    fresh.run_on_server_loop.assert_awaited_once()
    # The stale server is not running, so the watchdog does not probe it.
    reachable.assert_not_awaited()


@pytest.fixture
def server_loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    server = object.__new__(ws.WebServer)
    server._loop = loop
    yield server, loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


def test_server_side_cancel_becomes_runtime_error(server_loop):
    server, loop = server_loop

    async def run():
        started = threading.Event()

        async def operation():
            started.set()
            await asyncio.Future()

        call = asyncio.create_task(server.run_on_server_loop(operation()))
        await asyncio.to_thread(started.wait, 5)

        def cancel_all():
            for task in asyncio.all_tasks(loop):
                task.cancel()

        loop.call_soon_threadsafe(cancel_all)
        with pytest.raises(RuntimeError, match="Web server stopped"):
            await call

    asyncio.run(run())


def test_caller_cancel_stays_cancelled(server_loop):
    server, _loop = server_loop

    async def run():
        started = threading.Event()

        async def operation():
            started.set()
            await asyncio.Future()

        call = asyncio.create_task(server.run_on_server_loop(operation()))
        await asyncio.to_thread(started.wait, 5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(run())


def test_caller_timeout_becomes_timeout_error(server_loop):
    server, _loop = server_loop

    async def run():
        async def operation():
            await asyncio.Future()

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await server.run_on_server_loop(operation())

    asyncio.run(run())


@pytest.fixture
def owner_device(monkeypatch):
    from device import IntegrationManagerDevice

    monkeypatch.setattr(IntegrationManagerDevice, "_is_owner", lambda self: True)
    monkeypatch.setattr(IntegrationManagerDevice, "log_id", "test")
    monkeypatch.setattr(device_module, "_web_server_wanted", True)
    device = object.__new__(IntegrationManagerDevice)
    device._is_docked = True
    device._is_external = False
    device._health = device_module.HealthCounter("[test]")
    return device


def test_health_check_starts_missing_server(fake_server, owner_device, monkeypatch):
    replace = AsyncMock(return_value=FakeServer())
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)

    asyncio.run(owner_device._check_web_server_health())
    replace.assert_awaited_once_with(None)


def test_health_check_skips_when_server_was_replaced(
    fake_server, owner_device, monkeypatch
):
    stale = FakeServer()
    fresh = FakeServer()
    fresh.is_running = True
    device_module._web_server_instance = stale
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)

    async def unreachable(_port):
        # Another path publishes a new server while this check probes.
        device_module._web_server_instance = fresh
        return False

    stale.is_running = True
    # Next failure reaches the restart, so the check under the lock runs.
    owner_device._health._server = stale
    owner_device._health.failures = device_module.HEALTH_FAILURES_BEFORE_RESTART - 1
    monkeypatch.setattr(device_module, "web_server_reachable", unreachable)
    asyncio.run(owner_device._check_web_server_health())
    replace.assert_not_awaited()


def test_health_check_replaces_new_server_that_is_not_running(
    fake_server, owner_device, monkeypatch
):
    stale = FakeServer()
    stale.is_running = True
    stopped = FakeServer()
    device_module._web_server_instance = stale
    replace = AsyncMock(return_value=FakeServer())
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)

    async def unreachable(_port):
        # Another path publishes a server that is not running.
        device_module._web_server_instance = stopped
        return False

    owner_device._health._server = stale
    owner_device._health.failures = device_module.HEALTH_FAILURES_BEFORE_RESTART - 1
    monkeypatch.setattr(device_module, "web_server_reachable", unreachable)
    asyncio.run(owner_device._check_web_server_health())
    replace.assert_awaited_once_with(stopped)


def test_health_check_restarts_only_after_repeated_failures(
    fake_server, owner_device, monkeypatch
):
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running
    monkeypatch.setattr(device_module, "web_server_reachable", AsyncMock(return_value=False))
    replace = AsyncMock(return_value=FakeServer())
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)

    asyncio.run(owner_device._check_web_server_health())
    replace.assert_not_awaited()
    asyncio.run(owner_device._check_web_server_health())
    replace.assert_awaited_once_with(running)


def test_health_check_does_not_restart_after_stop(fake_server, owner_device, monkeypatch):
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)

    async def run():
        async with device_module._web_server_lock:
            await device_module.stop_web_server_locked()
        await owner_device._check_web_server_health()

    asyncio.run(run())
    replace.assert_not_awaited()


def test_stop_stops_published_server_and_clears_wanted(fake_server, monkeypatch):
    monkeypatch.setattr(device_module, "_web_server_wanted", True)
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running

    async def run():
        async with device_module._web_server_lock:
            await device_module.stop_web_server_locked()

    asyncio.run(run())
    running.stop.assert_called_once()
    assert device_module._web_server_instance is None
    assert device_module._web_server_wanted is False


def test_new_server_resets_health_failures(fake_server, owner_device, monkeypatch):
    first = FakeServer()
    first.is_running = True
    second = FakeServer()
    second.is_running = True
    monkeypatch.setattr(device_module, "web_server_reachable", AsyncMock(return_value=False))
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)

    device_module._web_server_instance = first
    asyncio.run(owner_device._check_web_server_health())
    device_module._web_server_instance = second
    asyncio.run(owner_device._check_web_server_health())
    replace.assert_not_awaited()


def test_external_disconnect_before_connect_keeps_server(fake_server, monkeypatch):
    from device import IntegrationManagerDevice

    monkeypatch.setenv("UC_INTG_MANAGER_EXTERNAL", "1")
    monkeypatch.setattr(device_module, "set_remote_online", Mock())
    monkeypatch.setattr(device_module, "register_remote_config", Mock())
    monkeypatch.setattr(
        IntegrationManagerDevice, "_ensure_remote_in_manager_json", Mock()
    )
    monkeypatch.setattr(IntegrationManagerDevice, "_is_owner", lambda self: True)
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running

    async def run():
        config = RemoteConfig(identifier="r1", name="Remote", address="192.0.2.1")
        device = IntegrationManagerDevice(config, asyncio.get_running_loop())
        device._client = Mock(close=AsyncMock())
        await device.disconnect()

    asyncio.run(run())
    running.stop.assert_not_called()
    assert device_module._web_server_instance is running


def test_watchdog_waits_for_repeated_health_failures(fake_server, monkeypatch):
    monkeypatch.setattr(
        driver_module,
        "_all_remote_configs",
        [RemoteConfig(identifier="r1", name="Remote", address="192.0.2.1")],
    )
    replace = AsyncMock(return_value=None)
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)
    # The watchdog ignores _web_server_wanted and restarts anyway.
    monkeypatch.setattr(device_module, "_web_server_wanted", False)
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running
    restarts_before_second_probe = []

    async def run():
        probes = 0
        second_probe = asyncio.Event()

        async def unreachable(_port):
            nonlocal probes
            probes += 1
            if probes == 2:
                restarts_before_second_probe.append(replace.await_count)
                second_probe.set()
            return False

        monkeypatch.setattr(device_module, "web_server_reachable", unreachable)
        watchdog = asyncio.create_task(driver_module._web_server_watchdog(interval=0))
        await asyncio.wait_for(second_probe.wait(), timeout=5)
        # The first failure only counts; the second one starts the restart.
        await asyncio.sleep(0)
        watchdog.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watchdog

    asyncio.run(run())
    assert restarts_before_second_probe == [0]
    replace.assert_awaited_with(running)
    # No connectivity probe while a /health failure is counted.
    running.run_on_server_loop.assert_not_awaited()


def _new_device(monkeypatch, external: bool):
    from device import IntegrationManagerDevice

    monkeypatch.setenv("UC_INTG_MANAGER_EXTERNAL", "1" if external else "0")
    monkeypatch.setattr(device_module, "set_remote_online", Mock())
    monkeypatch.setattr(device_module, "register_remote_config", Mock())
    monkeypatch.setattr(
        IntegrationManagerDevice, "_ensure_remote_in_manager_json", Mock()
    )
    monkeypatch.setattr(IntegrationManagerDevice, "_is_owner", lambda self: True)
    config = RemoteConfig(identifier="r1", name="Remote", address="192.0.2.1")
    return IntegrationManagerDevice(config, asyncio.get_running_loop())


def test_on_remote_disconnect_stops_polling_then_server(fake_server, monkeypatch):
    from ucapi_framework import PollingDevice

    order = []
    monkeypatch.setattr(device_module, "_web_server_wanted", True)
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running

    tasks: list[asyncio.Task[None]] = []

    def stop_server():
        assert all(task.cancelled() for task in tasks)
        order.append("server")

    running.stop.side_effect = stop_server

    async def base_disconnect(_self):
        assert not any(task.done() for task in tasks)
        order.append("polling")

    monkeypatch.setattr(PollingDevice, "disconnect", base_disconnect)

    async def run():
        device = _new_device(monkeypatch, external=False)
        device._client = Mock(close=AsyncMock(side_effect=lambda: order.append("client")))
        tasks.append(asyncio.create_task(asyncio.sleep(3600)))
        tasks.append(asyncio.create_task(asyncio.sleep(3600)))
        device._health_task, device._initial_checks_task = tasks
        device._health.failures = 1
        await device.disconnect()
        assert device._health.failures == 0
        assert device._health_task is None
        assert device._initial_checks_task is None

    asyncio.run(run())
    assert order == ["polling", "server", "client"]
    assert device_module._web_server_instance is None
    assert device_module._web_server_wanted is False


@pytest.mark.parametrize(
    "error", [TimeoutError(), RuntimeError("Web server stopped during operation")]
)
def test_poll_server_loop_error_invalidates_status(
    fake_server, monkeypatch, caplog, error
):
    invalidate = Mock()
    monkeypatch.setattr(device_module, "invalidate_integration_status", invalidate)
    running = FakeServer()
    running.is_running = True
    running.run_on_server_loop.side_effect = error
    running.check_all_error_states = Mock()
    device_module._web_server_instance = running

    async def run():
        device = _new_device(monkeypatch, external=True)
        device._check_scheduled_backup = AsyncMock()
        device.push_update = Mock()
        await device.poll_device()

    asyncio.run(run())
    invalidate.assert_called_once_with("r1")
    assert any(
        r.levelno == logging.WARNING and "Poll failed" in r.message
        for r in caplog.records
    )


@pytest.mark.parametrize(
    ("external", "ports"),
    [
        (True, [device_module.WEB_SERVER_PORT]),
        (
            False,
            [device_module.WEB_SERVER_PORT, device_module.LEGACY_WEB_SERVER_PORT],
        ),
    ],
)
def test_replace_waits_for_ports_by_mode(fake_server, monkeypatch, external, ports):
    monkeypatch.setenv("UC_INTG_MANAGER_EXTERNAL", "1" if external else "0")
    checked = []

    async def port_free(port):
        checked.append(port)
        return True

    monkeypatch.setattr(device_module, "_wait_for_port_free", port_free)
    monkeypatch.setattr(
        device_module, "_wait_for_web_server_ready", AsyncMock(return_value=True)
    )

    async def run():
        async with device_module._web_server_lock:
            await device_module.replace_web_server_locked(None)

    asyncio.run(run())
    assert checked == ports


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, "OK", True),
        (200, "UPDATING", True),
        (200, "<html>other</html>", False),
        (503, "OK", False),
        (200, b"\xff", False),
    ],
)
def test_web_server_reachable_checks_status_and_body(status, body, expected):
    from aiohttp import web

    async def health(_request):
        raw = body if isinstance(body, bytes) else body.encode()
        return web.Response(
            status=status, body=raw, content_type="text/plain", charset="utf-8"
        )

    async def run():
        app = web.Application()
        app.router.add_get("/health", health)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            port = runner.addresses[0][1]
            return await device_module.web_server_reachable(port)
        finally:
            await runner.cleanup()

    assert asyncio.run(run()) is expected


def test_start_reuses_running_server_in_external_mode(fake_server, monkeypatch):
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)
    running = FakeServer()
    running.is_running = True
    running.reload_remotes = Mock()
    device_module._web_server_instance = running

    async def run():
        device = _new_device(monkeypatch, external=True)
        async with device_module._web_server_lock:
            return await device._start_web_server()

    assert asyncio.run(run()) is True
    replace.assert_not_awaited()
    running.reload_remotes.assert_not_called()
    assert device_module._web_server_wanted is True


def test_start_reloads_running_server_on_remote(fake_server, monkeypatch):
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)
    running = FakeServer()
    running.is_running = True
    running.reload_remotes = Mock()
    device_module._web_server_instance = running

    async def run():
        device = _new_device(monkeypatch, external=False)
        async with device_module._web_server_lock:
            return await device._start_web_server()

    assert asyncio.run(run()) is False
    replace.assert_not_awaited()
    running.reload_remotes.assert_called_once_with(device_module._all_remote_configs)
    assert device_module._web_server_wanted is True


def test_poll_server_loop_hang_times_out_and_invalidates(fake_server, monkeypatch):
    monkeypatch.setattr(device_module, "SERVER_LOOP_TIMEOUT", 0.05)
    invalidate = Mock()
    monkeypatch.setattr(device_module, "invalidate_integration_status", invalidate)
    running = FakeServer()
    running.is_running = True
    running.check_all_error_states = Mock()

    async def hang(_op):
        await asyncio.Future()

    running.run_on_server_loop.side_effect = hang
    device_module._web_server_instance = running

    async def run():
        device = _new_device(monkeypatch, external=True)
        device._check_scheduled_backup = AsyncMock()
        device.push_update = Mock()
        await device.poll_device()

    asyncio.run(run())
    invalidate.assert_called_once_with("r1")


def test_health_check_skips_on_battery_with_shutdown_on(
    fake_server, owner_device, monkeypatch
):
    from device import IntegrationManagerDevice

    owner_device._is_docked = False
    monkeypatch.setattr(IntegrationManagerDevice, "identifier", "r1")
    monkeypatch.setattr(
        device_module.Settings, "load", Mock(return_value=Mock(shutdown_on_battery=True))
    )
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)

    asyncio.run(owner_device._check_web_server_health())
    replace.assert_not_awaited()


def test_undock_with_shutdown_on_stops_server_and_clears_wanted(
    fake_server, monkeypatch
):
    monkeypatch.setattr(
        device_module.Settings, "load", Mock(return_value=Mock(shutdown_on_battery=True))
    )
    monkeypatch.setattr(device_module, "_web_server_wanted", True)
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running

    async def run():
        device = _new_device(monkeypatch, external=False)
        await device._on_undocked()

    asyncio.run(run())
    running.stop.assert_called_once()
    assert device_module._web_server_instance is None
    assert device_module._web_server_wanted is False


def _check(counter, ws, reachable, monkeypatch):
    monkeypatch.setattr(
        device_module, "web_server_reachable", AsyncMock(return_value=reachable)
    )
    return asyncio.run(counter.needs_restart(ws))


def test_health_counter_restarts_missing_or_stopped_server_at_once(monkeypatch):
    counter = device_module.HealthCounter("[test]")
    assert _check(counter, None, True, monkeypatch) is True
    assert _check(counter, FakeServer(), True, monkeypatch) is True
    assert counter.failures == 0


def test_health_counter_restarts_after_repeated_failures(monkeypatch):
    counter = device_module.HealthCounter("[test]")
    running = FakeServer()
    running.is_running = True
    results = [
        _check(counter, running, False, monkeypatch)
        for _ in range(device_module.HEALTH_FAILURES_BEFORE_RESTART)
    ]
    assert results == [False] * (len(results) - 1) + [True]
    assert counter.failures == 0


def test_health_counter_resets_on_success_and_new_instance(monkeypatch):
    counter = device_module.HealthCounter("[test]")
    first = FakeServer()
    first.is_running = True
    second = FakeServer()
    second.is_running = True
    assert _check(counter, first, False, monkeypatch) is False
    assert _check(counter, first, True, monkeypatch) is False
    assert counter.failures == 0
    assert _check(counter, first, False, monkeypatch) is False
    assert _check(counter, second, False, monkeypatch) is False
    assert counter.failures == 1


def test_restart_returns_running_server_published_by_another_path(
    fake_server, monkeypatch
):
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)
    seen = FakeServer()
    fresh = FakeServer()
    fresh.is_running = True
    device_module._web_server_instance = fresh

    async def run():
        async with device_module._web_server_lock:
            return await device_module.restart_web_server_locked(seen)

    assert asyncio.run(run()) is fresh
    replace.assert_not_awaited()


def test_restart_requires_the_lock(fake_server):
    with pytest.raises(AssertionError):
        asyncio.run(device_module.restart_web_server_locked(None))


def test_stop_requires_the_lock():
    with pytest.raises(AssertionError):
        asyncio.run(device_module.stop_web_server_locked())


def test_replace_rejects_server_that_is_not_published(fake_server):
    async def run():
        async with device_module._web_server_lock:
            await device_module.replace_web_server_locked(FakeServer())

    with pytest.raises(AssertionError):
        asyncio.run(run())


def test_watchdog_connectivity_probe_times_out(fake_server, monkeypatch):
    monkeypatch.setattr(
        driver_module,
        "_all_remote_configs",
        [RemoteConfig(identifier="r1", name="Remote", address="192.0.2.1")],
    )
    monkeypatch.setattr(device_module, "SERVER_LOOP_TIMEOUT", 0.05)
    monkeypatch.setattr(
        device_module, "web_server_reachable", AsyncMock(return_value=True)
    )
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running

    async def run():
        second_cycle = asyncio.Event()
        calls = 0

        async def hang(_op):
            nonlocal calls
            calls += 1
            if calls == 2:
                second_cycle.set()
            await asyncio.Future()

        running.run_on_server_loop.side_effect = hang
        watchdog = asyncio.create_task(driver_module._web_server_watchdog(interval=0))
        # A hung probe times out, so the watchdog reaches the next cycle.
        await asyncio.wait_for(second_cycle.wait(), timeout=5)
        watchdog.cancel()
        with pytest.raises(asyncio.CancelledError):
            await watchdog

    asyncio.run(run())


def test_ready_wait_fails_when_server_stops(fake_server, monkeypatch):
    reachable = AsyncMock(return_value=True)
    monkeypatch.setattr(device_module, "web_server_reachable", reachable)
    stopped = FakeServer()

    ready = asyncio.run(
        device_module._wait_for_web_server_ready(stopped, max_wait=1, poll=0)
    )
    assert ready is False
    reachable.assert_not_awaited()


def test_ready_wait_succeeds_once_health_answers(fake_server, monkeypatch):
    reachable = AsyncMock(side_effect=[False, False, True])
    monkeypatch.setattr(device_module, "web_server_reachable", reachable)
    running = FakeServer()
    running.is_running = True

    ready = asyncio.run(
        device_module._wait_for_web_server_ready(running, max_wait=5, poll=0)
    )
    assert ready is True
    assert reachable.await_count == 3


def test_connect_during_disconnect_starts_new_task(fake_server, monkeypatch):
    from device import IntegrationManagerDevice
    from ucapi_framework import PollingDevice

    monkeypatch.setattr(PollingDevice, "disconnect", AsyncMock())
    calls = 0

    async def connect_with_retry(_self):
        nonlocal calls
        calls += 1
        if calls == 1:
            await asyncio.Future()
        return True

    monkeypatch.setattr(
        IntegrationManagerDevice, "_connect_with_retry", connect_with_retry
    )

    async def run():
        device = _new_device(monkeypatch, external=True)
        device._client = Mock(close=AsyncMock())
        first = asyncio.create_task(device.connect())
        await asyncio.sleep(0)
        old_task = device._connection_task
        disconnect = asyncio.create_task(device.disconnect())
        # Waits for the lock that disconnect() holds.
        second = asyncio.create_task(device.connect())
        assert await first is False
        await disconnect
        assert await second is True
        assert old_task.cancelled()
        assert device._connection_task is not old_task

    asyncio.run(run())
    assert calls == 2


def test_disconnect_reraises_its_own_cancel(fake_server, monkeypatch):
    from device import IntegrationManagerDevice

    started = None
    cleanup = None

    async def connect_with_retry(_self):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            # Slow cleanup keeps disconnect() waiting for this task.
            cleanup.set()
            await asyncio.Future()
        return True

    monkeypatch.setattr(
        IntegrationManagerDevice, "_connect_with_retry", connect_with_retry
    )

    async def run():
        nonlocal started, cleanup
        started = asyncio.Event()
        cleanup = asyncio.Event()
        device = _new_device(monkeypatch, external=True)
        device._client = Mock(close=AsyncMock())
        connect = asyncio.create_task(device.connect())
        await started.wait()
        disconnect = asyncio.create_task(device.disconnect())
        await cleanup.wait()
        disconnect.cancel()
        with pytest.raises(asyncio.CancelledError):
            await disconnect
        device._client.close.assert_not_awaited()
        # The shared task was cancelled, not the connect() caller.
        assert await connect is False

    asyncio.run(run())


def test_poll_skips_server_loop_work_while_health_failure_counted(
    fake_server, monkeypatch
):
    invalidate = Mock()
    monkeypatch.setattr(device_module, "invalidate_integration_status", invalidate)
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running

    async def run():
        device = _new_device(monkeypatch, external=False)
        device._is_docked = True
        device._get_dock_state = AsyncMock(return_value=True)
        device._check_scheduled_backup = AsyncMock()
        device.push_update = Mock()
        device._health.failures = 1
        await device.poll_device()

    asyncio.run(run())
    running.run_on_server_loop.assert_not_awaited()
    invalidate.assert_called_once_with("r1")


def test_replace_logs_warning_when_old_stop_raises(fake_server, monkeypatch, caplog):
    monkeypatch.setattr(
        device_module, "_wait_for_web_server_ready", AsyncMock(return_value=True)
    )
    old = FakeServer()
    old.stop.side_effect = RuntimeError("boom")
    device_module._web_server_instance = old

    async def run():
        async with device_module._web_server_lock:
            return await device_module.replace_web_server_locked(old)

    new = asyncio.run(run())
    assert new is not None
    assert device_module._web_server_instance is new
    assert any(
        r.levelno == logging.WARNING and "Stop of old web server raised" in r.message
        for r in caplog.records
    )


def test_stop_logs_warning_when_stop_raises(fake_server, monkeypatch, caplog):
    monkeypatch.setattr(device_module, "_web_server_wanted", True)
    running = FakeServer()
    running.stop.side_effect = RuntimeError("boom")
    device_module._web_server_instance = running

    async def run():
        async with device_module._web_server_lock:
            await device_module.stop_web_server_locked()

    asyncio.run(run())
    assert device_module._web_server_instance is None
    assert device_module._web_server_wanted is False
    assert any(
        r.levelno == logging.WARNING and "Stop of web server raised" in r.message
        for r in caplog.records
    )


def test_health_check_skips_restart_when_stopped_during_probe(
    fake_server, owner_device, monkeypatch
):
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)

    async def unreachable(_port):
        # disconnect() or undock stops the server while this check probes.
        device_module._web_server_wanted = False
        return False

    owner_device._health._server = running
    owner_device._health.failures = device_module.HEALTH_FAILURES_BEFORE_RESTART - 1
    monkeypatch.setattr(device_module, "web_server_reachable", unreachable)
    asyncio.run(owner_device._check_web_server_health())
    replace.assert_not_awaited()


def test_ready_wait_gives_up_after_max_wait(fake_server, monkeypatch):
    reachable = AsyncMock(return_value=False)
    monkeypatch.setattr(device_module, "web_server_reachable", reachable)
    running = FakeServer()
    running.is_running = True

    ready = asyncio.run(
        device_module._wait_for_web_server_ready(running, max_wait=0.1, poll=0.01)
    )
    assert ready is False
    assert reachable.await_count > 0


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
def test_remote_online_reads_caller_frame_only_at_debug(monkeypatch, caplog, level):
    caplog.set_level(level, logger=ws.__name__)
    getframe = Mock(return_value=Mock(f_code=Mock(co_name="caller")))
    monkeypatch.setattr(ws, "sys", Mock(_getframe=getframe))
    monkeypatch.setattr(ws, "_remote_online", {})

    ws.set_remote_online("r1", True)
    assert ws.is_remote_online("r1") is True
    assert getframe.call_count == (2 if level == logging.DEBUG else 0)


@pytest.mark.parametrize(
    "external,owner,wanted", [(True, True, True), (False, False, True), (False, True, False)]
)
def test_health_check_does_nothing_and_resets_count_when_not_needed(
    fake_server, owner_device, monkeypatch, external, owner, wanted
):
    from device import IntegrationManagerDevice

    owner_device._is_external = external
    monkeypatch.setattr(IntegrationManagerDevice, "_is_owner", lambda self: owner)
    monkeypatch.setattr(device_module, "_web_server_wanted", wanted)
    reachable = AsyncMock(return_value=False)
    monkeypatch.setattr(device_module, "web_server_reachable", reachable)
    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)
    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running
    owner_device._health._server = running
    owner_device._health.failures = 1

    asyncio.run(owner_device._check_web_server_health())
    reachable.assert_not_awaited()
    replace.assert_not_awaited()
    assert owner_device._health.failures == 0


def test_connect_reraises_its_own_cancel(fake_server, monkeypatch):
    from device import IntegrationManagerDevice

    async def connect_with_retry(_self):
        await asyncio.Future()

    monkeypatch.setattr(
        IntegrationManagerDevice, "_connect_with_retry", connect_with_retry
    )

    async def run():
        device = _new_device(monkeypatch, external=True)
        connect = asyncio.create_task(device.connect())
        await asyncio.sleep(0)
        connect.cancel()
        with pytest.raises(asyncio.CancelledError):
            await connect
        # The shared task keeps running for other callers.
        assert not device._connection_task.done()
        device._connection_task.cancel()

    asyncio.run(run())


def test_health_check_resets_count_when_it_does_not_run(
    fake_server, owner_device, monkeypatch
):
    from device import IntegrationManagerDevice

    running = FakeServer()
    running.is_running = True
    device_module._web_server_instance = running
    owner_device._health._server = running
    owner_device._health.failures = 1
    owner_device._is_docked = False
    monkeypatch.setattr(IntegrationManagerDevice, "identifier", "r1")
    monkeypatch.setattr(
        device_module.Settings, "load", Mock(return_value=Mock(shutdown_on_battery=True))
    )

    asyncio.run(owner_device._check_web_server_health())
    assert owner_device._health.failures == 0


def test_start_as_non_owner_on_remote_does_nothing(fake_server, monkeypatch):
    from device import IntegrationManagerDevice

    replace = AsyncMock()
    monkeypatch.setattr(device_module, "replace_web_server_locked", replace)

    async def run():
        device = _new_device(monkeypatch, external=False)
        monkeypatch.setattr(IntegrationManagerDevice, "_is_owner", lambda self: False)
        async with device_module._web_server_lock:
            return await device._start_web_server()

    assert asyncio.run(run()) is False
    replace.assert_not_awaited()
    assert device_module._web_server_wanted is False


def test_connectivity_recheck_failure_logs_warning(fake_server, monkeypatch, caplog):
    running = FakeServer()
    running.is_running = True
    running.check_all_remote_connectivity = Mock()
    running.run_on_server_loop.side_effect = RuntimeError("boom")
    device_module._web_server_instance = running
    driver = object.__new__(driver_module.IntegrationManagerDriver)

    asyncio.run(driver._recheck_all_connectivity(delay=0))
    assert any(
        r.levelno == logging.WARNING and "Connectivity recheck failed" in r.message
        for r in caplog.records
    )


def test_wait_timeout_raises_and_keeps_operation_running(server_loop):
    server, _loop = server_loop
    release = threading.Event()
    finished = threading.Event()

    async def operation():
        await asyncio.to_thread(release.wait, 5)
        finished.set()

    async def run():
        with pytest.raises(ws.ServerLoopWaitTimeout):
            await server.run_on_server_loop(operation(), wait_timeout=0.05)

    asyncio.run(run())
    release.set()
    assert finished.wait(5)


def test_wait_timeout_returns_result_in_time(server_loop):
    server, _loop = server_loop

    async def operation():
        return 42

    async def run():
        return await server.run_on_server_loop(operation(), wait_timeout=5)

    assert asyncio.run(run()) == 42


def test_wait_timeout_caller_cancel_cancels_operation(server_loop):
    server, _loop = server_loop
    started = threading.Event()
    cancelled = threading.Event()

    async def operation():
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def run():
        call = asyncio.create_task(
            server.run_on_server_loop(operation(), wait_timeout=60)
        )
        await asyncio.to_thread(started.wait, 5)
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call

    asyncio.run(run())
    assert cancelled.wait(5)


def test_wait_timeout_server_side_cancel_becomes_runtime_error(server_loop):
    server, loop = server_loop

    async def run():
        started = threading.Event()

        async def operation():
            started.set()
            await asyncio.Future()

        call = asyncio.create_task(
            server.run_on_server_loop(operation(), wait_timeout=60)
        )
        await asyncio.to_thread(started.wait, 5)

        def cancel_all():
            for task in asyncio.all_tasks(loop):
                task.cancel()

        loop.call_soon_threadsafe(cancel_all)
        with pytest.raises(RuntimeError, match="Web server stopped"):
            await call

    asyncio.run(run())


def test_health_loop_runs_while_poll_hangs(fake_server, monkeypatch):
    monkeypatch.setattr(device_module, "POWER_POLL_INTERVAL", 0.01)

    async def run():
        device = _new_device(monkeypatch, external=False)
        checked = asyncio.Event()
        calls = 0

        async def check():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("boom")
            checked.set()

        device._check_web_server_health = check
        device._get_dock_state = AsyncMock(return_value=False)
        hang = asyncio.Event()
        device._on_undocked = AsyncMock(side_effect=hang.wait)
        device._is_docked = True
        poll = asyncio.create_task(device.poll_device())
        device._start_health_task()
        await asyncio.wait_for(checked.wait(), 5)
        assert not poll.done()
        poll.cancel()
        await device._stop_background_tasks()
        assert calls >= 2

    asyncio.run(run())


def test_health_task_not_started_in_external_mode(fake_server, monkeypatch):
    async def run():
        device = _new_device(monkeypatch, external=True)
        device._start_health_task()
        assert device._health_task is None

    asyncio.run(run())


def test_connect_starts_health_task_once(fake_server, monkeypatch):
    from ucapi_framework import PollingDevice

    monkeypatch.setattr(PollingDevice, "connect", AsyncMock(return_value=True))

    async def run():
        device = _new_device(monkeypatch, external=False)
        assert await device._connect_with_retry() is True
        first = device._health_task
        assert first is not None and not first.done()
        assert await device._connect_with_retry() is True
        assert device._health_task is first
        await device._stop_background_tasks()
        assert first.cancelled()

    asyncio.run(run())


def test_poll_uses_server_replaced_during_checks(fake_server, monkeypatch):
    invalidate = Mock()
    monkeypatch.setattr(device_module, "invalidate_integration_status", invalidate)
    old = FakeServer()
    old.is_running = True
    new = FakeServer()
    new.is_running = True
    new.check_connectivity = Mock()
    new.check_error_states = Mock()
    device_module._web_server_instance = old

    async def replace_during_backup():
        old.is_running = False
        device_module._web_server_instance = new

    async def run():
        device = _new_device(monkeypatch, external=False)
        monkeypatch.setattr(type(device), "_is_owner", lambda self: False)
        device._is_docked = True
        device._get_dock_state = AsyncMock(return_value=True)
        device._check_scheduled_backup = AsyncMock(side_effect=replace_during_backup)
        device.push_update = Mock()
        await device.poll_device()

    asyncio.run(run())
    invalidate.assert_not_called()
    assert new.run_on_server_loop.await_count == 2
    old.run_on_server_loop.assert_not_awaited()


def test_scheduled_backup_timeout_marks_day_done(fake_server, monkeypatch, caplog):
    running = FakeServer()
    running.is_running = True
    running.perform_scheduled_backup = Mock()
    device_module._web_server_instance = running
    monkeypatch.setattr(
        device_module.Settings,
        "load",
        Mock(return_value=Mock(backup_configs=True, backup_time="03:00")),
    )

    from datetime import datetime

    clock = Mock()
    clock.now.return_value = datetime(2026, 1, 1, 23, 59)
    monkeypatch.setattr(device_module, "datetime", clock)

    async def wait_past_midnight(*_args, **_kwargs):
        clock.now.return_value = datetime(2026, 1, 2, 0, 13)
        raise ws.ServerLoopWaitTimeout()

    running.run_on_server_loop.side_effect = wait_past_midnight

    async def run():
        device = _new_device(monkeypatch, external=False)
        device._is_backup_time = Mock(return_value=True)
        await device._check_scheduled_backup()
        return device

    device = asyncio.run(run())
    call = running.run_on_server_loop.await_args
    assert call is not None
    assert call.kwargs["wait_timeout"] == device_module.SERVER_LOOP_BACKUP_TIMEOUT
    assert device._last_backup_date == "2026-01-01"
    assert any(
        r.levelno == logging.WARNING and "Scheduled backup not done" in r.message
        for r in caplog.records
    )


def test_integration_checks_use_check_timeout(fake_server, monkeypatch):
    running = FakeServer()
    running.is_running = True
    for name in (
        "refresh_integration_versions",
        "check_new_integrations",
        "check_orphaned_entities",
        "check_system_messages",
    ):
        setattr(running, name, Mock())
    device_module._web_server_instance = running

    async def run():
        device = _new_device(monkeypatch, external=False)
        await device._check_integration_versions()
        await device._run_initial_integration_checks()
        return device.log_id

    log_id = asyncio.run(run())
    calls = running.run_on_server_loop.await_args_list
    assert len(calls) == 6
    assert all(c.kwargs["label"] == log_id for c in calls)
    assert all(
        c.kwargs["wait_timeout"] == device_module.SERVER_LOOP_CHECK_TIMEOUT
        for c in calls
    )


def test_on_docked_runs_initial_checks_in_own_task(fake_server, monkeypatch):
    async def run():
        device = _new_device(monkeypatch, external=False)
        device._start_web_server = AsyncMock(return_value=True)
        release = asyncio.Event()
        checks = AsyncMock(side_effect=release.wait)
        device._run_initial_integration_checks = checks
        await asyncio.wait_for(device._on_docked(), 5)
        first = device._initial_checks_task
        assert first is not None and not first.done()
        await device._on_docked()
        assert device._initial_checks_task is first
        await asyncio.sleep(0)
        checks.assert_awaited_once()
        release.set()
        await first
        await device._on_docked()
        assert device._initial_checks_task is not first
        await device._stop_background_tasks()

    asyncio.run(run())


@pytest.mark.parametrize(("saved", "level"), [(0, logging.WARNING), (1, logging.INFO)])
def test_scheduled_backup_logs_warning_when_nothing_saved(
    monkeypatch, caplog, saved, level
):
    integrations = [
        Mock(driver_id="d1", version="1.0", state="CONFIGURED"),
        Mock(driver_id="d2", version="1.0", state="CONFIGURED"),
    ]
    monkeypatch.setitem(ws._remote_clients, "r1", Mock())
    monkeypatch.setattr(ws, "load_registry", lambda: [{"id": "d1"}, {"id": "d2"}])
    monkeypatch.setattr(
        ws, "_get_installed_integrations", AsyncMock(return_value=integrations)
    )
    monkeypatch.setattr(ws, "backup_support_status", lambda _v, _r: (True, ""))
    results = iter([{"data": 1}] * saved + [None] * (2 - saved))
    monkeypatch.setattr(
        ws, "backup_integration", AsyncMock(side_effect=lambda *_a, **_k: next(results))
    )
    server = object.__new__(ws.WebServer)

    with caplog.at_level(logging.INFO, logger=ws._LOG.name):
        assert asyncio.run(server.perform_scheduled_backup("r1")) is bool(saved)
    records = [r for r in caplog.records if "Scheduled backup complete" in r.message]
    assert [r.levelno for r in records] == [level]


@pytest.mark.parametrize(
    ("outcome", "level", "text"),
    [
        ("cancel", logging.WARNING, "was stopped after timeout"),
        ("error", logging.WARNING, "failed after timeout"),
        ("done", logging.INFO, "finished after timeout"),
    ],
)
def test_wait_timeout_logs_late_outcome(server_loop, outcome, level, text):
    server, loop = server_loop
    release = threading.Event()
    seen: list[int] = []
    logged = threading.Event()

    async def operation():
        await asyncio.to_thread(release.wait, 5)
        if outcome == "error":
            raise ValueError("late")
        if outcome == "cancel":
            await asyncio.Future()

    class _Handler(logging.Handler):
        def emit(self, record):
            message = record.getMessage()
            if "[r1]" in message and text in message:
                seen.append(record.levelno)
                logged.set()

    handler = _Handler(level=logging.INFO)
    old_level = ws._LOG.level
    ws._LOG.setLevel(logging.INFO)
    ws._LOG.addHandler(handler)
    try:

        async def run():
            with pytest.raises(ws.ServerLoopWaitTimeout):
                await server.run_on_server_loop(
                    operation(), wait_timeout=0.05, label="r1"
                )
            release.set()
            if outcome == "cancel":

                def cancel_all():
                    for task in asyncio.all_tasks(loop):
                        task.cancel()

                await asyncio.sleep(0.05)
                loop.call_soon_threadsafe(cancel_all)
            # The done callback runs on this loop; keep it alive until then.
            await asyncio.to_thread(logged.wait, 5)

        asyncio.run(run())
    finally:
        ws._LOG.removeHandler(handler)
        ws._LOG.setLevel(old_level)
    assert seen == [level]


def test_poll_skips_version_checks_while_initial_checks_run(fake_server, monkeypatch):
    running = FakeServer()
    running.is_running = True
    running.check_connectivity = Mock()
    running.check_error_states = Mock()
    device_module._web_server_instance = running

    async def run():
        device = _new_device(monkeypatch, external=False)
        monkeypatch.setattr(type(device), "_is_owner", lambda self: False)
        device._is_docked = True
        device._get_dock_state = AsyncMock(return_value=True)
        device._check_integration_versions = AsyncMock()
        device._check_system_update = AsyncMock()
        device._check_dock_updates = AsyncMock()
        device._check_scheduled_backup = AsyncMock()
        device.push_update = Mock()
        device._poll_count = device_module.VERSION_CHECK_INTERVAL_POLLS - 1
        device._initial_checks_task = asyncio.create_task(asyncio.sleep(3600))
        await device.poll_device()
        device._check_integration_versions.assert_not_awaited()
        device._check_system_update.assert_awaited_once()
        await device._stop_background_tasks()
        device._poll_count = 2 * device_module.VERSION_CHECK_INTERVAL_POLLS - 1
        await device.poll_device()
        device._check_integration_versions.assert_awaited_once()

    asyncio.run(run())
