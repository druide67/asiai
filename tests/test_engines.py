"""Tests for engine detection and adapters."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from asiai.engines.detect import (
    detect_engine_type,
    detect_engines,
    detect_port_process,
    discover_via_processes,
    http_get_json,
    http_post_json,
)
from asiai.engines.llamacpp import LlamaCppEngine
from asiai.engines.lmstudio import LMStudioEngine
from asiai.engines.mlxlm import MlxLmEngine
from asiai.engines.mtplx import MtplxEngine
from asiai.engines.ollama import OllamaEngine
from asiai.engines.vllm_mlx import VllmMlxEngine
from asiai.engines.vmlx import VmlxEngine


class TestHttpGetJson:
    def test_success(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"version": "0.17.4"}'
        mock_resp.headers = MagicMock()
        mock_resp.headers.items.return_value = [("Content-Type", "application/json")]
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("asiai.engines.detect.urlopen", return_value=mock_resp):
            data, headers = http_get_json("http://localhost:11434/api/version")

        assert data == {"version": "0.17.4"}
        assert headers["content-type"] == "application/json"

    def test_connection_error(self):
        with patch("asiai.engines.detect.urlopen", side_effect=OSError("refused")):
            data, headers = http_get_json("http://localhost:11434/api/version")

        assert data is None
        assert headers == {}


class TestDetectEngineType:
    def test_ollama(self):
        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return {"version": "0.17.4"}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:11434")

        assert engine == "ollama"
        assert version == "0.17.4"

    def test_lmstudio(self):
        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": []}, {"x-lm-studio-version": "0.3.5"}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:1234")

        assert engine == "lmstudio"
        assert version == "0.3.5"

    def test_unknown(self):
        with patch("asiai.engines.detect.http_get_json", return_value=(None, {})):
            engine, version = detect_engine_type("http://localhost:9999")

        assert engine == "unknown"
        assert version == ""


class TestOllamaEngine:
    def _mock_get(self, responses: dict):
        def mock(url, timeout=5):
            for path, resp in responses.items():
                if path in url:
                    return resp, {}
            return None, {}

        return mock

    def test_is_reachable(self):
        with patch(
            "asiai.engines.ollama.http_get_json",
            return_value=({"version": "0.17.4"}, {}),
        ):
            engine = OllamaEngine("http://localhost:11434")
            assert engine.is_reachable()

    def test_list_running(self):
        ps_response = {
            "models": [
                {
                    "name": "qwen3-coder:30b",
                    "size_vram": 20_000_000_000,
                    "size": 16_000_000_000,
                    "details": {"format": "gguf", "quantization_level": "Q4_K_M"},
                }
            ]
        }
        show_response = {"model_info": {"llama.context_length": 32768}}
        mock = self._mock_get({"/api/ps": ps_response})
        with (
            patch("asiai.engines.ollama.http_get_json", side_effect=mock),
            patch("asiai.engines.ollama.http_post_json", return_value=(show_response, {})),
        ):
            engine = OllamaEngine("http://localhost:11434")
            models = engine.list_running()

        assert len(models) == 1
        assert models[0].name == "qwen3-coder:30b"
        assert models[0].size_vram == 20_000_000_000
        assert models[0].quantization == "Q4_K_M"
        assert models[0].context_length == 32768

    def test_list_running_no_context_length(self):
        ps_response = {"models": [{"name": "test:latest", "details": {}}]}
        mock = self._mock_get({"/api/ps": ps_response})
        with (
            patch("asiai.engines.ollama.http_get_json", side_effect=mock),
            patch("asiai.engines.ollama.http_post_json", return_value=(None, {})),
        ):
            engine = OllamaEngine("http://localhost:11434")
            models = engine.list_running()

        assert len(models) == 1
        assert models[0].context_length == 0

    def test_list_available(self):
        tags_response = {
            "models": [
                {"name": "llama3:8b", "size": 4_000_000_000},
                {"name": "qwen3-coder:30b", "size": 16_000_000_000},
            ]
        }
        mock = self._mock_get({"/api/tags": tags_response})
        with patch("asiai.engines.ollama.http_get_json", side_effect=mock):
            engine = OllamaEngine("http://localhost:11434")
            models = engine.list_available()

        assert len(models) == 2


class TestOllamaMeasureLoadTime:
    def test_load_time_from_api(self):
        def mock_post(url, data, timeout=300):
            if "/api/generate" in url:
                return {"load_duration": 2_000_000_000}, {}  # 2s in ns
            return None, {}

        with patch("asiai.engines.ollama.http_post_json", side_effect=mock_post):
            engine = OllamaEngine("http://localhost:11434")
            result = engine.measure_load_time("test-model")

        assert result == 2000.0  # 2000 ms

    def test_load_time_no_data(self):
        with patch("asiai.engines.ollama.http_post_json", return_value=(None, {})):
            engine = OllamaEngine("http://localhost:11434")
            result = engine.measure_load_time("test-model")

        assert result == 0.0


class TestHttpPostJson:
    def test_success(self):
        mock_resp = MagicMock()
        mock_resp.read.return_value = b'{"response": "hello"}'
        mock_resp.headers = MagicMock()
        mock_resp.headers.items.return_value = [("Content-Type", "application/json")]
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("asiai.engines.detect.urlopen", return_value=mock_resp):
            data, headers = http_post_json("http://localhost/api", {"prompt": "hi"})

        assert data == {"response": "hello"}

    def test_error(self):
        with patch("asiai.engines.detect.urlopen", side_effect=OSError("refused")):
            data, headers = http_post_json("http://localhost/api", {"prompt": "hi"})

        assert data is None
        assert headers == {}


def _ollama_stream_response(chunks: list[dict]):
    """Build a mock urlopen response yielding NDJSON lines (Ollama /api/generate stream)."""
    lines = [json.dumps(c).encode() + b"\n" for c in chunks]

    class MockResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter(lines)

    return MockResp()


class TestOllamaGenerate:
    def test_generate_success(self):
        chunks = [
            {"response": "class BST:"},
            {"response": "\n    pass"},
            {
                "done": True,
                "eval_count": 150,
                "eval_duration": 3_000_000_000,
                "prompt_eval_duration": 800_000_000,
                "total_duration": 4_000_000_000,
            },
        ]

        with (
            patch("asiai.engines.ollama.urlopen", return_value=_ollama_stream_response(chunks)),
            patch("asiai.engines.ollama.time") as mock_time,
        ):
            # t0, first token (0.2), last token (3.18). Unified client-side decode:
            # (150-1) tokens over the 2.98s span = 50 tok/s.
            mock_time.monotonic.side_effect = [0.0, 0.2, 3.18]
            engine = OllamaEngine("http://localhost:11434")
            result = engine.generate("test-model", "Write a BST", 512)

        assert result.tokens_generated == 150
        assert result.tok_per_sec == 50.0
        assert result.ttft_ms == 800.0  # server-native prompt eval, unchanged
        assert result.text == "class BST:\n    pass"
        assert result.error == ""

    def test_generate_error(self):
        # Streaming server returns an error chunk without `done=True` —
        # the engine never sees a final chunk and reports the truncation.
        chunks = [{"error": "model not found"}]

        with patch(
            "asiai.engines.ollama.urlopen",
            return_value=_ollama_stream_response(chunks),
        ):
            engine = OllamaEngine("http://localhost:11434")
            result = engine.generate("bad-model", "hello", 512)

        assert "no final chunk" in result.error

    def test_generate_connection_failed(self):
        with patch(
            "asiai.engines.ollama.urlopen",
            side_effect=ConnectionRefusedError("Connection refused"),
        ):
            engine = OllamaEngine("http://localhost:11434")
            result = engine.generate("model", "hello", 512)

        assert "Connection refused" in result.error


def _sse_response(chunks: list[dict]):
    """Build a mock HTTP response that yields SSE lines."""
    lines: list[bytes] = []
    for chunk in chunks:
        lines.append(f"data: {json.dumps(chunk)}\n".encode())
        lines.append(b"\n")
    lines.append(b"data: [DONE]\n")
    lines.append(b"\n")

    class MockSSEResponse:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def __iter__(self):
            return iter(lines)

    return MockSSEResponse()


class TestLMStudioGenerate:
    def test_generate_success(self):
        chunks = [
            {"choices": [{"text": "def hello():"}]},
            {"choices": [{"text": " pass"}], "usage": {"completion_tokens": 80}},
        ]

        with (
            patch("asiai.engines.openai_compat.urlopen", return_value=_sse_response(chunks)),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            # t0, first token (0.1), last token (1.7), elapsed. (80-1)/1.6 = 49.38.
            mock_time.monotonic.side_effect = [0.0, 0.1, 1.7, 2.0]
            engine = LMStudioEngine("http://localhost:1234")
            result = engine.generate("test-model", "Write code", 512)

        assert result.tokens_generated == 80
        assert result.tok_per_sec == 49.38
        assert result.ttft_ms == 100.0
        assert result.text == "def hello(): pass"
        assert result.error == ""

    def test_generate_error(self):
        from urllib.error import URLError

        with (
            patch(
                "asiai.engines.openai_compat.urlopen",
                side_effect=URLError("model not loaded"),
            ),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            mock_time.monotonic.side_effect = [0.0]
            engine = LMStudioEngine("http://localhost:1234")
            result = engine.generate("bad-model", "hello", 512)

        assert "model not loaded" in result.error


class TestLMStudioEngine:
    def test_list_running(self):
        def mock_get(url, timeout=5):
            if "/v1/models" in url:
                return {
                    "data": [
                        {"id": "qwen-2.5-32b-instruct"},
                        {"id": "phi-3-mini"},
                    ]
                }, {}
            return None, {}

        with patch("asiai.engines.openai_compat.http_get_json", side_effect=mock_get):
            engine = LMStudioEngine("http://localhost:1234")
            models = engine.list_running()

        assert len(models) == 2
        assert models[0].name == "qwen-2.5-32b-instruct"
        assert models[0].format == "MLX"


class TestMlxLmEngine:
    def test_is_reachable(self):
        with patch(
            "asiai.engines.openai_compat.http_get_json",
            return_value=({"data": []}, {}),
        ):
            engine = MlxLmEngine("http://localhost:8080")
            assert engine.is_reachable()

    def test_is_not_reachable(self):
        with patch(
            "asiai.engines.openai_compat.http_get_json",
            return_value=(None, {}),
        ):
            engine = MlxLmEngine("http://localhost:8080")
            assert not engine.is_reachable()

    def test_list_running(self):
        def mock_get(url, timeout=5):
            if "/v1/models" in url:
                return {
                    "data": [
                        {"id": "mlx-community/gemma-2-9b-4bit"},
                    ]
                }, {}
            return None, {}

        with patch("asiai.engines.openai_compat.http_get_json", side_effect=mock_get):
            engine = MlxLmEngine("http://localhost:8080")
            models = engine.list_running()

        assert len(models) == 1
        assert models[0].name == "mlx-community/gemma-2-9b-4bit"
        assert models[0].format == "MLX"

    def test_list_available(self):
        engine = MlxLmEngine("http://localhost:8080")
        assert engine.list_available() == []

    def test_version_via_brew(self):
        with patch("asiai.engines.mlxlm.subprocess") as mock_sub:
            mock_result = MagicMock()
            mock_result.stdout = "mlx-lm 0.30.7\n"
            mock_sub.run.return_value = mock_result
            engine = MlxLmEngine("http://localhost:8080")
            assert engine.version() == "0.30.7"

    def test_version_not_installed(self):
        with patch("asiai.engines.mlxlm.subprocess") as mock_sub:
            mock_result = MagicMock()
            mock_result.stdout = ""
            mock_sub.run.return_value = mock_result
            engine = MlxLmEngine("http://localhost:8080")
            assert engine.version() == ""


class TestMlxLmGenerate:
    def test_generate_success(self):
        chunks = [
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"content": "def hello():"}}]},
            {"choices": [{"delta": {"content": " pass"}}], "usage": {"completion_tokens": 80}},
        ]

        with (
            patch("asiai.engines.openai_compat.urlopen", return_value=_sse_response(chunks)),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            # t0, first token (0.1), last token (1.7), elapsed. (80-1)/1.6 = 49.38.
            mock_time.monotonic.side_effect = [0.0, 0.1, 1.7, 2.0]
            engine = MlxLmEngine("http://localhost:8080")
            result = engine.generate("test-model", "Write code", 512)

        assert result.tokens_generated == 80
        assert result.tok_per_sec == 49.38
        assert result.text == "def hello(): pass"
        assert result.error == ""

    def test_generate_error(self):
        from urllib.error import URLError

        with (
            patch(
                "asiai.engines.openai_compat.urlopen",
                side_effect=URLError("model not loaded"),
            ),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            mock_time.monotonic.side_effect = [0.0]
            engine = MlxLmEngine("http://localhost:8080")
            result = engine.generate("bad-model", "hello", 512)

        assert "model not loaded" in result.error

    def test_generate_connection_failed(self):
        from urllib.error import URLError

        with (
            patch(
                "asiai.engines.openai_compat.urlopen",
                side_effect=URLError("connection refused"),
            ),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            mock_time.monotonic.side_effect = [0.0]
            engine = MlxLmEngine("http://localhost:8080")
            result = engine.generate("model", "hello", 512)

        assert result.error != ""


class TestDetectMlxLm:
    def test_detect_mlxlm_no_lmstudio_headers(self):
        """mlx-lm responds to /v1/models but has no LM Studio markers."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "gemma-2-9b"}]}, {}
            if "/lms/version" in url:
                return None, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:8080")

        assert engine == "mlxlm"

    def test_detect_lmstudio_with_header(self):
        """LM Studio with header should NOT be detected as mlx-lm."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": []}, {"x-lm-studio-version": "0.4.6"}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:1234")

        assert engine == "lmstudio"
        assert version == "0.4.6"


class TestDetectPortProcess:
    def test_detect_mlxlm(self):
        mock_result = MagicMock()
        mock_result.stdout = "p1234\ncmlx_lm.server\n"
        with patch("asiai.engines.detect.subprocess") as mock_sub:
            mock_sub.run.return_value = mock_result
            assert detect_port_process(8080) == "mlxlm"

    def test_detect_llamacpp(self):
        mock_result = MagicMock()
        mock_result.stdout = "p5678\ncllama-server\n"
        with patch("asiai.engines.detect.subprocess") as mock_sub:
            mock_sub.run.return_value = mock_result
            assert detect_port_process(8080) == "llamacpp"

    def test_detect_vllm(self):
        mock_result = MagicMock()
        mock_result.stdout = "p9999\ncvllm\n"
        with patch("asiai.engines.detect.subprocess") as mock_sub:
            mock_sub.run.return_value = mock_result
            assert detect_port_process(8000) == "vllm_mlx"

    def test_detect_unknown_process(self):
        mock_result = MagicMock()
        mock_result.stdout = "p1111\ncpython3\n"
        with patch("asiai.engines.detect.subprocess") as mock_sub:
            mock_sub.run.return_value = mock_result
            assert detect_port_process(8080) == ""

    def test_detect_no_listener(self):
        mock_result = MagicMock()
        mock_result.stdout = ""
        with patch("asiai.engines.detect.subprocess") as mock_sub:
            mock_sub.run.return_value = mock_result
            assert detect_port_process(8080) == ""

    def test_detect_lsof_error(self):
        with patch("asiai.engines.detect.subprocess") as mock_sub:
            mock_sub.run.side_effect = Exception("command failed")
            assert detect_port_process(8080) == ""


class TestLlamaCppEngine:
    def test_name(self):
        engine = LlamaCppEngine("http://localhost:8080")
        assert engine.name == "llamacpp"

    def test_is_reachable_ok(self):
        with patch(
            "asiai.engines.llamacpp.http_get_json",
            return_value=({"status": "ok"}, {}),
        ):
            engine = LlamaCppEngine("http://localhost:8080")
            assert engine.is_reachable()

    def test_is_reachable_down(self):
        with patch(
            "asiai.engines.llamacpp.http_get_json",
            return_value=(None, {}),
        ):
            engine = LlamaCppEngine("http://localhost:8080")
            assert not engine.is_reachable()

    def test_version_via_props(self):
        def mock_get(url, timeout=5):
            if "/props" in url:
                return {"build_info": {"version": "b4567"}}, {}
            return None, {}

        with patch("asiai.engines.llamacpp.http_get_json", side_effect=mock_get):
            engine = LlamaCppEngine("http://localhost:8080")
            assert engine.version() == "b4567"

    def test_version_from_props_string_build_info(self):
        props = ({"build_info": "b1-b019be0"}, {})
        with patch("asiai.engines.llamacpp.http_get_json", return_value=props):
            assert LlamaCppEngine("http://localhost:8080").version() == "b1-b019be0"

    def test_version_never_falls_back_to_the_installed_formula(self):
        """A server built outside Homebrew must not report the formula's version."""
        with (
            patch("asiai.engines.llamacpp.http_get_json", return_value=(None, {})),
            patch("asiai.engines.llamacpp.running_engine_version", return_value="") as running,
        ):
            assert LlamaCppEngine("http://localhost:8080").version() == ""
            running.assert_called_once_with("http://localhost:8080", ("llama.cpp",))

    def _patch_running(self, models_id, props):
        """Patch /v1/models (parent adapter) + /props (llamacpp) responses."""
        models_resp = {"data": [{"id": models_id}]}

        def compat_get(url, timeout=5):
            if "/v1/models" in url:
                return models_resp, {}
            return None, {}

        def cpp_get(url, timeout=5):
            if "/props" in url:
                return props, {}
            return None, {}

        return (
            patch("asiai.engines.openai_compat.http_get_json", side_effect=compat_get),
            patch("asiai.engines.llamacpp.http_get_json", side_effect=cpp_get),
        )

    def test_preset_symlink_resolved_to_real_model(self, tmp_path):
        # Preset-managed instances load a stable symlink; the operator must
        # see the real model filename, not "active.gguf".
        real = tmp_path / "Qwen3-4B-Instruct-UD-Q5_K_XL.gguf"
        real.write_bytes(b"gguf")
        link = tmp_path / "active.gguf"
        link.symlink_to(real)
        p1, p2 = self._patch_running("active.gguf", {"model_path": str(link)})
        with p1, p2:
            models = LlamaCppEngine("http://localhost:8090").list_running()
        assert models[0].name == "Qwen3-4B-Instruct-UD-Q5_K_XL.gguf"

    def test_custom_alias_untouched_by_symlink_resolution(self, tmp_path):
        # A deliberate --alias is an operator choice — never rewritten.
        real = tmp_path / "model.gguf"
        real.write_bytes(b"gguf")
        link = tmp_path / "active.gguf"
        link.symlink_to(real)
        p1, p2 = self._patch_running("my-prod-model", {"model_path": str(link)})
        with p1, p2:
            models = LlamaCppEngine("http://localhost:8090").list_running()
        assert models[0].name == "my-prod-model"

    def test_remote_model_path_kept_as_reported(self):
        # A --url engine reports a path from ANOTHER machine: it does not
        # exist locally, so the reported name must survive untouched.
        p1, p2 = self._patch_running(
            "active.gguf", {"model_path": "/nonexistent/elsewhere/active.gguf"}
        )
        with p1, p2:
            models = LlamaCppEngine("http://localhost:8090").list_running()
        assert models[0].name == "active.gguf"

    def test_plain_file_model_path_untouched(self, tmp_path):
        # Not a symlink → nothing to resolve.
        real = tmp_path / "model.gguf"
        real.write_bytes(b"gguf")
        p1, p2 = self._patch_running("model.gguf", {"model_path": str(real)})
        with p1, p2:
            models = LlamaCppEngine("http://localhost:8090").list_running()
        assert models[0].name == "model.gguf"

    def test_generate_uses_chat_mode(self):
        chunks = [
            {"choices": [{"delta": {"content": "hello"}}], "usage": {"completion_tokens": 10}},
        ]

        with (
            patch("asiai.engines.openai_compat.urlopen", return_value=_sse_response(chunks)),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            mock_time.monotonic.side_effect = [0.0, 0.1, 1.0]
            engine = LlamaCppEngine("http://localhost:8080")
            result = engine.generate("model", "hi", 256)

        assert result.text == "hello"
        assert result.engine == "llamacpp"

    def test_generate_reasoning_content_counted_in_throughput(self):
        # Qwen3/3.5/3.6 with --jinja or preserve_thinking emits reasoning tokens
        # in delta.reasoning_content. TTFT must fire on first reasoning chunk;
        # text returned to user excludes reasoning; throughput counts both.
        chunks = [
            {"choices": [{"delta": {"reasoning_content": "Let me think..."}}]},
            {"choices": [{"delta": {"reasoning_content": " more thinking."}}]},
            {
                "choices": [{"delta": {"content": "Final answer"}}],
                "usage": {"completion_tokens": 50},
            },
        ]
        with (
            patch("asiai.engines.openai_compat.urlopen", return_value=_sse_response(chunks)),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            mock_time.monotonic.side_effect = [0.0, 0.1, 0.2, 0.3, 1.1]
            engine = LlamaCppEngine("http://localhost:8080")
            result = engine.generate("qwen3.6", "hi", 512)

        assert result.text == "Final answer"
        assert result.ttft_ms == 100.0
        assert result.tokens_generated == 50
        assert result.tok_per_sec > 0

    def test_generate_reasoning_only_no_usage_counts_chunks(self):
        # Edge case: model stops in thinking mode (no content), no usage block.
        # The old chars//4 estimate is gone — reasoning chunks are counted as
        # tokens (tokens_source='chunks'); reasoning stays out of the user text.
        chunks = [
            {"choices": [{"delta": {"reasoning_content": "thinking "}}]},
            {"choices": [{"delta": {"reasoning_content": "more "}}]},
            {"choices": [{"delta": {"reasoning_content": "done"}}]},
        ]
        with (
            patch("asiai.engines.openai_compat.urlopen", return_value=_sse_response(chunks)),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            mock_time.monotonic.side_effect = [0.0, 0.1, 0.5, 0.9, 1.1]
            engine = LlamaCppEngine("http://localhost:8080")
            result = engine.generate("qwen3.6", "hi", 512)

        assert result.text == ""  # reasoning excluded from user-facing text
        assert result.tokens_generated == 3  # 3 reasoning chunks counted
        assert result.tokens_source == "chunks"
        assert result.tok_per_sec == 2.5  # (3-1) tokens over the 0.8s span

    def test_list_running(self):
        data = {"data": [{"id": "my-gguf-model"}]}
        props = {"default_generation_settings": {"n_ctx": 8192}}

        def mock_get(url, timeout=5):
            if "/v1/models" in url:
                return data, {}
            if "/props" in url:
                return props, {}
            return None, {}

        with (
            patch("asiai.engines.openai_compat.http_get_json", side_effect=mock_get),
            patch("asiai.engines.llamacpp.http_get_json", side_effect=mock_get),
        ):
            engine = LlamaCppEngine("http://localhost:8080")
            models = engine.list_running()
        assert len(models) == 1
        assert models[0].format == "GGUF"
        assert models[0].context_length == 8192

    def test_list_running_no_props(self):
        data = {"data": [{"id": "my-gguf-model"}]}

        def mock_get(url, timeout=5):
            if "/v1/models" in url:
                return data, {}
            return None, {}

        with (
            patch("asiai.engines.openai_compat.http_get_json", side_effect=mock_get),
            patch("asiai.engines.llamacpp.http_get_json", side_effect=mock_get),
        ):
            engine = LlamaCppEngine("http://localhost:8080")
            models = engine.list_running()
        assert len(models) == 1
        assert models[0].context_length == 0


class TestVllmMlxEngine:
    def test_name(self):
        engine = VllmMlxEngine("http://localhost:8000")
        assert engine.name == "vllm_mlx"

    def test_version(self):
        with patch(
            "asiai.engines.vllm_mlx.http_get_json",
            return_value=({"version": "0.1.2"}, {}),
        ):
            engine = VllmMlxEngine("http://localhost:8000")
            assert engine.version() == "0.1.2"

    def test_version_unreachable(self):
        with patch(
            "asiai.engines.vllm_mlx.http_get_json",
            return_value=(None, {}),
        ):
            engine = VllmMlxEngine("http://localhost:8000")
            assert engine.version() == ""

    def test_generate_uses_chat_mode(self):
        chunks = [
            {"choices": [{"delta": {"content": "fa"}}]},
            {"choices": [{"delta": {"content": "st"}}], "usage": {"completion_tokens": 200}},
        ]

        with (
            patch("asiai.engines.openai_compat.urlopen", return_value=_sse_response(chunks)),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            # t0, first (0.1), last (0.5), elapsed. (200-1)/0.4 = 497.5.
            mock_time.monotonic.side_effect = [0.0, 0.1, 0.5, 0.6]
            engine = VllmMlxEngine("http://localhost:8000")
            result = engine.generate("model", "hi", 256)

        assert result.text == "fast"
        assert result.tok_per_sec == 497.5
        assert result.engine == "vllm_mlx"

    def test_list_running(self):
        data = {"data": [{"id": "mlx-model"}]}
        with patch("asiai.engines.openai_compat.http_get_json", return_value=(data, {})):
            engine = VllmMlxEngine("http://localhost:8000")
            models = engine.list_running()
        assert len(models) == 1
        assert models[0].format == "MLX"


class TestVmlxEngine:
    def test_name(self):
        engine = VmlxEngine("http://localhost:8000")
        assert engine.name == "vmlx"

    def test_version_via_endpoint(self):
        with patch(
            "asiai.engines.vmlx.http_get_json",
            return_value=({"version": "1.5.38"}, {}),
        ):
            engine = VmlxEngine("http://localhost:8000")
            assert engine.version() == "1.5.38"

    def test_version_via_pip_fallback(self):
        class _Out:
            stdout = "Name: vmlx\nVersion: 1.5.38\nSummary: ...\n"

        with (
            patch("asiai.engines.vmlx.http_get_json", return_value=(None, {})),
            patch("asiai.engines.vmlx.subprocess.run", return_value=_Out()),
        ):
            engine = VmlxEngine("http://localhost:8000")
            assert engine.version() == "1.5.38"

    def test_version_unreachable(self):
        class _Out:
            stdout = ""

        with (
            patch("asiai.engines.vmlx.http_get_json", return_value=(None, {})),
            patch("asiai.engines.vmlx.subprocess.run", return_value=_Out()),
        ):
            engine = VmlxEngine("http://localhost:8000")
            assert engine.version() == ""

    def test_generate_uses_chat_mode(self):
        chunks = [
            {"choices": [{"delta": {"content": "vm"}}]},
            {"choices": [{"delta": {"content": "lx"}}], "usage": {"completion_tokens": 100}},
        ]
        with (
            patch("asiai.engines.openai_compat.urlopen", return_value=_sse_response(chunks)),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            # t0, first (0.1), last (0.5), elapsed. (100-1)/0.4 = 247.5.
            mock_time.monotonic.side_effect = [0.0, 0.1, 0.5, 0.6]
            engine = VmlxEngine("http://localhost:8000")
            result = engine.generate("model", "hi", 256)

        assert result.text == "vmlx"
        assert result.tok_per_sec == 247.5
        assert result.engine == "vmlx"

    def test_list_running(self):
        data = {"data": [{"id": "mlx-model", "owned_by": "vmlx"}]}
        with patch("asiai.engines.openai_compat.http_get_json", return_value=(data, {})):
            engine = VmlxEngine("http://localhost:8000")
            models = engine.list_running()
        assert len(models) == 1
        assert models[0].format == "MLX"


class TestMtplxEngine:
    def test_name(self):
        engine = MtplxEngine("http://localhost:8005")
        assert engine.name == "mtplx"

    def test_version_reads_the_package_of_the_serving_process(self):
        health = {"mlx_runtime": {"path": "/x/venv-2.8.3/lib/x.so"}}
        with (
            patch("asiai.engines.detect.http_get_json", return_value=(health, {})),
            patch("asiai.engines.mtplx.running_engine_version", return_value="2.13.1") as running,
        ):
            assert MtplxEngine("http://localhost:8005").version() == "2.13.1"
            running.assert_called_once_with("http://localhost:8005", ("mtplx",), ("mtplx",))

    def test_version_falls_back_to_the_runtime_directory_name(self):
        health = {"mlx_runtime": {"path": "/opt/homebrew/var/mtplx/venv-2.8.3/lib/x.so"}}
        with (
            patch("asiai.engines.detect.http_get_json", return_value=(health, {})),
            patch("asiai.engines.mtplx.running_engine_version", return_value=""),
        ):
            assert MtplxEngine("http://localhost:8005").version() == "2.8.3"

    def test_version_never_falls_back_to_the_installed_formula(self):
        with (
            patch("asiai.engines.detect.http_get_json", return_value=(None, {})),
            patch("asiai.engines.mtplx.running_engine_version", return_value=""),
            patch("subprocess.run", side_effect=AssertionError("no brew lookup")),
        ):
            assert MtplxEngine("http://localhost:8005").version() == ""

    def test_generate_uses_chat_mode(self):
        chunks = [
            {"choices": [{"delta": {"content": "mt"}}]},
            {"choices": [{"delta": {"content": "plx"}}], "usage": {"completion_tokens": 100}},
        ]
        with (
            patch("asiai.engines.openai_compat.urlopen", return_value=_sse_response(chunks)),
            patch("asiai.engines.openai_compat.time") as mock_time,
        ):
            # t0, first (0.1), last (0.5), elapsed. (100-1)/0.4 = 247.5.
            mock_time.monotonic.side_effect = [0.0, 0.1, 0.5, 0.6]
            engine = MtplxEngine("http://localhost:8005")
            result = engine.generate("model", "hi", 256)

        assert result.text == "mtplx"
        assert result.tok_per_sec == 247.5
        assert result.engine == "mtplx"

    def test_list_running(self):
        data = {"data": [{"id": "mtplx-qwen36-27b-optimized-speed", "owned_by": "mtplx"}]}
        with patch("asiai.engines.openai_compat.http_get_json", return_value=(data, {})):
            engine = MtplxEngine("http://localhost:8005")
            models = engine.list_running()
        assert len(models) == 1
        assert models[0].format == "MLX"

    def test_cli_engine_map_instantiates_mtplx(self):
        """cli._discover_engines maps the 'mtplx' detection result to MtplxEngine."""
        from asiai import cli

        with patch(
            "asiai.engines.detect.detect_engines",
            return_value=[("http://localhost:8005", "mtplx", "2.0.2")],
        ):
            engines = cli._discover_engines(["http://localhost:8005"])

        assert len(engines) == 1
        assert isinstance(engines[0], MtplxEngine)


class TestDetectCascade:
    """Full cascade detection tests for every engine in the cascade."""

    def test_detect_llamacpp(self):
        """llama.cpp: /v1/models OK, no LM Studio, /health OK."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "model"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return {"status": "ok"}, {}
            if "/props" in url:
                return {"build_info": {"version": "b9999"}}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:8080")

        assert engine == "llamacpp"
        assert version == "b9999"

    def test_detect_llamacpp_build_info_string(self):
        """llama.cpp: build_info as string 'b8180-d979f2b17' -> version '8180'."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "model"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return {"status": "ok"}, {}
            if "/props" in url:
                return {"build_info": "b8180-d979f2b17"}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:8080")

        assert engine == "llamacpp"
        assert version == "8180"

    def test_detect_mlx_serve_despite_llamacpp_and_ollama_routes(self):
        """mlx-serve answers /api/version, /health and /props; owned_by decides."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return {"version": "26.11.4"}, {}
            if "/v1/models" in url:
                return {"data": [{"id": "Inkling-2-Mini", "owned_by": "mlx-serve"}]}, {}
            if "/health" in url:
                return {"status": "ok"}, {}
            if "/props" in url:
                return {"total_slots": 1}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:11234")

        assert (engine, version) == ("mlxserve", "26.11.4")

    def test_detect_mlx_serve_without_ollama_route(self):
        def mock_get(url, timeout=5):
            if "/v1/models" in url:
                return {"data": [{"id": "m", "owned_by": "mlx-serve"}]}, {}
            if "/health" in url:
                return {"status": "ok"}, {}
            if "/props" in url:
                return {"total_slots": 1}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:11234")

        assert (engine, version) == ("mlxserve", "")

    def test_detect_splash_by_owned_by(self):
        """Splash has /health but no /props: without owned_by it reads as mlx-lm."""

        def fake_get(url, **kwargs):
            if url.endswith("/v1/models"):
                return {"data": [{"id": "m", "owned_by": "splash"}]}, {}
            if url.endswith("/health"):
                return {"status": "ok"}, {}
            return None, {}

        with (
            patch("asiai.engines.detect.http_get_json", side_effect=fake_get),
            patch("asiai.collectors.system.running_engine_version", return_value="1.7.2"),
        ):
            engine, version = detect_engine_type("http://localhost:8000")

        assert (engine, version) == ("splash", "1.7.2")

    def test_detect_omlx_via_owned_by(self):
        """oMLX: /v1/models with owned_by:'omlx' -> detected as omlx."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "Qwen3-Coder-30B", "owned_by": "omlx"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return None, {}
            if "/admin/info" in url:
                return {"detail": "Not Found"}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:8800")

        assert engine == "omlx"

    def test_detect_omlx_via_owned_by_with_version(self):
        """oMLX: owned_by:'omlx' + /admin/info version."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "model", "owned_by": "omlx"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return None, {}
            if "/admin/info" in url:
                return {"version": "0.9.2"}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:8800")

        assert engine == "omlx"
        assert version == "0.9.2"

    def test_detect_vllm_mlx(self):
        """vllm-mlx: /v1/models OK, no LM Studio, no /health, /version OK."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "model"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return None, {}
            if "/version" in url:
                return {"version": "0.2.0"}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:8000")

        assert engine == "vllm_mlx"
        assert version == "0.2.0"

    def test_detect_vllm_mlx_via_owned_by(self):
        """vllm-mlx: /v1/models with owned_by:'vllm-mlx', no /version endpoint."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "model", "owned_by": "vllm-mlx"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return {"status": "healthy"}, {}
            if "/version" in url:
                return None, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:8000")

        assert engine == "vllm_mlx"
        assert version == ""

    def test_detect_vmlx_via_owned_by(self):
        """vMLX: /v1/models with owned_by:'vmlx' takes precedence over /version."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "model", "owned_by": "vmlx"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return None, {}
            if "/version" in url:
                return {"version": "1.5.38"}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:8000")

        assert engine == "vmlx"
        assert version == "1.5.38"

    def test_detect_vmlx_via_version_engine_field(self):
        """vMLX: /version exposes {engine:'vmlx', version:'...'} as discriminator."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "model"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return None, {}
            if "/version" in url:
                return {"engine": "vmlx", "version": "1.5.38"}, {}
            return None, {}

        with patch("asiai.engines.detect.http_get_json", side_effect=mock_get):
            engine, version = detect_engine_type("http://localhost:8000")

        assert engine == "vmlx"
        assert version == "1.5.38"

    def test_detect_mtplx_via_owned_by(self):
        """MTPLX: /v1/models with owned_by:'mtplx' -> detected as mtplx, version via brew."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {
                    "data": [
                        {
                            "id": "mtplx-qwen36-27b-optimized-speed",
                            "owned_by": "mtplx",
                            "context_length": 262144,
                        }
                    ]
                }, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                # MTPLX /health is rich JSON with "ok" (not "status"), so 2b won't match.
                return {"ok": True, "generation_mode": "mtp"}, {}
            return None, {}

        class _Out:
            stdout = "mtplx 2.0.2\n"

        with (
            patch("asiai.engines.detect.http_get_json", side_effect=mock_get),
            patch("asiai.engines.detect.subprocess.run", return_value=_Out()),
        ):
            engine, version = detect_engine_type("http://localhost:8005")

        assert engine == "mtplx"
        assert version == "2.0.2"

    def test_detect_no_mtplx_owned_by_stays_mlxlm(self):
        """/v1/models WITHOUT owned_by:'mtplx' must not match -> mlx-lm fallback."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "some-model", "owned_by": "someone-else"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return None, {}
            if "/version" in url:
                return None, {}
            return None, {}

        with (
            patch("asiai.engines.detect.http_get_json", side_effect=mock_get),
            patch("asiai.engines.detect.detect_port_process", return_value=""),
        ):
            engine, _ = detect_engine_type("http://localhost:8006")

        assert engine == "mlxlm"

    def test_detect_mlxlm_fallback(self):
        """mlx-lm: /v1/models OK, no other markers -> fallback."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": [{"id": "model"}]}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return None, {}
            if "/version" in url:
                return None, {}
            return None, {}

        with (
            patch("asiai.engines.detect.http_get_json", side_effect=mock_get),
            patch("asiai.engines.detect.detect_port_process", return_value=""),
        ):
            engine, version = detect_engine_type("http://localhost:8080")

        assert engine == "mlxlm"

    def test_detect_via_lsof_fallback(self):
        """Process detection via lsof when no API markers match."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": []}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return None, {}
            if "/version" in url:
                return None, {}
            return None, {}

        with (
            patch("asiai.engines.detect.http_get_json", side_effect=mock_get),
            patch("asiai.engines.detect.detect_port_process", return_value="llamacpp"),
        ):
            engine, version = detect_engine_type("http://localhost:8080")

        assert engine == "llamacpp"

    def test_llamacpp_health_not_ok(self):
        """llama.cpp /health exists but status != ok -> not llamacpp."""

        def mock_get(url, timeout=5):
            if "/api/version" in url:
                return None, {}
            if "/v1/models" in url:
                return {"data": []}, {}
            if "/lms/version" in url:
                return None, {}
            if "/health" in url:
                return {"status": "loading"}, {}
            if "/version" in url:
                return None, {}
            return None, {}

        with (
            patch("asiai.engines.detect.http_get_json", side_effect=mock_get),
            patch("asiai.engines.detect.detect_port_process", return_value=""),
        ):
            engine, _ = detect_engine_type("http://localhost:8080")

        # Should fall through to mlxlm fallback
        assert engine == "mlxlm"


class TestDetectEnginesCascade:
    """Tests for the 3-layer detection cascade in detect_engines()."""

    def test_explicit_urls_bypass_config(self):
        """When urls are provided, config is not consulted."""

        def mock_detect(url):
            if url == "http://localhost:9999":
                return "ollama", "0.17"
            return "unknown", ""

        with (
            patch("asiai.engines.detect.detect_engine_type", side_effect=mock_detect),
        ):
            result = detect_engines(urls=["http://localhost:9999"])

        assert len(result) == 1
        assert result[0] == ("http://localhost:9999", "ollama", "0.17")

    def test_config_layer_returns_known_engines(self, tmp_path, monkeypatch):
        """L1: engines from config are probed first."""
        config_dir = str(tmp_path / "asiai")
        config_path = str(tmp_path / "asiai" / "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        # Pre-populate config with a non-standard port
        import json
        import os
        import time

        os.makedirs(config_dir, exist_ok=True)
        config = {
            "version": 1,
            "engines": [
                {
                    "url": "http://localhost:8800",
                    "engine": "omlx",
                    "version": "0.9",
                    "last_seen": int(time.time()),
                    "source": "auto",
                    "label": "",
                }
            ],
        }
        with open(config_path, "w") as f:
            json.dump(config, f)

        def mock_detect(url):
            if url == "http://localhost:8800":
                return "omlx", "0.9.2"
            return "unknown", ""

        with (
            patch("asiai.engines.detect.detect_engine_type", side_effect=mock_detect),
            patch("asiai.engines.detect.discover_via_processes", return_value=[]),
        ):
            result = detect_engines()

        urls = [r[0] for r in result]
        assert "http://localhost:8800" in urls

    def test_dedup_across_layers(self, tmp_path, monkeypatch):
        """An engine found in L1 should not be duplicated in L2."""
        config_dir = str(tmp_path / "asiai")
        config_path = str(tmp_path / "asiai" / "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        import json
        import os
        import time

        os.makedirs(config_dir, exist_ok=True)
        config = {
            "version": 1,
            "engines": [
                {
                    "url": "http://localhost:11434",
                    "engine": "ollama",
                    "version": "0.17",
                    "last_seen": int(time.time()),
                    "source": "auto",
                    "label": "",
                }
            ],
        }
        with open(config_path, "w") as f:
            json.dump(config, f)

        def mock_detect(url):
            if url == "http://localhost:11434":
                return "ollama", "0.17"
            return "unknown", ""

        with (
            patch("asiai.engines.detect.detect_engine_type", side_effect=mock_detect),
            patch("asiai.engines.detect.discover_via_processes", return_value=[]),
        ):
            result = detect_engines()

        ollama_entries = [r for r in result if r[1] == "ollama"]
        assert len(ollama_entries) == 1

    def test_process_detection_finds_odd_port(self, tmp_path, monkeypatch):
        """L3: process detection discovers an engine on a non-default port."""
        config_dir = str(tmp_path / "asiai")
        config_path = str(tmp_path / "asiai" / "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        def mock_detect(url):
            if url == "http://localhost:8800":
                return "omlx", "0.9"
            return "unknown", ""

        with (
            patch("asiai.engines.detect.detect_engine_type", side_effect=mock_detect),
            patch(
                "asiai.engines.detect.discover_via_processes",
                return_value=[("omlx", 8800)],
            ),
        ):
            result = detect_engines()

        urls = [r[0] for r in result]
        assert "http://localhost:8800" in urls

    def test_explicit_urls_no_persist(self, tmp_path, monkeypatch):
        """Explicit --url should not write to config."""
        config_dir = str(tmp_path / "asiai")
        config_path = str(tmp_path / "asiai" / "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        def mock_detect(url):
            return "ollama", "0.17"

        with patch("asiai.engines.detect.detect_engine_type", side_effect=mock_detect):
            detect_engines(urls=["http://localhost:11434"])

        from asiai.engines.config import load_config

        config = load_config()
        assert len(config["engines"]) == 0


class TestDiscoverViaProcesses:
    def test_returns_empty_on_ps_failure(self):
        with patch(
            "asiai.engines.detect.subprocess.run",
            side_effect=OSError("no ps"),
        ):
            result = discover_via_processes()
        assert result == []

    def test_finds_process_with_port(self):
        ps_output = "  PID COMMAND\n  123 /opt/homebrew/opt/omlx/bin/omlx serve --port 8800\n"
        lsof_output = (
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
            "omlx    123 user 5u  IPv4 0x1234 0t0  TCP *:8800 (LISTEN)\n"
        )

        mock_ps = MagicMock()
        mock_ps.stdout = ps_output
        mock_lsof = MagicMock()
        mock_lsof.stdout = lsof_output

        def mock_run(cmd, **kwargs):
            if cmd[0] == "ps":
                return mock_ps
            if cmd[0] == "lsof":
                return mock_lsof
            return MagicMock(stdout="")

        with patch("asiai.engines.detect.subprocess.run", side_effect=mock_run):
            result = discover_via_processes()

        assert ("omlx", 8800) in result

    def test_finds_python_wrapped_engine(self):
        """Python process running omlx via full command line."""
        ps_output = (
            "  PID COMMAND\n"
            "  83180 /opt/homebrew/.../Python /opt/homebrew/opt/omlx/bin/omlx serve --port 8800\n"
        )
        lsof_output = (
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
            "Python  83180 user 8u  IPv4 0x1234 0t0  TCP *:8800 (LISTEN)\n"
        )

        mock_ps = MagicMock()
        mock_ps.stdout = ps_output
        mock_lsof = MagicMock()
        mock_lsof.stdout = lsof_output

        def mock_run(cmd, **kwargs):
            if cmd[0] == "ps":
                return mock_ps
            if cmd[0] == "lsof":
                return mock_lsof
            return MagicMock(stdout="")

        with patch("asiai.engines.detect.subprocess.run", side_effect=mock_run):
            result = discover_via_processes()

        assert ("omlx", 8800) in result
