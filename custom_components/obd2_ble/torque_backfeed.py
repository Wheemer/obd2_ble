"""Torque-compatible backfeed publisher for OBD2 BLE."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
import logging
from time import monotonic
from typing import Any

from aiohttp import ClientError

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from obdii import Response

from .const import (
    CONF_TORQUE_BACKFEED_BEARER_TOKEN,
    CONF_TORQUE_BACKFEED_ENABLED,
    CONF_TORQUE_BACKFEED_INTERVAL,
    CONF_TORQUE_BACKFEED_URL,
    CONF_TORQUE_BACKFEED_USER_EMAIL,
    CONF_TORQUE_BACKFEED_VEHICLE_ID,
    DEFAULT_TORQUE_BACKFEED_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

TORQUE_EMAIL_FIELD = "eml"
TORQUE_VEHICLE_ID_FIELD = "id"


@dataclass(frozen=True)
class TorqueField:
    """Torque upload field metadata."""

    pid: str
    name: str
    unit: str


@dataclass(frozen=True)
class TorqueTarget:
    """Resolved Torque receiver target."""

    url: str
    user_email: str
    vehicle_id: str


TORQUE_OBD_DOMAIN = "torque_obd"
TORQUE_OBD_CONF_EMAIL = "email"
TORQUE_OBD_CONF_VEHICLE_NAME = "vehicle_name"

TORQUE_FIELDS: dict[str, TorqueField] = {
    "ENGINE_SPEED": TorqueField("0C", "Engine RPM", "rpm"),
    "VEHICLE_SPEED": TorqueField("0D", "Speed", "km/h"),
    "ENGINE_COOLANT_TEMP": TorqueField("05", "Coolant Temp", "°C"),
    "INTAKE_AIR_TEMP": TorqueField("0F", "Intake Temp", "°C"),
    "ENGINE_LOAD": TorqueField("04", "Engine Load", "%"),
    "THROTTLE_POSITION": TorqueField("11", "Throttle", "%"),
    "FUEL_LEVEL": TorqueField("2F", "Fuel Level", "%"),
    "ENGINE_RUN_TIME": TorqueField("1F", "Run Time", "s"),
    # Private Torque-compatible PID keys. The legacy HA Torque receiver accepts
    # any hex key, then creates/updates sensors from userFullName/userUnit/k.
    "VEHICLE_VOLTAGE": TorqueField("F001", "Battery Voltage", "V"),
    "HONDA_ATF_TEMP": TorqueField("222201", "ATF Temp", "°C"),
}


def _slugify_torque_vehicle_name(vehicle_name: str) -> str:
    """Return the same URL-safe slug used by the Torque OBD integration."""
    slug = vehicle_name.lower().replace(" ", "-")
    return "".join(char for char in slug if char.isalnum() or char in "-_")


def _format_torque_value(value: Any) -> str | None:
    """Return a compact string value suitable for the Torque endpoint."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value)


def build_torque_query(
    data: dict[str, Response],
    *,
    user_email: str,
    vehicle_id: str,
) -> dict[str, str]:
    """Build Torque web-upload query parameters from coordinator response data."""
    query: dict[str, str] = {
        TORQUE_EMAIL_FIELD: user_email,
        TORQUE_VEHICLE_ID_FIELD: vehicle_id,
        "time": str(int(datetime.now(UTC).timestamp() * 1000)),
    }

    for command_name, response in data.items():
        field = TORQUE_FIELDS.get(command_name)
        if field is None:
            continue
        value = _format_torque_value(response.value)
        if value is None:
            continue
        pid = field.pid.lower()
        query[f"userFullName{pid}"] = field.name
        query[f"userUnit{pid}"] = field.unit
        query[f"k{pid}"] = value

    return query


class TorqueBackfeedPublisher:
    """Publish OBD2 BLE data to Home Assistant's Torque HTTP receiver."""

    def __init__(self, hass: HomeAssistant, options: dict[str, Any]) -> None:
        """Initialize the publisher from config-entry options."""
        self.hass = hass
        self.options = options
        self.last_successful_publish: datetime | None = None
        self.last_error: str | None = None
        self._last_publish_monotonic = 0.0

    @property
    def enabled(self) -> bool:
        """Return whether Torque backfeed is enabled."""
        if CONF_TORQUE_BACKFEED_ENABLED in self.options:
            return bool(self.options[CONF_TORQUE_BACKFEED_ENABLED])
        return self._default_torque_target() is not None

    def _default_torque_target(self) -> TorqueTarget | None:
        """Resolve the local Torque OBD receiver if one exists."""
        entries = self.hass.config_entries.async_entries(TORQUE_OBD_DOMAIN)
        if not entries:
            return None

        entry = entries[0]
        vehicle_name = str(
            entry.data.get(TORQUE_OBD_CONF_VEHICLE_NAME)
            or entry.title
            or "vehicle"
        )
        slug = _slugify_torque_vehicle_name(vehicle_name)
        if not slug:
            return None

        user_email = str(
            entry.data.get(TORQUE_OBD_CONF_EMAIL)
            or self.options.get(CONF_TORQUE_BACKFEED_USER_EMAIL)
            or "obd2_ble"
        )
        return TorqueTarget(
            url=f"http://127.0.0.1:8123/api/torque-{slug}",
            user_email=user_email,
            vehicle_id=vehicle_name,
        )

    def update_options(self, options: dict[str, Any]) -> None:
        """Refresh options after a config-entry reload."""
        self.options = options

    async def _async_publish_direct_to_torque_obd(
        self,
        query: dict[str, str],
    ) -> bool:
        """Publish directly into the custom torque_obd integration."""
        torque_data = self.hass.data.get(TORQUE_OBD_DOMAIN)
        if not isinstance(torque_data, dict):
            return False

        entries = self.hass.config_entries.async_entries(TORQUE_OBD_DOMAIN)
        if not entries:
            return False

        entry = entries[0]
        entry_data = torque_data.get(entry.entry_id)
        if not isinstance(entry_data, dict):
            return False

        data_dict = dict(query)
        entry_data["data"] = data_dict

        async_add_entities = entry_data.get("async_add_entities")
        added_sensors = entry_data.get("added_sensors")
        if not isinstance(added_sensors, set):
            added_sensors = set(added_sensors or [])
            entry_data["added_sensors"] = added_sensors

        if async_add_entities is not None:
            from custom_components.torque_obd import _normalize_pid
            from custom_components.torque_obd.sensor import TorqueSensor

            sensor_definitions = torque_data.get("sensor_definitions", {})
            sensor_names = entry_data.setdefault("sensor_names", {})
            for key, value in data_dict.items():
                if key.startswith("userFullName"):
                    pid = key.removeprefix("userFullName")
                    sensor_names.setdefault(_normalize_pid(f"k{pid}"), {})[
                        "full_name"
                    ] = value
                elif key.startswith("userShortName"):
                    pid = key.removeprefix("userShortName")
                    sensor_names.setdefault(_normalize_pid(f"k{pid}"), {})[
                        "short_name"
                    ] = value

            new_sensors = []
            for key in data_dict:
                if not key.startswith("k"):
                    continue

                normalized_key = _normalize_pid(key)
                if key in added_sensors or normalized_key in added_sensors:
                    continue

                name_info = sensor_names.get(normalized_key, {})
                definition = dict(sensor_definitions.get(normalized_key, {}))
                if not definition:
                    definition = {
                        "name": (
                            name_info.get("full_name")
                            or name_info.get("short_name")
                            or f"PID {key}"
                        ),
                        "unit": data_dict.get(f"userUnit{key[1:]}", None),
                        "icon": "mdi:car-info",
                        "device_class": None,
                        "state_class": None,
                    }
                elif name_info.get("full_name") or name_info.get("short_name"):
                    definition["name"] = (
                        name_info.get("full_name") or name_info.get("short_name")
                    )
                    if data_dict.get(f"userUnit{key[1:]}"):
                        definition["unit"] = data_dict[f"userUnit{key[1:]}"]

                new_sensors.append(
                    TorqueSensor(
                        self.hass,
                        entry.entry_id,
                        entry_data.get("email", ""),
                        entry_data.get("vehicle_name", entry.title),
                        normalized_key,
                        definition,
                    )
                )
                added_sensors.update({key, normalized_key})

            if new_sensors:
                async_add_entities(new_sensors, True)

        async_dispatcher_send(
            self.hass,
            f"{TORQUE_OBD_DOMAIN}_{entry.entry_id}_update",
            data_dict,
        )
        return True

    async def async_publish(self, data: dict[str, Response]) -> None:
        """Publish the current OBD data to the Torque endpoint if configured."""
        if not self.enabled or not data:
            return

        default_target = self._default_torque_target()
        url = str(
            self.options.get(CONF_TORQUE_BACKFEED_URL)
            or (default_target.url if default_target else "")
        ).strip()
        user_email = str(
            self.options.get(CONF_TORQUE_BACKFEED_USER_EMAIL)
            or (default_target.user_email if default_target else "")
        ).strip()
        vehicle_id = str(
            self.options.get(CONF_TORQUE_BACKFEED_VEHICLE_ID)
            or (default_target.vehicle_id if default_target else "")
        ).strip()
        if not url or not user_email:
            self.last_error = "Torque backfeed is enabled but URL or user email is missing"
            _LOGGER.warning(self.last_error)
            return

        interval = int(
            self.options.get(
                CONF_TORQUE_BACKFEED_INTERVAL,
                DEFAULT_TORQUE_BACKFEED_INTERVAL,
            )
        )
        now = monotonic()
        if interval > 0 and now - self._last_publish_monotonic < interval:
            return

        query = build_torque_query(
            data,
            user_email=user_email,
            vehicle_id=vehicle_id or user_email,
        )
        if not any(key.startswith("k") for key in query):
            return

        if await self._async_publish_direct_to_torque_obd(query):
            self._last_publish_monotonic = now
            self.last_successful_publish = datetime.now(UTC)
            self.last_error = None
            _LOGGER.debug("Torque backfeed directly published %s values", len(query))
            return

        headers = {}
        token = str(self.options.get(CONF_TORQUE_BACKFEED_BEARER_TOKEN, "")).strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"

        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                url,
                params=query,
                headers=headers,
                timeout=10,
            ) as response:
                body = await response.text()
                if response.status >= 400:
                    raise ClientError(
                        f"Torque backfeed HTTP {response.status}: {body[:200]}"
                    )
        except (TimeoutError, ClientError) as err:
            self.last_error = str(err)
            _LOGGER.warning("Torque backfeed publish failed: %s", err)
            return

        self._last_publish_monotonic = now
        self.last_successful_publish = datetime.now(UTC)
        self.last_error = None
        _LOGGER.debug("Torque backfeed published %s values", len(query))
