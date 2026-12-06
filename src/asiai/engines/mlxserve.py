"""mlx-serve inference engine adapter.

mlx-serve (github.com/ddalcu/mlx-serve) is a native MLX inference server for
Apple Silicon, written in Zig. It exposes OpenAI, Anthropic and Ollama
compatible APIs on port 11234, and llama.cpp-style ``/health`` and ``/props``.
"""

from __future__ import annotations

from asiai.engines.detect import _mlx_serve_version
from asiai.engines.openai_compat import OpenAICompatEngine


class MlxServeEngine(OpenAICompatEngine):
    """Adapter for mlx-serve (OpenAI-compatible API on port 11234 by default)."""

    _generate_endpoint = "/v1/chat/completions"
    _generate_mode = "chat"
    _model_format = "MLX"

    @property
    def name(self) -> str:
        return "mlxserve"

    def version(self) -> str:
        """Return the mlx-serve version reported by /props."""
        return _mlx_serve_version(self.base_url, self._http_kwargs())
