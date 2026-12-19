"""The backup platform is found by Home Assistant and never blocks a backup."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from homeassistant.components.backup import manager as backup_manager
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.energiegrootboek import backup


async def test_platform(hass):
    registry = SimpleNamespace(platforms={})
    backup_manager.BackupManager._add_platform_pre_post_handler(registry, "energiegrootboek", backup)
    assert "energiegrootboek" in registry.platforms

    await backup.async_pre_backup(hass)  # no entry: nothing happens
    entry = MockConfigEntry(domain="energiegrootboek", state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(ledger=MagicMock())
    await backup.async_pre_backup(hass)
    await backup.async_post_backup(hass)
    entry.runtime_data.ledger.begin_backup.assert_called_once()
    entry.runtime_data.ledger.end_backup.assert_called_once()

    entry.runtime_data.ledger.begin_backup.side_effect = RuntimeError("ledger is not open")
    with patch.object(backup._LOGGER, "exception") as log:
        await backup.async_pre_backup(hass)
    log.assert_called_once()
