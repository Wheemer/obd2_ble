"""Extra OBD commands not always exposed as named Mode 01 PIDs."""

from __future__ import annotations

from obdii import Command

# Mode 03 / 07 / 0A — stored, pending, permanent DTCs (SAE J1979).
_GET_DTC = Command(mode=3, pid="", expected_bytes=0, units="string")
_GET_DTC.name = "GET_DTC"

_GET_PENDING_DTC = Command(mode=7, pid="", expected_bytes=0, units="string")
_GET_PENDING_DTC.name = "GET_PENDING_DTC"

_GET_PERMANENT_DTC = Command(mode=10, pid="", expected_bytes=0, units="string")
_GET_PERMANENT_DTC.name = "GET_PERMANENT_DTC"

EXTRA_COMMANDS: dict[str, Command] = {
    "GET_DTC": _GET_DTC,
    "GET_PENDING_DTC": _GET_PENDING_DTC,
    "GET_PERMANENT_DTC": _GET_PERMANENT_DTC,
}
