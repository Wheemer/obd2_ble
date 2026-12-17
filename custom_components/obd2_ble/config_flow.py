"""Adds config flow for OBD2 BLE."""

import logging
from typing import Any

try:
    from bluetooth_data_tools import human_readable_name # type: ignore
except ImportError:  # pragma: no cover - fallback for missing dependency
    def human_readable_name(_manufacturer: str | None, name: str | None, address: str):
        """Fallback if bluetooth_data_tools is unavailable."""
        return name or address
import voluptuous as vol

from bleak.backends.device import BLEDevice
from bleak.backends.characteristic import BleakGATTCharacteristic

from obdii import Command
from obdii.protocol import Protocol

from homeassistant import config_entries
from homeassistant.components.bluetooth import (
    BluetoothServiceInfoBleak,
    async_ble_device_from_address,
    async_discovered_service_info,
)
from homeassistant.const import CONF_ADDRESS
from homeassistant.core import callback
from homeassistant.helpers import device_registry, selector
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.helpers.update_coordinator import UpdateFailed

from . import Obd2BleConfigEntry
from .const import (
    DOMAIN,
    CONF_AUTO_CONFIGURE,
    CONF_CHARACTERISTIC_UUID_READ,
    CONF_CHARACTERISTIC_UUID_WRITE,
    CONF_PROTOCOL,
    DEFAULT_CHARACTERISTIC_UUID_READ,
    DEFAULT_CHARACTERISTIC_UUID_WRITE,

    CONF_CACHED_VALUES,
    CONF_FAST_POLL,
    CONF_SLOW_POLL,
    CONF_XS_POLL,
    CONF_BLE_TIMEOUT,
    CONF_TORQUE_BACKFEED_BEARER_TOKEN,
    CONF_TORQUE_BACKFEED_ENABLED,
    CONF_TORQUE_BACKFEED_INTERVAL,
    CONF_TORQUE_BACKFEED_URL,
    CONF_TORQUE_BACKFEED_USER_EMAIL,
    CONF_TORQUE_BACKFEED_VEHICLE_ID,
    DEFAULT_CACHED_VALUES,
    DEFAULT_FAST_POLL,
    DEFAULT_SLOW_POLL,
    DEFAULT_XS_POLL,
    DEFAULT_BLE_TIMEOUT,
    DEFAULT_TORQUE_BACKFEED_INTERVAL,

    CONF_COMMANDS,
    CONF_COMMAND,
    CONF_ICON,
    CONF_UNIT,
    CONF_DEVICE_CLASS,
    CONF_STATE_CLASS,
    REMOVED_COMMAND_NAMES,
)
from .obdii.transport_ble import TransportBLE
from .obdii.transport_ble_identifiers import (
    AVAILABLE_OBD2_CLASSES,
    BaseOBD2,
    advertisement_matches,
)
from .enhanced_commands import available_enhanced_commands, command_label, get_command
from .command_options import command_configs_from_options
from .sensor import get_list_of_units, propose_icon_from_command, propose_sensor_device_class, propose_sensor_state_class

_LOGGER = logging.getLogger(__name__)


def _characteristic_label(characteristic: BleakGATTCharacteristic) -> str:
    """Return a stable label for a BLE characteristic option."""
    handle = getattr(characteristic, "handle", "unknown")
    properties = ", ".join(characteristic.properties) or "no properties"
    return (
        f"{characteristic.description} {characteristic.uuid.split('-')[0]} "
        f"(handle {handle}; {properties})"
    )


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow handler."""

    VERSION = 2

    def __init__(self) -> None:
        """Initialize."""
        self._errors = {}
        self._discovery_info: BluetoothServiceInfoBleak | None = None
        self._discovered_devices: dict[str, BluetoothServiceInfoBleak] = {}
        self._characteristic_uuid_read: str = DEFAULT_CHARACTERISTIC_UUID_READ
        self._characteristic_uuid_write: str = DEFAULT_CHARACTERISTIC_UUID_WRITE
        self._protocol: int = Protocol.AUTO.value
        self._transport: TransportBLE | None = None

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: Obd2BleConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the options flow."""
        return Obd2BleOptionsFlowHandler()

    async def _async_device_supported(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> type[BaseOBD2] | None:
        """Check if device is supported by an available OBD2 BLE class."""
        for obd2_class in AVAILABLE_OBD2_CLASSES:
            if any(
                advertisement_matches(matcher, discovery_info.advertisement, discovery_info.address)
                for matcher in obd2_class.matcher_dict_list()
            ):
                _LOGGER.debug(
                    "Device %s (%s) detected as '%s'",
                    discovery_info.name,
                    device_registry.format_mac(discovery_info.address),
                    # obd2_class.obd2_id(),
                    obd2_class.__name__,
                )
                return obd2_class
        return None

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> config_entries.ConfigFlowResult:
        """Handle the bluetooth discovery step."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        # if not (obd2_class := await self._async_device_supported(discovery_info)):
        if not (await self._async_device_supported(discovery_info)):
            return self.async_abort(reason="not_supported")

        self._discovery_info = discovery_info
        self.context["title_placeholders"] = {
            "name": human_readable_name(
                None, discovery_info.name, discovery_info.address
            )
        }
        return await self.async_step_user()

    async def async_step_user(self, user_input: dict | None = None) -> config_entries.ConfigFlowResult:
        """Handle the user step to pick discovered device."""
        errors: dict[str, str] = {}

        if user_input is not None:
            auto_configured = False
            self._discovery_info = self._discovered_devices[user_input[CONF_ADDRESS]]
            await self.async_set_unique_id(
                self._discovery_info.address, raise_on_progress=False
            )
            self._abort_if_unique_id_configured()

            if user_input.get(CONF_AUTO_CONFIGURE, True):
                if obdii_dev := await self._async_device_supported(self._discovery_info):
                    _LOGGER.debug("Auto-configuring device %s using class %s", self._discovery_info.name, obdii_dev.__name__)
                    self._characteristic_uuid_read = obdii_dev.uuid_rx()
                    self._characteristic_uuid_write = obdii_dev.uuid_tx()
                    auto_configured = True
                else:
                    _LOGGER.warning("Device %s does not match any known OBD2 classes, auto-configuration may fail", self._discovery_info.name)

            ble_device: BLEDevice | None = async_ble_device_from_address(
                self.hass, self._discovery_info.address, True
            )
            if ble_device is None:
                errors["base"] = "device_not_found"
            else:
                self._transport = TransportBLE(
                    ble_device=ble_device,
                    uuid_write=self._characteristic_uuid_write,
                    uuid_read=self._characteristic_uuid_read,
                    loop=self.hass.loop,
                )
                try:
                    await self._transport.async_connect()
                except Exception as err:
                    _LOGGER.warning(
                        "Failed to connect to %s during setup: %s",
                        self._discovery_info.name,
                        err,
                    )
                    errors["base"] = "cannot_connect"
                else:
                    if auto_configured:
                        await self._transport.async_close()
                        return self._async_create_obd2_entry()
                    return await self.async_step_connection()


        if discovery := self._discovery_info:
            self._discovered_devices[discovery.address] = discovery
        else:
            current_addresses = self._async_current_ids()
            for discovery in async_discovered_service_info(self.hass):
                if (
                    discovery.address in current_addresses
                    or discovery.address in self._discovered_devices
                    or not (await self._async_device_supported(discovery))
                ):
                    continue
                self._discovered_devices[discovery.address] = discovery

        if not self._discovered_devices:
            return self.async_abort(reason="no_unconfigured_devices")

        data_schema = vol.Schema(
            {
                vol.Required(CONF_ADDRESS): vol.In(
                    {
                        service_info.address: f"{service_info.name} ({service_info.address})"
                        for service_info in self._discovered_devices.values()
                    }
                ),
                vol.Required(
                    CONF_AUTO_CONFIGURE, default=True
                ): bool,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=data_schema,
            errors=errors,
        )

    def _async_create_obd2_entry(self) -> config_entries.ConfigFlowResult:
        """Create a config entry with the selected BLE connection settings."""
        assert self._discovery_info is not None, "Discovery info should have been set by now"
        return self.async_create_entry(
            title=self._discovery_info.name,
            data={
                CONF_ADDRESS: self._discovery_info.address,
                CONF_CHARACTERISTIC_UUID_READ: self._characteristic_uuid_read,
                CONF_CHARACTERISTIC_UUID_WRITE: self._characteristic_uuid_write,
                CONF_PROTOCOL: self._protocol,
            },
        )

    async def async_step_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Manage the options."""
        # if not self.options:
        #     self.options = dict(self.config_entry.options)

        if user_input is not None:
            self._characteristic_uuid_read = user_input[CONF_CHARACTERISTIC_UUID_READ]
            self._characteristic_uuid_write = user_input[CONF_CHARACTERISTIC_UUID_WRITE]
            self._protocol = int(user_input[CONF_PROTOCOL])
            if self._transport is not None and self._transport.is_connected():
                await self._transport.async_close()

            if self.source == config_entries.SOURCE_RECONFIGURE:
                reconfigure_entry = self._get_reconfigure_entry()
                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data={
                        **reconfigure_entry.data,
                        CONF_CHARACTERISTIC_UUID_READ: self._characteristic_uuid_read,
                        CONF_CHARACTERISTIC_UUID_WRITE: self._characteristic_uuid_write,
                        CONF_PROTOCOL: self._protocol,
                    },
                )

            return self._async_create_obd2_entry()

        assert self._transport is not None and self._transport.is_connected(), "Transport should have been initialized and connected by now"
        characteristics: list[BleakGATTCharacteristic] = []
        for service in self._transport.get_service_collection():
            characteristics.extend(service.characteristics)
        if not characteristics:
            raise ValueError("No characteristics found")

        return self.async_show_form(
            step_id="connection",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_CHARACTERISTIC_UUID_READ, default=self._characteristic_uuid_read): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": characteristic.uuid,
                                    "label": _characteristic_label(characteristic)
                                } for characteristic in characteristics],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            translation_key="ble_read_characteristics",
                        )
                    ),
                    vol.Required(CONF_CHARACTERISTIC_UUID_WRITE, default=self._characteristic_uuid_write): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": characteristic.uuid,
                                    "label": _characteristic_label(characteristic)
                                } for characteristic in characteristics],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            translation_key="ble_write_characteristics",
                        )
                    ),
                    vol.Required(CONF_PROTOCOL, default=str(self._protocol)): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": str(protocol.value),
                                    "label": f"{protocol.name} ({protocol.value})"
                                } for protocol in Protocol if protocol != Protocol.UNKNOWN],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            translation_key="obdii_protocol",
                        ),
                    ),
                }
            )
        )

    async def async_step_reconfigure(self, user_input: dict | None = None) -> config_entries.ConfigFlowResult:
        self._transport = self._get_reconfigure_entry().runtime_data.transport
        assert self._transport is not None, "Transport should have been initialized by now"
        if not self._transport.is_connected():
            await self._transport.async_connect()
        self._characteristic_uuid_read = self._get_reconfigure_entry().data.get(CONF_CHARACTERISTIC_UUID_READ, DEFAULT_CHARACTERISTIC_UUID_READ)
        self._characteristic_uuid_write = self._get_reconfigure_entry().data.get(CONF_CHARACTERISTIC_UUID_WRITE, DEFAULT_CHARACTERISTIC_UUID_WRITE)
        self._protocol = self._get_reconfigure_entry().data.get(CONF_PROTOCOL, Protocol.AUTO.value)
        return await self.async_step_connection(user_input)

    @callback
    def async_remove(self) -> None:
        """Handle flow removal/cancellation."""
        if self._transport and self._transport.is_connected():
            _LOGGER.debug("Config flow cancelled/removed. Forcing BLE disconnect.")
            self._transport.close()
        super().async_remove()

class Obd2BleOptionsFlowHandler(config_entries.OptionsFlowWithReload):
    """Config flow options handler for obd2_ble."""

    def __init__(self) -> None:
        """Initialize options flow."""
        self._options: dict = {}
        self._selected_commands: list[Command] = []
        self._configured_commands: list[dict[str, str | None]] = []

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """First step: Display the built-in option menu selection."""
        if not self._options:
            self._options = dict(self.config_entry.options)

        return self.async_show_menu(
            step_id="init",
            menu_options=["polling", "commands_select", "torque_backfeed"],
        )

    async def async_step_polling(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle polling interval setup options form."""

        if user_input is not None:
            self._options.update(user_input)
            return self.async_create_entry(
                title=self.config_entry.data.get(CONF_ADDRESS),
                data=self._options,
            )

        return self.async_show_form(
            step_id="polling",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_CACHED_VALUES, default=self._options.get(CONF_CACHED_VALUES, DEFAULT_CACHED_VALUES)
                    ): bool,
                    vol.Required(
                        CONF_FAST_POLL, default=self._options.get(CONF_FAST_POLL, DEFAULT_FAST_POLL)
                    ): int,
                    vol.Required(
                        CONF_SLOW_POLL, default=self._options.get(CONF_SLOW_POLL, DEFAULT_SLOW_POLL)
                    ): int,
                    vol.Required(
                        CONF_XS_POLL, default=self._options.get(CONF_XS_POLL, DEFAULT_XS_POLL)
                    ): int,
                    vol.Required(
                        CONF_BLE_TIMEOUT,
                        default=self._options.get(CONF_BLE_TIMEOUT, DEFAULT_BLE_TIMEOUT),
                    ): vol.All(vol.Coerce(int), vol.Range(min=4, max=15)),
                }
            ),
        )

    async def async_step_torque_backfeed(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle Torque-compatible backfeed setup."""

        if user_input is not None:
            self._options.update(user_input)
            if not self._options.get(CONF_TORQUE_BACKFEED_ENABLED):
                self._options.pop(CONF_TORQUE_BACKFEED_BEARER_TOKEN, None)
            return self.async_create_entry(
                title=self.config_entry.data.get(CONF_ADDRESS),
                data=self._options,
            )

        return self.async_show_form(
            step_id="torque_backfeed",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_TORQUE_BACKFEED_ENABLED,
                        default=self._options.get(CONF_TORQUE_BACKFEED_ENABLED, False),
                    ): bool,
                    vol.Optional(
                        CONF_TORQUE_BACKFEED_URL,
                        default=self._options.get(CONF_TORQUE_BACKFEED_URL, ""),
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.URL)
                    ),
                    vol.Optional(
                        CONF_TORQUE_BACKFEED_USER_EMAIL,
                        default=self._options.get(CONF_TORQUE_BACKFEED_USER_EMAIL, ""),
                    ): selector.TextSelector(),
                    vol.Optional(
                        CONF_TORQUE_BACKFEED_VEHICLE_ID,
                        default=self._options.get(CONF_TORQUE_BACKFEED_VEHICLE_ID, ""),
                    ): selector.TextSelector(),
                    vol.Optional(
                        CONF_TORQUE_BACKFEED_BEARER_TOKEN,
                        default=self._options.get(CONF_TORQUE_BACKFEED_BEARER_TOKEN, ""),
                    ): selector.TextSelector(
                        selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                    ),
                    vol.Required(
                        CONF_TORQUE_BACKFEED_INTERVAL,
                        default=self._options.get(
                            CONF_TORQUE_BACKFEED_INTERVAL,
                            DEFAULT_TORQUE_BACKFEED_INTERVAL,
                        ),
                    ): vol.All(vol.Coerce(int), vol.Range(min=0, max=60)),
                }
            ),
        )

    async def async_step_commands_select(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle choosing which commands should be loaded."""

        if user_input is not None:
            self._options[CONF_COMMANDS] = [
                {CONF_COMMAND: command_name}
                for command_name in user_input[CONF_COMMANDS]
                if command_name not in REMOVED_COMMAND_NAMES
            ]
            return self.async_create_entry(
                title=self.config_entry.data.get(CONF_ADDRESS),
                data=self._options,
            )

        try:
            _, commands = await self.config_entry.runtime_data.async_get_all_pid_commands(force_refresh=True)
        except UpdateFailed as err:
            _LOGGER.warning("Could not refresh supported OBD commands: %s", err)
            commands = []
        if pre_configured := command_configs_from_options(self._options):
            for cmd in pre_configured:
                try:
                    commands.append(get_command(cmd[CONF_COMMAND]))
                except KeyError:
                    _LOGGER.warning("Configured command %s is no longer available", cmd[CONF_COMMAND])
        commands = list(set(commands) | set(available_enhanced_commands()))
        commands = sorted(commands, key=lambda cmd: (cmd.name, cmd.mode, cmd.pid))

        return self.async_show_form(
            step_id="commands_select",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_COMMANDS, default=[cmd[CONF_COMMAND] for cmd in self._options.get(CONF_COMMANDS, [])]): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": command.name,
                                    "label": f"{command_label(command)} ({command.mode} {command.pid})"
                                } for command in commands],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                            translation_key="commands",
                            multiple=True,
                        )
                    ),
                }
            ),
        )

    async def async_step_commands_config(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:

        if user_input is not None:
            self._configured_commands.append(
                {
                    CONF_COMMAND: self._command.name,
                    CONF_ICON: user_input.get(CONF_ICON),
                    CONF_UNIT: user_input.get(CONF_UNIT),
                    CONF_DEVICE_CLASS: user_input.get(CONF_DEVICE_CLASS),
                    CONF_STATE_CLASS: user_input.get(CONF_STATE_CLASS),
                }
            )

            if len(self._selected_commands) == 0:
                self._options[CONF_COMMANDS] = self._configured_commands
                return self.async_create_entry(
                    title=self.config_entry.data.get(CONF_ADDRESS),
                    data=self._options,
            )

        assert len(self._selected_commands) != 0, "Should not have gotten to here if no commands are selected"
        self._command = self._selected_commands.pop(0)
        previous_config = next((cmd_config for cmd_config in self._options.get(CONF_COMMANDS, []) if cmd_config[CONF_COMMAND] == self._command.name), None)

        return self.async_show_form(
            step_id="commands_config",
            description_placeholders={
                "command_name": command_label(self._command)
            },
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_ICON,
                        default=previous_config.get(CONF_ICON) if previous_config
                                else propose_icon_from_command(self._command),
                    ): selector.IconSelector(),
                    vol.Optional(
                        CONF_UNIT,
                        default=previous_config.get(CONF_UNIT) if previous_config 
                                else get_list_of_units(self._command)[0] if get_list_of_units(self._command)
                                else None,
                    ): vol.Any(None, selector.TextSelector()),
                    vol.Optional(
                        CONF_DEVICE_CLASS,
                        default=previous_config.get(CONF_DEVICE_CLASS) if previous_config
                                else propose_sensor_device_class(self._command)
                                or None,
                    ): vol.Any(None, selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": dev_cls.value,
                                    "label": f"{dev_cls.name.replace('_', ' ').title()}"
                                } for dev_cls in SensorDeviceClass],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        ),
                    )),
                    vol.Optional(
                        CONF_STATE_CLASS,
                        default=previous_config.get(CONF_STATE_CLASS) if previous_config
                                else propose_sensor_state_class(self._command)
                                or None,
                    ): vol.Any(None, selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=[
                                {
                                    "value": state_cls.value,
                                    "label": f"{state_cls.name.replace('_', ' ').title()}"
                                } for state_cls in SensorStateClass],
                            mode=selector.SelectSelectorMode.DROPDOWN,
                        ),
                    )),
                }
            ),
        )
