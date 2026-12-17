"""Custom integration to integrate OBD2 BLE with Home Assistant.

For more details about this integration, please refer to
https://github.com/dala318/obd2_ble
"""

from __future__ import annotations

import importlib
import json
import logging
import sys
from typing import Any
import voluptuous as vol
from aiohttp import web
from obdii.protocol import Protocol

from homeassistant.components import bluetooth, webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import (
    CoreState,
    Event,
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ConfigEntryError, ServiceValidationError
from homeassistant.helpers.config_validation import config_entry_only_config_schema

from .const import (
    DOMAIN,
    CONF_COMMANDS,
    CONF_COMMAND,
    CONF_PROTOCOL,
    DEFAULT_COMMAND_NAMES,
    PLATFORMS,
    STARTUP_MESSAGE,
    ACTION_ATTEMPT_CONNECT,
    ACTION_PROBE_RAW,
    ACTION_RELEASE_BLE,
    ACTION_RESUME_BLE,
    ACTION_DUMP_BLUETOOTH_CANDIDATES,
    ACTION_PHONE_GATE,
    INTEGRATION_BUILD,
    FIT_DASH_WEBHOOK_ID,
    PHONE_GATE_WEBHOOK_ID,
    PHONE_GATE_WEBHOOK_TOKEN,
    REMOVED_COMMAND_NAMES,
)
from .coordinator import Obd2BleDataUpdateCoordinator, Obd2BleConfigEntry
from .obdii.transport_ble_identifiers import AVAILABLE_OBD2_CLASSES

_LOGGER: logging.Logger = logging.getLogger(__package__)

CONFIG_SCHEMA = config_entry_only_config_schema(DOMAIN)
SERVICE_ATTEMPT_CONNECT_SCHEMA = vol.Schema({vol.Optional("entry_id"): str})
SERVICE_PHONE_GATE_SCHEMA = vol.Schema(
    {
        vol.Required("torque_allowed"): bool,
        vol.Optional("stereo_connected"): bool,
        vol.Optional("entry_id"): str,
        vol.Optional("source"): str,
        vol.Optional("device_name"): str,
        vol.Optional("event"): str,
    }
)
SERVICE_PROBE_RAW_SCHEMA = vol.Schema(
    {
        vol.Required("command"): str,
        vol.Optional("entry_id"): str,
    }
)
POST_START_REDISCOVERY_MATCHERS = tuple(
    matcher
    for obd2_class in AVAILABLE_OBD2_CLASSES
    for matcher in obd2_class.matcher_dict_list()
)

_RUNTIME_RELOAD_MODULES = (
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
    "config_flow",
)
PHONE_GATE_WEBHOOK_REGISTERED_KEY = f"{DOMAIN}_phone_gate_webhook_registered"
FIT_DASH_WEBHOOK_REGISTERED_KEY = f"{DOMAIN}_fit_dash_webhook_registered"
FIT_DASH_DECK_BLUETOOTH_ADDRESS = "9E:E3:46:00:00:3B"
FIT_DASH_ENTITY_IDS = (
    "sensor.fit_engine_coolant_temperature",
    "sensor.fit_atf_temp",
    "sensor.fit_honda_atf_temp",
    "sensor.fit_voltage_obd_adapter",
    "sensor.fit_fuel_level",
    "sensor.fit_gps_speed",
    "sensor.fit_vehicle_speed",
    "sensor.fit_mass_air_flow_rate",
    "sensor.fit_engine_fuel_rate",
    "sensor.fit_engine_rpm",
    "sensor.fit_relative_throttle_position",
    "sensor.fit_instant_fuel_economy",
    "sensor.fit_fuel_rate",
    "sensor.fit_last_torque_update",
    "binary_sensor.veepeak_ble_connected",
    "binary_sensor.veepeak_car_connected",
    "sensor.stevep7_bluetooth_connection",
    "weather.home",
)


def _runtime_module_name(module_name: str) -> str:
    """Return a fully-qualified integration module name."""
    return f"{__package__}.{module_name}"


def _reload_runtime_modules() -> None:
    """Reload OBD2 BLE runtime modules for config-entry reloads.

    Home Assistant unloads config entries and platforms, but Python modules
    remain in sys.modules. Reload the integration's implementation modules so a
    config-entry reload can pick up edited coordinator/sensor/backfeed code.
    """
    for module_name in _RUNTIME_RELOAD_MODULES:
        qualified_name = _runtime_module_name(module_name)
        module = sys.modules.get(qualified_name)
        if module is not None:
            importlib.reload(module)

    const_module = importlib.import_module(_runtime_module_name("const"))
    coordinator_module = importlib.import_module(_runtime_module_name("coordinator"))
    identifiers_module = importlib.import_module(
        _runtime_module_name("obdii.transport_ble_identifiers")
    )

    globals().update(
        {
            "DOMAIN": const_module.DOMAIN,
            "CONF_COMMANDS": const_module.CONF_COMMANDS,
            "CONF_COMMAND": const_module.CONF_COMMAND,
            "CONF_PROTOCOL": const_module.CONF_PROTOCOL,
            "DEFAULT_COMMAND_NAMES": const_module.DEFAULT_COMMAND_NAMES,
            "PLATFORMS": const_module.PLATFORMS,
            "STARTUP_MESSAGE": const_module.STARTUP_MESSAGE,
            "ACTION_ATTEMPT_CONNECT": const_module.ACTION_ATTEMPT_CONNECT,
            "ACTION_PROBE_RAW": const_module.ACTION_PROBE_RAW,
            "ACTION_RELEASE_BLE": const_module.ACTION_RELEASE_BLE,
            "ACTION_RESUME_BLE": const_module.ACTION_RESUME_BLE,
            "ACTION_DUMP_BLUETOOTH_CANDIDATES": (
                const_module.ACTION_DUMP_BLUETOOTH_CANDIDATES
            ),
            "ACTION_PHONE_GATE": const_module.ACTION_PHONE_GATE,
            "INTEGRATION_BUILD": const_module.INTEGRATION_BUILD,
            "FIT_DASH_WEBHOOK_ID": const_module.FIT_DASH_WEBHOOK_ID,
            "PHONE_GATE_WEBHOOK_ID": const_module.PHONE_GATE_WEBHOOK_ID,
            "PHONE_GATE_WEBHOOK_TOKEN": const_module.PHONE_GATE_WEBHOOK_TOKEN,
            "REMOVED_COMMAND_NAMES": const_module.REMOVED_COMMAND_NAMES,
            "Obd2BleDataUpdateCoordinator": (
                coordinator_module.Obd2BleDataUpdateCoordinator
            ),
            "Obd2BleConfigEntry": coordinator_module.Obd2BleConfigEntry,
            "AVAILABLE_OBD2_CLASSES": identifiers_module.AVAILABLE_OBD2_CLASSES,
            "POST_START_REDISCOVERY_MATCHERS": tuple(
                matcher
                for obd2_class in identifiers_module.AVAILABLE_OBD2_CLASSES
                for matcher in obd2_class.matcher_dict_list()
            ),
        }
    )


def _coordinator_for_service(
    hass: HomeAssistant, entry_id: str | None
) -> Obd2BleDataUpdateCoordinator:
    """Resolve a coordinator for a service call."""
    coordinators: dict[str, Obd2BleDataUpdateCoordinator] = hass.data.get(DOMAIN, {})
    if entry_id is None:
        if not coordinators:
            raise ServiceValidationError("No OBD2 BLE entries are configured.")
        if len(coordinators) > 1:
            raise ServiceValidationError(
                "Provide entry_id when multiple OBD2 BLE entries are configured."
            )
        return next(iter(coordinators.values()))

    coordinator = coordinators.get(entry_id)
    if coordinator is None:
        raise ServiceValidationError(f"No OBD2 BLE entry found for entry_id {entry_id}.")
    return coordinator


async def _async_handle_attempt_to_connect(
    hass: HomeAssistant,
    call: ServiceCall,
) -> ServiceResponse:
    """Attempt a connection to one configured vehicle and return a boolean status."""
    coordinator = _coordinator_for_service(hass, call.data.get("entry_id"))
    coordinator.resume_from_hand_off()
    _LOGGER.info("Firing action 'attempt_to_connect' via user trigger")
    try:
        connected_successfully = await coordinator.async_force_update()
        return {"connected": bool(connected_successfully)}
    except Exception as err:
        return {
            "connected": False,
            "ble_connected": False,
            "ble_found": coordinator.ble_found(),
            "error": str(err),
        }


async def _async_handle_probe_raw(
    hass: HomeAssistant,
    call: ServiceCall,
) -> ServiceResponse:
    """Send one raw ELM command through a configured OBD2 BLE connection."""
    coordinator = _coordinator_for_service(hass, call.data.get("entry_id"))
    command = call.data["command"]
    _LOGGER.info("Firing action 'probe_raw' with command %s", command)
    try:
        response = await coordinator.async_probe_raw(command)
        return {"response": response}
    except Exception as err:
        coordinator.last_error = f"Raw OBD2 probe failed: {err}"
        _LOGGER.warning("obd2_ble probe_raw failed: %s", err)
        return {"error": str(err)}


async def _async_handle_release_ble(
    hass: HomeAssistant,
    call: ServiceCall,
) -> ServiceResponse:
    """Drop the house BLE session so a phone BLE proxy can own the dongle."""
    coordinator = _coordinator_for_service(hass, call.data.get("entry_id"))
    _LOGGER.info("Firing action 'release_ble' via user trigger")
    try:
        released = await coordinator.async_release_ble()
        return {"released": bool(released)}
    except Exception as err:
        coordinator.last_error = f"Release BLE failed: {err}"
        _LOGGER.warning("obd2_ble release_ble failed: %s", err)
        return {"released": False, "error": str(err)}


async def _async_handle_resume_ble(
    hass: HomeAssistant,
    call: ServiceCall,
) -> ServiceResponse:
    """Resume normal BLE polling after a phone BLE proxy handoff."""
    coordinator = _coordinator_for_service(hass, call.data.get("entry_id"))
    _LOGGER.info("Firing action 'resume_ble' via user trigger")
    try:
        coordinator.resume_from_hand_off()
        connected = await coordinator.async_force_update()
        return {
            "resumed": True,
            "connected": bool(connected),
            "ble_connected": coordinator.ble_connected(),
            "ble_found": coordinator.ble_found(),
        }
    except Exception as err:
        coordinator.last_error = f"Resume BLE failed: {err}"
        _LOGGER.warning("obd2_ble resume_ble failed: %s", err)
        return {"resumed": False, "error": str(err)}


async def _async_handle_dump_bluetooth_candidates(
    hass: HomeAssistant,
    call: ServiceCall,
) -> ServiceResponse:
    """Return Bluetooth advertisements relevant to the OBD2 adapter."""
    coordinator = _coordinator_for_service(hass, call.data.get("entry_id"))
    return coordinator.bluetooth_candidate_diagnostics()


async def _async_apply_phone_gate_to_coordinators(
    hass: HomeAssistant,
    payload: dict,
) -> ServiceResponse:
    """Apply a phone gate event to one coordinator or all loaded coordinators."""
    coordinators: dict[str, Obd2BleDataUpdateCoordinator] = hass.data.get(DOMAIN, {})
    if not coordinators:
        return {"accepted": False, "error": "No OBD2 BLE entries are loaded."}

    entry_id = payload.get("entry_id")
    if entry_id:
        targets = {entry_id: _coordinator_for_service(hass, entry_id)}
    else:
        targets = dict(coordinators)

    results: dict[str, Any] = {}
    for target_entry_id, coordinator in targets.items():
        results[target_entry_id] = await coordinator.async_apply_phone_gate(
            torque_allowed=bool(payload["torque_allowed"]),
            stereo_connected=payload.get("stereo_connected"),
            source=payload.get("source"),
            device_name=payload.get("device_name"),
            event=payload.get("event"),
        )

    return {"accepted": True, "results": results}


async def _async_handle_phone_gate(
    hass: HomeAssistant,
    call: ServiceCall,
) -> ServiceResponse:
    """Receive a phone/stereo gate transition from an HA service call."""
    return await _async_apply_phone_gate_to_coordinators(hass, dict(call.data))


async def _async_handle_phone_gate_webhook(
    hass: HomeAssistant,
    webhook_id: str,
    request,
) -> web.Response:
    """Receive a phone/stereo gate transition from the Android helper app."""
    if webhook_id != PHONE_GATE_WEBHOOK_ID:
        return web.json_response({"accepted": False, "error": "Invalid webhook."}, status=404)
    if not PHONE_GATE_WEBHOOK_TOKEN or request.query.get("token") != PHONE_GATE_WEBHOOK_TOKEN:
        return web.json_response({"accepted": False, "error": "Invalid token."}, status=403)

    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        return web.json_response({"accepted": False, "error": "Invalid JSON."}, status=400)

    if not isinstance(payload, dict) or "torque_allowed" not in payload:
        return web.json_response(
            {"accepted": False, "error": "Missing torque_allowed."},
            status=400,
        )

    result = await _async_apply_phone_gate_to_coordinators(hass, payload)
    status = 200 if result.get("accepted") else 503
    return web.json_response(result, status=status)


async def _async_handle_fit_dash_webhook(
    hass: HomeAssistant,
    webhook_id: str,
    request,
) -> web.Response:
    """Expose a narrow unauthenticated JSON feed for the in-car dash."""
    if webhook_id != FIT_DASH_WEBHOOK_ID:
        return web.json_response({"ok": False, "error": "Invalid webhook."}, status=404)

    states: dict[str, dict[str, Any]] = {}
    for entity_id in FIT_DASH_ENTITY_IDS:
        state = hass.states.get(entity_id)
        if state is None:
            states[entity_id] = {
                "state": "unavailable",
                "attributes": {},
                "last_changed": None,
                "last_updated": None,
            }
            continue
        states[entity_id] = {
            "state": state.state,
            "attributes": {
                "unit_of_measurement": state.attributes.get("unit_of_measurement"),
                "friendly_name": state.attributes.get("friendly_name"),
                "device_class": state.attributes.get("device_class"),
                "temperature": state.attributes.get("temperature"),
                "temperature_unit": state.attributes.get("temperature_unit"),
                "deck_connected": (
                    any(
                        FIT_DASH_DECK_BLUETOOTH_ADDRESS
                        in str(device).upper()
                        for device in state.attributes.get(
                            "connected_paired_devices", []
                        )
                    )
                    if entity_id == "sensor.stevep7_bluetooth_connection"
                    else None
                ),
            },
            "last_changed": state.last_changed.isoformat(),
            "last_updated": state.last_updated.isoformat(),
        }

    return web.json_response(
        {"ok": True, "states": states},
        headers={"Cache-Control": "no-store"},
    )


def _async_register_services(hass: HomeAssistant) -> None:
    """Register domain services once while any entry is loaded."""

    async def _handle_attempt_to_connect(call: ServiceCall) -> ServiceResponse:
        return await _async_handle_attempt_to_connect(hass, call)

    async def _handle_probe_raw(call: ServiceCall) -> ServiceResponse:
        return await _async_handle_probe_raw(hass, call)

    async def _handle_release_ble(call: ServiceCall) -> ServiceResponse:
        return await _async_handle_release_ble(hass, call)

    async def _handle_resume_ble(call: ServiceCall) -> ServiceResponse:
        return await _async_handle_resume_ble(hass, call)

    async def _handle_dump_bluetooth_candidates(call: ServiceCall) -> ServiceResponse:
        return await _async_handle_dump_bluetooth_candidates(hass, call)

    async def _handle_phone_gate(call: ServiceCall) -> ServiceResponse:
        return await _async_handle_phone_gate(hass, call)

    if not hass.services.has_service(DOMAIN, ACTION_ATTEMPT_CONNECT):
        hass.services.async_register(
            domain=DOMAIN,
            service=ACTION_ATTEMPT_CONNECT,
            service_func=_handle_attempt_to_connect,
            schema=SERVICE_ATTEMPT_CONNECT_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, ACTION_PROBE_RAW):
        hass.services.async_register(
            domain=DOMAIN,
            service=ACTION_PROBE_RAW,
            service_func=_handle_probe_raw,
            schema=SERVICE_PROBE_RAW_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, ACTION_RELEASE_BLE):
        hass.services.async_register(
            domain=DOMAIN,
            service=ACTION_RELEASE_BLE,
            service_func=_handle_release_ble,
            schema=SERVICE_ATTEMPT_CONNECT_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, ACTION_RESUME_BLE):
        hass.services.async_register(
            domain=DOMAIN,
            service=ACTION_RESUME_BLE,
            service_func=_handle_resume_ble,
            schema=SERVICE_ATTEMPT_CONNECT_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, ACTION_DUMP_BLUETOOTH_CANDIDATES):
        hass.services.async_register(
            domain=DOMAIN,
            service=ACTION_DUMP_BLUETOOTH_CANDIDATES,
            service_func=_handle_dump_bluetooth_candidates,
            schema=SERVICE_ATTEMPT_CONNECT_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    if not hass.services.has_service(DOMAIN, ACTION_PHONE_GATE):
        hass.services.async_register(
            domain=DOMAIN,
            service=ACTION_PHONE_GATE,
            service_func=_handle_phone_gate,
            schema=SERVICE_PHONE_GATE_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )


def _async_remove_services(hass: HomeAssistant) -> None:
    """Remove domain services when the last entry unloads."""
    if hass.services.has_service(DOMAIN, ACTION_ATTEMPT_CONNECT):
        hass.services.async_remove(DOMAIN, ACTION_ATTEMPT_CONNECT)
    if hass.services.has_service(DOMAIN, ACTION_PROBE_RAW):
        hass.services.async_remove(DOMAIN, ACTION_PROBE_RAW)
    if hass.services.has_service(DOMAIN, ACTION_RELEASE_BLE):
        hass.services.async_remove(DOMAIN, ACTION_RELEASE_BLE)
    if hass.services.has_service(DOMAIN, ACTION_RESUME_BLE):
        hass.services.async_remove(DOMAIN, ACTION_RESUME_BLE)
    if hass.services.has_service(DOMAIN, ACTION_DUMP_BLUETOOTH_CANDIDATES):
        hass.services.async_remove(DOMAIN, ACTION_DUMP_BLUETOOTH_CANDIDATES)
    if hass.services.has_service(DOMAIN, ACTION_PHONE_GATE):
        hass.services.async_remove(DOMAIN, ACTION_PHONE_GATE)


def _async_register_phone_gate_webhook(hass: HomeAssistant) -> None:
    """Register the phone gate webhook once while any entry is loaded."""
    if hass.data.get(PHONE_GATE_WEBHOOK_REGISTERED_KEY):
        return
    webhook.async_register(
        hass,
        DOMAIN,
        "OBD2 BLE Phone Gate",
        PHONE_GATE_WEBHOOK_ID,
        _async_handle_phone_gate_webhook,
        local_only=False,
        allowed_methods=("POST",),
    )
    hass.data[PHONE_GATE_WEBHOOK_REGISTERED_KEY] = True
    _LOGGER.info("Registered OBD2 BLE phone gate webhook")


def _async_unregister_phone_gate_webhook(hass: HomeAssistant) -> None:
    """Unregister the phone gate webhook when no entries are loaded."""
    if not hass.data.pop(PHONE_GATE_WEBHOOK_REGISTERED_KEY, False):
        return
    webhook.async_unregister(hass, PHONE_GATE_WEBHOOK_ID)
    _LOGGER.info("Unregistered OBD2 BLE phone gate webhook")


def _async_register_fit_dash_webhook(hass: HomeAssistant) -> None:
    """Register the public Fit dash data webhook once while any entry is loaded."""
    if hass.data.get(FIT_DASH_WEBHOOK_REGISTERED_KEY):
        return
    webhook.async_register(
        hass,
        DOMAIN,
        "OBD2 BLE Fit Dash",
        FIT_DASH_WEBHOOK_ID,
        _async_handle_fit_dash_webhook,
        local_only=False,
        allowed_methods=("POST",),
    )
    hass.data[FIT_DASH_WEBHOOK_REGISTERED_KEY] = True
    _LOGGER.info("Registered OBD2 BLE Fit dash webhook")


def _async_unregister_fit_dash_webhook(hass: HomeAssistant) -> None:
    """Unregister the public Fit dash data webhook when no entries are loaded."""
    if not hass.data.pop(FIT_DASH_WEBHOOK_REGISTERED_KEY, False):
        return
    webhook.async_unregister(hass, FIT_DASH_WEBHOOK_ID)
    _LOGGER.info("Unregistered OBD2 BLE Fit dash webhook")


def _migrate_entry_data_options(entry: ConfigEntry) -> tuple[dict | None, dict | None]:
    """Return migrated entry data/options without mutating the entry."""
    data: dict | None = None
    configured_protocol = entry.data.get(CONF_PROTOCOL, Protocol.AUTO.value)
    # Older builds force-saved protocol 6 before any real ECU success. Leave
    # learned protocols alone, but reset unproven forced protocol values so the
    # coordinator can probe both Honda CAN header widths and persist the winner.
    if (
        configured_protocol == Protocol.ISO_15765_4_CAN.value
        and not entry.data.get("protocol_learned")
    ):
        data = dict(entry.data)
        data[CONF_PROTOCOL] = Protocol.AUTO.value
        data.pop("protocol_learned", None)

    options: dict | None = None
    command_options = list(entry.options.get(CONF_COMMANDS) or [])
    filtered_commands = [
        cmd
        for cmd in command_options
        if (cmd.get(CONF_COMMAND) if isinstance(cmd, dict) else cmd)
        not in REMOVED_COMMAND_NAMES
    ]
    configured_command_names = {
        cmd.get(CONF_COMMAND) if isinstance(cmd, dict) else cmd
        for cmd in filtered_commands
    }
    for command_name in DEFAULT_COMMAND_NAMES:
        if command_name not in configured_command_names:
            filtered_commands.append({CONF_COMMAND: command_name})
            configured_command_names.add(command_name)

    if filtered_commands != command_options:
        options = dict(entry.options)
        options[CONF_COMMANDS] = filtered_commands

    return data, options


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entries before setup."""
    if hass.state is CoreState.running:
        _reload_runtime_modules()
    data, options = _migrate_entry_data_options(entry)
    if data is not None or options is not None or entry.version < 2:
        hass.config_entries.async_update_entry(
            entry,
            data=data if data is not None else entry.data,
            options=options if options is not None else entry.options,
            version=2,
        )
        _LOGGER.info("Migrated OBD2 BLE entry %s to version 2", entry.title)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: Obd2BleConfigEntry) -> bool:
    """Set up this integration using UI."""
    if hass.state is CoreState.running:
        _reload_runtime_modules()
    if DOMAIN not in hass.data:
        hass.data[DOMAIN] = {}
        _LOGGER.info(STARTUP_MESSAGE)

    data, options = _migrate_entry_data_options(entry)
    if data is not None or options is not None:
        hass.config_entries.async_update_entry(
            entry,
            data=data if data is not None else entry.data,
            options=options if options is not None else entry.options,
            version=max(entry.version, 2),
        )
        _LOGGER.info("Updated OBD2 BLE entry %s setup defaults/options", entry.title)

    _LOGGER.info(
        "Setting up OBD2 BLE entry %s (%s) build=%s",
        entry.title,
        entry.entry_id,
        INTEGRATION_BUILD,
    )

    if entry.unique_id is None:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="missing_unique_id",
        )

    coordinator = Obd2BleDataUpdateCoordinator(hass, entry=entry)
    entry.runtime_data = coordinator
    hass.data[DOMAIN][entry.entry_id] = coordinator
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if not hass.data.get(DOMAIN):
            hass.data.pop(DOMAIN, None)
        await coordinator.async_shutdown()
        raise

    @callback
    def _async_specific_device_found(
        service_info: bluetooth.BluetoothServiceInfoBleak,
        change: bluetooth.BluetoothChange,
    ) -> None:
        """Handle re-discovery of the device."""
        _LOGGER.debug("New service_info: %s - %s", service_info, change)
        coordinator.request_refresh_from_bluetooth()

    @callback
    def _async_register_post_start_rediscovery() -> None:
        """Register rediscovery only after HA startup is complete."""
        matchers = (
            {"address": entry.data.get(CONF_ADDRESS, entry.unique_id)},
            *POST_START_REDISCOVERY_MATCHERS,
        )
        for matcher in matchers:
            entry.async_on_unload(
                bluetooth.async_register_callback(
                    hass,
                    _async_specific_device_found,
                    matcher,
                    bluetooth.BluetoothScanningMode.ACTIVE,
                )
            )

    started_unsub: list = []

    @callback
    def _async_refresh_after_started(_event: Event) -> None:
        """Wake the coordinator after HA startup has completed."""
        # listen_once auto-removes itself when it fires; clear our handle so
        # config-entry unload does not try to remove an already-gone listener.
        started_unsub.clear()
        _async_register_post_start_rediscovery()
        coordinator.request_refresh_after_setup(defer_ble=False)

    if hass.state is CoreState.running:
        coordinator.request_refresh_after_setup(defer_ble=False)
        _async_register_post_start_rediscovery()
    else:
        coordinator.defer_ble_connect_after_startup()
        coordinator.request_refresh_after_setup(defer_ble=False)
        unsub = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STARTED,
            _async_refresh_after_started,
        )
        started_unsub.append(unsub)

        @callback
        def _async_cancel_started_listener() -> None:
            if started_unsub:
                started_unsub.pop()()

        entry.async_on_unload(_async_cancel_started_listener)

    _async_register_services(hass)
    _async_register_phone_gate_webhook(hass)
    _async_register_fit_dash_webhook(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: Obd2BleConfigEntry) -> bool:
    """Unload a config entry and release all runtime resources."""
    _LOGGER.info(
        "Unloading OBD2 BLE entry %s (%s) build=%s",
        entry.title,
        entry.entry_id,
        INTEGRATION_BUILD,
    )

    coordinator: Obd2BleDataUpdateCoordinator | None = getattr(
        entry, "runtime_data", None
    )
    if coordinator is None:
        coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)

    # Stop polling and close BLE before tearing down entities so no in-flight
    # update races platform unload. Safe if on_unload calls shutdown again.
    if coordinator is not None:
        await coordinator.async_shutdown()

    unloaded = await hass.config_entries.async_unload_platforms(
        entry, PLATFORMS
    )
    _LOGGER.debug("Unloaded config entry: %s, ok? %s!", entry.unique_id, unloaded)
    if not unloaded:
        return False

    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    if not hass.data.get(DOMAIN):
        _async_remove_services(hass)
        _async_unregister_phone_gate_webhook(hass)
        _async_unregister_fit_dash_webhook(hass)
        hass.data.pop(DOMAIN, None)

    return True


async def async_reload_entry(hass: HomeAssistant, entry: Obd2BleConfigEntry) -> bool:
    """Reload a config entry, including the integration's runtime Python."""
    if not await async_unload_entry(hass, entry):
        return False
    _reload_runtime_modules()
    return await async_setup_entry(hass, entry)
