from typing import Literal

from app.core.config import get_settings
from app.providers.base import ColabAPIError, ColabControlProvider, JupyterProxyProvider
from app.providers.colab_control import LiveColabControlProvider
from app.providers.jupyter_proxy import LiveJupyterProxyProvider
from app.providers.mock_colab import MockColabControlProvider
from app.providers.mock_jupyter import MockJupyterProxyProvider


class ProviderRegistry:
    def __init__(self) -> None:
        settings = get_settings()
        self._mode: Literal["mock", "live"] = settings.colab_console_mode
        self.live_control = LiveColabControlProvider()
        self.mock_control = MockColabControlProvider()
        self.live_jupyter = LiveJupyterProxyProvider()
        self.mock_jupyter = MockJupyterProxyProvider()

    @property
    def mode(self) -> Literal["mock", "live"]:
        return self._mode

    def set_mode(self, mode: Literal["mock", "live"]) -> Literal["mock", "live"]:
        if mode == "live" and not get_settings().has_google_oauth_config:
            raise ColabAPIError(
                "Cannot switch to live mode: GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are empty in .env.",
                status_code=400,
                reason="OAUTH_NOT_CONFIGURED",
            )
        self._mode = mode
        return self._mode

    def get_control(self, mode: str | None = None) -> ColabControlProvider:
        target = mode or self._mode
        return self.live_control if target == "live" else self.mock_control

    def get_jupyter(self, mode: str | None = None) -> JupyterProxyProvider:
        target = mode or self._mode
        return self.live_jupyter if target == "live" else self.mock_jupyter

    async def aclose(self) -> None:
        await self.live_control.aclose()
        await self.live_jupyter.aclose()


registry = ProviderRegistry()
