"""Generic OpenAI-compatible provider for custom endpoints."""

from typing import Any

from providers.openai_provider import OpenAIProvider

# The most tokens one answer may take, in the older parameter: the one every
# server that speaks this API knows, and a number a local model's context
# has room for.
MAX_TOKENS = 4096


class OpenAICompatProvider(OpenAIProvider):
    """OpenAI-compatible provider with custom base_url."""

    name = "openai_compat"
    display_name = "Custom API"

    def __init__(self, api_key: str, base_url: str, model: str, display_name: str = "Custom API"):
        super().__init__(api_key=api_key, base_url=base_url)
        self._custom_model = model
        self.display_name = display_name

    def models(self) -> list[str]:
        return [self._custom_model]

    def _bounds(self, tools: bool) -> dict[str, Any]:
        return {"max_tokens": MAX_TOKENS}
