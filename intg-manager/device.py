"""
Device Communication Module.

This module handles communication with the Unfolded Circle Remote.
It manages connections, polls power status, and controls the web server.

:license: Mozilla Public License Version 2.0, see LICENSE for more details.
"""

import asyncio
import json
import logging
import os
from asyncio import AbstractEventLoop
from datetime import datetime
from typing import Any

import aiohttp
from const import (
    LEGACY_WEB_SERVER_PORT,
    MANAGER_DATA_FILE,
    POWER_POLL_INTERVAL,
    VERSION_CHECK_INTERVAL_POLLS,
    WEB_SERVER_PORT,
    RemoteConfig,
    Settings,
    is_external_mode,
)
from integration_status import invalidate_integration_status
from notification_manager import get_notification_manager as _get_nm
from ucapi_framework import BaseConfigManager, BaseIntegrationDriver, PollingDevice
from unfurled.api import CoreAPI
from unfurled.helpers.exceptions import UnfurledError as RemoteAPIError
from web_server import (
    ServerLoopWaitTimeout,
    WebServer,
    set_remote_online,
    set_system_update_info,
)

_LOG = logging.getLogger(__name__)

# Module-level web server coordination
_all_remote_configs: list[RemoteConfig] = []
# The only reference to the running web server.
_web_server_instance: WebServer | None = None
# True while a device wants the server to run. Health checks only restart
# the server while it is set; stop_web_server_locked() clears it. The
# external-mode watchdog does not read it.
_web_server_wanted: bool = False
# Serializes every path that starts, stops or publishes the web server.
_web_server_lock = asyncio.Lock()

# Limit for connectivity and error-state calls on the web server loop, so a
# hung loop cannot block polling or the watchdog.
SERVER_LOOP_TIMEOUT = 60.0
# Wait limits for long jobs on the web server loop. After the limit the
# caller stops waiting; the job is not cancelled.
SERVER_LOOP_CHECK_TIMEOUT = 5 * 60.0
SERVER_LOOP_BACKUP_TIMEOUT = 14 * 60.0
# Failed /health requests in a row before a running server is restarted.
HEALTH_FAILURES_BEFORE_RESTART = 2

# Allow Wi-Fi to recover after wake without abandoning the connection.
_CONNECTION_RETRY_DELAY = 2
_CONNECTION_RETRY_MAX_DELAY = 30


def register_remote_config(config: RemoteConfig) -> None:
    """Register a remote config for multi-remote support."""
    if config not in _all_remote_configs:
        _all_remote_configs.append(config)


async def _async_port_in_use(port: int, timeout: float = 0.5) -> bool:
    """Return True if a TCP connect to 127.0.0.1:port succeeds within timeout.

    Non-blocking: uses asyncio.open_connection so the event loop stays
    responsive while waiting for the connect attempt.
    """
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port), timeout=timeout
        )
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


# Bodies that /health returns when the Integration Manager is serving.
_HEALTH_OK_BODIES = frozenset({"OK", "UPDATING"})


async def web_server_reachable(port: int, timeout: float = 2.0) -> bool:
    """Return True if the Integration Manager answers on /health.

    Checks both HTTP 200 and the body, so another process that listens on
    the same port does not count as a healthy server.
    """
    try:
        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=timeout)
        ) as session:
            async with session.get(f"http://127.0.0.1:{port}/health") as resp:
                if resp.status != 200:
                    return False
                body = (await resp.text(errors="replace")).strip()
                return body in _HEALTH_OK_BODIES
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
        return False


async def _wait_for_web_server_ready(
    ws: WebServer, max_wait: float = 15.0, poll: float = 0.2
) -> bool:
    """Return True once ws is running and answers on /health.

    WebServer.start() sets is_running before Hypercorn binds the port, so
    only a successful /health request counts. Gives up after max_wait
    seconds, including the time spent in each request.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max_wait
    while loop.time() < deadline:
        await asyncio.sleep(poll)
        if not ws.is_running:
            return False
        remaining = max(0.1, deadline - loop.time())
        if await web_server_reachable(ws.port, timeout=remaining):
            return True
    return False


async def _wait_for_port_free(port: int, attempts: int = 15) -> bool:
    """Return True once nothing accepts TCP connections on port."""
    for _ in range(attempts):
        if not await _async_port_in_use(port):
            return True
        await asyncio.sleep(0.2)
    return False


async def replace_web_server_locked(old: WebServer | None) -> WebServer | None:
    """Stop old, then start and publish a new web server.

    The caller must hold _web_server_lock. Returns the new server, or None
    when it could not start. On failure, _web_server_instance is None.
    """
    global _web_server_instance
    assert _web_server_lock.locked(), "caller must hold _web_server_lock"
    assert old is _web_server_instance, "old must be the published server"

    _web_server_instance = None
    if old is not None:
        try:
            # stop() joins the Hypercorn thread (up to 5s); run off-loop.
            await asyncio.to_thread(old.stop)
        except Exception as e:
            _LOG.warning("Stop of old web server raised: %s", e)

    # An old Hypercorn thread can still hold the port after stop() timed
    # out. A new WebServer would clear the module globals that thread uses.
    # On the Remote, the server also binds the legacy port.
    ports = (
        (WEB_SERVER_PORT,)
        if is_external_mode()
        else (WEB_SERVER_PORT, LEGACY_WEB_SERVER_PORT)
    )
    for port in ports:
        if not await _wait_for_port_free(port):
            _LOG.error(
                "Port %d is still in use - not starting a new web server", port
            )
            return None

    new = WebServer(remote_configs=_all_remote_configs)
    new.start()
    try:
        ready = await _wait_for_web_server_ready(new)
    except BaseException:
        # Do not leave a started but unpublished server behind.
        try:
            await asyncio.to_thread(new.stop)
        except Exception as e:
            _LOG.warning("Stop of unpublished web server raised: %s", e)
        raise
    if not ready:
        _LOG.error(
            "Web server failed to start (running=%s, check logs for port conflicts)",
            new.is_running,
        )
        try:
            await asyncio.to_thread(new.stop)
        except Exception as e:
            _LOG.warning("Stop of failed web server raised: %s", e)
        return None

    _web_server_instance = new
    _LOG.info("Web server started")
    return new


async def restart_web_server_locked(seen: WebServer | None) -> WebServer | None:
    """Replace the published web server after a failed health check of seen.

    The caller must hold _web_server_lock. If another path published a
    different running server after seen was read, return that server and do
    not restart. Otherwise return the new server, or None on failure.
    """
    assert _web_server_lock.locked(), "caller must hold _web_server_lock"
    current = _web_server_instance
    if current is not seen and current is not None and current.is_running:
        _LOG.info("Another path started a new web server - no restart")
        return current
    restarted = await replace_web_server_locked(current)
    if restarted is not None:
        _LOG.info("Web server restarted")
    return restarted


class HealthCounter:
    """Count failed /health checks in a row for one web server instance."""

    __slots__ = ("_label", "_server", "failures")

    def __init__(self, label: str) -> None:
        self._label = label
        self._server: WebServer | None = None
        self.failures = 0

    def reset(self) -> None:
        """Forget the counted failures, for example when no check runs."""
        self._server = None
        self.failures = 0

    async def needs_restart(self, ws: WebServer | None) -> bool:
        """Probe ws and return True when it must be restarted.

        A missing or stopped server needs a restart at once. A running server
        needs one after HEALTH_FAILURES_BEFORE_RESTART failed /health checks
        in a row. failures starts again at 0 when ws is a different instance
        than in the last call. It is 0 after True and after a good check.
        """
        if ws is not self._server:
            self._server = ws
            self.failures = 0
        if ws is None or not ws.is_running:
            self.failures = 0
            return True
        if await web_server_reachable(ws.port):
            self.failures = 0
            return False
        self.failures += 1
        if self.failures < HEALTH_FAILURES_BEFORE_RESTART:
            _LOG.warning(
                "%s Web server did not answer on /health (%d/%d)",
                self._label,
                self.failures,
                HEALTH_FAILURES_BEFORE_RESTART,
            )
            return False
        self.failures = 0
        return True


async def stop_web_server_locked() -> None:
    """Stop the published web server and mark it as not wanted.

    The caller must hold _web_server_lock.
    """
    global _web_server_instance, _web_server_wanted
    assert _web_server_lock.locked(), "caller must hold _web_server_lock"
    _web_server_wanted = False
    ws = _web_server_instance
    _web_server_instance = None
    if ws is not None:
        try:
            # stop() joins the Hypercorn thread (up to 5s); run off-loop.
            await asyncio.to_thread(ws.stop)
        except Exception as e:
            _LOG.warning("Stop of web server raised: %s", e)
            return
        _LOG.info("Web server stopped")


class IntegrationManagerDevice(PollingDevice):
    """
    Device class representing the connection to the Unfolded Circle Remote.

    This class handles:
    - Polling the remote for power/dock status
    - Starting/stopping the web server based on dock status
    - Managing the remote API connection
    """

    def __init__(
        self,
        device_config: RemoteConfig,
        loop: AbstractEventLoop | None,
        config_manager: BaseConfigManager | None = None,
        driver: BaseIntegrationDriver | None = None,
    ) -> None:
        """
        Initialize the device.

        :param device_config: Configuration for this device
        :param loop: Event loop for async operations
        :param config_manager: Configuration manager instance
        """
        super().__init__(
            device_config=device_config,
            loop=loop,
            config_manager=config_manager,
            poll_interval=POWER_POLL_INTERVAL,
            driver=driver,
        )

        self._device_config: RemoteConfig = device_config

        # Keep one unfurled client per configured Remote for polling.
        self._client = CoreAPI(
            f"http://{device_config.address}:80/api/",
            pin=device_config.pin if device_config.pin else None,
            api_key=device_config.api_key if device_config.api_key else None,
        )

        # Failed /health checks in a row (owner, on-remote mode)
        self._health = HealthCounter(f"[{self.log_id}]")
        # Runs the health check apart from polling (on-remote mode).
        self._health_task: asyncio.Task[None] | None = None
        # Runs the initial integration checks after a server start.
        self._initial_checks_task: asyncio.Task[None] | None = None

        # Track dock state
        self._is_docked: bool = False
        self._connected: bool = False
        self._connection_task: asyncio.Task[bool] | None = None
        # Serializes connect-task creation with disconnect.
        self._lifecycle_lock = asyncio.Lock()

        # Track if we're running in external/Docker mode
        self._is_external: bool = is_external_mode()

        # Poll counter for periodic version checking
        self._poll_count: int = 0

        # Last backup date for scheduling
        self._last_backup_date: str | None = None

        # Register this remote config for multi-remote support
        register_remote_config(device_config)

        # Ensure this remote exists in manager.json
        self._ensure_remote_in_manager_json()

    # =========================================================================
    # Properties
    # =========================================================================

    @property
    def identifier(self) -> str:
        """Return the device identifier."""
        return self._device_config.identifier

    @property
    def name(self) -> str:
        """Return the device name."""
        return self._device_config.name

    @property
    def address(self) -> str | None:
        """Return the device address."""
        return self._device_config.address

    def _is_owner(self) -> bool:
        """
        Check if this remote is the web server owner.

        The owner is simply the first remote in the configuration file.
        This avoids race conditions and complex election logic.
        """
        return (
            len(_all_remote_configs) > 0
            and _all_remote_configs[0].identifier == self.identifier
        )

    @property
    def log_id(self) -> str:
        """Return the device log identifier."""
        return self.name if self.name else self.identifier

    @property
    def is_docked(self) -> bool:
        """Return whether the remote is currently docked."""
        return self._is_docked

    # =========================================================================
    # Remote Registration
    # =========================================================================

    def _ensure_remote_in_manager_json(self) -> None:
        """
        Ensure this remote has an entry in manager.json.

        This is called during device initialization to automatically add
        new remotes to the manager.json file so they appear in the web UI.
        """
        try:
            # Load existing manager.json
            if not os.path.exists(MANAGER_DATA_FILE):
                # No manager.json yet - will be created on first save
                _LOG.debug(
                    "[%s] No manager.json yet, will be created on first save",
                    self.log_id,
                )
                return

            with open(MANAGER_DATA_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)

            # Check if this remote already exists
            remotes = data.get("remotes", {})
            if self.identifier in remotes:
                _LOG.debug("[%s] Remote already exists in manager.json", self.log_id)
                # Still trigger reload in case this is a newly added remote from config.json
                self._trigger_web_server_reload()
                return

            # Add this remote to manager.json
            _LOG.info("[%s] Adding new remote to manager.json", self.log_id)

            # Ensure v2.0 structure
            if "version" not in data:
                data["version"] = "2.0"
            if "remotes" not in data:
                data["remotes"] = {}
            if "shared" not in data:
                data["shared"] = {}

            # Add remote entry with empty sections
            data["remotes"][self.identifier] = {
                "settings": {},
                "integrations": {},
                "notification_state": {},
            }

            # Save back to file
            with open(MANAGER_DATA_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)

            _LOG.info("[%s] Successfully added remote to manager.json", self.log_id)

            # Trigger web server reload if it's already running
            self._trigger_web_server_reload()

        except (json.JSONDecodeError, OSError) as e:
            _LOG.error(
                "[%s] Failed to ensure remote in manager.json: %s", self.log_id, e
            )

    def _trigger_web_server_reload(self) -> None:
        """
        Trigger web server reload with updated remote configs.

        This is called after adding a new remote to ensure the web UI
        immediately shows the new remote in the dropdown.
        """
        global _web_server_instance

        # Use global web server reference if available
        if _web_server_instance and _web_server_instance.is_running:
            _LOG.info("[%s] Reloading web server with new remote configs", self.log_id)
            _web_server_instance.reload_remotes()
            return

        # Otherwise, remote will appear after web server starts or page refresh
        _LOG.debug(
            "[%s] New remote added - will be available when web server starts",
            self.log_id,
        )

    # =========================================================================
    # Connection Management
    # =========================================================================

    async def connect(self) -> bool:
        """Connect and start polling, retrying until connected or disconnected.

        Wake/connect events can overlap while Wi-Fi is still recovering. Share
        one task so only one connection attempt and polling loop can run.
        """
        async with self._lifecycle_lock:
            if self._connection_task is None or self._connection_task.done():
                self._connection_task = asyncio.create_task(
                    self._connect_with_retry()
                )
            task = self._connection_task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # disconnect() cancelled the shared task, not this caller.
            current = asyncio.current_task()
            if task.cancelled() and current is not None and not current.cancelling():
                return False
            raise

    async def _connect_with_retry(self) -> bool:
        """Retry the full connection lifecycle with capped exponential backoff."""
        delay = _CONNECTION_RETRY_DELAY
        while True:
            # The base class emits connection/error events and starts polling
            # only after establish_connection() succeeds.
            if await super().connect():
                self._start_health_task()
                return True
            _LOG.info(
                "[%s] Connection failed; retrying in %s seconds", self.log_id, delay
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, _CONNECTION_RETRY_MAX_DELAY)

    @property
    def _initial_checks_running(self) -> bool:
        """Return whether the initial integration checks task runs."""
        task = self._initial_checks_task
        return task is not None and not task.done()

    def _start_health_task(self) -> None:
        """Start the health check task if it does not run (on-remote mode)."""
        if self._is_external:
            return
        if self._health_task is None or self._health_task.done():
            self._health_task = asyncio.create_task(self._health_loop())

    async def _stop_background_tasks(self) -> None:
        """Cancel the health check and initial check tasks and wait for them.

        Also resets the health failure count.
        """
        tasks = [
            task
            for task in (self._health_task, self._initial_checks_task)
            if task is not None and not task.done()
        ]
        self._health_task = None
        self._initial_checks_task = None
        # No health check runs until the next connect, so a counted failure
        # must not make the polls after reconnect skip work.
        self._health.reset()
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise

    async def _health_loop(self) -> None:
        """Run the web server health check every POWER_POLL_INTERVAL seconds.

        Runs in its own task, so server-loop work that hangs a poll does not
        stop the health check.
        """
        while True:
            await asyncio.sleep(POWER_POLL_INTERVAL)
            try:
                await self._check_web_server_health()
            except Exception as e:
                _LOG.error(
                    "[%s] Health check error: %s", self.log_id, e, exc_info=True
                )

    async def _test_remote_connection(self) -> bool:
        """Return whether the Remote responds to its public version endpoint."""
        try:
            await self._client.get_version()
            return True
        except RemoteAPIError:
            return False

    async def _get_dock_state(self) -> bool:
        """Return whether the Remote is docked or wirelessly charging."""
        charger = await self._client.get_charger()
        return bool(
            charger.get("power_supply", False)
            or charger.get("wireless_charging", False)
        )

    async def establish_connection(self) -> None:
        """Establish connection to the remote (required by PollingDevice)."""
        _LOG.debug("[%s] Connecting to remote at %s", self.log_id, self.address)

        try:
            # Test connection
            if await self._test_remote_connection():
                self._connected = True
                set_remote_online(self.identifier, True)
                _LOG.info("[%s] Connected to remote", self.log_id)

                config_home = os.getenv("UC_CONFIG_HOME", "")

                if self._is_external:
                    # Running externally (Docker, PC, Mac, etc.) - always start web server
                    _LOG.info(
                        "[%s] Running in external mode (UC_CONFIG_HOME: %s) - starting web server",
                        self.log_id,
                        config_home if config_home else "not set",
                    )
                    self._is_docked = True  # Treat as always "docked" in external mode
                    await self._on_docked()
                else:
                    # Running on Remote as integration - check dock state and start web server if appropriate
                    _LOG.info(
                        "[%s] Running on remote as integration (UC_CONFIG_HOME: %s)",
                        self.log_id,
                        config_home,
                    )
                    try:
                        self._is_docked = await self._get_dock_state()
                        if self._is_docked:
                            _LOG.info(
                                "[%s] Remote is charging at startup (dock or wireless)",
                                self.log_id,
                            )
                            await self._on_docked()
                        else:
                            _LOG.info(
                                "[%s] Remote is on battery at startup", self.log_id
                            )
                            # Check if web server should run even on battery
                            if not Settings.load(self.identifier).shutdown_on_battery:
                                _LOG.info(
                                    "[%s] Starting web server on battery (shutdown_on_battery=False)",
                                    self.log_id,
                                )
                                await self._on_docked()
                    except RemoteAPIError as e:
                        _LOG.warning(
                            "[%s] Failed to check initial charging status: %s",
                            self.log_id,
                            e,
                        )
                    except Exception as e:
                        # Catches unexpected errors in the startup dock check
                        _LOG.error(
                            "[%s] Error during startup initialization: %s",
                            self.log_id,
                            e,
                        )
            else:
                raise RemoteAPIError("Connection test failed")

        except RemoteAPIError as e:
            _LOG.error("[%s] Failed to connect: %s", self.log_id, e)
            self._connected = False
            set_remote_online(self.identifier, False)
            raise
        except asyncio.TimeoutError as e:
            _LOG.error("[%s] Timeout while trying to connect: %s", self.log_id, e)
            self._connected = False
            set_remote_online(self.identifier, False)
            raise RemoteAPIError("Connection test timed out") from e
        except Exception as e:
            _LOG.error("[%s] Unexpected error during connection: %s", self.log_id, e)
            self._connected = False
            set_remote_online(self.identifier, False)
            raise RemoteAPIError(f"Connection test failed: {e}") from e

    async def disconnect(self) -> None:
        """Disconnect from the remote."""
        _LOG.debug("[%s] Disconnecting from remote", self.log_id)

        async with self._lifecycle_lock:
            # Stop both delayed retries and in-flight connection tests before
            # closing the client, so standby cannot restart the server or polling.
            if self._connection_task and not self._connection_task.done():
                self._connection_task.cancel()
                try:
                    await self._connection_task
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
            self._connection_task = None

            set_remote_online(self.identifier, False)

            # Stop polling, then the background tasks, so none of them can
            # start the web server again after it was stopped below. Polling
            # stops first because a poll can start the initial check task.
            await super().disconnect()
            await self._stop_background_tasks()

            # Only stop web server if:
            # 1. We're running on the remote (not Docker), AND
            # 2. We're the owner
            # In Docker mode, web server should keep running even if this remote disconnects
            if not self._is_external and self._is_owner():
                async with _web_server_lock:
                    await stop_web_server_locked()

            # Close API client
            await self._client.close()
            self._connected = False

    async def verify_connection(self) -> None:
        """
        Verify connection to the remote and emit current state.

        This method is called by the framework to check device connectivity.
        """
        _LOG.debug("[%s] Verifying connection to remote", self.log_id)

        try:
            if await self._test_remote_connection():
                self._connected = True
                set_remote_online(self.identifier, True)
                _LOG.debug("[%s] Connection verified", self.log_id)
            else:
                self._connected = False
                set_remote_online(self.identifier, False)
                _LOG.warning("[%s] Connection verification failed", self.log_id)
        except RemoteAPIError as err:
            _LOG.error("[%s] Connection verification failed: %s", self.log_id, err)
            self._connected = False
            set_remote_online(self.identifier, False)
            raise
        except asyncio.TimeoutError as err:
            _LOG.error("[%s] Connection verification timed out: %s", self.log_id, err)
            self._connected = False
            set_remote_online(self.identifier, False)
            raise
        except Exception as err:
            _LOG.error(
                "[%s] Unexpected error during connection verification: %s",
                self.log_id,
                err,
            )
            self._connected = False
            set_remote_online(self.identifier, False)
            raise

    # =========================================================================
    # Polling Implementation
    # =========================================================================

    async def poll_device(self) -> None:
        """
        Poll the remote for charging status (required by PollingDevice).

        This method is called periodically by the PollingDevice base class.
        It checks if the remote is charging (docked or wireless) and starts/stops
        the web server accordingly. Also triggers periodic version checks for
        installed integrations.

        When running in external/Docker mode, skip charging status checks since
        the web server should always be running.
        """
        self._poll_count += 1

        # Build poll activity summary for consolidated logging
        poll_tasks = []
        periodic_check = self._poll_count % VERSION_CHECK_INTERVAL_POLLS == 0

        if periodic_check:
            if not self._initial_checks_running:
                poll_tasks.append("versions/orphans/registry")
            poll_tasks.append("system-update")
        if self._is_owner() and periodic_check:
            poll_tasks.append("repo-batch")
        poll_tasks.append("backup-check")
        poll_tasks.append("error-states")

        tasks_str = ", ".join(poll_tasks) if poll_tasks else "dock-status-only"
        _LOG.debug(
            "[%s] Poll #%d: %s | docked=%s owner=%s",
            self.identifier,
            self._poll_count,
            tasks_str,
            self._is_docked,
            self._is_owner(),
        )

        try:
            # Skip dock polling in external/Docker mode - web server always runs
            if not self._is_external:
                was_docked = self._is_docked
                self._is_docked = await self._get_dock_state()

                # Handle dock state changes
                if self._is_docked and not was_docked:
                    # Remote just docked - start web server
                    await self._on_docked()
                elif not self._is_docked and was_docked:
                    # Remote just undocked - stop web server
                    await self._on_undocked()

            # Use global web server instance for polling tasks
            # This allows all remotes to perform their checks even if they're not the owner
            web_server = _web_server_instance

            # Periodic version check (every VERSION_CHECK_INTERVAL_POLLS polls)
            # Only check when docked and web server is running
            if (
                self._is_docked
                and web_server
                and web_server.is_running
                and self._poll_count % VERSION_CHECK_INTERVAL_POLLS == 0
            ):
                # Per-remote task: Check integration versions for this remote.
                # Skipped while the initial checks run the same jobs.
                if not self._initial_checks_running:
                    await self._check_integration_versions()

                # Per-remote task: Check for system firmware updates
                await self._check_system_update()

                # Per-remote task: Check firmware updates for associated docks
                await self._check_dock_updates()

                # Shared task: Fetch repository batch (owner only)
                if self._is_owner():
                    web_server.fetch_repository_batch()

            # Periodic backup check - only when docked and web server is running
            if self._is_docked and web_server and web_server.is_running:
                # Per-remote task: Scheduled backup for this remote
                await self._check_scheduled_backup()

            # Connectivity heartbeat + integration error states. Read the
            # server again: the health task can replace it during the checks
            # above. Skipped while this device's health check (on-remote)
            # counts a /health failure, so a hung server loop does not block
            # the poll.
            web_server = _web_server_instance
            if web_server and web_server.is_running and not self._health.failures:
                async with asyncio.timeout(SERVER_LOOP_TIMEOUT):
                    if self._is_owner():
                        # Owner handles ALL remotes — some (added via setup) have no polling device
                        await web_server.run_on_server_loop(
                            web_server.check_all_remote_connectivity()
                        )
                        await web_server.run_on_server_loop(
                            web_server.check_all_error_states()
                        )
                    else:
                        await web_server.run_on_server_loop(
                            web_server.check_connectivity(self.identifier)
                        )
                        await web_server.run_on_server_loop(
                            web_server.check_error_states(self.identifier)
                        )
            else:
                invalidate_integration_status(self.identifier)

        except RemoteAPIError as e:
            invalidate_integration_status(self.identifier)
            _LOG.warning("[%s] Failed to poll power status: %s", self.log_id, e)
        except (TimeoutError, RuntimeError) as e:
            # Timeouts and RuntimeError, for example when the server loop stops
            # during an operation.
            invalidate_integration_status(self.identifier)
            _LOG.warning("[%s] Poll failed: %r", self.log_id, e)
        finally:
            self.push_update()

    async def _on_docked(self) -> None:
        """Start or reuse the web server.

        Called when the remote starts charging, at connect in external mode,
        and at connect on battery when shutdown_on_battery is off. In
        on-remote mode only the owner starts it; in external mode any
        device does. Starts the initial integration checks in their own task
        when needed.
        """
        _LOG.info("[%s] Remote charging started", self.log_id)

        try:
            async with _web_server_lock:
                run_checks = await self._start_web_server()
        except Exception as e:
            _LOG.error(
                "[%s] Failed to start web server: %s", self.log_id, e, exc_info=True
            )
            return

        # Runs in its own task without the lock: the checks can take a long
        # time and must not block connect or polling.
        if run_checks and not self._initial_checks_running:
            self._initial_checks_task = asyncio.create_task(
                self._run_initial_integration_checks()
            )

    async def _start_web_server(self) -> bool:
        """Start or reuse the web server. Caller holds _web_server_lock.

        Returns True when the initial integration checks should run.
        """
        global _web_server_wanted
        assert _web_server_lock.locked(), "caller must hold _web_server_lock"

        # In remote mode, only the owner (first in config) starts the web server
        if not self._is_external and not self._is_owner():
            _LOG.info(
                "[%s] Skipping web server start - not owner (owner is %s)",
                self.log_id,
                _all_remote_configs[0].identifier
                if _all_remote_configs
                else "unknown",
            )
            return False

        _web_server_wanted = True
        current = _web_server_instance
        if current is not None and current.is_running:
            if self._is_external:
                _LOG.info(
                    "[%s] Web server already running in external mode - reusing",
                    self.log_id,
                )
                return True
            # Server already runs (for example after setup added a remote):
            # reload remote configs.
            _LOG.info(
                "[%s] Reloading web server with updated remote configs", self.log_id
            )
            current.reload_remotes(_all_remote_configs)
            return False

        if self._is_external:
            _LOG.info("[%s] Starting web server in Docker mode", self.log_id)
        else:
            _LOG.info(
                "[%s] Starting web server as owner (first remote in config)",
                self.log_id,
            )
        return await replace_web_server_locked(current) is not None

    async def _run_initial_integration_checks(self) -> None:
        """Trigger per-remote startup checks once the web server is available."""
        # Keep one reference: another path can replace the server meanwhile.
        ws = _web_server_instance
        if not ws:
            return

        _LOG.info("[%s] Triggering initial integration checks...", self.log_id)
        try:
            # Per-remote: Check for version updates
            await ws.run_on_server_loop(
                ws.refresh_integration_versions(self.identifier),
                wait_timeout=SERVER_LOOP_CHECK_TIMEOUT,
                label=self.log_id,
            )
            # Per-remote: Check for new integrations in registry
            await ws.run_on_server_loop(
                ws.check_new_integrations(self.identifier),
                wait_timeout=SERVER_LOOP_CHECK_TIMEOUT,
                label=self.log_id,
            )
            # Per-remote: Check for orphaned entities in activities
            await ws.run_on_server_loop(
                ws.check_orphaned_entities(self.identifier),
                wait_timeout=SERVER_LOOP_CHECK_TIMEOUT,
                label=self.log_id,
            )
            # Shared (owner only): Check for new system messages from GitHub
            if self._is_owner():
                ws.check_system_messages()
            _LOG.info("[%s] Initial integration checks complete", self.log_id)
        except Exception as e:
            _LOG.warning(
                "[%s] Initial integration checks failed: %s", self.log_id, e
            )

    async def _on_undocked(self) -> None:
        """Handle remote being undocked/unplugged - conditionally stop web server."""
        # In Docker mode, this should never be called, but add safety check
        if self._is_external:
            _LOG.debug(
                "[%s] Ignoring undock event in Docker mode - web server always runs",
                self.log_id,
            )
            return

        # Load settings for THIS remote
        settings = Settings.load(self.identifier)

        if not settings.shutdown_on_battery:
            _LOG.info(
                "[%s] Remote on battery - web server remains running (shutdown_on_battery=False)",
                self.log_id,
            )
            return

        _LOG.info("[%s] Remote on battery", self.log_id)

        # Only stop web server if we're the owner
        if self._is_owner():
            async with _web_server_lock:
                await stop_web_server_locked()

    async def _check_integration_versions(self) -> None:
        """
        Check for updates to installed integrations.

        This is called periodically during polling to refresh version info.
        The web server caches this data for display in the UI.
        """
        web_server = _web_server_instance
        if not web_server:
            return

        _LOG.info("[%s] Checking for integration updates...", self.log_id)
        try:
            # Per-remote: Trigger the web server to refresh version data
            # This updates the cached update availability info and sends update notifications
            await web_server.run_on_server_loop(
                web_server.refresh_integration_versions(self.identifier),
                wait_timeout=SERVER_LOOP_CHECK_TIMEOUT,
                label=self.log_id,
            )

            # Per-remote: Check for new integrations in registry
            await web_server.run_on_server_loop(
                web_server.check_new_integrations(self.identifier),
                wait_timeout=SERVER_LOOP_CHECK_TIMEOUT,
                label=self.log_id,
            )

            # Per-remote: Check for orphaned entities in activities
            await web_server.run_on_server_loop(
                web_server.check_orphaned_entities(self.identifier),
                wait_timeout=SERVER_LOOP_CHECK_TIMEOUT,
                label=self.log_id,
            )

            # Shared (owner only): Check for new system messages from GitHub
            if self._is_owner():
                web_server.check_system_messages()

            _LOG.debug("[%s] Integration checks complete", self.log_id)
        except Exception as e:
            _LOG.warning("[%s] Failed to check integrations: %s", self.log_id, e)

    async def _check_system_update(self) -> None:
        """
        Check for system firmware updates and notify if a new version is available.

        Stores the update info in web_server for the diagnostics page.
        Only sends one notification per available firmware version.
        """
        web_server = _web_server_instance
        try:
            update_info = await self._client.get_system_update()
            if not update_info:
                return

            # Cache for diagnostics page
            if web_server:
                set_system_update_info(self.identifier, update_info)

            installed = update_info.get("installed_version", "")
            available = update_info.get("available", [])

            if not available:
                _LOG.debug(
                    "[%s] System firmware is up to date (%s)", self.log_id, installed
                )
                return

            latest = available[0]
            latest_version = latest.get("version", "")
            latest_title = latest.get("title", f"Firmware {latest_version}")

            _LOG.info(
                "[%s] Firmware update available: %s -> %s",
                self.log_id,
                installed,
                latest_version,
            )

            nm = _get_nm(self.identifier)
            await nm.notify_firmware_update(
                installed_version=installed,
                available_version=latest_version,
                title=latest_title,
            )

        except RemoteAPIError as e:
            _LOG.debug("[%s] Failed to check system update: %s", self.log_id, e)
        except Exception as e:
            _LOG.warning("[%s] Error checking system update: %s", self.log_id, e)

    async def _check_dock_updates(self) -> None:
        """Check associated docks for firmware updates and send notifications."""
        try:
            docks = await self._client.get_docks()
        except RemoteAPIError as e:
            _LOG.debug("[%s] Failed to get associated docks: %s", self.log_id, e)
            return

        for dock in docks:
            dock_id = dock.get("dock_id") if isinstance(dock, dict) else None
            if not dock_id:
                _LOG.debug("[%s] Skipping dock without an ID: %s", self.log_id, dock)
                continue

            try:
                update_info = await self._client.get_dock_update(dock_id)
            except RemoteAPIError as e:
                _LOG.debug(
                    "[%s] Failed to check update for dock %s: %s",
                    self.log_id,
                    dock_id,
                    e,
                )
                continue

            if not update_info.get("update_available"):
                continue

            firmware_update = update_info.get("firmware_update") or {}
            available_version = firmware_update.get("version", "")
            installed_version = update_info.get("version", "")
            if not available_version:
                _LOG.warning(
                    "[%s] Dock %s reports an update without a version",
                    self.log_id,
                    dock_id,
                )
                continue

            model = firmware_update.get("model", "Dock")
            _LOG.info(
                "[%s] %s %s firmware update available: %s -> %s",
                self.log_id,
                model,
                dock_id,
                installed_version,
                available_version,
            )
            await _get_nm(self.identifier).notify_dock_firmware_update(
                dock_id=dock_id,
                installed_version=installed_version,
                available_version=available_version,
                title=model,
            )

    def _is_backup_time(self, backup_time_str: str) -> bool:
        """
        Check if the current time matches the scheduled backup time.

        :param backup_time_str: Time string in "HH:MM" format
        :return: True if it's time to backup
        """

        try:
            now = datetime.now()
            current_date = now.strftime("%Y-%m-%d")

            # Check if we already backed up today
            if self._last_backup_date == current_date:
                return False

            # Parse the backup time
            backup_hour, backup_minute = map(int, backup_time_str.split(":"))

            # Check if current time matches (within the polling window)
            current_hour = now.hour
            current_minute = now.minute

            # Allow a 5-minute window around the scheduled time
            if backup_hour == current_hour:
                time_diff = abs(current_minute - backup_minute)
                return time_diff <= 5

            return False
        except (ValueError, AttributeError) as e:
            _LOG.warning(
                "[%s] Invalid backup time format '%s': %s",
                self.log_id,
                backup_time_str,
                e,
            )
            return False

    async def _check_scheduled_backup(self) -> None:
        """
        Check if it's time for scheduled backup and perform if needed.

        This is called during each poll cycle when docked and web server is running.
        """
        web_server = _web_server_instance
        if not web_server:
            return

        try:
            # Load current settings for THIS remote to check if backups are enabled
            settings = Settings.load(self.identifier)

            if not settings.backup_configs:
                return  # Automatic backups disabled

            if not self._is_backup_time(settings.backup_time):
                return  # Not backup time yet

            _LOG.info(
                "[%s] Starting scheduled backup at %s",
                self.log_id,
                settings.backup_time,
            )

            # Date of the start, so a backup that ends after midnight does not
            # mark the next day as done.
            today = datetime.now().strftime("%Y-%m-%d")

            # Perform the backup via web server
            # Per-remote task: backup for this remote only
            try:
                backup_result = await web_server.run_on_server_loop(
                    web_server.perform_scheduled_backup(self.identifier),
                    wait_timeout=SERVER_LOOP_BACKUP_TIMEOUT,
                    label=self.log_id,
                )
            except ServerLoopWaitTimeout:
                # The backup keeps running. Mark the start day as done, so no
                # second backup starts while this one runs.
                self._last_backup_date = today
                _LOG.warning(
                    "[%s] Scheduled backup not done after %.0f s - it keeps "
                    "running, no new backup for %s",
                    self.log_id,
                    SERVER_LOOP_BACKUP_TIMEOUT,
                    today,
                )
                return

            # Update last backup date on success
            if backup_result:
                self._last_backup_date = today
                _LOG.info("[%s] Scheduled backup completed successfully", self.log_id)
            else:
                _LOG.warning("[%s] Scheduled backup failed", self.log_id)

        except Exception as e:
            _LOG.error("[%s] Error during scheduled backup: %s", self.log_id, e)

    async def _check_web_server_health(self) -> None:
        """
        Restart the web server if it should be running but does not respond.

        Called by the health task every POWER_POLL_INTERVAL seconds. A
        missing or stopped server is restarted at once. A running server is
        restarted after HEALTH_FAILURES_BEFORE_RESTART failed /health requests
        in a row, so a short busy period does not stop an install or backup.
        On-remote mode only; external mode uses the driver-level watchdog.
        """
        # Only the web server owner performs health checks. Each early return
        # resets the count, so an old failure does not make the poll skip work.
        if self._is_external or not self._is_owner() or not _web_server_wanted:
            self._health.reset()
            return

        if not self._is_docked and Settings.load(self.identifier).shutdown_on_battery:
            self._health.reset()
            return  # Server should not be running

        web_server = _web_server_instance
        if not await self._health.needs_restart(web_server):
            return

        _LOG.warning(
            "[%s] Web server unhealthy (instance=%s, running=%s, port=%d) - restarting",
            self.log_id,
            "present" if web_server is not None else "missing",
            getattr(web_server, "is_running", False),
            web_server.port if web_server is not None else WEB_SERVER_PORT,
        )

        try:
            async with _web_server_lock:
                # disconnect() or undock can stop the server while this check ran.
                if not _web_server_wanted:
                    return
                await restart_web_server_locked(web_server)
        except Exception as e:
            _LOG.error(
                "[%s] Failed to restart web server during health check: %s",
                self.log_id,
                e,
                exc_info=True,
            )

    # =========================================================================
    # Command Handling
    # =========================================================================

    async def send_command(self, command: str, *_args: Any, **_kwargs: Any) -> None:
        """
        Send a command to the device.

        This integration doesn't have traditional commands as it's a manager UI.

        :param command: Command to send
        :param _args: Positional arguments (unused)
        :param _kwargs: Keyword arguments (unused)
        """
        _LOG.debug("[%s] Command received: %s (not implemented)", self.log_id, command)
