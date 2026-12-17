"""Keep private authentication through Marketplace installs and missing files."""
import importlib.util
import json
from pathlib import Path

import pytest

path = Path(__file__).parents[1] / "custom_components/obd2_ble/private_config.py"
spec = importlib.util.spec_from_file_location("obd_private_config", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_token_survives_component_replacement(tmp_path, monkeypatch):
    monkeypatch.delenv("OBD2_BLE_PHONE_GATE_TOKEN", raising=False)
    settings = tmp_path / "obd2_ble_private.json"
    settings.write_text(json.dumps({"phone_gate_token": "test-household-token"}))
    component = tmp_path / "custom_components" / "obd2_ble"
    component.mkdir(parents=True)
    (component / "const.py").write_text("replacement")
    assert module.load_phone_gate_token(tmp_path) == "test-household-token"


@pytest.mark.parametrize("content", [None, "invalid-json", "[]", "{}", '{"phone_gate_token": 1}'])
def test_missing_or_invalid_settings_fail_closed(tmp_path, monkeypatch, content):
    monkeypatch.delenv("OBD2_BLE_PHONE_GATE_TOKEN", raising=False)
    if content is not None:
        (tmp_path / "obd2_ble_private.json").write_text(content)
    assert module.load_phone_gate_token(tmp_path) == ""


def test_environment_override(tmp_path, monkeypatch):
    monkeypatch.setenv("OBD2_BLE_PHONE_GATE_TOKEN", "test-environment-token")
    assert module.load_phone_gate_token(tmp_path) == "test-environment-token"


def test_empty_override_fails_closed(tmp_path, monkeypatch):
    (tmp_path / "obd2_ble_private.json").write_text('{"phone_gate_token":"fallback"}')
    monkeypatch.setenv("OBD2_BLE_PHONE_GATE_TOKEN", "")
    assert module.load_phone_gate_token(tmp_path) == ""
