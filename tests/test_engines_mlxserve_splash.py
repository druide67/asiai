"""Unit tests for the mlx-serve and Splash adapters, on simulated responses."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from asiai import cli, doctor
from asiai.engines.detect import DEFAULT_URLS, detect_engine_type
from asiai.engines.mlxserve import MlxServeEngine
from asiai.engines.splash import SplashEngine
from asiai.versions import registry

MLX_URL = "http://localhost:11234"
SPLASH_URL = "http://localhost:8000"

MALFORMED_MODELS = [
    None,
    [],
    "not json we expect",
    {},
    {"data": None},
    {"data": "oops"},
    {"data": {"id": "m"}},
    {"object": "error", "message": "no model loaded"},
]


def _routes(table: dict):
    """A fake ``http_get_json`` answering by URL suffix; unknown routes fail."""

    def fake(url, **kwargs):
        for suffix, payload in table.items():
            if url.endswith(suffix):
                return payload, {}
        return None, {}

    return fake


# --- mlx-serve ----------------------------------------------------------------


def test_mlxserve_identity():
    engine = MlxServeEngine(MLX_URL)
    assert engine.name == "mlxserve"
    assert engine._generate_mode == "chat" and engine._model_format == "MLX"


def test_mlxserve_version_from_props_settings():
    table = {"/props": {"settings": {"version": "1.2.3"}}, "/api/version": {"version": "9.9.9"}}
    with patch("asiai.engines.detect.http_get_json", side_effect=_routes(table)):
        assert MlxServeEngine(MLX_URL).version() == "1.2.3"


def test_mlxserve_version_falls_back_to_the_version_route():
    table = {"/props": {"total_slots": 1}, "/api/version": {"version": "1.2.3"}}
    with patch("asiai.engines.detect.http_get_json", side_effect=_routes(table)):
        assert MlxServeEngine(MLX_URL).version() == "1.2.3"


@pytest.mark.parametrize(
    "table",
    [
        {},
        {"/props": [], "/api/version": []},
        {"/props": {"settings": "x"}, "/api/version": {"version": None}},
        {"/props": {"settings": {"version": 3}}, "/api/version": {"version": 3}},
        {"/props": {"settings": {"version": ""}}, "/api/version": "1.2.3"},
    ],
)
def test_mlxserve_version_is_empty_on_malformed_answers(table):
    with patch("asiai.engines.detect.http_get_json", side_effect=_routes(table)):
        assert MlxServeEngine(MLX_URL).version() == ""


def test_mlxserve_lists_running_models_as_mlx():
    data = {"data": [{"id": "model-a", "owned_by": "mlx-serve"}, {"id": "model-b"}]}
    with (
        patch("asiai.engines.openai_compat.http_get_json", return_value=(data, {})),
        patch("asiai.collectors.system.find_engine_process", return_value=None),
    ):
        models = MlxServeEngine(MLX_URL).list_running()
    assert [m.name for m in models] == ["model-a", "model-b"]
    assert {m.format for m in models} == {"MLX"}


@pytest.mark.parametrize("engine_cls", [MlxServeEngine, SplashEngine])
@pytest.mark.parametrize("payload", MALFORMED_MODELS)
def test_malformed_model_list_yields_no_model(engine_cls, payload):
    with patch("asiai.engines.openai_compat.http_get_json", return_value=(payload, {})):
        engine = engine_cls("http://localhost:9")
        assert engine.list_running() == []


@pytest.mark.parametrize("engine_cls", [MlxServeEngine, SplashEngine])
def test_malformed_entries_are_skipped_and_valid_ones_kept(engine_cls):
    data = {"data": ["x", None, 3, {"id": None}, {"id": "kept", "meta": "bad"}]}
    with (
        patch("asiai.engines.openai_compat.http_get_json", return_value=(data, {})),
        patch("asiai.collectors.system.find_engine_process", return_value=None),
    ):
        names = [m.name for m in engine_cls("http://localhost:9").list_running()]
    assert names == ["unknown", "kept"]


@pytest.mark.parametrize("engine_cls", [MlxServeEngine, SplashEngine])
def test_reachability_follows_the_model_route(engine_cls):
    engine = engine_cls("http://localhost:9")
    with patch("asiai.engines.openai_compat.http_get_json", return_value=({"data": []}, {})):
        assert engine.is_reachable() is True
    with patch("asiai.engines.openai_compat.http_get_json", return_value=(None, {})):
        assert engine.is_reachable() is False


# --- Splash -------------------------------------------------------------------


def test_splash_identity():
    engine = SplashEngine(SPLASH_URL)
    assert engine.name == "splash" and engine._generate_mode == "chat"


def test_splash_version_is_read_from_the_serving_process():
    with patch("asiai.collectors.system.running_engine_version", return_value="1.0.1") as running:
        assert SplashEngine(SPLASH_URL).version() == "1.0.1"
    running.assert_called_once_with(SPLASH_URL, ("splash",))


def test_splash_version_is_empty_when_the_process_cannot_be_read():
    with patch("asiai.collectors.system.running_engine_version", return_value=""):
        assert SplashEngine(SPLASH_URL).version() == ""


# --- detection ----------------------------------------------------------------


@pytest.mark.parametrize("payload", MALFORMED_MODELS + [{"data": ["mlx-serve", "splash"]}])
def test_malformed_model_list_is_neither_mlxserve_nor_splash(payload):
    table = {"/v1/models": payload}
    with (
        patch("asiai.engines.detect.http_get_json", side_effect=_routes(table)),
        patch("asiai.engines.detect.detect_port_process", return_value=""),
    ):
        engine, _ = detect_engine_type("http://localhost:9")
    assert engine not in ("mlxserve", "splash")


def test_another_owner_is_not_taken_for_the_new_engines():
    table = {"/v1/models": {"data": [{"id": "m", "owned_by": "omlx"}]}}
    with patch("asiai.engines.detect.http_get_json", side_effect=_routes(table)):
        engine, _ = detect_engine_type(SPLASH_URL)
    assert engine not in ("mlxserve", "splash")


def test_default_scan_covers_the_mlxserve_port():
    assert MLX_URL in DEFAULT_URLS


@pytest.mark.parametrize(
    ("name", "engine_cls"), [("mlxserve", MlxServeEngine), ("splash", SplashEngine)]
)
def test_detected_name_maps_to_its_adapter(name, engine_cls):
    with patch(
        "asiai.engines.detect.detect_engines", return_value=[("http://localhost:9", name, "1.0")]
    ):
        engines = cli._discover_engines(["http://localhost:9"])
    assert len(engines) == 1 and isinstance(engines[0], engine_cls)


# --- version registry ---------------------------------------------------------


def test_every_adapter_has_a_version_source():
    with patch.object(registry, "entry_points", return_value=[]):
        specs = registry.load_specs()
    assert specs["mlxserve"].brew_formula == "mlx-serve"
    assert specs["splash"].brew_formula == "splash"
    assert set(cli._engine_classes()) <= set(specs)


# --- doctor -------------------------------------------------------------------


def _doctor(check, *, installed: bool, models):
    with (
        patch("asiai.doctor._which", return_value="/bin/x" if installed else None),
        patch("asiai.doctor._get_engine_urls", return_value=["http://localhost:9"]),
        patch("asiai.doctor.http_get_json", return_value=(models, {})),
        patch("asiai.doctor._mlx_serve_version", return_value="1.2.3"),
        patch("asiai.doctor._splash_version", return_value=""),
    ):
        return check()


@pytest.mark.parametrize(
    ("check", "owner"),
    [(doctor._check_mlxserve, "mlx-serve"), (doctor._check_splash, "splash")],
)
def test_doctor_reports_the_three_states(check, owner):
    absent = _doctor(check, installed=False, models=None)
    assert absent.status == "fail" and absent.fix.startswith("brew ")
    stopped = _doctor(check, installed=True, models=None)
    assert stopped.status == "warn" and "not running" in stopped.message
    running = _doctor(check, installed=False, models={"data": [{"id": "m", "owned_by": owner}]})
    assert running.status == "ok" and "1 model(s): m" in running.message


@pytest.mark.parametrize("check", [doctor._check_mlxserve, doctor._check_splash])
@pytest.mark.parametrize(
    "models", [{"data": [{"id": "m", "owned_by": "omlx"}]}, {"data": "oops"}, [], {"data": [3]}]
)
def test_doctor_ignores_a_server_that_is_not_the_engine(check, models):
    assert _doctor(check, installed=True, models=models).status == "warn"
    assert _doctor(check, installed=False, models=models).status == "fail"


def test_doctor_shows_the_version_when_the_server_reports_one():
    models = {"data": [{"id": "m", "owned_by": "mlx-serve"}]}
    assert "v1.2.3" in _doctor(doctor._check_mlxserve, installed=True, models=models).message
    models = {"data": [{"id": "m", "owned_by": "splash"}]}
    assert _doctor(doctor._check_splash, installed=True, models=models).message.startswith("1 ")
