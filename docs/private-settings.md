# Private phone-gate authentication

Keep the existing phone-gate token in `obd2_ble_private.json` in the Home Assistant configuration directory, outside `custom_components`:

```json
{"phone_gate_token": "YOUR_EXISTING_TOKEN"}
```

The token is also accepted through `OBD2_BLE_PHONE_GATE_TOKEN`. An explicit empty environment override disables authenticated requests. With no valid token configured, the phone-gate endpoint rejects requests.

Container installations use `/config` by default. A different configuration directory can be selected with `HA_CONFIG_DIR`. The token file is private deployment configuration; do not commit it. It survives Marketplace updates because the installer only replaces the integration folder.
