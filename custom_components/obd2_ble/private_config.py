"""Read household authentication outside the update-managed component folder."""
from __future__ import annotations

import json
import os
from pathlib import Path


def load_phone_gate_token(config_dir: str | Path | None = None) -> str:
    """Return the configured token, or fail closed when none is available."""
    if "OBD2_BLE_PHONE_GATE_TOKEN" in os.environ:
        return os.environ["OBD2_BLE_PHONE_GATE_TOKEN"]
    root = Path(config_dir or os.environ.get("HA_CONFIG_DIR", "/config"))
    try:
        settings = json.loads((root / "obd2_ble_private.json").read_text())
    except (OSError, ValueError):
        return ""
    if not isinstance(settings, dict):
        return ""
    token = settings.get("phone_gate_token")
    return token if isinstance(token, str) else ""
