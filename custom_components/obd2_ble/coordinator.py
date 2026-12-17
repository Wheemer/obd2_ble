"""Coordinator for OBD2 BLE."""

from contextlib import contextmanager
import asyncio
from datetime import UTC, datetime, timedelta
import logging
import re
from threading import Lock, RLock
from time import monotonic, sleep
from typing import Any, Callable, Iterator

from bleak.backends.device import BLEDevice

from obdii import Command, Connection, Protocol, Response, Context, at_commands, commands as veh_commands, __version__ as obdii_version
from obdii.basetypes import MISSING
from obdii.errors import ResponseError
from obdii.protocols.protocol_base import ProtocolBase

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.components.bluetooth.api import async_address_present
from homeassistant.components.bluetooth.const import DOMAIN as BLUETOOTH_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import ConditionError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_CACHED_VALUES,
    CONF_FAST_POLL,
    CONF_HW_VERSION,
    CONF_SLOW_POLL,
    CONF_XS_POLL,
    CONF_BLE_TIMEOUT,
    CONF_CHARACTERISTIC_UUID_READ,
    CONF_CHARACTERISTIC_UUID_WRITE,
    CONF_PROTOCOL,
    DOMAIN,
    DEFAULT_FAST_POLL,
    DEFAULT_SLOW_POLL,
    DEFAULT_XS_POLL,
    DEFAULT_BLE_TIMEOUT,
    DEFAULT_STARTUP_BLE_DEFER,
    DEFAULT_CACHED_VALUES,
    DEFAULT_CHARACTERISTIC_UUID_READ,
    DEFAULT_CHARACTERISTIC_UUID_WRITE,
    MIN_SLOW_POLL,
)
from .command_options import commands_from_options
from .obdii.transport_ble import TransportBLE
from .obdii.transport_ble_identifiers import (
    AVAILABLE_OBD2_CLASSES,
    advertisement_matches,
)
from .torque_backfeed import TorqueBackfeedPublisher
try:
    from .debug import FAKE_COMMANDS
except ImportError:
    FAKE_COMMANDS: list[Command] = []

_LOGGER = logging.getLogger(__name__)
logging.getLogger("obdii.connection").setLevel(logging.WARNING)
ECU_HEALTH_COMMANDS = (veh_commands["ENGINE_SPEED"],)
HONDA_ELM_BASE_INIT_COMMANDS = ("ATE0", "ATL0", "ATS0", "ATH1", "ATAT2", "ATSTFF")
ELM_ATZ_TIMEOUT = 15.0
ELM_POST_RESET_DELAY = 2.0
ELM_OBD_QUERY_TIMEOUT = 8.0
BLE_SOURCE_STICKY_SECONDS = 90.0
BLE_SOURCE_FAILURE_PENALTY_SECONDS = 75.0
BLE_SOURCE_FALLBACK_AFTER_FAILURES = 3
PREFERRED_HOME_BLE_SOURCE = "00:1A:7D:DA:71:13"
PREFERRED_HOME_BLE_SOURCE_CACHE_SECONDS = 300.0
BLE_CONNECT_BACKOFF_STEPS = (60, 180, 600, 1800)


def _decode_vehicle_speed(payload: list[int]) -> float | None:
    """Decode PID 0D; reject implausible parked/garbage readings."""
    if not payload:
        return None
    speed = float(payload[0])
    # 0xFF is a common invalid sentinel; >250 km/h is not real for this car.
    if speed >= 250:
        return None
    return speed


def _decode_honda_atf_temp_2201(payload: list[int]) -> float | None:
    """Decode Honda Mode 22 PID 2201 ATF temperature."""
    # Live Fit frames and HA state agree on this byte: recent raw response had
    # 0x50 here while the entity reported about 40 C. The following byte can be
    # much higher and is not the ATF temperature.
    if len(payload) <= 25:
        return None
    temp_c = float(payload[25] - 40)
    if temp_c < -40 or temp_c > 215:
        return None
    return temp_c


RAW_PID_DECODERS: dict[str, Callable[[list[int]], Any]] = {
    "ENGINE_SPEED": lambda b: ((b[0] << 8) + b[1]) / 4.0 if len(b) >= 2 else None,
    "VEHICLE_SPEED": _decode_vehicle_speed,
    "FUEL_LEVEL": lambda b: (b[0] * 100.0 / 255.0) if b else None,
    "ENGINE_RUN_TIME": lambda b: float((b[0] << 8) + b[1]) if len(b) >= 2 else None,
    "ENGINE_COOLANT_TEMP": lambda b: float(b[0] - 40) if b else None,
    "ENGINE_LOAD": lambda b: (b[0] * 100.0 / 255.0) if b else None,
    "THROTTLE_POSITION": lambda b: (b[0] * 100.0 / 255.0) if b else None,
    "INTAKE_AIR_TEMP": lambda b: float(b[0] - 40) if b else None,
    "HONDA_ATF_TEMP": _decode_honda_atf_temp_2201,
}


def _protocol_from_atdpn(response: str) -> Protocol | None:
    """Decode ELM ATDPN output into an obdii protocol."""
    token = response.strip().splitlines()[0].strip().upper() if response.strip() else ""
    if token.startswith("A"):
        token = token[1:]
    try:
        return Protocol(int(token))
    except (ValueError, TypeError):
        return None


AUTO_PROTOCOL_CANDIDATES = (
    Protocol.ISO_15765_4_CAN,
    Protocol.ISO_15765_4_CAN_B,
)
EXPECTED_PROBE_LOGGERS = (
    "obdii.protocols.protocol_can",
    "obdii.protocols.protocol_kwp",
    "obdii.protocols.protocol_base",
    "obdii.protocols.mixins",
)
FUNCTIONAL_CAN_HEADERS = {
    Protocol.ISO_15765_4_CAN: "7DF",
    Protocol.ISO_15765_4_CAN_B: "18DB33F1",
    Protocol.ISO_15765_4_CAN_C: "7DF",
    Protocol.ISO_15765_4_CAN_D: "18DB33F1",
}
MISSING_ADAPTER_FAST_RETRIES = 12
MISSING_ADAPTER_CLOSE_RETRIES = 3
CONNECT_FAILURE_PROTOCOL_RETRIES = 3
STATE_STARTUP_DEFERRED = "startup_deferred"
STATE_ADAPTER_MISSING = "adapter_missing"
STATE_ADAPTER_VISIBLE = "adapter_visible"
STATE_BLE_CONNECTED = "ble_connected"
STATE_ECU_LIVE = "ecu_live"


@contextmanager
def _suppress_expected_probe_logs() -> Iterator[None]:
    """Mute noisy protocol-level logs for expected car-off probe failures."""
    loggers = [logging.getLogger(name) for name in EXPECTED_PROBE_LOGGERS]
    previous_levels = [logger.level for logger in loggers]
    try:
        for logger in loggers:
            logger.setLevel(logging.CRITICAL + 1)
        yield
    finally:
        for logger, level in zip(loggers, previous_levels, strict=True):
            logger.setLevel(level)

type Obd2BleConfigEntry = ConfigEntry[Obd2BleDataUpdateCoordinator]


class Obd2BleDataUpdateCoordinator(DataUpdateCoordinator[dict[str, Response]]):
    """Class to manage fetching data from the API."""

    def __init__(
        self, hass: HomeAssistant, entry: Obd2BleConfigEntry
    ) -> None:
        """Initialize."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=entry.options.get(CONF_FAST_POLL, DEFAULT_FAST_POLL)),
            always_update=True,
            config_entry=entry,
        )

        self._cache_data: dict[str, Response] = {}
        self._supported_pids = []
        self._supported_cmds = []
        self._last_fetch_successful = False
        self.last_successful_update: datetime | None = None
        self.last_error: str | None = None
        self.last_connect_duration_ms: int | None = None
        self.connection_state = STATE_STARTUP_DEFERRED

        self.transport: TransportBLE | None = None
        self.api: Connection | None = None
        # Backfeed mode has no vehicle entities to register commands from, so
        # the coordinator owns the configured polling set.
        self.active_commands: set[Command] = commands_from_options(entry.options)
        self.torque_backfeed = TorqueBackfeedPublisher(hass, dict(entry.options))
        self._update_lock = asyncio.Lock()
        self._protocol_candidate_index = 0
        self._last_requested_protocol: Protocol | None = None
        self._last_active_protocol: Protocol | None = None
        self._active_obd_header: str | None = None
        self._active_ble_address: str | None = None
        self._ecu_seen = False
        self._connect_failures = 0
        self._ecu_failures = 0
        self._missing_adapter_retries = 0
        self._last_bluetooth_refresh_request = 0.0
        self._startup_connect_allowed_after: float | None = (
            self.hass.loop.time() + DEFAULT_STARTUP_BLE_DEFER
            if self.hass.state is not CoreState.running
            else None
        )
        self._resolved_address: str = entry.data.get(CONF_ADDRESS, entry.unique_id)
        self._last_resolved_service_info: BluetoothServiceInfoBleak | None = None
        self._preferred_ble_source: str | None = None
        self._preferred_ble_source_until = 0.0
        self._preferred_home_service_info: BluetoothServiceInfoBleak | None = None
        self._preferred_home_service_info_seen_at = 0.0
        self._ble_source_failures: dict[str, tuple[int, float]] = {}
        self._ble_connect_backoff_until = 0.0
        self._ble_connect_backoff_failures = 0
        self._warned_slow_poll_clamped = False
        self._elm_initialized = False
        self._elm_lock = Lock()
        # Serializes multi-step ELM sessions (connect/init/discovery/probe) so
        # concurrent coordinator updates cannot stomp ATSH / ATZ mid-flight.
        self._session_lock = RLock()
        self._obd2_shutdown_done = False
        self._hand_off_paused = False
        self.phone_gate_active = False
        self.phone_gate_last_event: dict[str, Any] = {}
        self.phone_gate_last_event_at: datetime | None = None

        if not entry or not entry.unique_id:
            raise ConditionError("No unique_id found in config entry")

        self.device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id), (BLUETOOTH_DOMAIN, entry.unique_id)},
            connections={(CONNECTION_BLUETOOTH, entry.unique_id)},
            hw_version=entry.data.get(CONF_HW_VERSION),
            model_id=Protocol(entry.data.get(CONF_PROTOCOL, Protocol.AUTO.value)).name,
            sw_version=obdii_version,
        )

        # self._connect_ble()

    def _configured_protocol(self) -> Protocol:
        """Return the user-configured protocol."""
        return Protocol(self.config_entry.data.get(CONF_PROTOCOL, Protocol.AUTO.value))

    def _configured_address(self) -> str:
        """Return the current configured BLE address."""
        return self.config_entry.data.get(CONF_ADDRESS, self.config_entry.unique_id)

    def _protocol_candidates(self) -> tuple[Protocol, ...]:
        """Return protocol candidates for the current config entry."""
        configured = self._configured_protocol()
        if self.config_entry.data.get("protocol_learned") and configured not in (
            Protocol.AUTO,
            Protocol.UNKNOWN,
        ):
            return (configured, *(p for p in AUTO_PROTOCOL_CANDIDATES if p != configured))
        if configured not in (Protocol.AUTO, Protocol.UNKNOWN):
            if configured == Protocol.ISO_15765_4_CAN:
                # Earlier live Fit probes answered the 29-bit functional
                # header. Older builds force-saved protocol 6 before an ECU
                # success, so keep protocol 7 available until one really works.
                return (Protocol.ISO_15765_4_CAN, Protocol.ISO_15765_4_CAN_B)
            return (configured,)
        return AUTO_PROTOCOL_CANDIDATES

    def _active_functional_header(self) -> str:
        """Return the functional request header for the active CAN protocol."""
        protocol = self._last_active_protocol or self._current_protocol_candidate()
        return FUNCTIONAL_CAN_HEADERS.get(protocol, "")

    def _current_protocol_candidate(self) -> Protocol:
        """Return the protocol candidate to try on the next connection."""
        candidates = self._protocol_candidates()
        return candidates[self._protocol_candidate_index % len(candidates)]

    def _advance_protocol_candidate(self) -> None:
        """Advance to the next protocol candidate when AUTO probing fails."""
        if self._ecu_seen:
            _LOGGER.debug(
                "Keeping OBD2 protocol pinned to %s after prior ECU success",
                self._current_protocol_candidate().name,
            )
            return
        candidates = self._protocol_candidates()
        if len(candidates) <= 1:
            return
        self._protocol_candidate_index = (self._protocol_candidate_index + 1) % len(candidates)
        _LOGGER.debug(
            "Advancing OBD2 AUTO protocol probe to %s",
            candidates[self._protocol_candidate_index].name,
        )

    def _reset_protocol_candidate(self) -> None:
        """Keep using the current protocol after a successful ECU response."""
        candidates = self._protocol_candidates()
        if self._last_requested_protocol in candidates:
            self._protocol_candidate_index = candidates.index(self._last_requested_protocol)

    def _close_api(self) -> None:
        """Close and clear the active OBD connection."""
        if self.api is not None:
            try:
                self.api.close()
            finally:
                self.api = None
                self.transport = None
                self._active_obd_header = None
                self._active_ble_address = None
                self._ecu_failures = 0
                self._elm_initialized = False

    def _mark_car_disconnected(self, error: str) -> None:
        """Clear live-car state after an adapter or ECU disconnect."""
        self._last_fetch_successful = False
        self.last_error = error

    def _mark_connection_state(self, state: str) -> None:
        """Update the coarse connection state diagnostic."""
        if self.connection_state != state:
            _LOGGER.info("OBD2 BLE connection state: %s -> %s", self.connection_state, state)
        self.connection_state = state

    def _missing_adapter_interval(self) -> timedelta:
        """Return retry interval for a missing adapter before long backoff."""
        self._missing_adapter_retries += 1
        if self._missing_adapter_retries <= MISSING_ADAPTER_FAST_RETRIES:
            return self._slow_poll_interval()
        xs_poll = int(self.config_entry.options.get(CONF_XS_POLL, DEFAULT_XS_POLL))
        return timedelta(
            seconds=max(MIN_SLOW_POLL, xs_poll)
        )

    def _slow_poll_interval(self) -> timedelta:
        """Return a bounded offline/slow polling interval."""
        configured = int(self.config_entry.options.get(CONF_SLOW_POLL, DEFAULT_SLOW_POLL))
        if configured < MIN_SLOW_POLL:
            if not self._warned_slow_poll_clamped:
                _LOGGER.warning(
                    "OBD2 BLE slow/offline polling is configured for %ss; clamping to %ss to avoid Bluetooth-stack pressure",
                    configured,
                    MIN_SLOW_POLL,
                )
                self._warned_slow_poll_clamped = True
            configured = MIN_SLOW_POLL
        return timedelta(seconds=configured)

    def _reset_missing_adapter_retries(self) -> None:
        """Reset missing-adapter backoff once HA can see the adapter again."""
        self._missing_adapter_retries = 0

    def defer_ble_connect_after_startup(self) -> None:
        """Hold heavy BLE/ELM/ECU work until HA's startup tail settles."""
        self._startup_connect_allowed_after = (
            self.hass.loop.time() + DEFAULT_STARTUP_BLE_DEFER
        )

    def _startup_ble_defer_remaining(self) -> float:
        """Return remaining seconds before post-startup BLE work is allowed."""
        if self._startup_connect_allowed_after is None:
            return 0.0
        return max(0.0, self._startup_connect_allowed_after - self.hass.loop.time())

    def _service_info_matches_obd2(self, service_info: BluetoothServiceInfoBleak) -> bool:
        """Return whether a discovered advertisement looks like an OBD2 adapter."""
        if any(
            advertisement_matches(matcher, service_info.advertisement, service_info.address)
            for obd2_class in AVAILABLE_OBD2_CLASSES
            for matcher in obd2_class.matcher_dict_list()
        ):
            return True

        return False

    def bluetooth_candidate_diagnostics(self) -> dict[str, Any]:
        """Return Bluetooth discovery details relevant to this OBD2 adapter."""
        configured_address = self._configured_address()
        rows: list[dict[str, Any]] = []
        name_hints = (
            "veepeak",
            "vpack",
            "vpac",
            "obd",
            "elm",
            "vlink",
            "vgate",
            "viecar",
            "kiwi",
        )

        for service_info in bluetooth.async_discovered_service_info(self.hass):
            name = service_info.name or service_info.advertisement.local_name or ""
            name_lower = name.lower()
            matcher_hit = self._service_info_matches_obd2(service_info)
            configured_hit = service_info.address.upper() == configured_address.upper()
            diagnostic_name_hit = any(hint in name_lower for hint in name_hints)
            if not (matcher_hit or configured_hit or diagnostic_name_hit):
                continue

            rows.append(
                {
                    "address": service_info.address,
                    "name": name,
                    "rssi": service_info.rssi,
                    "source": service_info.source,
                    "matches_obd2": matcher_hit,
                    "is_configured_address": configured_hit,
                    "present": async_address_present(
                        self.hass,
                        service_info.address,
                        connectable=False,
                    ),
                    "connectable": async_address_present(
                        self.hass,
                        service_info.address,
                        connectable=True,
                    ),
                    "service_uuids": sorted(service_info.advertisement.service_uuids),
                }
            )

        rows.sort(
            key=lambda row: (
                not row["matches_obd2"],
                not row["is_configured_address"],
                -(row["rssi"] or -999),
            )
        )
        return {
            "configured_address": configured_address,
            "resolved_address": self._resolved_address,
            "candidate_count": len(rows),
            "candidates": rows,
        }

    def _resolve_ble_address(self, configured_address: str) -> str:
        """Return the safest BLE address to try.

        During HA startup, stay pinned to the configured address. Once HA is
        running, allow a temporary OBD-like candidate so rotating BLE addresses
        can recover, but only a successful ECU health probe persists the change.
        """
        if self.hass.state is not CoreState.running:
            self._resolved_address = configured_address
            self._last_resolved_service_info = None
            return configured_address

        configured_connectable = async_address_present(
            self.hass,
            configured_address,
            connectable=True,
        )
        if configured_connectable:
            self._resolved_address = configured_address
            self._last_resolved_service_info = None
            return configured_address

        discovered = [
            service_info
            for service_info in bluetooth.async_discovered_service_info(self.hass)
            if self._service_info_matches_obd2(service_info)
        ]
        best_by_address: dict[str, BluetoothServiceInfoBleak] = {}
        for service_info in discovered:
            current = best_by_address.get(service_info.address)
            if current is None or service_info.rssi > current.rssi:
                best_by_address[service_info.address] = service_info

        if not best_by_address:
            self._resolved_address = configured_address
            self._last_resolved_service_info = None
            return configured_address

        configured_info = best_by_address.get(configured_address)
        if configured_info is not None and async_address_present(
            self.hass,
            configured_address,
            connectable=False,
        ):
            self._resolved_address = configured_address
            self._last_resolved_service_info = configured_info
            return configured_address

        connectable_candidates = [
            service_info
            for service_info in best_by_address.values()
            if async_address_present(self.hass, service_info.address, connectable=True)
        ]
        if not connectable_candidates:
            best_info = configured_info or max(
                best_by_address.values(),
                key=lambda service_info: service_info.rssi,
            )
            if best_info.address != self._resolved_address:
                _LOGGER.info(
                    "Trying present OBD2 BLE advertisement %s (%s, RSSI=%s) even though HA reports no connectable candidates for configured address %s",
                    best_info.address,
                    best_info.name or best_info.advertisement.local_name,
                    best_info.rssi,
                    configured_address,
                )
            self._resolved_address = best_info.address
            self._last_resolved_service_info = best_info
            return best_info.address

        best_info = max(connectable_candidates, key=lambda service_info: service_info.rssi)
        if best_info.address != self._resolved_address:
            _LOGGER.warning(
                "Configured OBD2 adapter %s is not connectable; trying discovered OBD-like adapter %s (%s, RSSI=%s) after startup",
                configured_address,
                best_info.address,
                best_info.name or best_info.advertisement.local_name,
                best_info.rssi,
            )
        self._resolved_address = best_info.address
        self._last_resolved_service_info = best_info
        return best_info.address

    def _ble_source_failure_count(self, source: str) -> int:
        """Return recent connection failures for a Bluetooth source."""
        count, updated_at = self._ble_source_failures.get(source, (0, 0.0))
        if monotonic() - updated_at > BLE_SOURCE_FAILURE_PENALTY_SECONDS:
            self._ble_source_failures.pop(source, None)
            return 0
        return count

    def _record_ble_source_failure(self) -> None:
        """Penalize the source used for the last failed GATT attempt."""
        service_info = self._last_resolved_service_info
        if service_info is None:
            return
        source = str(service_info.source)
        count = self._ble_source_failure_count(source) + 1
        self._ble_source_failures[source] = (count, monotonic())
        _LOGGER.info(
            "Recorded OBD2 BLE source failure for %s (%s recent failure%s)",
            source,
            count,
            "" if count == 1 else "s",
        )

    def _record_ble_source_success(self, service_info: BluetoothServiceInfoBleak) -> None:
        """Stick to the Bluetooth source that successfully opened GATT."""
        source = str(service_info.source)
        self._preferred_ble_source = source
        self._preferred_ble_source_until = monotonic() + BLE_SOURCE_STICKY_SECONDS
        self._ble_source_failures.pop(source, None)
        self._record_ble_connect_success()

    def _ble_connect_backoff_remaining(self) -> float:
        """Return seconds left before another BLE connect attempt is allowed."""
        return max(0.0, self._ble_connect_backoff_until - monotonic())

    def _record_ble_connect_failure(self, error: Exception | str) -> timedelta:
        """Escalate cooldown after failed BLE connects to protect HA Bluetooth."""
        self._ble_connect_backoff_failures += 1
        step_index = min(
            self._ble_connect_backoff_failures - 1,
            len(BLE_CONNECT_BACKOFF_STEPS) - 1,
        )
        delay = BLE_CONNECT_BACKOFF_STEPS[step_index]
        self._ble_connect_backoff_until = monotonic() + delay
        interval = timedelta(seconds=delay)
        _LOGGER.warning(
            "OBD2 BLE connect failed (%s consecutive failure%s); backing off for %s instead of retrying aggressively: %s",
            self._ble_connect_backoff_failures,
            "" if self._ble_connect_backoff_failures == 1 else "s",
            interval,
            error,
        )
        return interval

    def _record_ble_connect_success(self) -> None:
        """Clear BLE connect cooldown after a successful GATT connection."""
        self._ble_connect_backoff_failures = 0
        self._ble_connect_backoff_until = 0.0

    def _select_ble_service_info(
        self,
        candidates: list[BluetoothServiceInfoBleak],
    ) -> BluetoothServiceInfoBleak:
        """Select a stable Bluetooth source for a single-session OBD adapter."""
        if not candidates:
            raise ValueError("No Bluetooth candidates to select from")

        now = monotonic()
        preferred_home = [
            service_info
            for service_info in candidates
            if str(service_info.source).upper() == PREFERRED_HOME_BLE_SOURCE
        ]
        if preferred_home:
            best_info = max(preferred_home, key=lambda service_info: service_info.rssi or -999)
            self._preferred_ble_source = str(best_info.source)
            self._preferred_ble_source_until = now + BLE_SOURCE_STICKY_SECONDS
            self._preferred_home_service_info = best_info
            self._preferred_home_service_info_seen_at = now
            return best_info

        if self._preferred_ble_source and now <= self._preferred_ble_source_until:
            sticky = [
                service_info
                for service_info in candidates
                if str(service_info.source) == self._preferred_ble_source
            ]
            if (
                sticky
                and self._ble_source_failure_count(self._preferred_ble_source)
                < BLE_SOURCE_FALLBACK_AFTER_FAILURES
            ):
                return max(sticky, key=lambda service_info: service_info.rssi or -999)

        best_info = max(
            candidates,
            key=lambda service_info: (
                -self._ble_source_failure_count(str(service_info.source)),
                service_info.rssi or -999,
            ),
        )
        self._preferred_ble_source = str(best_info.source)
        self._preferred_ble_source_until = now + BLE_SOURCE_STICKY_SECONDS
        return best_info

    def _get_ble_device(self, address: str) -> BLEDevice | None:
        """Return the best BLEDevice HA currently has for the adapter.

        Prefer the nearby HA USB adapter when it has a fresh advertisement, but
        do not treat that source as mandatory. If the car is running and another
        HA Bluetooth path can see VEEPEAK, use the normal source selector instead
        of leaving the integration stuck at adapter_missing.
        """
        discovered_for_address = [
            service_info
            for service_info in bluetooth.async_discovered_service_info(self.hass)
            if service_info.address.upper() == address.upper()
        ]
        if discovered_for_address:
            preferred_home = [
                service_info
                for service_info in discovered_for_address
                if str(service_info.source).upper() == PREFERRED_HOME_BLE_SOURCE
            ]
            if preferred_home:
                self._preferred_home_service_info = max(
                    preferred_home,
                    key=lambda service_info: service_info.rssi or -999,
                )
                self._preferred_home_service_info_seen_at = monotonic()
                best_info = self._preferred_home_service_info
                self._preferred_ble_source = str(best_info.source)
                self._preferred_ble_source_until = monotonic() + BLE_SOURCE_STICKY_SECONDS
                self._last_resolved_service_info = best_info
                _LOGGER.info(
                    "Using OBD2 BLEDevice from Home Assistant USB Bluetooth source %s for %s (%s, RSSI=%s)",
                    best_info.source,
                    best_info.address,
                    best_info.name or best_info.advertisement.local_name,
                    best_info.rssi,
                )
                return best_info.device

            best_info = self._select_ble_service_info(discovered_for_address)
            self._last_resolved_service_info = best_info
            _LOGGER.info(
                "Using OBD2 BLEDevice from fallback Bluetooth source %s for %s (%s, RSSI=%s); preferred HA USB source %s has not seen it",
                best_info.source,
                best_info.address,
                best_info.name or best_info.advertisement.local_name,
                best_info.rssi,
                PREFERRED_HOME_BLE_SOURCE,
            )
            return best_info.device

        if (
            self._preferred_home_service_info is not None
            and self._preferred_home_service_info.address.upper() == address.upper()
            and monotonic() - self._preferred_home_service_info_seen_at
            <= PREFERRED_HOME_BLE_SOURCE_CACHE_SECONDS
        ):
            best_info = self._preferred_home_service_info
            self._last_resolved_service_info = best_info
            _LOGGER.info(
                "Using cached Home Assistant USB BLEDevice from source %s for %s (%s, RSSI=%s)",
                best_info.source,
                best_info.address,
                best_info.name or best_info.advertisement.local_name,
                best_info.rssi,
            )
            return best_info.device

        _LOGGER.info(
            "OBD2 adapter %s is not available from any HA Bluetooth source; preferred HA USB source is %s",
            address,
            PREFERRED_HOME_BLE_SOURCE,
        )
        self._last_resolved_service_info = None
        return None

    async def _async_persist_resolved_address(self, address: str) -> None:
        """Persist a proven current BLE address without changing stable identity."""
        if address == self.config_entry.data.get(CONF_ADDRESS):
            return

        old_address = self.config_entry.data.get(CONF_ADDRESS, self.config_entry.unique_id)
        data = dict(self.config_entry.data)
        data[CONF_ADDRESS] = address
        self.hass.config_entries.async_update_entry(self.config_entry, data=data)
        _LOGGER.warning(
            "Updated OBD2 BLE adapter address from %s to %s after successful ECU health probe",
            old_address,
            address,
        )

    def _build_api(self, ble_device: BLEDevice, protocol: Protocol) -> None:
        """Create the transport and OBD API objects for a BLE device."""

        if not self.config_entry or not self.config_entry.unique_id:
            raise ConnectionError("No config entry available for coordinator")

        entry_data = dict(self.config_entry.data)
        timeout = max(
            float(self.config_entry.options.get(CONF_BLE_TIMEOUT, DEFAULT_BLE_TIMEOUT)),
            float(DEFAULT_BLE_TIMEOUT),
        )

        self.transport = TransportBLE(
            ble_device=ble_device,
            uuid_write=entry_data.get(CONF_CHARACTERISTIC_UUID_WRITE, DEFAULT_CHARACTERISTIC_UUID_WRITE),
            uuid_read=entry_data.get(CONF_CHARACTERISTIC_UUID_READ, DEFAULT_CHARACTERISTIC_UUID_READ),
            timeout=timeout,
            loop = self.hass.loop,
        )

        self.api = Connection(
            transport=self.transport,
            auto_connect=False,
            protocol=protocol,
            log_handler=None,
            log_formatter=MISSING,
            log_level=MISSING,
        )

        self._last_requested_protocol = protocol

    def _connect_ble_transport(self, ble_device: BLEDevice, protocol: Protocol) -> bool:
        """Open the BLE GATT transport before running ELM initialization."""
        with self._session_lock:
            # Idempotent: concurrent update + attempt_to_connect must not open
            # a second GATT session on top of a live one.
            if (
                self.api is not None
                and self.api.is_connected()
                and self._active_ble_address
                and self._active_ble_address.upper() == ble_device.address.upper()
            ):
                _LOGGER.debug(
                    "Reusing existing OBD2 BLE GATT session to %s",
                    ble_device.address,
                )
                return True

            self._build_api(ble_device, protocol)
            assert self.transport is not None

            started = monotonic()
            try:
                self.transport.connect()
            except Exception:
                self._record_ble_source_failure()
                raise
            self.last_connect_duration_ms = int((monotonic() - started) * 1000)
            self._active_ble_address = ble_device.address
            self._active_obd_header = None
            self._elm_initialized = False
            if self._last_resolved_service_info is not None:
                self._record_ble_source_success(self._last_resolved_service_info)
            _LOGGER.info(
                "Opened OBD2 BLE GATT transport in %sms using requested=%s",
                self.last_connect_duration_ms,
                protocol.name,
            )
            return True

    def _send_raw_elm(self, command: str, timeout: float | None = None) -> str:
        """Send one raw ELM command and return the adapter response text."""
        with self._elm_lock:
            if self.transport is None or not self.transport.is_connected():
                raise ConnectionError("BLE transport is not connected")
            normalized = "".join(command.strip().upper().split())
            if not normalized:
                raise ValueError("Command must not be empty")

            old_timeout = self.transport.config["timeout"]
            if timeout is not None:
                self.transport.config["timeout"] = timeout
            try:
                self.transport.write_bytes(f"{normalized}\r".encode())
                response = self.transport.read_bytes()
            finally:
                self.transport.config["timeout"] = old_timeout

            text = response.decode(errors="replace").strip()
            _LOGGER.debug("ELM %s -> %s", normalized, text)
            return text

    def _elm_response_is_error(self, response: str) -> bool:
        """Return whether an ELM response indicates a failed AT command."""
        upper = response.upper().replace("\r", " ").replace("\n", " ").strip()
        if not upper:
            return False
        return (
            "?" in upper
            or "ERROR" in upper
            or upper == "STOPPED"
            or upper.endswith(" STOPPED")
        )

    def _reassemble_isotp_bytes(self, response: str) -> bytes:
        """Reassemble ISO-TP payload from ATH1 CAN frames, stripping headers/PCI."""
        assembled = bytearray()
        for raw_line in response.replace("\r", "\n").split("\n"):
            line = re.sub(r"[^0-9A-F]", "", raw_line.upper())
            if not line or line in {"SEARCHING", "OK"}:
                continue
            # Drop trailing prompt fragments.
            if line.endswith("3E"):
                line = line[:-2]
            frame = line
            if len(frame) >= 10 and frame.startswith("18"):
                frame = frame[8:]
            elif len(frame) >= 5 and not frame.startswith(("41", "62", "7F")):
                # 11-bit header (3 hex digits) + PCI...
                frame = frame[3:]
            if len(frame) < 2:
                continue
            try:
                pci = int(frame[0:2], 16)
            except ValueError:
                continue
            frame_type = pci >> 4
            if frame_type == 0:
                length = pci & 0x0F
                chunk = frame[2 : 2 + length * 2]
            elif frame_type == 1:
                chunk = frame[4:]
            elif frame_type == 2:
                chunk = frame[2:]
            else:
                continue
            if len(chunk) % 2:
                chunk = chunk[:-1]
            try:
                assembled.extend(bytes.fromhex(chunk))
            except ValueError:
                continue
        return bytes(assembled)

    def _extract_obd_payload(self, response: str, query: str) -> list[int] | None:
        """Extract OBD payload bytes after the positive-response marker.

        Works for Mode 01 (`41xx...`) and Mode 22 (`62xxxx...`), including
        29-bit framed replies such as `18DAF10E04410C0D8C`.
        """
        normalized_query = "".join(query.strip().upper().split())
        if len(normalized_query) < 4:
            return None
        try:
            mode = int(normalized_query[0:2], 16)
        except ValueError:
            return None
        pid_hex = normalized_query[2:]
        marker = bytes.fromhex(f"{mode + 0x40:02X}{pid_hex}")

        assembled = self._reassemble_isotp_bytes(response)
        idx = assembled.find(marker)
        if idx == -1:
            # Fallback for adapters that already strip headers.
            compact = re.sub(r"[^0-9A-F]", "", response.upper())
            marker_hex = marker.hex().upper()
            hex_idx = compact.find(marker_hex)
            if hex_idx == -1:
                return None
            hex_payload = compact[hex_idx + len(marker_hex) :]
            data: list[int] = []
            for offset in range(0, len(hex_payload), 2):
                chunk = hex_payload[offset : offset + 2]
                if len(chunk) < 2:
                    break
                try:
                    data.append(int(chunk, 16))
                except ValueError:
                    break
            return data or None

        payload = list(assembled[idx + len(marker) :])
        return payload or None

    def _raw_set_header(self, header: str) -> None:
        """Set the ELM request header via raw ATSH for 11-bit or 29-bit IDs."""
        normalized = header.replace(" ", "").upper()
        if normalized == self._active_obd_header:
            return
        response = self._send_raw_elm(f"ATSH{normalized}")
        # Do not treat bus "CAN ERROR" as an AT command failure.
        upper = response.upper().replace("\r", " ").replace("\n", " ").strip()
        if (
            not upper
            or "?" in upper
            or "STOPPED" in upper
            or upper == "ERROR"
        ):
            raise ConnectionError(f"ATSH{normalized} failed: {response!r}")
        self._active_obd_header = normalized
        _LOGGER.debug("Raw ELM header set to %s (%r)", normalized, response)

    def _restore_functional_header(self) -> None:
        """Force the functional broadcast header used for Mode 01 polling."""
        functional_header = self._active_functional_header()
        if not functional_header:
            self._active_obd_header = None
            return
        try:
            # Clear cache so ATSH is always sent after probe_raw ATSH games.
            self._active_obd_header = None
            self._raw_set_header(functional_header)
        except Exception as err:
            _LOGGER.warning("Failed to restore functional CAN header: %s", err)
            self._active_obd_header = None

    def _make_response(self, command: Command, value: Any, raw: str) -> Response:
        """Build a py-obdii Response object from a decoded raw value."""
        protocol = self._configured_honda_protocol()
        return Response(
            context=Context(command, protocol),
            raw=raw.encode(errors="replace"),
            value=value,
        )

    def _raw_query_atrv(self, command: Command) -> Response | None:
        """Read adapter/vehicle voltage via ATRV."""
        response = self._send_raw_elm("ATRV", timeout=5.0)
        match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*V", response, flags=re.IGNORECASE)
        if match is None:
            _LOGGER.info("Raw ATRV -> %r", response)
            return None
        return self._make_response(command, float(match.group(1)), response)

    def _query_with_library_decoder(self, command: Command) -> Response | None:
        """Query a command through py-obdii when no local raw decoder exists."""
        try:
            response = self._query_command(command)
        except Exception as err:
            _LOGGER.debug("Library decoder failed for command %s: %s", command.name, err)
            return None
        if response is None or response.value is None:
            _LOGGER.debug("Library decoder returned no value for command %s", command.name)
            return None
        return response

    def _raw_query_command(self, command: Command) -> Response | None:
        """Query one OBD command through raw ELM traffic and local decoding."""
        self._ensure_elm_ready()
        assert self.transport is not None

        if command.name == "VEHICLE_VOLTAGE":
            return self._raw_query_atrv(command)

        requested_header = getattr(command, "obd_header", None)
        custom_header = bool(requested_header)
        try:
            functional_header = self._active_functional_header()
            if requested_header:
                self._raw_set_header(requested_header)
            elif functional_header:
                self._raw_set_header(functional_header)

            query = command.build().decode(errors="replace").strip().upper()
            # command.build() may include spaces and a trailing CR
            query = "".join(query.replace("\r", " ").replace("\n", " ").split())
            response = self._send_raw_elm(query, timeout=ELM_OBD_QUERY_TIMEOUT)
            upper = response.upper()
            if "NODATA" in upper.replace(" ", "") or self._elm_response_is_error(response):
                _LOGGER.info("Raw OBD %s -> %r", query, response)
                return None

            payload = self._extract_obd_payload(response, query)
            if payload is None:
                _LOGGER.info("Raw OBD %s response had no payload: %r", query, response)
                return None

            decoder = RAW_PID_DECODERS.get(command.name)
            if decoder is None:
                _LOGGER.debug(
                    "No raw decoder for command %s; trying py-obdii decoder",
                    command.name,
                )
                return self._query_with_library_decoder(command)
        finally:
            # Never leave Mode 22 / TCM headers sticky for the next RPM poll.
            if custom_header or self._active_obd_header not in (
                None,
                self._active_functional_header(),
            ):
                self._restore_functional_header()

        value = decoder(payload)
        if value is None:
            if command.name == "VEHICLE_SPEED":
                _LOGGER.info("Ignoring implausible speed payload %s from %r", payload, response)
            return None

        if command.name == "VEHICLE_SPEED":
            _LOGGER.info("Raw OBD %s -> %s km/h (%r)", query, value, response)
        else:
            _LOGGER.debug("Raw OBD %s -> %s (%r)", query, value, response)
        return self._make_response(command, value, response)

    def _configured_honda_protocol(self) -> Protocol:
        """Return the protocol for the current connection attempt."""
        configured = self._configured_protocol()
        if configured in (Protocol.AUTO, Protocol.UNKNOWN):
            return self._current_protocol_candidate()
        return configured

    def _ensure_elm_ready(self) -> None:
        """Initialize or recover the ELM adapter before OBD traffic."""
        if self.transport is None or not self.transport.is_connected():
            raise ConnectionError("BLE transport is not connected")
        if self.api is not None and self.api.init_completed and self._elm_initialized:
            return
        self._elm_initialized = False
        self._initialize_honda_obd()

    def _initialize_honda_obd(self) -> bool:
        """Initialize the Veepeak ELM profile for a Honda Fit OBD2 session."""
        with self._session_lock:
            if self.api is None:
                raise ConnectionError("No OBD2 API connection")

            # Another worker may have finished init while we waited for the lock.
            if self.api.init_completed and self._elm_initialized:
                return True

            protocol = self._configured_honda_protocol()
            started = monotonic()

            if not self._elm_initialized:
                reset_response = self._send_raw_elm("ATZ", timeout=ELM_ATZ_TIMEOUT)
                _LOGGER.info("Honda ELM init ATZ response: %s", reset_response)
                sleep(ELM_POST_RESET_DELAY)

            init_commands = (
                *HONDA_ELM_BASE_INIT_COMMANDS,
                f"ATSP{protocol.value}",
            )
            for command in init_commands:
                response = self._send_raw_elm(command)
                _LOGGER.info("Honda ELM init %s response: %s", command, response)
                if self._elm_response_is_error(response):
                    raise ConnectionError(
                        f"ELM init command {command} failed: {response!r}"
                    )

            ati = self._send_raw_elm("ATI")
            if "ELM" not in ati.upper() and "OBD" not in ati.upper():
                # Concurrent BLE chatter can leave a stale OK; retry once.
                sleep(0.2)
                ati = self._send_raw_elm("ATI")
            if "ELM" not in ati.upper() and "OBD" not in ati.upper():
                raise ConnectionError(f"ELM adapter not ready after init: ATI={ati!r}")

            try:
                functional_header = self._active_functional_header()
                if functional_header:
                    self._raw_set_header(functional_header)
            except ConnectionError as err:
                _LOGGER.info(
                    "Honda ELM functional header %s not accepted; continuing with adapter default: %s",
                    functional_header,
                    err,
                )

            # Wake the ISO-TP session; first request after protocol select can be slow.
            wake = self._send_raw_elm("0100", timeout=ELM_OBD_QUERY_TIMEOUT)
            _LOGGER.info("Honda ELM bus wake 0100 response: %s", wake)

            protocol_number = self._send_raw_elm("ATDPN")
            resolved_protocol = _protocol_from_atdpn(protocol_number)
            protocol_text = self._send_raw_elm("ATDP")
            _LOGGER.info("Honda ELM active protocol: %s", protocol_text)

            active_protocol = (
                resolved_protocol
                if protocol in (Protocol.AUTO, Protocol.UNKNOWN) and resolved_protocol is not None
                else protocol
            )
            self.api.protocol = active_protocol
            self.api.protocol_handler = ProtocolBase.get_handler(active_protocol)
            self.api.init_completed = True
            self._last_active_protocol = active_protocol
            self._elm_initialized = True
            self.device_info["hw_version"] = ati.splitlines()[0]
            self.device_info["model_id"] = active_protocol.name
            _LOGGER.info(
                "Initialized OBD2 adapter in %sms using Honda ELM profile requested=%s active=%s",
                int((monotonic() - started) * 1000),
                protocol.name,
                active_protocol.name,
            )
            return True

    def _raw_rpm_probe(self) -> Response | None:
        """Return a decoded RPM response when the ECU is live."""
        command = veh_commands["ENGINE_SPEED"]
        return self._raw_query_command(command)

    def _persist_successful_protocol(self) -> None:
        """Persist the working protocol after a real ECU response."""
        if self.api is None:
            return
        active_protocol = self.api.protocol
        if active_protocol in (Protocol.AUTO, Protocol.UNKNOWN):
            return
        if self._configured_protocol() != Protocol.AUTO:
            return
        if (
            self.config_entry.data.get(CONF_PROTOCOL) == active_protocol.value
            and self.config_entry.data.get("protocol_learned")
        ):
            self.device_info["model_id"] = active_protocol.name
            return

        data = dict(self.config_entry.data)
        data[CONF_PROTOCOL] = active_protocol.value
        data["protocol_learned"] = True
        self.hass.config_entries.async_update_entry(self.config_entry, data=data)
        self.device_info["model_id"] = active_protocol.name
        _LOGGER.info(
            "Persisted successful OBD2 protocol %s after ECU health probe",
            active_protocol.name,
        )

    def _query_command(self, command: Command) -> Response:
        """Query a command while muting noisy expected protocol failures."""
        if self.api is None:
            raise ConnectionError("No OBD2 API connection")
        with _suppress_expected_probe_logs():
            requested_header = getattr(command, "obd_header", None)
            if requested_header is not None:
                self._set_obd_header(requested_header)
            elif self._active_obd_header is not None:
                functional_header = self._active_functional_header()
                if functional_header:
                    self._set_obd_header(functional_header)
            return self.api.query(command)

    def _set_obd_header(self, header: str) -> None:
        """Set the ELM request header when an enhanced PID needs a module target."""
        if self.api is None:
            raise ConnectionError("No OBD2 API connection")

        normalized = header.replace(" ", "").upper()
        if normalized == self._active_obd_header:
            return

        if len(normalized) == 3:
            command = at_commands.SET_HEADER_11(
                x=normalized[0],
                y=normalized[1],
                z=normalized[2],
            )
        elif len(normalized) == 6:
            command = at_commands.SET_HEADER(
                xx=normalized[0:2],
                yy=normalized[2:4],
                zz=normalized[4:6],
            )
        elif len(normalized) == 8:
            command = at_commands.SET_HEADER_29(
                ww=normalized[0:2],
                xx=normalized[2:4],
                yy=normalized[4:6],
                zz=normalized[6:8],
            )
        else:
            raise ValueError(f"Unsupported OBD header length: {header}")

        _LOGGER.debug("Setting OBD request header to %s", normalized)
        self.api.query(command)
        self._active_obd_header = normalized

    def _query_ecu_health(self) -> tuple[Command | None, Response | None]:
        """Probe for a live ECU using raw RPM traffic."""
        command = veh_commands["ENGINE_SPEED"]
        try:
            response = self._raw_rpm_probe()
        except Exception as err:
            _LOGGER.info("Raw RPM health probe failed: %s", err)
            raise
        if response is not None and response.value is not None:
            _LOGGER.info("Raw RPM health probe succeeded: %s", response.value)
            return command, response
        _LOGGER.info("Raw RPM health probe returned no ECU data")
        return None, None

    async def async_shutdown(self) -> None:
        """Shutdown coordinator and close any open BLE/OBD connection."""
        if getattr(self, "_obd2_shutdown_done", False):
            return
        self._obd2_shutdown_done = True
        _LOGGER.debug("Shutting down OBD2 BLE (%s)", self.name)
        await super().async_shutdown()
        try:
            # Always clear the API/transport, even if the BLE link already dropped.
            await self.hass.async_add_executor_job(self._close_api)
        except Exception as err:
            self.last_error = f"Error occurred while closing API connection: {err}"
            _LOGGER.warning(self.last_error)
        else:
            _LOGGER.debug("API connection closed successfully")
        self._mark_connection_state(STATE_STARTUP_DEFERRED)
        self._mark_car_disconnected("Integration unloaded")

    async def async_release_ble(self) -> bool:
        """Release house BLE session for phone-side proxy handoff."""
        self._hand_off_paused = True
        self._mark_connection_state(STATE_ADAPTER_VISIBLE)
        self._last_fetch_successful = False
        try:
            await self.hass.async_add_executor_job(self._close_api)
        except Exception as err:
            self.last_error = f"Error while releasing BLE: {err}"
            _LOGGER.warning(self.last_error)
            return False
        return True

    def resume_from_hand_off(self) -> None:
        """Allow house BLE polling after phone proxy handoff ends."""
        self._hand_off_paused = False

    async def async_apply_phone_gate(
        self,
        *,
        torque_allowed: bool,
        stereo_connected: bool | None = None,
        source: str | None = None,
        device_name: str | None = None,
        event: str | None = None,
    ) -> dict[str, Any]:
        """Apply a phone/stereo gate transition to HA-side BLE ownership."""
        self.phone_gate_active = torque_allowed
        self.phone_gate_last_event_at = datetime.now(UTC)
        self.phone_gate_last_event = {
            "torque_allowed": torque_allowed,
            "stereo_connected": stereo_connected,
            "source": source,
            "device_name": device_name,
            "event": event,
            "received_at": self.phone_gate_last_event_at.isoformat(),
        }

        if torque_allowed:
            released = await self.async_release_ble()
            self.last_error = "Phone gate active: Torque owns the OBD2 adapter"
            self.async_set_updated_data(dict(self.data or {}))
            _LOGGER.info(
                "Phone gate opened from %s (%s); released HA BLE session=%s",
                source or "unknown",
                device_name or "unknown device",
                released,
            )
            return {
                "phone_gate_active": True,
                "released": bool(released),
                "connection_state": self.connection_state_value(),
            }

        self.resume_from_hand_off()
        self.last_error = "Phone gate inactive: Home Assistant may resume OBD2 BLE"
        self.update_interval = self._slow_poll_interval()
        self._mark_connection_state(
            STATE_ADAPTER_VISIBLE if self.ble_found() else STATE_ADAPTER_MISSING
        )
        self.async_set_updated_data(dict(self.data or {}))
        self.request_refresh_from_bluetooth()
        _LOGGER.info(
            "Phone gate closed from %s (%s); HA BLE polling resumed",
            source or "unknown",
            device_name or "unknown device",
        )
        return {
            "phone_gate_active": False,
            "resumed": True,
            "ble_found": self.ble_found(),
            "ble_connected": self.ble_connected(),
            "connection_state": self.connection_state_value(),
        }

    async def async_record_phone_gate_diagnostic(
        self, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Record a phone helper diagnostic event without changing BLE ownership."""
        self.phone_gate_last_event_at = datetime.now(UTC)
        self.phone_gate_last_event = dict(payload)
        self.phone_gate_last_event["received_at"] = self.phone_gate_last_event_at.isoformat()
        self.async_set_updated_data(dict(self.data or {}))
        return {
            "phone_gate_active": self.phone_gate_active,
            "recorded": True,
            "event": self.phone_gate_last_event.get("event"),
        }

    async def _async_update_data(self) -> dict[str, Response]:
        """Run one coordinator update at a time."""
        if self._update_lock.locked():
            _LOGGER.debug("Skipping overlapping OBD2 BLE coordinator refresh")
            return dict(self.data or {})

        async with self._update_lock:
            return await self._async_update_data_locked()

    async def _async_update_data_locked(self) -> dict[str, Response]:
        """Update data via library."""

        if not self.config_entry or not self.config_entry.unique_id:
            _LOGGER.error("No config entry available for coordinator")
            return {}

        if self._hand_off_paused:
            self._mark_connection_state(STATE_ADAPTER_VISIBLE)
            self._mark_car_disconnected("Handoff to phone BLE proxy is active")
            if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                return self._cache_data
            return {}

        startup_defer_remaining = self._startup_ble_defer_remaining()
        if self.hass.state is not CoreState.running and startup_defer_remaining > 0:
            self._mark_car_disconnected("Home Assistant startup is not complete")
            self._mark_connection_state(STATE_STARTUP_DEFERRED)
            self.update_interval = timedelta(seconds=max(5, int(startup_defer_remaining)))
            _LOGGER.info(
                "Deferring OBD2 BLE update for %ss while Home Assistant startup settles",
                int(startup_defer_remaining),
            )
            if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                return self._cache_data
            return {}

        if startup_defer_remaining > 0:
            address = self._resolve_ble_address(self._configured_address())
            if async_address_present(self.hass, address, connectable=False):
                self._reset_missing_adapter_retries()
                self._mark_connection_state(STATE_ADAPTER_VISIBLE)
                self._mark_car_disconnected(
                    "Waiting for Home Assistant startup to settle before opening BLE"
                )
            else:
                self._mark_connection_state(STATE_ADAPTER_MISSING)
                self._mark_car_disconnected("Bluetooth device is not currently present")
            self.update_interval = timedelta(seconds=max(5, int(startup_defer_remaining)))
            _LOGGER.info(
                "Deferring OBD2 BLE GATT/ELM startup work for %ss",
                int(startup_defer_remaining),
            )
            if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                return self._cache_data
            return {}

        configured_address = self._configured_address()
        address = self._resolve_ble_address(configured_address)
        ble_backoff_remaining = self._ble_connect_backoff_remaining()
        if ble_backoff_remaining > 0 and not (
            self.api is not None and self.api.is_connected()
        ):
            self._mark_connection_state(
                STATE_ADAPTER_VISIBLE
                if async_address_present(self.hass, address, connectable=False)
                else STATE_ADAPTER_MISSING
            )
            self._mark_car_disconnected(
                "BLE connect backoff active after failed adapter connection"
            )
            self.update_interval = timedelta(seconds=max(5, int(ble_backoff_remaining)))
            _LOGGER.debug(
                "Skipping OBD2 BLE connect while backoff has %ss remaining",
                int(ble_backoff_remaining),
            )
            if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                return self._cache_data
            return {}
        connected = self.api is not None and self.api.is_connected()
        # Only rebuild when we already know a different live address. A None
        # active address during an in-flight connect must not tear the session down.
        if (
            self.api is not None
            and self._active_ble_address
            and self._active_ble_address.upper() != address.upper()
        ):
            _LOGGER.info(
                "Resolved OBD2 BLE address changed from %s to %s; rebuilding BLE session",
                self._active_ble_address,
                address,
            )
            await self.hass.async_add_executor_job(self._close_api)
            connected = False
        present = connected or async_address_present(self.hass, address, connectable=False)
        connectable = connected or async_address_present(self.hass, address, connectable=True)

        _LOGGER.debug(
            "Bluetooth state for %s: present=%s connectable=%s connected=%s",
            address,
            present,
            connectable,
            connected,
        )
        if not present:
            self._mark_car_disconnected("Bluetooth device is not currently present")
            self._mark_connection_state(STATE_ADAPTER_MISSING)
            self.update_interval = self._missing_adapter_interval()
            if self._missing_adapter_retries >= MISSING_ADAPTER_CLOSE_RETRIES:
                await self.hass.async_add_executor_job(self._close_api)
            _LOGGER.info(
                "Bluetooth adapter is missing; retry %s/%s in %s",
                self._missing_adapter_retries,
                MISSING_ADAPTER_FAST_RETRIES,
                self.update_interval,
            )
            if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                return self._cache_data
            return {}

        self._reset_missing_adapter_retries()

        if not connectable:
            self._mark_connection_state(STATE_ADAPTER_VISIBLE)
            _LOGGER.info(
                "OBD2 adapter %s is present but HA reports connectable=False; attempting direct GATT anyway",
                address,
            )
        
        if self.api is None:
            ble_device = self._get_ble_device(address)
            if ble_device is None:
                self._mark_car_disconnected(f"Failed to discover device {address} via Bluetooth")
                self._mark_connection_state(STATE_ADAPTER_VISIBLE)
                self.update_interval = self._slow_poll_interval()
                _LOGGER.info(self.last_error)
                if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                    return self._cache_data
                return {}
            protocol = self._current_protocol_candidate()
            connect_started = monotonic()
            try:
                _LOGGER.info("Connecting to OBD2 adapter using protocol candidate %s", protocol.name)
                connected = await self.hass.async_add_executor_job(
                    self._connect_ble_transport, ble_device, protocol
                )
                if connected:
                    self._mark_connection_state(STATE_BLE_CONNECTED)
                    self.async_set_updated_data(dict(self.data or {}))
            except Exception as err:
                self.last_connect_duration_ms = int((monotonic() - connect_started) * 1000)
                self._mark_car_disconnected(f"Error connecting with OBD2: {err!r}")
                self._mark_connection_state(STATE_ADAPTER_VISIBLE)
                await self.hass.async_add_executor_job(self._close_api)
                self._connect_failures += 1
                if self._connect_failures >= CONNECT_FAILURE_PROTOCOL_RETRIES:
                    self._connect_failures = 0
                    _LOGGER.info(
                        "Keeping OBD2 protocol candidate at %s after BLE connect failures",
                        self._current_protocol_candidate().name,
                    )
                self.update_interval = self._record_ble_connect_failure(err)
                _LOGGER.info(
                    "OBD2 adapter is visible but not responding; retrying in %s: %r",
                    self.update_interval,
                    err,
                )
                if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                    return self._cache_data
                return {}
            if not connected:
                self._mark_car_disconnected("OBD2 adapter did not connect")
                self._mark_connection_state(STATE_ADAPTER_VISIBLE)
                await self.hass.async_add_executor_job(self._close_api)
                self.update_interval = self._record_ble_connect_failure(
                    "OBD2 adapter did not connect"
                )
                return {}

        assert self.api is not None, "API should be initialized at this point"
        if not self.api.init_completed:
            try:
                _LOGGER.info("BLE transport is open; running Honda ELM initialization")
                await self.hass.async_add_executor_job(self._initialize_honda_obd)
            except Exception as err:
                self._mark_car_disconnected(f"Error initializing OBD2 adapter: {err!r}")
                self._mark_connection_state(STATE_BLE_CONNECTED)
                self.last_error = str(err)
                self.update_interval = self._slow_poll_interval()
                _LOGGER.info(
                    "OBD2 adapter BLE session is open but ELM init failed; retrying in %s: %r",
                    self.update_interval,
                    err,
                )
                if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                    return self._cache_data
                return {}

        _LOGGER.debug("Device is available, check if connected")
        if not self.api.is_connected():
            connect_started = monotonic()
            try:
                _LOGGER.info("Device is available but not connected, attempt to reconnect BLE transport")
                if self.transport is None:
                    raise UpdateFailed("No BLE transport available for reconnect")
                await self.hass.async_add_executor_job(self.transport.connect)
                self._elm_initialized = False
                self.last_connect_duration_ms = int((monotonic() - connect_started) * 1000)
                if not self.api.is_connected():
                    raise UpdateFailed("No connection to OBD2 after reconnect attempt")
                self._mark_connection_state(STATE_BLE_CONNECTED)
            except Exception as err:
                self.last_connect_duration_ms = int((monotonic() - connect_started) * 1000)
                self._mark_car_disconnected(f"Error connecting with OBD2: {err!r}")
                if self.api is not None and self.api.is_connected():
                    self._mark_connection_state(STATE_BLE_CONNECTED)
                else:
                    self._mark_connection_state(STATE_ADAPTER_VISIBLE)
                self._connect_failures += 1
                if (
                    self._connect_failures >= CONNECT_FAILURE_PROTOCOL_RETRIES
                    and not (self.api is not None and self.api.is_connected())
                ):
                    await self.hass.async_add_executor_job(self._close_api)
                    self._connect_failures = 0
                    _LOGGER.info(
                        "Keeping OBD2 protocol candidate at %s after reconnect failures",
                        self._current_protocol_candidate().name,
                    )
                self.update_interval = self._record_ble_connect_failure(err)
                _LOGGER.debug(
                    "OBD2 adapter is visible but not responding; retrying in %s: %r",
                    self.update_interval,
                    err,
                )
                if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                    return self._cache_data
                return {}

        _LOGGER.debug("OBD2 BLE GATT session is connected; querying ECU data")
        if self.connection_state != STATE_ECU_LIVE:
            self._mark_connection_state(STATE_BLE_CONNECTED)
        try:
            self._last_fetch_successful = False
            new_data: dict[str, Response] = {}
            ecu_command: Command | None = None
            ecu_response: Response | None = None
            transport_error: bool = False
            try:
                _LOGGER.debug(
                    "Querying OBD2 health probes over requested=%s active=%s",
                    self._last_requested_protocol.name if self._last_requested_protocol else None,
                    self.api.protocol.name if self.api else None,
                )
                ecu_command, ecu_response = await self.hass.async_add_executor_job(
                    self._query_ecu_health
                )
                _LOGGER.debug(
                    "Received health probe response for %s: %s",
                    ecu_command,
                    ecu_response,
                )
            except Exception as err:
                self.last_error = f"Error occurred while querying ECU health probe: {err}"
                _LOGGER.info("ECU health probe failed: %s", err)
                if isinstance(err, (TimeoutError, ConnectionError, RuntimeError)):
                    transport_error = True

            ecu_detected = ecu_response is not None and ecu_response.value is not None
            if ecu_detected:
                self._ecu_seen = True
                self._connect_failures = 0
                self._ecu_failures = 0
                self._mark_connection_state(STATE_ECU_LIVE)
                self._reset_protocol_candidate()
                self._persist_successful_protocol()
                await self._async_persist_resolved_address(address)
            for command in tuple(self.active_commands):
                if command is None:
                    _LOGGER.warning("Skipping invalid command: %s", command)
                    continue
                if command == ecu_command and ecu_response is not None:
                    new_data[command.name] = ecu_response
                    continue
                if not ecu_detected:
                    continue
                try:
                    _LOGGER.debug("Querying OBD2 for command %s", command)
                    response = await self.hass.async_add_executor_job(
                        self._raw_query_command, command
                    )
                    _LOGGER.debug("Received response for command %s: %s", command, response)
                    if response is not None and response.value is not None:
                        new_data[command.name] = response
                    else:
                        _LOGGER.debug("Received empty response for command %s", command)
                except (ResponseError, TimeoutError) as err:
                    self.last_error = f"Command {command} did not return data: {err}"
                    _LOGGER.debug("Command %s did not return data: %s", command, err)
                except Exception as err:
                    self.last_error = f"Error occurred while querying command {command}: {err}"
                    _LOGGER.warning("Error occurred while querying command %s: %s", command, err)
                    if isinstance(err, (TimeoutError, ConnectionError, RuntimeError)):
                        transport_error = True
            if not ecu_detected and len(new_data) == 0:
                if transport_error:
                    self._mark_car_disconnected(
                        self.last_error or "Transport error while communicating with OBD2"
                    )
                    ble_session_connected = self.api is not None and self.api.is_connected()
                    if ble_session_connected:
                        self._mark_connection_state(STATE_BLE_CONNECTED)
                        self._ecu_failures += 1
                        _LOGGER.debug(
                            "ECU transport probe failed but BLE remains connected; keeping GATT open for retry (failure %s)",
                            self._ecu_failures,
                        )
                    else:
                        self._mark_connection_state(STATE_ADAPTER_VISIBLE)
                        self._ecu_failures = 0
                    self.update_interval = timedelta(
                        seconds=self.config_entry.options.get(CONF_FAST_POLL, DEFAULT_FAST_POLL)
                    ) if ble_session_connected else self._slow_poll_interval()
                    if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                        return self._cache_data
                    return {}
                self._mark_car_disconnected(
                    self.last_error or "ECU did not respond to OBD2 health probes"
                )
                ble_session_connected = self.api is not None and self.api.is_connected()
                completed_protocol_cycle = False
                advanced_protocol_candidate = False
                if ble_session_connected:
                    self._mark_connection_state(STATE_BLE_CONNECTED)
                    self._ecu_failures += 1
                    _LOGGER.debug(
                        "ECU did not respond over healthy BLE session; keeping GATT open for wake retry (failure %s)",
                        self._ecu_failures,
                    )
                    protocol_candidates = self._protocol_candidates()
                    if not self._ecu_seen and len(protocol_candidates) > 1:
                        failed_index = self._protocol_candidate_index % len(protocol_candidates)
                        completed_protocol_cycle = failed_index == len(protocol_candidates) - 1
                        failed_protocol = self._current_protocol_candidate()
                        await self.hass.async_add_executor_job(self._close_api)
                        self._elm_initialized = False
                        self._last_active_protocol = None
                        self._advance_protocol_candidate()
                        advanced_protocol_candidate = True
                        self._mark_connection_state(STATE_ADAPTER_VISIBLE)
                        if completed_protocol_cycle:
                            _LOGGER.info(
                                "ECU gave no data after trying all %s protocol candidates; backing off for %s",
                                len(protocol_candidates),
                                self._slow_poll_interval(),
                            )
                        else:
                            _LOGGER.info(
                                "ECU gave no data on %s; trying %s on next OBD2 poll",
                                failed_protocol.name,
                                self._current_protocol_candidate().name,
                            )
                    if self._ecu_failures == CONNECT_FAILURE_PROTOCOL_RETRIES:
                        _LOGGER.info(
                            "ECU has not responded after %s consecutive polls; keeping BLE connected because the adapter is still reachable",
                            self._ecu_failures,
                        )
                else:
                    self._mark_connection_state(STATE_ADAPTER_VISIBLE)
                    await self.hass.async_add_executor_job(self._close_api)
                current_ble_session_connected = self.api is not None and self.api.is_connected()
                if completed_protocol_cycle:
                    self.update_interval = self._slow_poll_interval()
                elif advanced_protocol_candidate:
                    self.update_interval = timedelta(
                        seconds=self.config_entry.options.get(CONF_FAST_POLL, DEFAULT_FAST_POLL)
                    )
                elif current_ble_session_connected:
                    self.update_interval = timedelta(
                        seconds=self.config_entry.options.get(CONF_FAST_POLL, DEFAULT_FAST_POLL)
                    )
                else:
                    self.update_interval = self._slow_poll_interval()
                _LOGGER.debug(
                    "ECU did not respond; retrying in %s",
                    self.update_interval,
                )
            else:
                self._last_fetch_successful = True
                self.last_error = None
                self.last_successful_update = datetime.now(UTC)
                self.update_interval = timedelta(seconds=self.config_entry.options.get(CONF_FAST_POLL, DEFAULT_FAST_POLL))
                await self.torque_backfeed.async_publish(new_data)
                _LOGGER.info(
                    "Car is on, polling: interval = %s",
                    self.update_interval,
                )
        except Exception as err:
            raise UpdateFailed(f"Unable to fetch data: {err}") from err
        else:
            if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                self._cache_data.update(new_data)
                return self._cache_data
            return new_data

    async def async_get_all_pid_commands(self, force_refresh=False) -> tuple[list[Any], list[Any]]:
        if self._supported_pids and self._supported_cmds and not force_refresh:
            return self._supported_pids, self._supported_cmds

        if self.api is None or not self.api.is_connected():
            raise UpdateFailed("No connection to OBD2 to get supported PIDs and Commands")
        
        self._supported_pids = []
        self._supported_cmds = FAKE_COMMANDS.copy()
        for cmd in range(0x00, 0xE0, 0x20):
            try:
                response: Response = await self.hass.async_add_executor_job(self.api.query, veh_commands[1][cmd])
                if isinstance(response.value, list):
                    self._supported_pids.extend(response.value)
                    for pid in response.value:
                        try:
                            self._supported_cmds.append(veh_commands[1][pid])
                        except KeyError:
                            _LOGGER.warning(f"PID {pid} is supported but no command found in library")
            except Exception:
                _LOGGER.warning(f"Failed to query supported PIDs for command {veh_commands[1][cmd]}")

        _LOGGER.info(f"Supported PIDs: {self._supported_pids}")
        _LOGGER.info(f"Supported Commands: {self._supported_cmds}")

        return self._supported_pids, self._supported_cmds
    
    def ble_found(self) -> bool:
        if self.ble_reachable():
            return True
        if not self.config_entry or not self.config_entry.unique_id:
            return False
        address = self._configured_address()
        address = self._resolve_ble_address(address)
        return async_address_present(self.hass, address, connectable=False)

    def ble_reachable(self) -> bool:
        """Return whether HA currently sees a connectable BLE adapter."""
        if self.ble_connected():
            return True
        if not self.config_entry or not self.config_entry.unique_id:
            return False
        address = self._resolve_ble_address(self._configured_address())
        return async_address_present(
            self.hass,
            address,
            connectable=True,
        )

    def ble_connected(self) -> bool:
        """Return whether the OBD2 BLE adapter is reachable by HA.

        This diagnostic is intentionally BLE-layer only. ECU wake/probe misses
        must not make the adapter look disconnected when HA still sees it.
        """
        if self.api and self.api.is_connected():
            return True
        if not self.config_entry or not self.config_entry.unique_id:
            return False
        address = self._resolve_ble_address(self._configured_address())
        return async_address_present(
            self.hass,
            address,
            connectable=False,
        )

    def car_connected(self) -> bool:
        return self._last_fetch_successful

    def update_interval_seconds(self) -> int | None:
        """Return the current coordinator polling interval in seconds."""
        if self.update_interval is None:
            return None
        return int(self.update_interval.total_seconds())

    def active_command_count(self) -> int:
        """Return the number of commands currently registered by entities."""
        return len(self.active_commands)

    def connection_state_value(self) -> str:
        """Return the coarse connection state diagnostic."""
        return self.connection_state

    def last_connect_duration_ms_value(self) -> int | None:
        """Return the last BLE connect duration in milliseconds."""
        return self.last_connect_duration_ms

    def _raw_probe(self, command: str) -> str:
        """Send a raw ELM command over the active transport and return raw text."""
        with self._session_lock:
            normalized = "".join(command.strip().upper().split())
            try:
                return self._send_raw_elm(command)
            finally:
                if normalized.startswith("ATSP"):
                    self._elm_initialized = False
                    if self.api is not None:
                        self.api.init_completed = False
                # Raw probe is a diagnostic escape hatch; do not let manual
                # AT commands leave the polling session on a stale protocol or
                # module header.
                if normalized.startswith(("ATSP", "ATD", "ATZ", "ATWS")):
                    if self.api is not None:
                        self.api.init_completed = False
                    self._elm_initialized = False
                    self._active_obd_header = None
                elif normalized and not normalized.startswith("ATSH"):
                    self._restore_functional_header()

    async def _async_ensure_ble_transport(self) -> None:
        """Open BLE GATT if needed so raw ELM probes can run."""
        if self.transport is not None and self.transport.is_connected():
            return

        configured_address = self._configured_address()
        address = self._resolve_ble_address(configured_address)
        ble_device = self._get_ble_device(address)
        if ble_device is None:
            raise ConnectionError(f"Failed to discover device {address} via Bluetooth")

        protocol = self._current_protocol_candidate()
        _LOGGER.info(
            "Opening BLE transport for raw probe using protocol candidate %s",
            protocol.name,
        )
        await self.hass.async_add_executor_job(
            self._connect_ble_transport, ble_device, protocol
        )
        self._mark_connection_state(STATE_BLE_CONNECTED)

    async def async_probe_raw(self, command: str) -> str:
        """Send a raw ELM command over the active connection."""
        await self._async_ensure_ble_transport()
        return await self.hass.async_add_executor_job(self._raw_probe, command)

    def request_refresh_from_bluetooth(self) -> None:
        """Request a refresh from a Bluetooth rediscovery callback with debounce."""
        if getattr(self, "_obd2_shutdown_done", False) or self._shutdown_requested:
            return
        if self.hass.state is not CoreState.running:
            _LOGGER.debug("Skipping OBD2 BLE rediscovery refresh during HA startup")
            return
        startup_defer_remaining = self._startup_ble_defer_remaining()
        if startup_defer_remaining > 0:
            self.update_interval = timedelta(seconds=max(5, int(startup_defer_remaining)))
            self._mark_connection_state(
                STATE_ADAPTER_VISIBLE if self.ble_found() else STATE_ADAPTER_MISSING
            )
            self._mark_car_disconnected(
                "Waiting for Home Assistant startup to settle before opening BLE"
            )
            self.async_set_updated_data(dict(self.data or {}))
            _LOGGER.debug(
                "Skipping OBD2 BLE rediscovery connect while startup defer has %ss remaining",
                int(startup_defer_remaining),
            )
            return
        if self.update_interval is None:
            self.update_interval = self._slow_poll_interval()
        ble_backoff_remaining = self._ble_connect_backoff_remaining()
        if ble_backoff_remaining > 0 and not (
            self.api is not None and self.api.is_connected()
        ):
            self.update_interval = timedelta(seconds=max(5, int(ble_backoff_remaining)))
            _LOGGER.debug(
                "Skipping OBD2 BLE rediscovery refresh while connect backoff has %ss remaining",
                int(ble_backoff_remaining),
            )
            return

        now = self.hass.loop.time()
        if self.api is not None and self.api.is_connected():
            minimum_refresh_gap = 2
        else:
            minimum_refresh_gap = int(self._slow_poll_interval().total_seconds())
        if now - self._last_bluetooth_refresh_request < minimum_refresh_gap:
            _LOGGER.debug(
                "Skipping OBD2 BLE rediscovery refresh; next offline refresh allowed in %ss",
                int(minimum_refresh_gap - (now - self._last_bluetooth_refresh_request)),
            )
            return
        self._last_bluetooth_refresh_request = now
        # Tie the task to the config entry so unload cancels it.
        self.config_entry.async_create_background_task(
            self.hass,
            self.async_request_refresh(),
            name="obd2_ble_bt_refresh",
        )

    def request_refresh_after_setup(self, *, defer_ble: bool = True) -> None:
        """Start coordinator polling after setup or HA startup completes."""
        if getattr(self, "_obd2_shutdown_done", False) or self._shutdown_requested:
            return
        if defer_ble:
            self.defer_ble_connect_after_startup()
        if self.update_interval is None:
            self.update_interval = self._slow_poll_interval()
        self._mark_car_disconnected("Waiting for OBD2 adapter connection")
        self._mark_connection_state(
            STATE_ADAPTER_VISIBLE if self.ble_found() else STATE_ADAPTER_MISSING
        )
        self.async_set_updated_data(dict(self.data or {}))
        _LOGGER.info("Starting OBD2 BLE coordinator polling after setup")
        self.config_entry.async_create_background_task(
            self.hass,
            self.async_request_refresh(),
            name="obd2_ble_setup_refresh",
        )

    async def async_force_update(self) -> bool:
        """Force an update of the coordinator data by calling the update method directly."""
        try:
            await self._async_update_data()
            if self.car_connected():
                _LOGGER.info("Successfully connected to the car during forced update")
                return True
        except Exception as err:
            self.last_error = f"Error during forced update: {err}"
            _LOGGER.error(f"Error during forced update: {err}")
        return False
