from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Any, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CONF_CONNECTION_MODE, CONF_DEVICE_ID, CONF_LOCAL_HOST, CONF_LOCAL_PORT, DOMAIN
from .nice_gate_core import CONNECTION_MODE_CLOUD, DEFAULT_LOCAL_PORT, GateStatus, NiceGateSession
from .nice_gate_core.client import merge_event_status
from .inspection import InspectionModules
from .credential_access import CredentialAccess
from .nice_gate_core.nhk import NHKCredentialRejected

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")
_RETRYABLE_NHK_ERRORS = (
    "Empty NHK response",
    "CONNECT response has no Authentication",
    "Timed out waiting for NHK response",
    "Device id",
    "not found in NHK response",
)
_POST_COMMAND_REFRESH_SECONDS = 30


class NiceGateDataUpdateCoordinator(DataUpdateCoordinator[GateStatus]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            logger=_LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=30),
        )
        self.entry = entry
        self.session: NiceGateSession | None = None
        self.device_index = 0
        self.last_status_error: str | None = None
        self._operation_lock = asyncio.Lock()
        self._post_command_refresh_tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self._last_event_monotonic = 0.0
        self.last_observation = None
        self.last_event = None
        self.state_source = 'poll'
        self.device_metadata = None
        self._info_attempted = False
        self._reconnect_task = None
        self.update_interval = timedelta(seconds=60)
        self._command_pending = 0
        self._runtime_options = dict(entry.options)
        self.inspection = InspectionModules(self)
        self.credential_access = CredentialAccess(self)

    async def _async_update_data(self) -> GateStatus:
        try:
            request_started = time.monotonic()
            if (self.data is not None and self.session is not None
                    and self.session.event_stream_active
                    and time.monotonic() - self._last_event_monotonic < 5):
                return self.data
            data = await self._async_run_session_job("status", self.device_index, 1, False)
            self.last_status_error = None
            self.last_observation = datetime.now(timezone.utc).isoformat()
            if self._last_event_monotonic <= request_started:
                self.state_source = 'poll'
            self.update_interval = timedelta(seconds=5 if data.status in {'opening','closing'} else 60)
            if not self._info_attempted:
                self._info_attempted = True
                try:
                    self.device_metadata = await self._async_run_session_job('info', self.device_index, False)
                except Exception:
                    _LOGGER.debug('Nice Gate INFO not available; gate state remains usable')
            if self._last_event_monotonic > request_started and self.data is not None:
                data = merge_event_status(data, self.data)
                self.state_source = 'event'
            return data
        except Exception as exc:
            self.last_status_error = type(exc).__name__
            self.update_interval = timedelta(seconds=60)
            raise UpdateFailed(f"Nice Gate status failed ({type(exc).__name__})") from exc

    async def async_send_command(self, action: str) -> None:
        if self._closed:
            raise RuntimeError('Nice Gate is unloading')
        self._cancel_post_command_refreshes()
        self._command_pending += 1
        try:
            await self._async_run_session_job("command", action, self.device_index, 1, False)
            try:
                await self.async_request_refresh()
            finally:
                self._schedule_post_command_refresh(action)
        finally:
            self._command_pending -= 1

    def _schedule_post_command_refresh(self, action: str) -> None:
        task = self.hass.async_create_task(self._async_track_command_status(action))
        self._post_command_refresh_tasks.add(task)
        task.add_done_callback(self._post_command_refresh_tasks.discard)

    def _cancel_post_command_refreshes(self) -> None:
        for task in tuple(self._post_command_refresh_tasks):
            task.cancel()
        self._post_command_refresh_tasks.clear()

    async def _async_track_command_status(self, action: str) -> None:
        expected = _expected_terminal_statuses(action)
        saw_motion = False
        last_status: str | None = None
        stable_count = 0

        try:
            for _ in range(_POST_COMMAND_REFRESH_SECONDS):
                await asyncio.sleep(1)
                # The persistent reader delivers changes from every source.
                # Poll only as a fallback, not once per second after a button.
                if time.monotonic() - self._last_event_monotonic >= 5:
                    if _ % 5 == 4:
                        await self.async_request_refresh()
                status = self.data.status if self.data is not None else None
                _LOGGER.debug("Nice Gate command-follow status action=%s status=%s", action, status)

                if status in {"opening", "closing"}:
                    saw_motion = True
                    last_status = status
                    stable_count = 0
                    continue

                if status == last_status:
                    stable_count += 1
                else:
                    last_status = status
                    stable_count = 1

                if expected is None:
                    terminal_statuses = {"open", "closed", "stopped"}
                else:
                    terminal_statuses, allow_stopped_after_motion = expected
                    if allow_stopped_after_motion and saw_motion:
                        terminal_statuses = terminal_statuses | {"stopped"}

                if status in terminal_statuses and stable_count >= 2:
                    return
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.debug("Nice Gate command-follow status tracking failed: %s", exc)

    async def _async_run_session_job(
        self,
        name: str,
        *args: Any,
    ) -> _T:
        async with self._operation_lock:
            for attempt in range(1, 4):
                try:
                    await self._async_ensure_session()
                    assert self.session is not None
                    job = getattr(self.session, name)
                    result = await self.hass.async_add_executor_job(job, *args)
                    if name in ('status', 'info'):
                        await self.credential_access.confirmed(self.session, self.device_index)
                    return result
                except Exception as exc:
                    if isinstance(exc, NHKCredentialRejected) and await self.credential_access.rejected():
                        old, self.session = self.session, None
                        if old is not None:
                            await self.hass.async_add_executor_job(old.close)
                        if name != 'command' and attempt < 3:
                            continue  # Retry only a read with cloud-recovered access.
                        self.last_status_error = 'NHK authentication rejected'
                        self.async_update_listeners()
                        if self._reconnect_task is None or self._reconnect_task.done():
                            self._reconnect_task = self.hass.async_create_task(self._async_recover_stream())
                        raise  # Never replay a movement command, even after reauth.
                    if name == 'command' or attempt >= 3 or not _is_retryable_nhk_error(exc):
                        raise
                    _LOGGER.debug("Retrying Nice Gate %s after NHK error: %s", name, exc)
                    old, self.session = self.session, None
                    if old is not None:
                        await self.hass.async_add_executor_job(old.close)
                    await asyncio.sleep(0.7 * attempt)

            raise RuntimeError(f"Nice Gate {name} failed without an exception")

    async def _async_ensure_session(self) -> None:
        if self.session is not None:
            return
        if self._closed:
            raise RuntimeError('Nice Gate is unloading')
        device_id = self.entry.data[CONF_DEVICE_ID]
        connection_mode = _entry_value(self.entry, CONF_CONNECTION_MODE, CONNECTION_MODE_CLOUD)
        local_host = _entry_value(self.entry, CONF_LOCAL_HOST, None)
        local_port = _entry_int(self.entry, CONF_LOCAL_PORT, DEFAULT_LOCAL_PORT)
        self.session, self.device_index = await self.credential_access.session(
            connection_mode, local_host, local_port)
        session = self.session
        session.event_callback = lambda data: self.hass.loop.call_soon_threadsafe(
            self._handle_stream_event, session, data)
        session.failure_callback = lambda error: self.hass.loop.call_soon_threadsafe(
            self._handle_stream_failure, session, error)
        for device in self.session.devices():
            if device.device_id == device_id:
                self.device_index = device.index
                return
        raise RuntimeError(f"Nice device {device_id} was not found in this account")

    def _handle_stream_event(self, session, data):
        if self._closed or session is not self.session:
            return
        self.last_event = datetime.now(timezone.utc).isoformat()
        self.inspection.observe_event(data, self.last_event)
        if data.status:
            self._last_event_monotonic = time.monotonic()
            self.last_observation = self.last_event
            self.state_source = 'event'
            self.last_status_error = None
        merged = merge_event_status(self.data, data)
        self.update_interval = timedelta(seconds=5 if merged.status in {'opening','closing'} else 60)
        if data.status:
            self.async_set_updated_data(merged)
        elif self.data is not None:
            # Diagnostics must not mark stale gate position available again,
            # nor continuously postpone the scheduled control poll.
            self.data = merged
            self.async_update_listeners()

    def _handle_stream_failure(self, session, error_type):
        if self._closed or session is not self.session:
            return
        self.last_status_error = 'Event stream disconnected ('+error_type+')'
        self.async_update_listeners()
        if self._reconnect_task is None or self._reconnect_task.done():
            self._reconnect_task = self.hass.async_create_task(self._async_recover_stream())

    async def _async_recover_stream(self):
        # Bounded reads, never retries of a movement command. A failed first
        # check must not leave the reader absent until the next idle poll.
        for delay in (5, 10, 30):
            await asyncio.sleep(delay)
            if self._closed:
                return
            if (self.session is not None and self.session.event_stream_active
                    and self.last_status_error is None):
                return
            try:
                await self.async_request_refresh()
            except Exception:
                _LOGGER.debug('Nice Gate stream recovery read failed')
            if (self.session is not None and self.session.event_stream_active
                    and self.last_status_error is None):
                return

    async def async_after_start(self, hass):
        """One confirmation after HA startup through the existing coordinator.

        No second client, historical event replay, TTS or actuator command.
        A recent pushed state still suppresses an unnecessary STATUS read.
        """
        if not self._closed:
            await self.async_request_refresh()

    async def async_close(self):
        self._closed = True
        self.inspection.close()
        self._cancel_post_command_refreshes()
        if self._reconnect_task is not None:
            self._reconnect_task.cancel()
        async with self._operation_lock:
            session, self.session = self.session, None
            if session is not None:
                await self.hass.async_add_executor_job(session.close)


def _is_retryable_nhk_error(exc: Exception) -> bool:
    text = str(exc)
    return any(marker in text for marker in _RETRYABLE_NHK_ERRORS)


def _expected_terminal_statuses(action: str) -> tuple[set[str], bool] | None:
    normalized = action.lower().replace("_", "-")
    if normalized in {"open", "open-remote", "master-open", "slave-open", "release-open"}:
        return {"open"}, True
    if normalized in {"close", "close-remote", "master-close", "slave-close", "release-close"}:
        return {"closed"}, True
    if normalized in {"stop", "stop-remote"}:
        return {"stopped", "open", "closed"}, False
    if normalized in {"partial1", "partial2", "partial3"}:
        return {"stopped", "open"}, False
    return None


def _entry_value(entry: ConfigEntry, key: str, default):
    return entry.options.get(key, entry.data.get(key, default))


def _entry_int(entry: ConfigEntry, key: str, default: int) -> int:
    try:
        return int(_entry_value(entry, key, default))
    except (TypeError, ValueError):
        return default
