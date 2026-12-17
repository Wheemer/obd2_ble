"""Stable Home Assistant package entrypoint for OBD2 BLE."""

from __future__ import annotations

import importlib
from functools import partial
import sys
from types import ModuleType
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.config_validation import config_entry_only_config_schema

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import Obd2BleConfigEntry
else:
    Obd2BleConfigEntry = ConfigEntry

CONFIG_SCHEMA = config_entry_only_config_schema(DOMAIN)


def _runtime(*, reload_modules: bool = False) -> ModuleType:
    """Import the implementation module for lifecycle calls.

    Avoid module reloads during Home Assistant startup. Reloading Python modules
    is only needed for explicit config-entry reloads while HA is already
    running; doing it during bootstrap adds unnecessary work to the startup tail.
    """
    if reload_modules:
        for module_name in (
            "const",
            "enhanced_commands",
            "command_options",
            "obdii.transport_ble_identifiers",
            "obdii.transport_ble",
            "torque_backfeed",
            "coordinator",
            "entity",
            "sensor",
            "binary_sensor",
            "diagnostics",
            "runtime",
        ):
            qualified_name = f"{__package__}.{module_name}"
            module = sys.modules.get(qualified_name)
            if module is not None:
                importlib.reload(module)
    module = importlib.import_module(f"{__package__}.runtime")
    if reload_modules:
        return importlib.reload(module)
    return module


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate a config entry using the reloadable runtime implementation."""
    runtime = await hass.async_add_import_executor_job(partial(_runtime, reload_modules=hass.state is CoreState.running))
    return await runtime.async_migrate_entry(hass, entry)


async def async_setup_entry(hass: HomeAssistant, entry: Obd2BleConfigEntry) -> bool:
    """Set up a config entry using the reloadable runtime implementation."""
    runtime = await hass.async_add_import_executor_job(partial(_runtime, reload_modules=hass.state is CoreState.running))
    return await runtime.async_setup_entry(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: Obd2BleConfigEntry) -> bool:
    """Unload a config entry using the reloadable runtime implementation."""
    runtime = await hass.async_add_import_executor_job(_runtime)
    return await runtime.async_unload_entry(hass, entry)


async def async_reload_entry(hass: HomeAssistant, entry: Obd2BleConfigEntry) -> bool:
    """Reload a config entry using freshly imported runtime code."""
    runtime = await hass.async_add_import_executor_job(_runtime)
    if not await runtime.async_unload_entry(hass, entry):
        return False
    runtime = await hass.async_add_import_executor_job(partial(_runtime, reload_modules=True))
    return await runtime.async_setup_entry(hass, entry)
