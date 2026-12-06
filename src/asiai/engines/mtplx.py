"""MTPLX inference engine adapter.

MTPLX is a third-party MLX-based inference server for Apple Silicon
(github.com/youssofal/MTPLX) with native MTP speculative decoding.  It
exposes an OpenAI-compatible API and is installable via
``brew tap youssofal/mtplx && brew install mtplx``.
"""

from __future__ import annotations

import logging

from asiai.collectors.system import running_engine_version
from asiai.engines.openai_compat import OpenAICompatEngine

logger = logging.getLogger("asiai.engines.mtplx")


class MtplxEngine(OpenAICompatEngine):
    """Adapter for MTPLX inference server (OpenAI-compatible API, quickstart port varies)."""

    _generate_endpoint = "/v1/chat/completions"
    _generate_mode = "chat"
    _model_format = "MLX"

    @property
    def name(self) -> str:
        return "mtplx"

    def version(self) -> str:
        """Version of the MTPLX process serving requests: the package in the
        virtualenv or keg it runs from, else the ``venv-X.Y.Z`` directory named
        by ``/health.mlx_runtime.path``. Never the installed formula."""
        import re

        from asiai.engines.detect import http_get_json

        running = running_engine_version(self.base_url, ("mtplx",), ("mtplx",))
        if running:
            return running
        try:
            data, _ = http_get_json(f"{self.base_url}/health", **self._http_kwargs())
            path = ((data or {}).get("mlx_runtime") or {}).get("path") or ""
            m = re.search(r"/venv-(\d+(?:\.\d+)+)/", path)
            if m:
                return m.group(1)
        except Exception:
            pass
        return ""
