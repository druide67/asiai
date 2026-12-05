"""Tests for the /api/bench-runs endpoints (History multi-type view)."""

from __future__ import annotations

import json
import time

import pytest

pytest.importorskip("fastapi", reason="web routes require FastAPI optional dep")
pytest.importorskip("httpx", reason="TestClient requires httpx")

from fastapi.testclient import TestClient  # noqa: E402

from asiai.storage.db import init_db, store_bench_run  # noqa: E402
from asiai.web.app import create_app  # noqa: E402
from asiai.web.state import AppState  # noqa: E402

NOW = int(time.time())


@pytest.fixture
def client(tmp_path):
    db_path = str(tmp_path / "bench.db")
    init_db(db_path)
    store_bench_run(
        db_path,
        {
            "ts": NOW,
            "finished_ts": NOW + 60,
            "bench_type": "code",
            "engine": "llamacpp",
            "engine_version": "b9580",
            "model": "qwen3.5:4b",
            "asiai_version": "1.24.0",
            "score_primary": 90.0,
            "score_label": "mean_pct_clean_deterministic",
            "gates_failed": 0,
            "payload": json.dumps({"code_results": {"tool_call": {"pct_clean": 90.0}}}),
        },
    )
    store_bench_run(
        db_path,
        {
            "ts": NOW - 100,
            "bench_type": "agentic",
            "engine": "llamacpp",
            "model": "qwen3.5:4b",
            "score_primary": 0.93,
            "score_label": "reuse_fraction",
            "gates_failed": 1,
            "payload": "{}",
        },
    )
    state = AppState(engines=[], db_path=db_path)
    return TestClient(create_app(state))


class TestBenchRunsList:
    def test_list_without_payload(self, client):
        resp = client.get("/api/bench-runs")
        assert resp.status_code == 200
        body = resp.json()
        assert body["count"] == 2
        assert all("payload" not in r for r in body["runs"])
        # Newest first
        assert body["runs"][0]["bench_type"] == "code"

    def test_type_filter(self, client):
        body = client.get("/api/bench-runs?type=agentic").json()
        assert body["count"] == 1
        assert body["runs"][0]["score_label"] == "reuse_fraction"
        assert body["runs"][0]["gates_failed"] == 1

    def test_unknown_type_rejected(self, client):
        assert client.get("/api/bench-runs?type=evil").status_code == 422

    def test_model_and_engine_filters(self, client):
        assert client.get("/api/bench-runs?model=qwen3.5:4b").json()["count"] == 2
        assert client.get("/api/bench-runs?engine=nope").json()["count"] == 0

    def test_hours_window(self, client):
        # Both rows are recent; a 1-hour window keeps them.
        assert client.get("/api/bench-runs?hours=1").json()["count"] == 2


class TestBenchRunDetail:
    def test_detail_includes_parsed_payload(self, client):
        run_id = client.get("/api/bench-runs?type=code").json()["runs"][0]["id"]
        resp = client.get(f"/api/bench-runs/{run_id}")
        assert resp.status_code == 200
        run = resp.json()
        assert run["payload"]["code_results"]["tool_call"]["pct_clean"] == 90.0

    def test_missing_run_404(self, client):
        assert client.get("/api/bench-runs/424242").status_code == 404

    def test_non_numeric_id_422(self, client):
        assert client.get("/api/bench-runs/abc").status_code == 422


class TestCompareSessionOnHistory:
    """A compare session persisted through the real producer chain must be
    listable, reportable and renderable — it used to never reach bench_runs."""

    @pytest.fixture
    def compare_client(self, tmp_path):
        from asiai.benchmark.persist import persist_standard_session
        from tests.test_result_model import _compare_session_payload

        db_path = str(tmp_path / "bench.db")
        init_db(db_path)
        payload = _compare_session_payload()
        payload["timestamp"] = NOW  # keep it inside the default hours window
        row_id = persist_standard_session(db_path, payload)
        assert row_id is not None
        state = AppState(engines=[], db_path=db_path)
        return TestClient(create_app(state)), row_id

    def test_listed_in_history(self, compare_client):
        client, _row_id = compare_client
        body = client.get("/api/bench-runs?type=standard").json()
        assert body["count"] == 1
        run = body["runs"][0]
        assert run["engine"] == "llamacpp,mlxlm,ollama"
        assert run["score_label"] == "winner_median_tok_s"
        assert run["gates_failed"] == 2  # thermal + memory pressure

    def test_markdown_report_renders(self, compare_client):
        client, row_id = compare_client
        resp = client.get(f"/bench/report/{row_id}.md")
        assert resp.status_code == 200
        assert "3-model comparison" in resp.text
        assert "qwen3.6:27b-instruct-q4_K_M / ollama" in resp.text

    def test_card_svg_renders(self, compare_client):
        client, row_id = compare_client
        resp = client.get(f"/bench/card/{row_id}.svg")
        assert resp.status_code == 200
        assert "unknown model" not in resp.text
        assert "✗ thermal" in resp.text


class TestRunSeries:
    """One chart series per model, score label, schema and dataset."""

    def _store(self, client, **over):
        row = {
            "ts": NOW,
            "bench_type": "agentic",
            "engine": "llamacpp",
            "model": "series-model",
            "score_primary": 0.8,
            "score_label": "reuse_fraction",
            "payload": "{}",
        }
        row.update(over)
        store_bench_run(client.app.state.app_state.db_path, row)

    def _series(self, client, bench_type):
        runs = client.get(f"/api/bench-runs?type={bench_type}&model=series-model").json()["runs"]
        return [r["series"] for r in runs]

    def test_two_agentic_schemas_are_two_series(self, client):
        self._store(client, schema_version="agentic-v5")
        self._store(client, ts=NOW + 1, schema_version="agentic-v6")
        self._store(client, ts=NOW + 2, schema_version="agentic-v6")
        series = self._series(client, "agentic")
        assert len(series) == 3 and len(set(series)) == 2
        assert {s.rsplit(" · ", 1)[1] for s in series} == {"agentic-v5", "agentic-v6"}

    def test_two_code_datasets_are_two_series(self, client):
        common = {"bench_type": "code", "schema_version": "code-v1", "score_label": "pct"}
        self._store(client, dataset_version="code-v2", **common)
        self._store(client, ts=NOW + 1, dataset_version="code-v3", **common)
        assert len(set(self._series(client, "code"))) == 2

    def test_same_schema_and_dataset_share_a_series(self, client):
        common = {"bench_type": "code", "schema_version": "code-v1", "dataset_version": "code-v3"}
        self._store(client, **common)
        self._store(client, ts=NOW + 1, **common)
        assert len(set(self._series(client, "code"))) == 1

    def test_run_without_versions_keeps_model_and_label(self, client):
        self._store(client)
        assert self._series(client, "agentic") == ["series-model · reuse_fraction"]
