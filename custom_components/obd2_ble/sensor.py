"""Sensor platform for OBD2 BLE."""

import logging
from collections.abc import Callable, Iterable, Mapping
from numbers import Real
from typing import Any

from obdii import Command, Response

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from . import Obd2BleConfigEntry
from .const import (
    CONF_COMMAND,
    CONF_ICON,
    CONF_UNIT,
    CONF_DEVICE_CLASS,
    CONF_STATE_CLASS,
    CONF_CREATE_VEHICLE_ENTITIES,
    DEFAULT_CREATE_VEHICLE_ENTITIES,
    ICON_KEYWORDS,
    REMOVED_COMMAND_NAMES,
)
from .command_options import command_configs_from_options
from .coordinator import Obd2BleDataUpdateCoordinator
from .enhanced_commands import command_label, get_command
from .entity import ObdBleEntity

_LOGGER = logging.getLogger(__name__)

COMMAND_ICONS: dict[str, str] = {
    "ENGINE_SPEED": "mdi:engine",
    "VEHICLE_SPEED": "mdi:speedometer",
    "ENGINE_LOAD": "mdi:gauge",
    "THROTTLE_POSITION": "mdi:gauge",
    "INTAKE_AIR_TEMP": "mdi:thermometer",
    "ENGINE_COOLANT_TEMP": "mdi:thermometer-water",
    "FUEL_LEVEL": "mdi:gas-station",
    "VEHICLE_VOLTAGE": "mdi:car-battery",
    "ENGINE_RUN_TIME": "mdi:timer-outline",
    "HONDA_ATF_TEMP": "mdi:thermometer",
}

OFFLINE_ZERO_COMMANDS = {
    "ENGINE_SPEED",
    "VEHICLE_SPEED",
    "ENGINE_LOAD",
    "THROTTLE_POSITION",
    "ENGINE_RUN_TIME",
}

KEEP_DIAGNOSTIC_SENSOR_KEYS = {
    "connection_state",
    "last_error",
    "phone_gate_last_event",
}


def _create_vehicle_entities(entry: Obd2BleConfigEntry) -> bool:
    """Return whether OBD2 BLE should expose local vehicle-data sensors."""
    return bool(
        entry.options.get(
            CONF_CREATE_VEHICLE_ENTITIES,
            DEFAULT_CREATE_VEHICLE_ENTITIES,
        )
    )


def propose_icon_from_command(command: Command) -> str:
    """Propose an mdi icon string by checking token suffixes backwards."""
    if command.name in COMMAND_ICONS:
        return COMMAND_ICONS[command.name]
    tokens = command.name.lower().split("_")
    # Iterate backwards so the modifier (like 'speed' or 'temp') wins over 'engine'
    for token in tokens[::-1]:
        if token in ICON_KEYWORDS:
            return ICON_KEYWORDS[token]
    return "mdi:car-diagnostic"


def propose_sensor_state_class(command: Command) -> SensorStateClass | None:
    """Analyze OBD2 metrics using normalized unit collections."""

    if isinstance(command.units, Iterable) and not isinstance(command.units, (str, bytes)):
        raw_units = list(command.units)
    else:
        raw_units = [command.units]
    primary_unit = raw_units[0] if raw_units else None
    tokens = command.name.lower().split("_")
    last_token = tokens[-1] if tokens else ""

    if primary_unit is None or primary_unit in ("string", "bool"):
        return None
    elif last_token in ("count", "distance", "odometer"):
        return SensorStateClass.TOTAL_INCREASING
    return SensorStateClass.MEASUREMENT


def get_list_of_units(command: Command) -> list[str]:
    if isinstance(command.units, Iterable) and not isinstance(command.units, (str, bytes)):
        return list(command.units)
    elif command.units is not None:
        return [str(command.units)]
    else:
        return []


def _primary_unit(command: Command) -> str | None:
    units = get_list_of_units(command)
    return units[0] if units else None


def _suggested_display_precision(command: Command) -> int | None:
    unit = _primary_unit(command)
    if unit is None or unit in ("string", "bool"):
        return None
    if unit in ("%", "°C", "V", "v"):
        return 2
    if unit in ("rpm", "km/h", "mph", "s", "seconds"):
        return 0
    return 2


def _rounded_native_value(value: Any, precision: int | None) -> Any:
    if precision is None or isinstance(value, bool):
        return value
    if isinstance(value, Real):
        return round(value, precision)
    return value


def propose_sensor_device_class(command: Command) -> SensorDeviceClass | None:
    """Analyze OBD2 metrics using normalized unit collections."""

    if isinstance(command.units, Iterable) and not isinstance(command.units, (str, bytes)):
        raw_units = list(command.units)
    else:
        raw_units = [command.units]
    primary_unit = raw_units[0] if raw_units else None
    tokens = command.name.lower().split("_")

    # Engine RPM contains the token "speed" but must never use SPEED device class.
    if command.name == "ENGINE_SPEED" or primary_unit == "rpm":
        return None
    if primary_unit == "°C":
        return SensorDeviceClass.TEMPERATURE
    elif primary_unit in ("kPa", "bar", "psi"):
        return SensorDeviceClass.PRESSURE
    elif primary_unit in ("V", "v"):
        return SensorDeviceClass.VOLTAGE
    elif command.name == "VEHICLE_SPEED" or primary_unit in ("km/h", "mph"):
        return SensorDeviceClass.SPEED
    elif primary_unit in ("s", "seconds", "min", "h"):
        return SensorDeviceClass.DURATION
    elif "temp" in tokens or "temperature" in tokens:
        return SensorDeviceClass.TEMPERATURE
    elif "velocity" in tokens or (
        "speed" in tokens and "engine" not in tokens
    ):
        return SensorDeviceClass.SPEED
    return None


class Obd2BleSensorEntityConfig:
    def __init__(self, command: Command, name: str|None=None, icon: str|None=None, unit: str|None=None, **kwargs) -> None:
        self.command = command
        suggested_display_precision = kwargs.pop(
            "suggested_display_precision",
            _suggested_display_precision(command),
        )
        self.description = SensorEntityDescription(
            key=command.name,
            name=name or command_label(command),
            icon=icon or propose_icon_from_command(command),
            native_unit_of_measurement=unit or _primary_unit(command),
            suggested_display_precision=suggested_display_precision,
            device_class=kwargs.pop("device_class", None) or propose_sensor_device_class(command),
            state_class=kwargs.pop("state_class", None) or propose_sensor_state_class(command),
            **kwargs,
        )


class Obd2BleDiagnosticSensorEntityConfig:
    def __init__(
        self,
        key: str,
        name: str,
        value_fn: Callable[[], Any],
        attributes_fn: Callable[[], Mapping[str, Any] | None] | None = None,
        icon: str | None = None,
        unit: str | None = None,
        **kwargs,
    ) -> None:
        self.key = key
        self.value_fn = value_fn
        self.attributes_fn = attributes_fn
        self.description = SensorEntityDescription(
            key=key,
            name=name,
            icon=icon,
            native_unit_of_measurement=unit,
            entity_category=EntityCategory.DIAGNOSTIC,
            **kwargs,
        )


def _state_safe_text(value: Any) -> Any:
    """Keep text sensor states inside Home Assistant's 255-character limit."""
    if not isinstance(value, str) or len(value) <= 255:
        return value
    return f"{value[:252]}..."


def _phone_gate_last_event_state(coordinator: Obd2BleDataUpdateCoordinator) -> str | None:
    event = coordinator.phone_gate_last_event.get("event")
    if event:
        return str(event)
    if coordinator.phone_gate_last_event_at is not None:
        return "unknown"
    return None


def _phone_gate_last_event_attributes(
    coordinator: Obd2BleDataUpdateCoordinator,
) -> Mapping[str, Any] | None:
    if not coordinator.phone_gate_last_event:
        return None
    return dict(coordinator.phone_gate_last_event)


async def async_setup_entry(
    hass: HomeAssistant, entry: Obd2BleConfigEntry, async_add_entities
):
    """Set up sensor platform."""

    command_configs = command_configs_from_options(entry.options)
    _LOGGER.debug("Configured commands %s", command_configs)

    active_command_names: set[str] = set()
    sensor_commands: list[Obd2BleSensorEntityConfig] = []
    for command_config in command_configs:
        command_name = command_config.get(CONF_COMMAND)
        if command_name in REMOVED_COMMAND_NAMES:
            _LOGGER.debug("Skipping retired OBD2 command %s", command_name)
            continue
        try:
            command = get_command(command_name)
        except KeyError:
            _LOGGER.error("Command %s not found in obdii.commands, skipping", command_name)
        else:
            active_command_names.add(command.name)
            sensor_commands.append(Obd2BleSensorEntityConfig(
                command=command,
                icon=command_config.get(CONF_ICON) or None,
                unit=command_config.get(CONF_UNIT) or None,
                device_class=command_config.get(CONF_DEVICE_CLASS) or None,
                state_class=command_config.get(CONF_STATE_CLASS) or None,
            ))

    ent_reg = entity_registry.async_get(hass)
    existing_registry_entries = entity_registry.async_entries_for_config_entry(ent_reg, entry.entry_id)
    _LOGGER.debug("Existing registry entries for this config entry: %s", existing_registry_entries)
    create_vehicle_entities = _create_vehicle_entities(entry)
    for registered_entity in existing_registry_entries:
        unique_id = registered_entity.unique_id
        if not unique_id:
            continue
        if not create_vehicle_entities and "-sensor-" in unique_id:
            _LOGGER.info(
                "Evicting OBD2 BLE local vehicle sensor in backfeed mode: %s",
                registered_entity.entity_id,
            )
            ent_reg.async_remove(registered_entity.entity_id)
            continue
        if "-diagnostic_sensor-" in unique_id:
            key = unique_id.rsplit("-diagnostic_sensor-", 1)[-1]
            if key not in KEEP_DIAGNOSTIC_SENSOR_KEYS:
                _LOGGER.info(
                    "Evicting redundant diagnostic sensor: %s",
                    registered_entity.entity_id,
                )
                ent_reg.async_remove(registered_entity.entity_id)
            continue
        # Unique ID signature from entity.py: f"{address}-sensor-{command.name}"
        unique_id_parts = unique_id.split("-sensor-")
        if len(unique_id_parts) < 2:
            continue
        registered_command_name = unique_id_parts[1]
        # If the tracking metric is not present in user options anymore, purge it entirely!
        if registered_command_name not in active_command_names:
            _LOGGER.info("Evicting unselected tracking sensor: %s", registered_entity.entity_id)
            ent_reg.async_remove(registered_entity.entity_id)

    coordinator = entry.runtime_data
    entities = []
    if create_vehicle_entities:
        entities.extend(
            ObdBleSensor(coordinator, entry, sensor)
            for sensor in sensor_commands
        )
    else:
        _LOGGER.info("Backfeed mode enabled; skipping local OBD2 BLE vehicle sensors")
    entities.extend(
        [
            ObdBleDiagnosticSensor(
                coordinator,
                entry,
                Obd2BleDiagnosticSensorEntityConfig(
                    key="connection_state",
                    name="Connection state",
                    value_fn=coordinator.connection_state_value,
                    icon="mdi:car-connected",
                ),
            ),
            ObdBleDiagnosticSensor(
                coordinator,
                entry,
                Obd2BleDiagnosticSensorEntityConfig(
                    key="last_error",
                    name="Last error",
                    value_fn=lambda: coordinator.last_error,
                    icon="mdi:alert-circle-outline",
                    entity_registry_enabled_default=False,
                ),
            ),
            ObdBleDiagnosticSensor(
                coordinator,
                entry,
                Obd2BleDiagnosticSensorEntityConfig(
                    key="phone_gate_last_event",
                    name="Phone gate last event",
                    value_fn=lambda: _phone_gate_last_event_state(coordinator),
                    attributes_fn=lambda: _phone_gate_last_event_attributes(coordinator),
                    icon="mdi:cellphone-cog",
                ),
            ),
        ]
    )
    async_add_entities(entities)

class ObdBleSensor(ObdBleEntity, SensorEntity):
    """Config entry for obd2_ble sensors."""

    def __init__(
        self,
        coordinator: Obd2BleDataUpdateCoordinator,
        config_entry,
        config: Obd2BleSensorEntityConfig,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, config_entry, config.command, "sensor")
        self._config = config
        self.entity_description = config.description
        # self._description = config.description
        # self._attr_name = f"{NAME} {config.description.name}"
        # self._attr_device_class = config.description.device_class
        # self._attr_native_unit_of_measurement = config.description.native_unit_of_measurement
        # self._attr_state_class = config.description.state_class

    # async def async_update(self) -> None:
    def _handle_coordinator_update(self) -> None:
        try:
            if self.coordinator.data is None:
                _LOGGER.debug("No coordinator data available for sensor %s", str(self._command))
                self._attr_available = False
                self._attr_native_value = None
                super()._handle_coordinator_update()
                return
            if not self.coordinator.car_connected():
                if self._command.name in OFFLINE_ZERO_COMMANDS:
                    self._attr_available = True
                    self._attr_native_value = 0
                else:
                    self._attr_available = False
                    self._attr_native_value = None
                super()._handle_coordinator_update()
                return
            data: Response | None = self.coordinator.data.get(self._command.name)
            _LOGGER.debug("Updating sensor %s with data: %s", self._command.name, data)
        except Exception as ex:
            _LOGGER.error(f"Error updating sensor {str(self._command)}: {ex}")
            self._attr_available = False
            self._attr_native_value = None
        else:
            if data is None:
                _LOGGER.debug("No data available for sensor %s", str(self._command))
                self._attr_available = False
                self._attr_native_value = None
            elif isinstance(data, Response):
                if isinstance(data.value, (list, tuple, dict)):
                    _LOGGER.debug(
                        "Skipping non-scalar value for sensor %s: %r",
                        self._command.name,
                        data.value,
                    )
                    self._attr_available = False
                    self._attr_native_value = None
                else:
                    self._attr_available = True
                    self._attr_native_value = _rounded_native_value(
                        data.value,
                        self.entity_description.suggested_display_precision,
                    )

        super()._handle_coordinator_update()


class ObdBleDiagnosticSensor(CoordinatorEntity[Obd2BleDataUpdateCoordinator], SensorEntity):
    """Diagnostic sensor for the OBD2 BLE coordinator."""

    def __init__(
        self,
        coordinator: Obd2BleDataUpdateCoordinator,
        config_entry,
        config: Obd2BleDiagnosticSensorEntityConfig,
    ) -> None:
        """Initialize the diagnostic sensor."""
        super().__init__(coordinator)
        self._config = config
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{config_entry.unique_id}-diagnostic_sensor-{config.key}"
        self.entity_description = config.description

    def _handle_coordinator_update(self) -> None:
        value = self._config.value_fn()
        self._attr_native_value = _state_safe_text(value)
        attributes = (
            dict(self._config.attributes_fn() or {})
            if self._config.attributes_fn is not None
            else {}
        )
        if isinstance(value, str) and len(value) > 255:
            attributes["full_value"] = value
        if attributes:
            self._attr_extra_state_attributes = attributes
        else:
            self._attr_extra_state_attributes = None
        self._attr_available = self._attr_native_value is not None
        super()._handle_coordinator_update()
