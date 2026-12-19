from pathlib import Path

import pytest

import custom_components

# The test plugin ships its own `custom_components` package; add ours to it.
_OURS = str(Path(__file__).resolve().parents[1] / "custom_components")
if _OURS not in custom_components.__path__:
    custom_components.__path__.insert(0, _OURS)

pytest_plugins = ["pytest_homeassistant_custom_component"]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(recorder_db_url, enable_custom_integrations):
    yield  # recorder_db_url first: the recorder fixture must come before hass
