"""Keep the ledger consistent in Home Assistant backups.

Home Assistant copies the database file and its WAL at different moments. Without
this, a checkpoint in between can leave an unreadable copy in the backup.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def _call(hass: HomeAssistant, method: str) -> None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is not ConfigEntryState.LOADED:
            continue
        try:
            await hass.async_add_executor_job(getattr(entry.runtime_data.ledger, method))
        except Exception:  # noqa: BLE001 - never block the backup of Home Assistant itself
            _LOGGER.exception("Ledger %s failed; the ledger in this backup may be unreadable", method)


async def async_pre_backup(hass: HomeAssistant) -> None:
    """Called before a backup starts."""
    await _call(hass, "begin_backup")


async def async_post_backup(hass: HomeAssistant) -> None:
    """Called after a backup finishes."""
    await _call(hass, "end_backup")
