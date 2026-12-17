"""Constants for OBD2 BLE."""

# Base component constants
from typing import Final

from .private_config import load_phone_gate_token
from homeassistant.const import Platform

NAME = "OBD2 BLE"
DOMAIN = "obd2_ble"
DOMAIN_DATA = f"{DOMAIN}_data"
# Bumped when reload/lifecycle behavior changes; logged on setup so reload
# can be verified without a full Home Assistant restart.
INTEGRATION_BUILD = "2026.09.12.honda-can-fallback4"

ATTRIBUTION = "Data provided by http://jsonplaceholder.typicode.com/"
ISSUE_URL = "https://github.com/dala318/obd2_ble/issues"

# Platforms
PLATFORMS: list[Platform] = [Platform.SENSOR, Platform.BINARY_SENSOR]

ACTION_ATTEMPT_CONNECT = "attempt_to_connect"
ACTION_PROBE_RAW = "probe_raw"
ACTION_RELEASE_BLE = "release_ble"
ACTION_RESUME_BLE = "resume_ble"
ACTION_DUMP_BLUETOOTH_CANDIDATES = "dump_bluetooth_candidates"
ACTION_PHONE_GATE = "phone_gate"
PHONE_GATE_WEBHOOK_ID = "obd2_ble_phone_gate"
PHONE_GATE_WEBHOOK_TOKEN = load_phone_gate_token()
FIT_DASH_WEBHOOK_ID = "obd2_ble_fit_dash"

# Configuration and options
CONF_AUTO_CONFIGURE = "auto_configure"
CONF_CHARACTERISTIC_UUID_READ = "characteristic_uuid_read"
CONF_CHARACTERISTIC_UUID_WRITE = "characteristic_uuid_write"
CONF_PROTOCOL = "protocol"
CONF_ENABLED = "enabled"
CONF_HW_VERSION = "hw_version"

CONF_CACHED_VALUES = "cached_values"
CONF_SLOW_POLL = "slow_poll"
CONF_FAST_POLL = "fast_poll"
CONF_XS_POLL = "xs_poll"
CONF_BLE_TIMEOUT = "ble_timeout"
CONF_TORQUE_BACKFEED_ENABLED = "torque_backfeed_enabled"
CONF_TORQUE_BACKFEED_URL = "torque_backfeed_url"
CONF_TORQUE_BACKFEED_USER_EMAIL = "torque_backfeed_user_email"
CONF_TORQUE_BACKFEED_VEHICLE_ID = "torque_backfeed_vehicle_id"
CONF_TORQUE_BACKFEED_BEARER_TOKEN = "torque_backfeed_bearer_token"
CONF_TORQUE_BACKFEED_INTERVAL = "torque_backfeed_interval"
CONF_CREATE_VEHICLE_ENTITIES = "create_vehicle_entities"

CONF_COMMANDS = "commands"
CONF_COMMAND = "command"
CONF_ICON = "icon"
CONF_UNIT = "unit"
CONF_DEVICE_CLASS = "device_class"
CONF_STATE_CLASS = "state_class"

DEFAULT_COMMAND_NAMES: Final[tuple[str, ...]] = (
    "ENGINE_SPEED",
    "VEHICLE_SPEED",
    "VEHICLE_VOLTAGE",
    "FUEL_LEVEL",
    "ENGINE_RUN_TIME",
    "ENGINE_COOLANT_TEMP",
    "HONDA_ATF_TEMP",
)

DEFAULT_BACKFEED_COMMAND_NAMES: Final[tuple[str, ...]] = (
    "ENGINE_SPEED",
    "ENGINE_COOLANT_TEMP",
    "VEHICLE_VOLTAGE",
    "HONDA_ATF_TEMP",
)

# Commands removed from this vehicle / integration; stripped from saved options
# on setup so stale sensors are not recreated after reload.
REMOVED_COMMAND_NAMES: Final[frozenset[str]] = frozenset(
    {
        # Keep this list for commands that are genuinely unsafe to recreate.
        # Do not use it as a broad cleanup bucket; users may intentionally keep
        # expanded OBD sensors even when a value is temporarily unavailable.
        "HONDA_ATF_TEMP_8220",
        "HONDA_ATF_TEMP_9023",
        "HONDA_ATF_TEMP_2201",
        "HONDA_ATF_TEMP_2201_TCM",
        "HONDA_ATF_TEMP_2201_TCM_7E1",
        # These were previously auto-added defaults, but they clutter the
        # device with low-value/duplicate-looking live percentage sensors.
        "ENGINE_LOAD",
        "THROTTLE_POSITION",
        "INTAKE_AIR_TEMP",
        "GET_PENDING_DTC",
        "GET_PERMANENT_DTC",
    }
)

# Defaults
DEFAULT_NAME = DOMAIN
DEFAULT_CHARACTERISTIC_UUID_READ = "0000fff1-0000-1000-8000-00805f9b34fb"
DEFAULT_CHARACTERISTIC_UUID_WRITE = "0000fff2-0000-1000-8000-00805f9b34fb"
DEFAULT_CACHED_VALUES = False
DEFAULT_CREATE_VEHICLE_ENTITIES = False
# when the device is in range, and the car is on, poll live data quickly without
# keeping BLE/ELM/Torque backfeed in a constant one-second loop.
DEFAULT_FAST_POLL = 5
# when the device is in range, but the car is off, we need to poll occasionally
DEFAULT_SLOW_POLL = 60
MIN_SLOW_POLL = 60
# when the device disappears from HA Bluetooth, keep probing often enough to
# recover from flaky/quiet adapters even if a rediscovery callback is missed.
DEFAULT_XS_POLL = 30
DEFAULT_BLE_TIMEOUT = 12
DEFAULT_TORQUE_BACKFEED_INTERVAL = 5
# Do not open a BLE GATT session, reset the ELM adapter, or query ECU data
# during HA's startup tail. This keeps setup lightweight while preserving
# advertisement-based BLE diagnostics immediately after boot.
DEFAULT_STARTUP_BLE_DEFER = 90

ICON_KEYWORDS: Final[dict[str, str]] = {
    # --- Speed & Rotations ---
    "rpm": "mdi:engine",
    "speed": "mdi:speedometer",
    "velocity": "mdi:speedometer",

    # --- Temperature Metrics ---
    "temp": "mdi:thermometer",
    "temperature": "mdi:thermometer",
    "coolant": "mdi:thermometer",

    # --- Electrical / Battery Systems ---
    "voltage": "mdi:sine-wave",
    "volt": "mdi:sine-wave",
    "v": "mdi:sine-wave",
    "battery": "mdi:battery",
    "current": "mdi:current-ac",

    # --- Pressures & Gauges ---
    "pressure": "mdi:gauge",
    "bar": "mdi:gauge",
    "psi": "mdi:gauge",
    "kpa": "mdi:gauge",
    "vacuum": "mdi:gauge-empty",

    # --- Fuel & Air Dynamics ---
    "fuel": "mdi:gas-station",
    "ethanol": "mdi:gas-station",
    "rate": "mdi:gas-station-outline",       # e.g., FUEL_RATE
    "level": "mdi:water-percent",            # e.g., FUEL_LEVEL_INPUT_A_B
    "ratio": "mdi:aspect-ratio",             # e.g., AIR_FUEL_EQUIV_RATIO
    "equivalence": "mdi:aspect-ratio",
    "maf": "mdi:air-filter",                 # Mass Air Flow
    "flow": "mdi:air-filter",
    "air": "mdi:air-conditioner",
    "throttle": "mdi:gauge",                 # Throttle positions
    "egr": "mdi:pipe-valve",                 # Exhaust Gas Recirculation

    # --- Exhaust, Emissions & Environment ---
    "sensor": "mdi:leak",                    # Generic fallback sensor
    "sensors": "mdi:leak",
    "o2": "mdi:molecule",                    # Oxygen sensors
    "nox": "mdi:smog",                       # NOx emissions metrics
    "particulate": "mdi:scooter",            # DPF (Diesel Particulate Filter)
    "dpf": "mdi:smoke-detector-alert",
    "catalyst": "mdi:factory",

    # --- Odometers, Timers & Distances ---
    "time": "mdi:clock-outline",
    "runtime": "mdi:timer-outline",
    "count": "mdi:counter",
    "counters": "mdi:counter",
    "distance": "mdi:map-marker-distance",
    "mil": "mdi:engine-outline",             # Malfunction Indicator Lamp distance
    "odometer": "mdi:counter",

    # --- Engine Loads & Ratios ---
    "load": "mdi:weight",
    "torque": "mdi:torque",
    "trim": "mdi:tune",                      # e.g., SHORT_TERM_FUEL_TRIM
    "trims": "mdi:tune",
    "advance": "mdi:angle-acute",            # Timing advance

    # --- Vehicle Metadata (Mode 09) ---
    "vin": "mdi:card-account-details",       # Vehicle Identification Number
    "id": "mdi:identifier",                  # Calibration IDs
    "cvn": "mdi:shield-check",               # Calibration Verification Number

    # --- Trouble Codes (Mode 03 / Mode 04) ---
    "dtc": "mdi:alert-octagon",              # Diagnostic Trouble Code strings
    "clear": "mdi:alert-octagon-check",      # Clear DTC command
}

STARTUP_MESSAGE = f"""
-------------------------------------------------------------------
{NAME}
This is a custom integration!
If you have any issues with this you need to open an issue here:
{ISSUE_URL}
-------------------------------------------------------------------
"""
