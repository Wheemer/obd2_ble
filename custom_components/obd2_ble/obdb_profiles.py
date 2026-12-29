"""OBDb profile access for obd2_ble.

Profiles are fetched at configuration time and stored in the config entry;
vehicle data is not bundled with the integration.
"""
from __future__ import annotations

import logging

import aiohttp
from elm327_obdii import ProfileConfig, extract_obdb_model_years, import_obdb_profile
from elm327_obdii.profiles.fetch import (
    fetch_obdb_repo_default_json,
    fetch_obdb_vehicles,
)

_LOGGER = logging.getLogger(__name__)


async def async_fetch_vehicles() -> dict[tuple[str, str], str]:
    """Return the current OBDb make/model catalog."""
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            return await fetch_obdb_vehicles(session)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.warning("Unable to fetch OBDb vehicle catalog: %s", err)
        return {}


async def async_import_profile(
    make: str,
    model: str,
    repo: str,
    selected_year: int | None = None,
) -> tuple[ProfileConfig, list[int]] | None:
    """Fetch and import one OBDb repository profile."""
    timeout = aiohttp.ClientTimeout(total=20)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            raw = await fetch_obdb_repo_default_json(session, make, model, repo=repo)
        if not isinstance(raw, dict):
            _LOGGER.warning("OBDb profile %s returned an unexpected payload", repo)
            return None
        return (
            import_obdb_profile(repo_default=raw, selected_year=selected_year, make=make, model=model),
            extract_obdb_model_years(raw),
        )
    except (aiohttp.ClientError, TimeoutError, ValueError, TypeError) as err:
        _LOGGER.warning("Unable to import OBDb profile %s: %s", repo, err)
        return None
