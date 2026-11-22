"""llama.cpp server inference engine adapter.

llama.cpp server (``llama-server``) is installable via ``brew install llama.cpp``.
It exposes an OpenAI-compatible API on port 8080 by default, plus /health and /props.
"""

from __future__ import annotations

import logging
import os

from asiai.collectors.system import running_engine_version
from asiai.engines.detect import http_get_json
from asiai.engines.openai_compat import OpenAICompatEngine

logger = logging.getLogger("asiai.engines.llamacpp")


class LlamaCppEngine(OpenAICompatEngine):
    """Adapter for llama.cpp server (OpenAI-compatible + /health, /props)."""

    _generate_endpoint = "/v1/chat/completions"
    _generate_mode = "chat"
    _model_format = "GGUF"

    @property
    def name(self) -> str:
        return "llamacpp"

    def version(self) -> str:
        """Version of the llama.cpp server answering, from ``/props`` then from
        its process. Never the installed formula: the server measured may be
        another build."""
        data, _ = http_get_json(f"{self.base_url}/props", **self._http_kwargs())
        if data and isinstance(data, dict):
            build_info = data.get("build_info")
            if isinstance(build_info, dict) and build_info.get("version"):
                return str(build_info["version"])
            if isinstance(build_info, str) and build_info.strip():
                return build_info.strip()
        return running_engine_version(self.base_url, ("llama.cpp",))

    def is_reachable(self) -> bool:
        """Check /health endpoint (unique to llama.cpp)."""
        data, _ = http_get_json(f"{self.base_url}/health", **self._http_kwargs())
        if data and isinstance(data, dict):
            return data.get("status") == "ok"
        return False

    def list_running(self) -> list:
        """List running models, enriched with context_length from /props.

        Preset-managed instances load a stable symlink (``active.gguf``)
        and the API reports that alias, which tells an operator nothing —
        resolve it to the real model filename when possible.
        """
        models = super().list_running()
        ctx_len = 0
        alias = ""
        resolved = ""
        data, _ = http_get_json(f"{self.base_url}/props", **self._http_kwargs())
        if data and isinstance(data, dict):
            gen_settings = data.get("default_generation_settings", {})
            if isinstance(gen_settings, dict):
                ctx_len = gen_settings.get("n_ctx", 0)
            alias, resolved = self._resolve_model_symlink(data.get("model_path"))
        for m in models:
            if ctx_len > 0:
                m.context_length = ctx_len
            # Only rewrite the DEFAULT alias (the file's own basename): a
            # custom --alias is an operator choice and must stay untouched.
            if resolved and m.name == alias:
                m.name = resolved
        return models

    @staticmethod
    def _resolve_model_symlink(model_path: object) -> tuple[str, str]:
        """``(default_alias, real_filename)`` behind a model-path symlink.

        The collector runs on the same host as a locally-detected engine,
        so resolving the path is legitimate; for a remote ``--url`` engine
        the path does not exist locally and both values stay empty (the
        reported name is kept). Never raises.
        """
        if not isinstance(model_path, str) or not model_path:
            return ("", "")
        try:
            if not os.path.islink(model_path):
                return ("", "")
            real_base = os.path.basename(os.path.realpath(model_path))
        except OSError:
            return ("", "")
        alias = os.path.basename(model_path)
        if not real_base or real_base == alias:
            return ("", "")
        return (alias, real_base)

    def scrape_metrics(self) -> dict:
        """Scrape llama.cpp /metrics for inference activity."""
        from asiai.collectors.inference import scrape_prometheus_metrics

        return scrape_prometheus_metrics(
            f"{self.base_url}/metrics", headers=self.auth_headers() or None
        )
