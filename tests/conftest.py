"""Shared fixtures."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

from homeassistant.core import HomeAssistant
import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from this repo."""


@pytest.fixture
def config_dir(hass: HomeAssistant, tmp_path: Path) -> Generator[Path]:
    """Point Home Assistant's config directory at an empty temp folder."""
    original = hass.config.config_dir
    hass.config.config_dir = str(tmp_path)
    yield tmp_path
    hass.config.config_dir = original
