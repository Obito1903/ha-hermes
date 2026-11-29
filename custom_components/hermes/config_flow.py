"""Configuration flow for Hermes."""

from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

from .const import DOMAIN


class HermesConfigFlow(ConfigFlow, domain=DOMAIN):
    """Prevent configuration until gateway support is implemented."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explain that the integration is not ready to configure."""
        return self.async_abort(reason="not_implemented")
