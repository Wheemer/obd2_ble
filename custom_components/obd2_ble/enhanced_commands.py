"""Enhanced manufacturer-specific OBD commands."""

from obdii import Command, commands as veh_commands


def _named_command(name: str, **kwargs) -> Command:
    """Create a py-obdii command with a stable integration command key."""
    command = Command(**kwargs)
    command.name = name
    return command


ENHANCED_COMMANDS: dict[str, Command] = {
    # 2008 Honda Fit 29-bit CAN. Live raw probe answered to functional header
    # 18DB33F1 with a 62 22 01 payload; byte AA decodes as deg C with AA - 40.
    "HONDA_ATF_TEMP": _named_command(
        "HONDA_ATF_TEMP",
        mode=0x22,
        pid="2201",
        expected_bytes=38,
        units="°C",
    ),
}

COMMAND_LABELS: dict[str, str] = {
    "ENGINE_SPEED": "Engine RPM",
    "VEHICLE_SPEED": "Speed",
    "ENGINE_LOAD": "Engine Load",
    "THROTTLE_POSITION": "Throttle",
    "INTAKE_AIR_TEMP": "Intake Temp",
    "ENGINE_COOLANT_TEMP": "Coolant Temp",
    "FUEL_LEVEL": "Fuel Level",
    "VEHICLE_VOLTAGE": "Battery Voltage",
    "ENGINE_RUN_TIME": "Run Time",
    "HONDA_ATF_TEMP": "ATF Temp",
}


def get_command(name: str) -> Command:
    """Return a built-in or enhanced OBD command by name."""
    try:
        return veh_commands[name]
    except KeyError:
        return ENHANCED_COMMANDS[name]


def available_enhanced_commands() -> list[Command]:
    """Return opt-in enhanced commands."""
    return list(ENHANCED_COMMANDS.values())


def command_label(command: Command) -> str:
    """Return a user-facing label for a command."""
    return COMMAND_LABELS.get(
        command.name,
        " ".join(command.name.replace("_", " ").split()).capitalize(),
    )
