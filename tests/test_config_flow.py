"""Tests for the incomplete configuration flow."""

from homeassistant import data_entry_flow
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import mock_component


async def test_setup_aborts_until_implemented(hass: HomeAssistant) -> None:
    """Do not create a nonfunctional entry while the integration is incomplete."""
    mock_component(hass, "conversation")
    result = await hass.config_entries.flow.async_init(
        "hermes", context={"source": "user"}
    )

    assert result["type"] is data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "not_implemented"
    assert hass.config_entries.async_entries("hermes") == []
