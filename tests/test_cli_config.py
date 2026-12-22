"""Tests for the 'asiai config' CLI subcommand."""

from __future__ import annotations

import os

from asiai.cli import main
from asiai.engines.config import load_config, upsert_engine


class TestCliConfigShow:
    def test_show_empty(self, capsys, tmp_path, monkeypatch):
        config_dir = str(tmp_path / "asiai")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        config_path = os.path.join(config_dir, "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        ret = main(["config", "show"])
        assert ret == 0
        assert "No engines" in capsys.readouterr().out

    def test_show_with_engines(self, capsys, tmp_path, monkeypatch):
        config_dir = str(tmp_path / "asiai")
        config_path = os.path.join(config_dir, "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        upsert_engine("http://localhost:11434", "ollama", "0.17")
        ret = main(["config", "show"])
        assert ret == 0
        out = capsys.readouterr().out
        assert "ollama" in out
        assert "11434" in out


class TestCliConfigAdd:
    def test_add_engine(self, capsys, tmp_path, monkeypatch):
        config_dir = str(tmp_path / "asiai")
        config_path = os.path.join(config_dir, "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        ret = main(["config", "add", "omlx", "http://localhost:8800", "--label", "mac-mini"])
        assert ret == 0
        assert "Added" in capsys.readouterr().out

        config = load_config()
        assert len(config["engines"]) == 1
        assert config["engines"][0]["source"] == "manual"
        assert config["engines"][0]["label"] == "mac-mini"


class TestCliConfigRemove:
    def test_remove_existing(self, capsys, tmp_path, monkeypatch):
        config_dir = str(tmp_path / "asiai")
        config_path = os.path.join(config_dir, "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        upsert_engine("http://localhost:11434", "ollama", "0.17")
        ret = main(["config", "remove", "http://localhost:11434"])
        assert ret == 0
        assert "Removed" in capsys.readouterr().out
        assert len(load_config()["engines"]) == 0

    def test_remove_nonexistent(self, capsys, tmp_path, monkeypatch):
        config_dir = str(tmp_path / "asiai")
        config_path = os.path.join(config_dir, "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        ret = main(["config", "remove", "http://localhost:99999"])
        assert ret == 0
        assert "No engine" in capsys.readouterr().out


class TestCliConfigReset:
    def test_reset(self, capsys, tmp_path, monkeypatch):
        config_dir = str(tmp_path / "asiai")
        config_path = os.path.join(config_dir, "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        upsert_engine("http://localhost:11434", "ollama", "0.17")
        ret = main(["config", "reset"])
        assert ret == 0
        assert "reset" in capsys.readouterr().out.lower()
        assert len(load_config()["engines"]) == 0


class TestManualCustomEngineNamePreserved:
    """Regression tests for issue #103: manual custom engine names survive polling."""

    def test_discover_engines_preserves_custom_manual_name(self, tmp_path, monkeypatch):
        from unittest.mock import patch

        from asiai.cli import _discover_engines
        from asiai.engines.ollama import OllamaEngine

        config_dir = str(tmp_path / "asiai")
        config_path = os.path.join(config_dir, "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        upsert_engine("http://localhost:13305", "lemonade", source="manual", label="llamacpp")

        def mock_detect(url):
            if url == "http://localhost:13305":
                return "ollama", "0.16.1"
            return "unknown", ""

        with (
            patch("asiai.engines.detect.detect_engine_type", side_effect=mock_detect),
            patch("asiai.engines.detect.discover_via_processes", return_value=[]),
        ):
            engines = _discover_engines()

        assert len(engines) == 1
        assert isinstance(engines[0], OllamaEngine)
        assert engines[0].name == "lemonade"
        assert engines[0].base_url == "http://localhost:13305"

        # Persistent config must also keep the manual name
        config = load_config()
        assert config["engines"][0]["engine"] == "lemonade"
        assert config["engines"][0]["source"] == "manual"

    def test_discover_engines_respects_known_manual_engine_type(self, tmp_path, monkeypatch):
        from unittest.mock import patch

        from asiai.cli import _discover_engines
        from asiai.engines.llamacpp import LlamaCppEngine

        config_dir = str(tmp_path / "asiai")
        config_path = os.path.join(config_dir, "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        upsert_engine("http://localhost:13305", "llamacpp", source="manual")

        def mock_detect(url):
            if url == "http://localhost:13305":
                return "ollama", "0.16.1"
            return "unknown", ""

        with (
            patch("asiai.engines.detect.detect_engine_type", side_effect=mock_detect),
            patch("asiai.engines.detect.discover_via_processes", return_value=[]),
        ):
            engines = _discover_engines()

        assert len(engines) == 1
        assert isinstance(engines[0], LlamaCppEngine)
        assert engines[0].name == "llamacpp"

    def test_models_then_config_show_keeps_custom_name(self, capsys, tmp_path, monkeypatch):
        from unittest.mock import patch

        config_dir = str(tmp_path / "asiai")
        config_path = os.path.join(config_dir, "engines.json")
        monkeypatch.setattr("asiai.engines.config.CONFIG_DIR", config_dir)
        monkeypatch.setattr("asiai.engines.config.CONFIG_PATH", config_path)

        assert (
            main(["config", "add", "lemonade", "http://localhost:13305", "--label", "llamacpp"])
            == 0
        )
        capsys.readouterr()

        def mock_detect(url):
            if url == "http://localhost:13305":
                return "ollama", "0.16.1"
            return "unknown", ""

        with (
            patch("asiai.engines.detect.detect_engine_type", side_effect=mock_detect),
            patch("asiai.engines.detect.discover_via_processes", return_value=[]),
            patch("asiai.engines.ollama.OllamaEngine.version", return_value="0.16.1"),
            patch("asiai.engines.ollama.OllamaEngine.list_running", return_value=[]),
        ):
            assert main(["models"]) == 0
        models_out = capsys.readouterr().out
        assert "lemonade" in models_out
        assert "ollama" not in models_out

        assert main(["config", "show"]) == 0
        show_out = capsys.readouterr().out
        assert "lemonade" in show_out
        assert "ollama" not in show_out
