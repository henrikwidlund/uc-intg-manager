"""
Integration Manager Driver.

This is the main entry point for the integration manager. It initializes
the driver, sets up logging, and starts the integration API.

:copyright: (c) 2025.
:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import logging
import os

import ucapi
import device as _device_module
from const import WEB_SERVER_PORT, RemoteConfig, is_external_mode
from data_migration import migrate
from device import IntegrationManagerDevice, _all_remote_configs
from discover import ManagerDiscovery
from log_handler import setup_log_handler
from manager_sensor import IntegrationsWithErrorsSensor, UpdatesAvailableSensor
from manager_webview import IntegrationManagerWebView
from setup import RemoteSetupFlow
from ucapi_framework import BaseConfigManager, BaseIntegrationDriver, get_config_path
from web_server import is_remote_online

_LOG = logging.getLogger("driver")

# Loggers set to UC_LOG_LEVEL at startup: every module logger plus unfurled.
LOGGER_NAMES = (
    "backup_service",
    "bundle_service",
    "const",
    "data_migration",
    "device",
    "driver",
    "github_api",
    "integration_service",
    "manager_webview",
    "notification_manager",
    "notification_service",
    "notification_settings",
    "setup",
    "sync_api",
    "system_messages",
    "unfurled",
    "web_server",
)


def _remote_id_from_ws(websocket) -> str | None:
    """Identifier of the configured remote whose IP matches the WebSocket peer."""
    if not websocket or not getattr(websocket, "remote_address", None):
        return None
    host = websocket.remote_address[0]
    for cfg in _all_remote_configs:
        if cfg.address == host:
            return cfg.identifier
    return None


class IntegrationManagerDriver(BaseIntegrationDriver):
    """Dispatch ucapi events to the originating remote (by client IP).

    When the websocket cannot be mapped to a configured remote (e.g.,
    rootless Docker rewrites the source IP to the bridge gateway), run a
    parallel HTTP probe against every configured remote and reconcile
    each device's connect/disconnect state with the probe result. The
    actual sender is then implicit: whichever remote just changed
    reachability is what the event was about.
    """

    async def _probe_and_reconcile_one(self, device_id: str) -> None:
        """Probe a single remote and align its device connect state."""
        ws = _device_module._web_server_instance
        if ws is None or not ws.is_running:
            return
        await ws.run_on_server_loop(ws.check_connectivity(device_id))
        device = self._device_instances.get(device_id)
        if device is None:
            return
        online = is_remote_online(device_id)
        connected = device.is_connected
        if online and not connected:
            _LOG.debug("Reconcile: %s online but not connected - connecting", device_id)
            self._loop.create_task(device.connect())
        elif not online and connected:
            _LOG.debug("Reconcile: %s offline but connected - disconnecting", device_id)
            self._loop.create_task(device.disconnect())

    async def _reconcile_devices_from_probe(self) -> None:
        """Probe every configured remote in parallel and align each device's
        connect state as soon as its own probe completes."""
        ws = _device_module._web_server_instance
        if ws is None or not ws.is_running:
            return
        device_ids = list(self._device_instances.keys())
        if not device_ids:
            return
        results = await asyncio.gather(
            *(self._probe_and_reconcile_one(did) for did in device_ids),
            return_exceptions=True,
        )
        for did, result in zip(device_ids, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                _LOG.warning("[%s] Reconcile raised: %r", did, result)

    async def on_r2_connect_cmd(self, websocket=None) -> None:
        """Connect the originating remote, or reconcile by probe if unmappable."""
        # DeviceState is set once and never flipped back: in external mode
        # the host is reachable while the process is alive, and the state
        # broadcasts to every connected remote.
        await self.api.set_device_state(ucapi.DeviceStates.CONNECTED)
        rid = _remote_id_from_ws(websocket)
        device = self._device_instances.get(rid) if rid else None
        if device:
            _LOG.debug("Connect command from %s", rid)
            self._loop.create_task(device.connect())
        else:
            _LOG.debug(
                "Connect command without identifiable source - reconciling by probe"
            )
            self._loop.create_task(self._reconcile_devices_from_probe())
        self._loop.create_task(self._recheck_all_connectivity(delay=3))

    async def on_r2_disconnect_cmd(self, websocket=None) -> None:
        """Disconnect the originating remote, or reconcile by probe if unmappable."""
        rid = _remote_id_from_ws(websocket)
        device = self._device_instances.get(rid) if rid else None
        if device:
            _LOG.debug("Disconnect command from %s", rid)
            self._loop.create_task(device.disconnect())
            return
        _LOG.debug(
            "Disconnect command without identifiable source - reconciling by probe"
        )
        self._loop.create_task(self._reconcile_devices_from_probe())

    async def on_r2_enter_standby(self, websocket=None) -> None:
        """Disconnect the remote that entered standby, or reconcile by probe."""
        rid = _remote_id_from_ws(websocket)
        device = self._device_instances.get(rid) if rid else None
        if device:
            _LOG.debug("Enter standby from %s", rid)
            self._loop.create_task(device.disconnect())
            return
        _LOG.debug(
            "Enter standby without identifiable source - reconciling by probe"
        )
        self._loop.create_task(self._reconcile_devices_from_probe())

    async def on_r2_exit_standby(self, websocket=None) -> None:
        """Reconnect the originating remote, or reconcile by probe if unmappable."""
        rid = _remote_id_from_ws(websocket)
        device = self._device_instances.get(rid) if rid else None
        if device:
            _LOG.debug("Exit standby from %s", rid)
            self._loop.create_task(device.connect())
        else:
            _LOG.debug(
                "Exit standby without identifiable source - reconciling by probe"
            )
            self._loop.create_task(self._reconcile_devices_from_probe())
        self._loop.create_task(self._recheck_all_connectivity(delay=3))

    async def _recheck_all_connectivity(self, delay: float = 3) -> None:
        """Wait briefly for connections to settle, then update all remote online statuses."""
        await asyncio.sleep(delay)
        ws = _device_module._web_server_instance
        if ws and ws.is_running:
            _LOG.debug(
                "Rechecking connectivity for all remotes after connect/exit-standby"
            )
            try:
                await ws.run_on_server_loop(ws.check_all_remote_connectivity(force=True))
            except Exception as e:
                _LOG.warning("Connectivity recheck failed: %r", e)


async def _web_server_watchdog(interval: float = 30) -> None:
    """Restart the web server if it stops serving and refresh remote status.

    Restart triggers: instance cleared or `is_running` is False (at once),
    or /health does not answer OK or UPDATING in
    HEALTH_FAILURES_BEFORE_RESTART cycles in a row. The connectivity probe
    runs each cycle while the server is healthy, so status stays fresh while
    device polling is idle. It is skipped while a /health failure is counted
    or after a failed restart.
    """
    health = _device_module.HealthCounter("Watchdog:")
    # Let the server bind before the first probe.
    await asyncio.sleep(0.2)
    while True:
        try:
            if not _all_remote_configs:
                await asyncio.sleep(interval)
                continue
            ws = _device_module._web_server_instance
            if await health.needs_restart(ws):
                _LOG.warning(
                    "Watchdog: web server unhealthy (instance=%s, running=%s, port=%d) - restarting",
                    "present" if ws is not None else "missing",
                    getattr(ws, "is_running", False),
                    ws.port if ws is not None else WEB_SERVER_PORT,
                )
                async with _device_module._web_server_lock:
                    ws = await _device_module.restart_web_server_locked(ws)
            elif health.failures:
                # Running, but the last /health check failed: skip the probe.
                ws = None
            if ws is None:
                await asyncio.sleep(interval)
                continue

            try:
                async with asyncio.timeout(_device_module.SERVER_LOOP_TIMEOUT):
                    await ws.run_on_server_loop(ws.check_all_remote_connectivity())
            except Exception as e:
                _LOG.warning("Watchdog connectivity probe failed: %r", e)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            _LOG.error("Watchdog loop error: %s", e, exc_info=True)
        await asyncio.sleep(interval)


async def main():
    """Start the Integration Manager driver."""
    logging.basicConfig(
        format="%(asctime)s.%(msecs)03d %(levelname)s:%(name)s:%(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Set up the ring buffer log handler to capture logs for the web UI
    setup_log_handler()

    # Configure logging level from environment variable
    level = os.getenv("UC_LOG_LEVEL", "DEBUG").upper()
    for name in LOGGER_NAMES:
        logging.getLogger(name).setLevel(level)

    # Force migration to v2.0 format if needed
    # This ensures all subsequent code can assume v2.0 structure
    migrate()

    # Initialize the integration driver
    driver = IntegrationManagerDriver(
        device_class=IntegrationManagerDevice,
        entity_classes=[
            IntegrationManagerWebView,
            UpdatesAvailableSensor,
            IntegrationsWithErrorsSensor,
        ],
        driver_id="intg_manager_driver",
    )

    # Configure the device config manager
    driver.config_manager = BaseConfigManager(
        get_config_path(driver.api.config_dir_path),
        driver.on_device_added,
        driver.on_device_removed,
        config_class=RemoteConfig,
    )

    # Register all configured devices from config file
    await driver.register_all_configured_devices()

    # External mode: web server is independent of remote lifecycle.
    # On-remote installs start it lazily from dock/charge state.
    if is_external_mode():
        if _all_remote_configs:
            async with _device_module._web_server_lock:
                existing = _device_module._web_server_instance
                if existing is not None and existing.is_running:
                    # A device's _on_docked() (or a prior boot path) already
                    # published a running instance. Constructing another
                    # WebServer here would clear shared module globals out
                    # from under the live server thread.
                    _LOG.info(
                        "External mode detected at boot - web server already running, reusing"
                    )
                else:
                    _LOG.info(
                        "External mode detected at boot - starting web server with %d configured remote(s)",
                        len(_all_remote_configs),
                    )
                    if await _device_module.replace_web_server_locked(existing) is None:
                        _LOG.error(
                            "External mode boot: web server failed to start - watchdog will retry"
                        )
        else:
            # No remotes yet; watchdog brings the server up after setup.
            _LOG.info(
                "External mode detected at boot - no remotes configured yet",
            )

        asyncio.create_task(_web_server_watchdog(interval=30))

    # Set up the setup handler
    discovery = ManagerDiscovery("_uc-remote._tcp.local.", timeout=3)
    setup_handler = RemoteSetupFlow.create_handler(driver, discovery=discovery)

    # Initialize the API with the driver configuration
    await driver.api.init("driver.json", setup_handler)

    # Keep the driver running
    await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
