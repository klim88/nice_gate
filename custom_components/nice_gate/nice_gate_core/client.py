from __future__ import annotations

import logging
import threading

import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, replace
from typing import Literal

from .cloud import AccessoryCredential, MyNiceCloud, extract_accessory_credentials
from .nhk import NHKClient, NHKError, NHKCredentialRejected, parse_nhk_error
from .persistent import PersistentNHKClient


GateCommand = Literal[
    "open",
    "stop",
    "close",
    "step",
    "partial1",
    "partial2",
    "partial3",
    "light-on",
    "light-toggle",
]

REMOTE_HOST = "integration.niceappdomain.com"
REMOTE_PORT = 7890
DEFAULT_LOCAL_PORT = 443

CONNECTION_MODE_CLOUD = "cloud"
CONNECTION_MODE_LOCAL_ONLY = "local_only"
CONNECTION_MODE_LOCAL_FIRST = "local_first"
CONNECTION_MODES = {
    CONNECTION_MODE_CLOUD,
    CONNECTION_MODE_LOCAL_ONLY,
    CONNECTION_MODE_LOCAL_FIRST,
}



_LOGGER = logging.getLogger(__name__)

@dataclass(frozen=True)
class GateDevice:
    index: int
    device_id: str
    cloud_id: str | None
    name: str | None
    product_type: str | None
    home_id: str | None
    permission: str | None
    maintenance_state: str | None

    def as_dict(self) -> dict[str, str | int | None]:
        return asdict(self)




@dataclass(frozen=True)
class GateStatus:
    status: str
    obstruct: str
    device_event: str
    interface_event: str
    timestamp: str
    interface_name: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    transport: str | None = None
    raw_xml: str | None = None
    diagnostic_code: str | None = None
    cause_code: str | None = None
    bluebus_error: str | None = None
    manoeuvre_count: str | None = None

    def as_dict(self, include_raw: bool = False) -> dict[str, object]:
        data = asdict(self)
        if not include_raw:
            data.pop("raw_xml", None)
        return data




@dataclass(frozen=True)
class GateInfo:
    type: str | None = None
    manufacturer: str | None = None
    product: str | None = None
    description: str | None = None
    version_hardware: str | None = None
    version_firmware: str | None = None
    serial: str | None = None
    interface_product: str | None = None
    interface_version_hardware: str | None = None
    interface_version_firmware: str | None = None
    raw_xml: str | None = None

    def as_dict(self, include_raw: bool = False) -> dict[str, str | None]:
        data = asdict(self)
        if not include_raw:
            data.pop("raw_xml", None)
        return data


class NiceGateSession:
    def __init__(
        self,
        credentials: list[AccessoryCredential],
        host: str = REMOTE_HOST,
        port: int = REMOTE_PORT,
        timeout: float = 12.0,
        connection_mode: str = CONNECTION_MODE_CLOUD,
        local_host: str | None = None,
        local_port: int = DEFAULT_LOCAL_PORT,
    ) -> None:
        self.credentials = credentials
        self.host = host
        self.port = int(port)
        self.timeout = timeout
        self.connection_mode = _normalize_connection_mode(connection_mode)
        self.local_host = (local_host or "").strip() or None
        self.local_port = int(local_port or DEFAULT_LOCAL_PORT)
        self._last_transport_error_log: dict[str, float] = {}
        self._clients = {}
        self._closed = False
        self._event_lock = threading.Lock()
        self._event_revision = 0
        self._latest_event = None
        self.event_callback = None
        self.failure_callback = None
        self.event_count = 0
        self.status_request_count = 0
        self.connection_count = 0
        self.inspection_requests = 0
        self._stream_generation = 0
        self._last_local_failure = 0.0

    @classmethod
    def login(
        cls,
        username: str,
        password: str,
        timeout: float = 12.0,
        connection_mode: str = CONNECTION_MODE_CLOUD,
        local_host: str | None = None,
        local_port: int = DEFAULT_LOCAL_PORT,
    ) -> "NiceGateSession":
        cloud = MyNiceCloud()
        token = cloud.login(username, password)
        credentials = extract_accessory_credentials(cloud.macro_user_data(token))
        if not credentials:
            raise RuntimeError("No Nice accessories were found in this MyNice account")
        return cls(
            credentials=credentials,
            timeout=timeout,
            connection_mode=connection_mode,
            local_host=local_host,
            local_port=local_port,
        )

    def devices(self) -> list[GateDevice]:
        return [
            GateDevice(
                index=index,
                device_id=credential.device_id,
                cloud_id=credential.cloud_id,
                name=credential.name,
                product_type=credential.product_type,
                home_id=credential.home_id,
                permission=credential.permission,
                maintenance_state=credential.maintenance_state,
            )
            for index, credential in enumerate(self.credentials)
        ]

    def status(self, device_index: int = 0, device_id: int = 1, include_raw: bool = False) -> GateStatus:
        credential = self._credential(device_index)
        with self._event_lock:
            revision = self._event_revision
        self.status_request_count += 1
        result = self._run_with_transport(
            credential,
            lambda client, transport: replace(
                _parse_status_with_retry(client, device_id=device_id, include_raw=include_raw),
                transport=transport,
            ),
        )
        with self._event_lock:
            if self._event_revision != revision and self._latest_event is not None:
                # Do not let a poll in flight overwrite a newer unsolicited
                # state. Clock/counter/geo fields still come from STATUS.
                result = merge_event_status(result, self._latest_event)
        return result

    def info(self, device_index: int = 0, include_raw: bool = False) -> GateInfo:
        credential = self._credential(device_index)
        return self._run_with_transport(
            credential,
            lambda client, _transport: parse_info(client.info(), include_raw=include_raw),
        )

    def command(
        self,
        action: GateCommand | str,
        device_index: int = 0,
        device_id: int = 1,
        include_raw: bool = False,
    ) -> dict[str, object]:
        credential = self._credential(device_index)
        def run(client: NHKClient, transport: str) -> dict[str, object]:
            response = client.change(device_id=device_id, t4_action=action)
            code, info = parse_nhk_error(response)
            if code:
                raise RuntimeError(f"NHK command failed with code {code}: {info or ''}".rstrip())
            status_error = None
            try:
                status = _parse_status_with_retry(client, device_id=device_id, include_raw=include_raw)
                status = replace(status, transport=transport)
                status_data = status.as_dict(include_raw=include_raw)
            except Exception as exc:
                status_data = None
                status_error = str(exc)
            return {
                "ok": True,
                "action": action,
                "transport": transport,
                "response_xml": response if include_raw else None,
                "status": status_data,
                "status_error": status_error,
            }

        return self._run_with_transport(credential, run, fallback_after_connected=False)

    @property
    def event_stream_active(self) -> bool:
        return any(client.healthy for _, client in tuple(self._clients.values()))

    def inspect_read(self, module, spec=None, device_index=0):
        """Use the already active socket only; diagnostics never reconnect it."""
        from .inspection import (ReadFailure, exchange, pairing_summary,
                                 read_body, dmp_value, MODULES)
        if self._closed or module not in MODULES:
            raise ReadFailure('no_connection', 'Сессия недоступна')
        credential = self._credential(device_index)
        active = [client for (device, _), (_, client) in self._clients.items()
                  if device == credential.device_id and client.healthy]
        if len(active) != 1:
            raise ReadFailure('no_connection', 'Нет единственного активного соединения')
        client = active[0]
        self.inspection_requests += 1
        if module == 'users':
            return pairing_summary(exchange(client, 'PAIRINGS'),
                                   credential.nhk_username, credential.nhk_controller_id)
        return dmp_value(exchange(client, 'T4_REQUEST', read_body(spec)), spec)

    def close(self) -> None:
        self._closed = True
        self._stream_generation += 1
        clients, self._clients = self._clients, {}
        for _, client in clients.values():
            client.close()

    def _on_event(self, frame: bytes, transport: str, generation=None) -> None:
        if self._closed or (generation is not None and generation != self._stream_generation):
            return
        try:
            root = ET.fromstring(frame.decode('utf-8').strip('\x02\x03'))
            if _tag(root) != 'Event':
                return
            device = _find_device(root, 1)
            state = _maybe_child_text(device, 'DoorStatus')
            if (root.get('type') or '').strip().casefold() == 'diagnostic':
                # As in upstream: DoorStatus in DIAGNOSTIC is contextual,
                # not an observed motion boundary. Do not speak it as one.
                state = None
            if state is not None:
                state = state.strip().casefold()
                state = {'opened':'open','close':'closed','stop':'stopped','unknow':'unknown'}.get(state,state)
                if state not in {'open', 'closed', 'opening', 'closing', 'stopped', 'unknown'}:
                    return
            data = parse_status(ET.tostring(root, encoding='unicode'))
            if state is None and all(_maybe_child_text(device, key) is None for key in (
                    'Obstruct','BasicDiagnostic','CauseCode','BlueBusErrStatus','ManoeuvreCount')):
                return
            data = replace(data, transport=transport,
                           status=state or '')
            with self._event_lock:
                if data.status:
                    self._latest_event = data
                    self._event_revision += 1
                self.event_count += 1
            if not self._closed and self.event_callback:
                self.event_callback(data)
        except (ET.ParseError, RuntimeError, ValueError):
            # No XML (which may contain private identifiers) in logs.
            _LOGGER.debug('Ignored NHK event without supported gate status')

    def _on_failure(self, error: Exception, generation=None) -> None:
        if (not self._closed and self.failure_callback
                and (generation is None or generation == self._stream_generation)):
            self.failure_callback(type(error).__name__)

    def _credential(self, index: int) -> AccessoryCredential:
        if index < 0 or index >= len(self.credentials):
            raise IndexError(f"Device index {index} is out of range")
        return self.credentials[index]

    def _log_transport_failure(self, transport: str, host: str, port: int, exc: Exception) -> None:
        now = time.monotonic()
        message = type(exc).__name__
        key = f"{transport}:{type(exc).__name__}:{message}"
        last = self._last_transport_error_log.get(key, 0.0)
        if now - last < 300:
            return
        self._last_transport_error_log[key] = now
        _LOGGER.warning(
            "Nice Gate transport %s failed (%s:%s): %s: %s",
            transport,
            host,
            port,
            type(exc).__name__,
            message,
        )

    def _run_with_transport(
        self,
        credential: AccessoryCredential,
        callback,
        fallback_after_connected: bool = True,
    ):
        errors: list[str] = []
        for transport, host, port, legacy_tls in self._transport_candidates():
            callback_started = False
            try:
                if self._closed:
                    raise RuntimeError('Nice Gate session is closed')
                key = (credential.device_id, transport)
                saved = self._clients.get(key)
                client = saved[1] if saved else None
                if client is None or not client.healthy:
                    self._stream_generation += 1
                    generation = self._stream_generation
                    if client is not None:
                        client.close()
                    # Keep just one active transport for this module.
                    for _, previous in self._clients.values():
                        previous.close()
                    self._clients.clear()
                    client = PersistentNHKClient(host, port, timeout=self.timeout, legacy_tls=legacy_tls,
                        event_callback=lambda frame, route=transport, gen=generation: self._on_event(frame, route, gen),
                        failure_callback=lambda error, gen=generation: self._on_failure(error, gen))
                    try:
                        client.open()
                        client.connect_session(username=credential.nhk_username,
                            app_udid=credential.nhk_controller_id, target=credential.device_id,
                            pairing_password=credential.nhk_password, gw_id=credential.cloud_id or '')
                    except BaseException:
                        client.close()
                        raise
                    self._clients[key] = (transport, client)
                    self.connection_count += 1
                callback_started = True
                return callback(client, transport)
            except Exception as exc:
                if isinstance(exc, NHKCredentialRejected):
                    raise  # Same rejected keys must be recovered, not retried on another route.
                if transport == 'local':
                    self._last_local_failure = time.monotonic()
                saved = self._clients.pop((credential.device_id, transport), None)
                if saved is not None:
                    saved[1].close()
                self._log_transport_failure(transport, host, port, exc)
                can_fallback_after_connected = (
                    fallback_after_connected
                )
                if self.connection_mode != CONNECTION_MODE_LOCAL_FIRST or (
                    callback_started and not can_fallback_after_connected
                ):
                    raise
                errors.append(f"{transport}: {type(exc).__name__}")
        raise RuntimeError("Nice Gate all transports failed: " + "; ".join(errors))

    def _transport_candidates(self) -> list[tuple[str, str, int, bool]]:
        cloud = ("cloud", self.host, self.port, False)
        local = (
            "local",
            self.local_host or "",
            self.local_port,
            True,
        )
        if self.connection_mode == CONNECTION_MODE_CLOUD:
            return [cloud]
        if self.connection_mode == CONNECTION_MODE_LOCAL_ONLY:
            if not self.local_host:
                raise RuntimeError("Local Nice Gate host is not configured")
            return [local]
        if self.connection_mode == CONNECTION_MODE_LOCAL_FIRST:
            if not self.local_host:
                return [cloud]
            # Keep a healthy fallback reader instead of destroying it just
            # because a local retry timer elapsed. Local is preferred again
            # after an actual disconnection, retaining only one active reader.
            if any(route == 'cloud' and c.healthy for route,c in self._clients.values()):
                return [cloud, local]
            return [local, cloud]
        return [cloud]

    def _connected_client(
        self,
        credential: AccessoryCredential,
        host: str,
        port: int,
        legacy_tls: bool,
    ) -> "_ConnectedClient":
        return _ConnectedClient(
            credential=credential,
            host=host,
            port=port,
            timeout=self.timeout,
            legacy_tls=legacy_tls,
        )


class _ConnectedClient:
    def __init__(
        self,
        credential: AccessoryCredential,
        host: str,
        port: int,
        timeout: float,
        legacy_tls: bool,
    ) -> None:
        self.credential = credential
        self.host = host
        self.port = port
        self.timeout = timeout
        self.legacy_tls = legacy_tls
        self.client: NHKClient | None = None

    def __enter__(self) -> NHKClient:
        self.client = NHKClient(self.host, self.port, timeout=self.timeout, legacy_tls=self.legacy_tls)
        self.client.open()
        self._connect_with_retry(self.client)
        return self.client

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.client:
            self.client.close()

    def _connect_with_retry(self, client: NHKClient, attempts: int = 4) -> None:
        last_exc: NHKError | None = None
        for attempt in range(1, attempts + 1):
            try:
                client.connect_session(
                    username=self.credential.nhk_username,
                    app_udid=self.credential.nhk_controller_id,
                    target=self.credential.device_id,
                    pairing_password=self.credential.nhk_password,
                    gw_id=self.credential.cloud_id or "",
                )
                return
            except NHKError as exc:
                last_exc = exc
                if "Empty NHK response" not in str(exc) or attempt >= attempts:
                    raise
                client.close()
                time.sleep(0.5)
                client.open()
        if last_exc:
            raise last_exc


def _normalize_connection_mode(value: str | None) -> str:
    if value in CONNECTION_MODES:
        return value
    return CONNECTION_MODE_CLOUD


def _is_safe_connected_fallback_error(exc: Exception) -> bool:
    return "NHK command failed with code" in str(exc)


def _parse_status_with_retry(
    client: NHKClient,
    device_id: int = 1,
    include_raw: bool = False,
    attempts: int = 2,
) -> GateStatus:
    last_exc: Exception | None = None
    for attempt in range(1, attempts + 1):
        xml = client.status()
        try:
            return parse_status(xml, device_id=device_id, include_raw=include_raw)
        except RuntimeError as exc:
            if not _is_retryable_status_response_error(exc) or attempt >= attempts:
                raise
            last_exc = exc
            time.sleep(0.2)
    if last_exc:
        raise last_exc
    raise RuntimeError("Nice Gate status failed without an exception")


def _is_retryable_status_response_error(exc: Exception) -> bool:
    text = str(exc)
    return "Device id" in text and "not found in NHK response" in text


def parse_status(xml: str, device_id: int = 1, include_raw: bool = False) -> GateStatus:
    root = _parse_xml(xml)
    device = _find_device(root, device_id)
    latitude, longitude = _parse_location(_first_text(root, "Location"))
    return GateStatus(
        status=_child_text(device, "DoorStatus"),
        obstruct=_normalize_obstruct(_child_text(device, "Obstruct")),
        device_event=_last_event(device),
        interface_event=_interface_last_event(root),
        timestamp=_first_text(root, "Date"),
        interface_name=_first_text(root, "Name") or None,
        latitude=latitude,
        longitude=longitude,
        raw_xml=xml if include_raw else None,
        diagnostic_code=_maybe_child_text(device, 'BasicDiagnostic'),
        cause_code=_maybe_child_text(device, 'CauseCode'),
        bluebus_error=_maybe_child_text(device, 'BlueBusErrStatus'),
        manoeuvre_count=_maybe_child_text(device, 'ManoeuvreCount'),
    )


def parse_info(xml: str, include_raw: bool = False) -> GateInfo:
    root = _parse_xml(xml)
    device = _first_element(root, "Device")
    interface = _first_element(root, "Interface")
    return GateInfo(
        type=_maybe_child_text(device, "Type"),
        manufacturer=_maybe_child_text(device, "Manuf"),
        product=_maybe_child_text(device, "Prod"),
        description=_maybe_child_text(device, "Desc"),
        version_hardware=_maybe_child_text(device, "VersionHW"),
        version_firmware=_maybe_child_text(device, "VersionFW"),
        serial=_maybe_child_text(device, "SerialNr"),
        interface_product=_maybe_child_text(interface, "Prod"),
        interface_version_hardware=_maybe_child_text(interface, "VersionHW"),
        interface_version_firmware=_maybe_child_text(interface, "VersionFW"),
        raw_xml=xml if include_raw else None,
    )


def merge_event_status(previous: GateStatus | None, event: GateStatus) -> GateStatus:
    """Merge only observed fields; CHANGE usually omits clock and location."""
    if previous is None:
        return replace(event, status=event.status or 'unknown')
    fields = {'transport': event.transport}
    if event.status:
        fields['status'] = event.status
    for key in ('obstruct', 'device_event', 'interface_event'):
        value = getattr(event, key)
        if value not in ('unknown', ''):
            fields[key] = value
    for key in ('timestamp', 'interface_name', 'latitude', 'longitude',
                'diagnostic_code', 'cause_code', 'bluebus_error', 'manoeuvre_count'):
        value = getattr(event, key)
        if value is not None and value != '':
            fields[key] = value
    return replace(previous, **fields)


def _normalize_obstruct(value: str) -> str:
    # Existing HA/iPad consumers use the original string 0/1 contract, while
    # unsolicited frames may encode the same flag as XML true/false.
    normalized=value.strip().casefold()
    if normalized in {'0','false','no','off'}:return '0'
    if normalized in {'1','true','yes','on'}:return '1'
    return 'unknown'


def _parse_xml(xml: str) -> ET.Element:
    try:
        return ET.fromstring(xml)
    except ET.ParseError as exc:
        raise RuntimeError(f"Could not parse NHK XML: {xml[:300]}") from exc


def _find_device(root: ET.Element, device_id: int) -> ET.Element:
    target = str(device_id)
    for child in root.iter():
        if _tag(child) == "Device" and (child.get("id") == target or child.get("id") is None):
            return child
    raise RuntimeError(f"Device id {device_id} not found in NHK response")


def _first_element(root: ET.Element, name: str) -> ET.Element | None:
    for child in root.iter():
        if _tag(child) == name:
            return child
    return None


def _child_text(root: ET.Element, name: str, default: str = "unknown") -> str:
    value = _maybe_child_text(root, name)
    return value if value is not None else default


def _maybe_child_text(root: ET.Element | None, name: str) -> str | None:
    if root is None:
        return None
    for child in root.iter():
        if _tag(child) == name:
            return (child.text or "").strip() or None
    return None


def _first_text(root: ET.Element, name: str, default: str = "") -> str:
    value = _maybe_child_text(root, name)
    return value if value is not None else default


def _last_event(root: ET.Element | None) -> str:
    if root is None:
        return "unknown"
    for child in root.iter():
        if _tag(child) == "LastEvent":
            return (child.text or "").strip() or "unknown"
    return "unknown"


def _interface_last_event(root: ET.Element) -> str:
    interface = _first_element(root, "Interface")
    return _last_event(interface)


def _tag(element: ET.Element) -> str:
    return element.tag.split("}", 1)[-1]


def _parse_location(value: str) -> tuple[float | None, float | None]:
    parts = [part.strip() for part in (value or "").split(",")]
    if len(parts) != 2:
        return None, None
    try:
        return float(parts[0]), float(parts[1])
    except ValueError:
        return None, None
