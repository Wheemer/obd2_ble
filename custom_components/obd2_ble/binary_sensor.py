"""Sensor platform for OBD2 BLE."""

import logging
from collections.abc import Callable

# from typing import Any
# from collections.abc import Iterable
# from obdii import Command, Response, commands as veh_commands
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import CONF_ADDRESS, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from obdii import Command
from obdii import commands as veh_commands

# from homeassistant.helpers import entity_registry
from . import Obd2BleConfigEntry
from .const import (
    CONF_COMMAND,
    CONF_COMMANDS,
    CONF_ENTITY_TYPE,
    # CONF_ICON,
    # CONF_UNIT,
    # CONF_DEVICE_CLASS,
    # CONF_STATE_CLASS,
)
from .coordinator import Obd2BleDataUpdateCoordinator

# from .entity import ObdBleEntity

_LOGGER = logging.getLogger(__name__)


class Obd2BleBinarySensorEntityConfig:
    """Configuration for a command-backed binary sensor."""

    def __init__(self, command: Command, icon: str | None = None) -> None:
        self.command = command
        self.description = BinarySensorEntityDescription(
            key=command.name,
            name=" ".join(command.name.replace("_", " ").split()).capitalize(),
            icon=icon,
        )


class Obd2BleStatusBinarySensorEntityConfig:
    def __init__(
        self, function: Callable[[], bool], icon, name: str | None = None, **kwargs
    ) -> None:
        self.function = function
        self.description = BinarySensorEntityDescription(
            key=function.__name__,
            name=name
            or " ".join(function.__name__.replace("_", " ").split()).capitalize(),
            icon=icon,
            entity_category=EntityCategory.DIAGNOSTIC,
            **kwargs,
        )


async def async_setup_entry(
    hass: HomeAssistant, entry: Obd2BleConfigEntry, async_add_entities
):
    """Set up sensor platform."""

    _LOGGER.debug("Configured commands %s", entry.options.get(CONF_COMMANDS))

    binary_sensor_commands: list[Obd2BleBinarySensorEntityConfig] = []
    for command_config in entry.options.get(CONF_COMMANDS, []):
        if command_config.get(CONF_ENTITY_TYPE, "sensor") != "binary_sensor":
            continue
        try:
            command = veh_commands[command_config[CONF_COMMAND]]
        except KeyError:
            _LOGGER.error(
                "Command %s not found in obdii.commands, skipping",
                command_config.get(CONF_COMMAND),
            )
            continue
        binary_sensor_commands.append(
            Obd2BleBinarySensorEntityConfig(
                command=command,
                icon=command_config.get("icon") or None,
            )
        )

    # ent_reg = entity_registry.async_get(hass)
    # existing_registry_entries = entity_registry.async_entries_for_config_entry(ent_reg, entry.entry_id)
    # _LOGGER.debug("Existing registry entries for this config entry: %s", existing_registry_entries)
    # for registered_entity in existing_registry_entries:
    #     # Unique ID signature from entity.py: f"{address}-sensor-{command.name}"
    #     unique_id_parts = registered_entity.unique_id.split("-sensor-")
    #     if len(unique_id_parts) < 2:
    #         continue
    #     registered_command_name = unique_id_parts[1]
    #     # If the tracking metric is not present in user options anymore, purge it entirely!
    #     if registered_command_name not in active_command_names:
    #         _LOGGER.info("Evicting unselected tracking sensor: %s", registered_entity.entity_id)
    #         ent_reg.async_remove(registered_entity.entity_id)

    coordinator = entry.runtime_data
    # entities: list[ObdBleBinarySensor | ObdBleStatusBinarySensor] = []
    entities: list[ObdBleStatusBinarySensor] = []

    entities.extend(
        ObdBleBinarySensor(coordinator, entry, config)
        for config in binary_sensor_commands
    )

    entities.append(
        ObdBleStatusBinarySensor(
            coordinator,
            entry,
            Obd2BleStatusBinarySensorEntityConfig(
                function=coordinator.ble_connected,
                name="BLE Connected",
                icon="mdi:bluetooth",
                device_class=BinarySensorDeviceClass.CONNECTIVITY,
            ),
        )
    )
    entities.append(
        ObdBleStatusBinarySensor(
            coordinator,
            entry,
            Obd2BleStatusBinarySensorEntityConfig(
                function=coordinator.car_connected,
                icon="mdi:car",
                device_class=BinarySensorDeviceClass.CONNECTIVITY,
            ),
        )
    )

    async_add_entities(entities)


class ObdBleBinarySensor(
    CoordinatorEntity[Obd2BleDataUpdateCoordinator], BinarySensorEntity
):
    """A selected OBD command represented as an on/off entity."""

    def __init__(self, coordinator, config_entry, config) -> None:
        super().__init__(coordinator)
        self._command = config.command
        self._config = config
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = (
            f"{config_entry.data[CONF_ADDRESS]}-binary_sensor-{config.command.name}"
        )
        self.entity_description = config.description

    #         # self._description = config.description
    #         # self._attr_name = f"{NAME} {config.description.name}"
    #         # self._attr_device_class = config.description.device_class
    #         # self._attr_native_unit_of_measurement = config.description.native_unit_of_measurement
    #         # self._attr_state_class = config.description.state_class

    #     # async def async_update(self) -> None:
    async def async_added_to_hass(self) -> None:
        self.coordinator.active_commands.add(self._command)
        await super().async_added_to_hass()

    async def async_will_remove_from_hass(self) -> None:
        self.coordinator.active_commands.discard(self._command)
        await super().async_will_remove_from_hass()

    def _handle_coordinator_update(self) -> None:
        data = (
            self.coordinator.data.get(str(self._command))
            if self.coordinator.data
            else None
        )
        if data is None:
            self._attr_available = False
        else:
            self._attr_available = True
            self._attr_is_on = bool(getattr(data, "value", data))
        super()._handle_coordinator_update()


#         super()._handle_coordinator_update()


class ObdBleStatusBinarySensor(
    CoordinatorEntity[Obd2BleDataUpdateCoordinator], BinarySensorEntity
):
    """Config entry for obd2_ble binary sensors."""

    def __init__(
        self,
        coordinator: Obd2BleDataUpdateCoordinator,
        config_entry,
        config: Obd2BleStatusBinarySensorEntityConfig,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._attr_device_info = coordinator.device_info
        self._attr_unique_id = f"{config_entry.data[CONF_ADDRESS]}-binary_sensor-{config.function.__name__}"
        self._config = config
        self.entity_description = config.description
        self.entitity_category = "diagnostic"

    # async def async_update(self) -> None:
    def _handle_coordinator_update(self) -> None:
        try:
            self._attr_is_on = self._config.function()
            _LOGGER.debug(
                "Updating sensor %s with data: %s",
                str(self._config.function.__name__),
                self._attr_is_on,
            )
        except Exception as ex:  # noqa: BLE001
            _LOGGER.error(
                f"Error updating sensor {self._config.function.__name__!s}: {ex}"
            )
            self._attr_available = False
        else:
            self._attr_available = True
        super()._handle_coordinator_update()
