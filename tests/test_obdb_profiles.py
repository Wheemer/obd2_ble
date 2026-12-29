"""Tests for OBDb profile import and formula handling."""

import importlib.util
from pathlib import Path

from elm327_obdii import ProfileConfig
from elm327_obdii._core.elm327_parsing import extract_clean_payload
from elm327_obdii._core.fmt_evaluator import evaluate_fmt
from elm327_obdii.profiles.obdb import import_obdb_profile

_PROFILE_ADAPTER_PATH = (
    Path(__file__).parents[1] / "custom_components" / "obd2_ble" / "obdb_profiles.py"
)
_PROFILE_ADAPTER_SPEC = importlib.util.spec_from_file_location(
    "obd2_ble_obdb_profiles", _PROFILE_ADAPTER_PATH
)
assert _PROFILE_ADAPTER_SPEC is not None and _PROFILE_ADAPTER_SPEC.loader is not None
_PROFILE_ADAPTER = importlib.util.module_from_spec(_PROFILE_ADAPTER_SPEC)
_PROFILE_ADAPTER_SPEC.loader.exec_module(_PROFILE_ADAPTER)


def test_profile_round_trip_keeps_custom_signal_metadata():
    raw = {
        "commands": [{
            "hdr": "7E0",
            "rax": "7E8",
            "proto": "15765-4-11bit",
            "cmd": {"22": "2028"},
            "signals": [{
                "id": "sample-temp",
                "name": "Sample temperature",
                "fmt": {"bix": 0, "len": 8, "mul": 1, "div": 1, "add": -40, "unit": "celsius"},
            }],
        }]
    }
    profile = import_obdb_profile(repo_default=raw, make="Example", model="Car")
    stored = ProfileConfig.from_dict(profile.to_dict())
    assert len(stored.custom_pids) == 1
    signal = stored.custom_pids[0]
    assert signal.id == "sample-temp"
    assert signal.can_header == "7E0"
    assert signal.can_filter == "7E8"
    assert evaluate_fmt([0x50], signal.fmt) == 40.0


def test_profile_reply_filter_rejects_other_ecus():
    response = b"7E9 04 62 20 28 50 00\r7E8 04 62 20 28 50 00\r>"

    assert extract_clean_payload(response, "22", query="2028", can_filter="7E8") == [0x50]
    assert extract_clean_payload(response, "22", query="2028", can_filter="7EA") == []


def test_empty_profile_is_valid():
    assert import_obdb_profile(repo_default={"commands": []}).custom_pids == []


def test_profile_import_can_filter_signals_by_model_year():
    raw = {
        "commands": [
            {
                "proto": "15765-4-11bit",
                "cmd": {"22": "2028"},
                "filter": {"from": 2010, "to": 2015},
                "signals": [{"id": "early", "name": "Early", "fmt": {"bix": 0, "len": 8}}],
            },
            {
                "proto": "15765-4-11bit",
                "cmd": {"22": "2029"},
                "filter": {"from": 2016, "to": 2020},
                "signals": [{"id": "late", "name": "Late", "fmt": {"bix": 0, "len": 8}}],
            },
        ]
    }

    profile = import_obdb_profile(repo_default=raw, selected_year=2012)

    assert [signal.id for signal in profile.custom_pids] == ["early"]


def test_profile_import_adapter_module_loads():
    assert _PROFILE_ADAPTER.async_import_profile.__name__ == "async_import_profile"
