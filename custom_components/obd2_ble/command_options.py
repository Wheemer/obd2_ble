"""Helpers for configured OBD command options."""

from __future__ import annotations

import logging
from typing import Any

from obdii import Command

from .const import (
    CONF_COMMAND,
    CONF_COMMANDS,
    CONF_CREATE_VEHICLE_ENTITIES,
    DEFAULT_BACKFEED_COMMAND_NAMES,
    DEFAULT_COMMAND_NAMES,
    DEFAULT_CREATE_VEHICLE_ENTITIES,
    REMOVED_COMMAND_NAMES,
)
from .enhanced_commands import get_command

_LOGGER = logging.getLogger(__name__)


def _backfeed_only_mode(options: dict[str, Any]) -> bool:
    """Return whether the entry is acting as a Torque backfeed instead of local sensors."""
    return not bool(
        options.get(CONF_CREATE_VEHICLE_ENTITIES, DEFAULT_CREATE_VEHICLE_ENTITIES)
    )


def command_configs_from_options(options: dict[str, Any]) -> list[dict[str, Any]]:
    """Return configured command option rows.

    Once a config entry has an explicit command list, respect it exactly. Older
    builds appended every default command here, which made trimmed backfeed
    setups expand back into a noisy full PID scan after reload.
    """
    if CONF_COMMANDS in options:
        command_configs: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in options[CONF_COMMANDS]:
            if isinstance(item, str):
                command_name = item
                command_config = {CONF_COMMAND: command_name}
            elif isinstance(item, dict):
                command_name = item.get(CONF_COMMAND)
                command_config = dict(item)
            else:
                _LOGGER.warning("Ignoring invalid OBD command option row: %r", item)
                continue

            if not command_name or command_name in REMOVED_COMMAND_NAMES or command_name in seen:
                continue
            seen.add(command_name)
            command_configs.append(command_config)
        if _backfeed_only_mode(options):
            backfeed_names = set(DEFAULT_BACKFEED_COMMAND_NAMES)
            return [
                command_config
                for command_config in command_configs
                if command_config.get(CONF_COMMAND) in backfeed_names
            ]
        return command_configs

    default_commands = (
        DEFAULT_BACKFEED_COMMAND_NAMES
        if _backfeed_only_mode(options)
        else DEFAULT_COMMAND_NAMES
    )
    return [{CONF_COMMAND: command} for command in default_commands]


def commands_from_options(options: dict[str, Any]) -> set[Command]:
    """Return command objects selected by config-entry options."""
    commands: set[Command] = set()
    for command_config in command_configs_from_options(options):
        command_name = command_config.get(CONF_COMMAND)
        if command_name in REMOVED_COMMAND_NAMES:
            continue
        try:
            commands.add(get_command(command_name))
        except KeyError:
            _LOGGER.error("Command %s not found in obdii.commands, skipping", command_name)
    return commands
