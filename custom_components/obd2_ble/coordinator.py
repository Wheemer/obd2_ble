"""Coordinator for OBD2 BLE."""

import logging
from datetime import timedelta
from typing import Any

from bleak.backends.device import BLEDevice
from elm327_obdii import ProfileConfig
from elm327_obdii._core.can_context import CanContext, context_for_custom_pid
from elm327_obdii._core.elm327_parsing import extract_clean_payload
from elm327_obdii._core.fmt_evaluator import evaluate_fmt
from elm327_obdii.polling import _apply_can_context
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth.api import async_address_present
from homeassistant.components.bluetooth.const import DOMAIN as BLUETOOTH_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConditionError
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from obdii import Command, Connection, Context, Protocol, Response, at_commands
from obdii import __version__ as obdii_version
from obdii import commands as veh_commands
from obdii.basetypes import MISSING

from .const import (
    CONF_CACHED_VALUES,
    CONF_CHARACTERISTIC_UUID_READ,
    CONF_CHARACTERISTIC_UUID_WRITE,
    CONF_FAST_POLL,
    CONF_HW_VERSION,
    CONF_PROTOCOL,
    CONF_SLOW_POLL,
    CONF_XS_POLL,
    DEFAULT_CACHED_VALUES,
    DEFAULT_CHARACTERISTIC_UUID_READ,
    DEFAULT_CHARACTERISTIC_UUID_WRITE,
    DEFAULT_FAST_POLL,
    DEFAULT_SLOW_POLL,
    DEFAULT_XS_POLL,
    DOMAIN,
)
from .obdii.transport_ble import TransportBLE

try:
    from .debug import FAKE_COMMANDS
except ImportError:
    FAKE_COMMANDS: list[Command] = []

_LOGGER = logging.getLogger(__name__)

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
        self.out_of_range = True

        self.transport: TransportBLE | None = None 
        self.api: Connection | None = None
        self.profile = ProfileConfig.from_dict(entry.options.get("profile", {})) if entry.options.get("profile") else ProfileConfig()
        self.active_commands: set[Command] = set()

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

    async def _async_connect_ble(self) -> bool:
        """Connect to the BLE device.

        The obdii library is synchronous and its BLE transport schedules
        coroutines on the HA event loop and waits for them, so every blocking
        call must run in the executor, never on the event loop itself.
        """

        if not self.config_entry or not self.config_entry.unique_id:
            _LOGGER.error("No config entry available for coordinator")
            return False
        address = self.config_entry.unique_id

        ble_device: BLEDevice | None = bluetooth.async_ble_device_from_address(
            self.hass, address, True
        )

        if ble_device is None:
            _LOGGER.warning("Failed to discover device %s via Bluetooth", address)
            return False

        entry_data = dict(self.config_entry.data)

        self.transport = TransportBLE(
            ble_device=ble_device,
            uuid_write=entry_data.get(CONF_CHARACTERISTIC_UUID_WRITE, DEFAULT_CHARACTERISTIC_UUID_WRITE),
            uuid_read=entry_data.get(CONF_CHARACTERISTIC_UUID_READ, DEFAULT_CHARACTERISTIC_UUID_READ),
            loop=self.hass.loop,
        )

        self.api = Connection(
            transport=self.transport,
            auto_connect=False,
            protocol=Protocol(entry_data.get(CONF_PROTOCOL, Protocol.AUTO.value)),
            log_handler=MISSING,
            log_formatter=MISSING,
            log_level=MISSING,
        )

        try:
            await self.hass.async_add_executor_job(self.api.connect)
            hw_version = await self.hass.async_add_executor_job(self.api.query, at_commands.VERSION_ID)
        except Exception as err:
            raise UpdateFailed(f"Error connecting with OBD2: {err}") from err
        if hw_version is not None and hw_version.value is not None and entry_data.get(CONF_HW_VERSION) != hw_version.value:
            entry_data[CONF_HW_VERSION] = hw_version.value
            self.device_info["hw_version"] = hw_version.value
            self.hass.config_entries.async_update_entry(self.config_entry, data=entry_data)

        return True

    async def _async_disconnect(self) -> None:
        """Close the BLE link so the adapter can sleep and the proxy slot is freed."""
        try:
            if self.api is not None and self.api.is_connected():
                await self.hass.async_add_executor_job(self.api.close)
                _LOGGER.debug("Car seems off, BLE connection closed until next poll")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Error while closing BLE connection: %s", err)

    async def async_shutdown(self) -> None:
        """Shutdown coordinator and any connection."""
        _LOGGER.debug("Shutting down BMS (%s)", self.name)
        await super().async_shutdown()
        try:
            if self.api is not None and self.api.is_connected():
                await self.hass.async_add_executor_job(self.api.close)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(f"Error occurred while closing API connection: {err}")
        else:
            _LOGGER.debug("API connection closed successfully")

    def _query_profile_pid(self, pid: Any) -> Response | None:
        """Query and decode one OBDb signal over the existing ELM session."""
        if self.api is None or self.transport is None:
            raise ConnectionError("OBD2 connection is not initialized")

        context = context_for_custom_pid(pid)
        default_context = CanContext()
        _apply_can_context(
            self.transport,
            context,
            self.api,
            previous_context=default_context,
        )
        try:
            command = Command(
                mode=int(pid.mode, 16),
                pid=pid.query,
                expected_bytes=pid.expected_bytes,
                units=pid.unit,
            )
            command.name = f"OBDB_{pid.id}"
            response = self.api.query(command)
            payload = extract_clean_payload(
                response.raw,
                pid.mode,
                query=pid.query,
                can_filter=pid.can_filter,
            )
            if not payload:
                return None
            value = evaluate_fmt(payload, pid.fmt)
            if value is None:
                return None
            return Response(
                context=Context(command, self.api.protocol),
                raw=response.raw,
                value=value,
            )
        finally:
            _apply_can_context(
                self.transport,
                default_context,
                self.api,
                previous_context=context,
            )

    async def _async_update_data(self) -> dict[str, Response]:
        """Update data via library."""

        if not self.config_entry or not self.config_entry.unique_id:
            _LOGGER.error("No config entry available for coordinator")
            return {}

        _LOGGER.debug("Check if the device is still available")
        available = async_address_present(self.hass, self.config_entry.unique_id, connectable=True)
        if not available:
            self.out_of_range = True
            await self._async_disconnect()
            _LOGGER.debug("Car out of range? Switch to extra slow polling")
            self.update_interval = timedelta(seconds=self.config_entry.options.get(CONF_XS_POLL, DEFAULT_XS_POLL))
            _LOGGER.debug(
                "Car out of range? Switch to ultra slow polling: interval = %s",
                self.update_interval,
            )
            if self.config_entry.options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES):
                return self._cache_data
            return {}
        
        self.out_of_range = False
        if self.api is None and not await self._async_connect_ble():
            return {}

        assert self.api is not None, "API should be initialized at this point"
        _LOGGER.debug("Device is available, check if connected")
        if not self.api.is_connected():
            try:
                _LOGGER.info("Device is available but not connected, attempt to connect")
                # Use a fresh BLEDevice, the best proxy/adapter may have changed.
                if self.transport is not None and (
                    ble_device := bluetooth.async_ble_device_from_address(
                        self.hass, self.config_entry.unique_id, True
                    )
                ):
                    self.transport._ble_device = ble_device
                await self.hass.async_add_executor_job(self.api.connect)
                if not self.api.is_connected():
                    raise UpdateFailed("No connection to OBD2 after connect attempt")
            except Exception as err:  # noqa: BLE001
                raise UpdateFailed(f"Error connecting with OBD2: {err}")

        _LOGGER.debug("Device is connected, proceed to query data")
        try:
            self._last_fetch_successful = False
            new_data: dict[str, Response] = {}
            profile_pids = {
                f"OBDB_{pid.id}": pid for pid in self.profile.custom_pids
            }
            for command in self.active_commands:
                if command is None:
                    _LOGGER.warning("Skipping invalid command: %s", command)
                    continue
                try:
                    _LOGGER.debug("Querying OBD2 for command %s", command)
                    if profile_pid := profile_pids.get(command.name):
                        response = await self.hass.async_add_executor_job(
                            self._query_profile_pid, profile_pid
                        )
                    else:
                        response = await self.hass.async_add_executor_job(
                            self.api.query, command
                        )
                    _LOGGER.debug("Received response for command %s: %s", command, response)
                    if response is not None and response.value is not None:
                        new_data[str(command)] = response
                    else:
                        _LOGGER.warning("Received empty response for command %s", command)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error(f"Error occurred while querying command {command}: {err}")
            if len(new_data) == 0:
                self.update_interval = timedelta(seconds=self.config_entry.options.get(CONF_SLOW_POLL, DEFAULT_SLOW_POLL))
                _LOGGER.debug(
                    "Car is probably off, switch to slow polling: interval = %s",
                    self.update_interval,
                )
                await self._async_disconnect()
            else:
                self._last_fetch_successful = True
                self.update_interval = timedelta(seconds=self.config_entry.options.get(CONF_FAST_POLL, DEFAULT_FAST_POLL))
                _LOGGER.debug(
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

        # The regular update closes the link while no data comes back (e.g.
        # no commands selected yet), so (re)connect here when needed.
        try:
            if self.api is None:
                await self._async_connect_ble()
            elif not self.api.is_connected():
                await self.hass.async_add_executor_job(self.api.connect)
        except Exception as err:
            raise UpdateFailed(f"Error connecting with OBD2: {err}") from err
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
            except Exception:  # noqa: BLE001
                _LOGGER.warning(f"Failed to query supported PIDs for command {veh_commands[1][cmd]}")

        _LOGGER.info(f"Supported PIDs: {self._supported_pids}")
        _LOGGER.info(f"Supported Commands: {self._supported_cmds}")

        return self._supported_pids, self._supported_cmds
    
    def ble_found(self) -> bool:
        if not self.config_entry or not self.config_entry.unique_id:
            return False
        address = self.config_entry.unique_id
        ble_device: BLEDevice | None = bluetooth.async_ble_device_from_address(
            self.hass, address, True
        )
        return ble_device is not None

    def ble_connected(self) -> bool:
        return self.api.is_connected() if self.api else False

    def car_connected(self) -> bool:
        return self._last_fetch_successful and self.ble_connected()

    async def async_force_update(self) -> bool:
        """Force an update of the coordinator data by calling the update method directly."""
        try:
            await self._async_update_data()
            if self.car_connected():
                _LOGGER.info("Successfully connected to the car during forced update")
                return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.error(f"Error during forced update: {err}")
        return False
