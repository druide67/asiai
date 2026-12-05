"""Splash inference engine adapter.

Splash (github.com/incoai/splash) serves GGUF and MLX models on Apple Silicon
with DFlash2 speculative decoding. It exposes OpenAI and Anthropic compatible
APIs on port 8000 and ``/health``, but no version endpoint.
"""

from __future__ import annotations

from asiai.engines.detect import _splash_version
from asiai.engines.openai_compat import OpenAICompatEngine


class SplashEngine(OpenAICompatEngine):
    """Adapter for Splash (OpenAI-compatible API on port 8000 by default)."""

    _generate_endpoint = "/v1/chat/completions"
    _generate_mode = "chat"

    @property
    def name(self) -> str:
        return "splash"

    def version(self) -> str:
        """Return the version of the Homebrew keg the serving process runs from."""
        return _splash_version(self.base_url)
