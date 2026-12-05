"""Session isolation, sampling gate, measured-port identity, export fields."""

from __future__ import annotations

import json
import os
import time
from unittest.mock import patch

import pytest

from asiai.benchmark import agentic as ag
from asiai.benchmark.quality_gates import check_other_engines_resident
from asiai.benchmark.result_model import build_result
from asiai.collectors import system
from asiai.engines.base import reasoning_delta
from asiai.engines.mlxlm import MlxLmEngine

# --- one reasoning field per delta ----------------------------------------


@pytest.mark.parametrize(
    "delta, expected",
    [
        ({"reasoning_content": "think"}, "think"),
        ({"reasoning": "think"}, "think"),
        ({"reasoning_content": "think", "reasoning": "think"}, "think"),
        ({"reasoning_content": "", "reasoning": "think"}, "think"),
        ({"content": "answer"}, ""),
    ],
)
def test_reasoning_delta_takes_one_field(delta, expected):
    assert reasoning_delta(delta) == expected


class _Stream:
    def __init__(self, chunks):
        self._lines = [b"data: " + json.dumps(c).encode() + b"\n" for c in chunks]
        self._lines.append(b"data: [DONE]\n")

    def __enter__(self):
        return iter(self._lines)

    def __exit__(self, *a):
        return False


def _single_run(chunks):
    with patch("asiai.benchmark.agentic.urllib.request.urlopen", return_value=_Stream(chunks)):
        return ag._do_single_run(
            base_url="http://x",
            model="m",
            phase_name="cold",
            sys_msg="s",
            user_msg="u",
            max_tokens=8,
        )


@pytest.mark.parametrize(
    "fields",
    [("reasoning_content",), ("reasoning",), ("reasoning_content", "reasoning")],
)
def test_reasoning_chars_counted_once_whatever_the_field(fields):
    chunks = [{"choices": [{"delta": {f: "abcde" for f in fields}}]} for _ in range(3)]
    chunks.append({"choices": [{"delta": {"content": "ok"}}]})
    assert _single_run(chunks).reasoning_chars == 15


# --- content length before truncation --------------------------------------


def test_text_chars_and_digest_cover_the_untruncated_content():
    long_a = [{"choices": [{"delta": {"content": "a" * 1500}}]} for _ in range(2)]
    long_b = long_a[:1] + [{"choices": [{"delta": {"content": "a" * 1499 + "b"}}]}]
    run_a, run_b = _single_run(long_a), _single_run(long_b)
    assert len(run_a.text) == 2000 and run_a.text_chars == 3000
    # Same first 2000 characters, different tail: only the digest tells them apart.
    assert run_a.text == run_b.text and run_a.text_sha256_16 != run_b.text_sha256_16


# --- one session per repetition ---------------------------------------------


def _prompts_sent(**kwargs):
    sent = []

    def fake_run(**kw):
        sent.append((kw["phase_name"], kw["sys_msg"], kw["user_msg"]))
        return ag.AgenticRun(phase=kw["phase_name"])

    with (
        patch("asiai.benchmark.agentic._do_single_run", side_effect=fake_run),
        patch("asiai.benchmark.agentic.time.sleep"),
    ):
        out = ag.run_agentic_bench(
            base_url="http://x",
            engine_name="e",
            model="m",
            pause=0,
            skip_quality_gates=True,
            **kwargs,
        )
    return sent, out


def test_no_repetition_resends_a_prompt_of_another():
    sent, out = _prompts_sent(repeats=3)
    n = len(ag.PHASES)
    reps = [{(s, u) for _, s, u in sent[i * n : (i + 1) * n]} for i in range(3)]
    assert not (reps[0] & reps[1]) and not (reps[1] & reps[2]) and not (reps[0] & reps[2])
    assert out["session_nonce"] and out["session_nonce"] in sent[0][1]


def test_replay_and_prefix_phases_keep_their_shared_prompt_within_a_repetition():
    sent, _ = _prompts_sent(repeats=2)
    n = len(ag.PHASES)
    for rep in (sent[:n], sent[n:]):
        by = {phase: (s, u) for phase, s, u in rep}
        assert by["cold"] == by["warm"] == by["prefix-test-2"]
        assert by["long-context"] == by["long-prefix"]
        # Same system message on every SYS_A phase: the prefix is still shared.
        assert by["cold"][0] == by["prefix-test-1"][0] == by["prefix-test-3"][0]
        assert by["cold-prefix"][0] != by["cold"][0]


def test_session_nonce_is_random_unless_pinned():
    a, _ = _prompts_sent()
    b, _ = _prompts_sent()
    assert a[0][1] != b[0][1]
    c, _ = _prompts_sent(session_nonce="pinned")
    d, _ = _prompts_sent(session_nonce="pinned")
    assert c == d


# --- sampling gate ------------------------------------------------------------


def _run(phase, repeat, digest, chars=900, error=None):
    return ag.AgenticRun(
        phase=phase, repeat=repeat, text_sha256_16=digest, text_chars=chars, error=error
    )


def test_sampling_gate_flags_identical_outputs_for_one_prompt():
    runs = [_run("cold", 0, "aa"), _run("warm", 0, "aa"), _run("prefix-test-2", 0, "bb")]
    g = ag._summarize_sampling(runs, {"temperature": 1.0})
    assert g["detected"] and g["status"] == "not_applied"
    assert g["identical_groups"] == [{"repeat": 0, "phases": ["cold", "warm"]}]


def test_sampling_gate_passes_when_outputs_differ():
    runs = [_run("cold", 0, "aa"), _run("warm", 0, "bb"), _run("prefix-test-2", 0, "cc")]
    g = ag._summarize_sampling(runs, {"temperature": 0.7})
    assert not g["detected"] and g["status"] == "applied"


@pytest.mark.parametrize(
    "extra_body, status",
    [
        (None, "greedy"),
        ({"temperature": 0}, "greedy"),
        ({"temperature": 1.0, "seed": 7}, "seeded"),
    ],
)
def test_sampling_gate_expects_identical_outputs_when_greedy_or_seeded(extra_body, status):
    runs = [_run("cold", 0, "aa"), _run("warm", 0, "aa")]
    g = ag._summarize_sampling(runs, extra_body)
    assert not g["detected"] and g["status"] == status


def test_sampling_gate_ignores_short_failed_and_unpaired_runs():
    runs = [
        _run("cold", 0, "aa", chars=20),
        _run("warm", 0, "aa", chars=20),
        _run("long-context", 0, "cc"),
        _run("long-prefix", 0, "cc", error="HTTP 500"),
        _run("cold", 1, "dd"),
        _run("prefix-test-1", 1, "dd"),  # different prompt: not comparable
    ]
    g = ag._summarize_sampling(runs, {"temperature": 1.0})
    assert not g["detected"] and g["status"] == "unknown"


def test_sampling_gate_reaches_the_result_and_can_fail():
    payload = {
        "schema_version": ag.SCHEMA_VERSION,
        "engine": "e",
        "model": "m",
        "runs": [],
        "phase_stats": {},
        "quality_gates": {
            "sampling": {
                "detected": True,
                "status": "not_applied",
                "identical_groups": [{"repeat": 0, "phases": ["cold", "warm"]}],
            }
        },
    }
    gates = {g.name: g for g in build_result("agentic", payload).gates}
    assert gates["sampling_not_applied"].passed is False
    payload["quality_gates"]["sampling"] = {"detected": False, "status": "applied"}
    gates = {g.name: g for g in build_result("agentic", payload).gates}
    assert gates["sampling_not_applied"].passed is True


# --- the process on the measured port is never "another engine" -------------


def _ps(rows):
    out = "  PID  PPID COMMAND\n" + "\n".join(f"{p} {pp} {c}" for p, pp, c in rows) + "\n"
    return type("R", (), {"stdout": out})()


_VLM = ("500", "1", "/venv/bin/python -m mlx_vlm.server --port 8017")


def test_measured_engine_under_another_name_is_reported_without_the_port():
    """The defect: the label says mlx-lm, the process is mlx-vlm."""
    with patch("asiai.benchmark.quality_gates.subprocess.run", return_value=_ps([_VLM])):
        found = check_other_engines_resident("mlxlm")
    assert [f["engine"] for f in found] == ["mlxvlm"]


def test_process_listening_on_the_measured_port_is_not_another_engine():
    with (
        patch("asiai.benchmark.quality_gates.subprocess.run", return_value=_ps([_VLM])),
        patch.object(system, "_pid_listening_on_port", return_value=500) as listening,
    ):
        assert check_other_engines_resident("mlxlm", base_url="http://127.0.0.1:8017") == []
    listening.assert_called_once_with(8017)


def test_port_identity_does_not_hide_a_real_second_engine():
    rows = [_VLM, ("600", "1", "/opt/homebrew/bin/llama-server --port 8080")]
    with (
        patch("asiai.benchmark.quality_gates.subprocess.run", return_value=_ps(rows)),
        patch.object(system, "_pid_listening_on_port", return_value=500),
    ):
        found = check_other_engines_resident("mlxlm", base_url="http://127.0.0.1:8017")
    assert [f["pid"] for f in found] == ["600"]


# --- standard export: prompt and cache tokens per run -----------------------


def _std_run(idx, **over):
    r = {
        "ts": 1000 + idx,
        "engine": "mtplx",
        "model": "m",
        "prompt_type": "code",
        "tok_per_sec": 50.0,
        "ttft_ms": 100.0,
        "tokens_generated": 101,
        "tokens_source": "usage",
        "total_duration_ms": 2000.0,
        "run_index": idx,
        "prompt_tokens": 32000,
        "cached_tokens": 31990,
        "text_chars": 4200,
        "soc_watts": 40.0,
        "tok_s_per_soc_watt": 1.25,
        "power_watts": 30.0,
        "tok_per_sec_per_watt": 1.6,
        "energy_per_token_j": 0.8,
        "run_energy_joules": 80.0,
        "interval_s": 2.0,
        "energy_rails": ["ane", "cpu", "dcs", "dram", "gpu"],
        "thermal_speed_limit": 100,
    }
    r.update(over)
    return r


def _export(runs):
    from asiai.benchmark.reporter import aggregate_results, build_export_payload

    return build_export_payload(runs, aggregate_results(runs))["benchmark"]["engines"]["mtplx"]


def test_standard_raw_runs_carry_prompt_cache_and_content_length():
    raw = _export([_std_run(0), _std_run(1, cached_tokens=None)])["raw_runs"]
    assert raw[0]["prompt_tokens"] == 32000 and raw[0]["cached_tokens"] == 31990
    assert raw[0]["text_chars"] == 4200
    assert raw[1]["cached_tokens"] is None  # not reported is not zero


def test_openai_stream_reports_cached_tokens():
    chunks = [
        {"choices": [{"delta": {"content": "a"}}]},
        {
            "choices": [{"delta": {"content": "b"}}],
            "usage": {
                "completion_tokens": 2,
                "prompt_tokens": 900,
                "prompt_tokens_details": {"cached_tokens": 850},
            },
        },
    ]

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def __iter__(self):
            return iter([f"data: {json.dumps(c)}\n".encode() for c in chunks])

    with patch("asiai.engines.openai_compat.urlopen", return_value=_Resp()):
        result = MlxLmEngine("http://localhost:1").generate("m", "hi", 8)
    assert result.prompt_tokens == 900 and result.cached_tokens == 850


# --- no per-token or per-watt average once provenance is refused ------------

_DERIVED = ("avg_energy_per_token_j", "avg_tok_s_per_soc_watt", "avg_tok_per_sec_per_watt")


def test_derived_energy_averages_are_published_when_energy_is_accepted():
    e = _export([_std_run(0), _std_run(1)])
    assert "energy_refused" not in e and all(k in e for k in _DERIVED)


def test_provenance_refusal_removes_derived_energy_averages():
    e = _export([_std_run(0), _std_run(1, energy_rails=["cpu", "dcs", "dram"])])
    assert e["energy_refused"].startswith("provenance:")
    assert not any(k in e for k in _DERIVED)


def test_thermal_refusal_keeps_the_averages_as_diagnostics():
    e = _export([_std_run(0, thermal_speed_limit=50), _std_run(1, thermal_speed_limit=60)])
    assert e["energy_refused"].startswith("thermal:")
    assert all(k in e for k in _DERIVED)


# --- engine version read from the serving process ---------------------------


def _fake_process(command, mapped="", lstart="Sat Nov 21 18:05:00 2026"):
    def run(argv, **kw):
        if argv[0] == "lsof":
            out = mapped
        elif "command=" in argv:
            out = command
        else:
            out = lstart
        return type("R", (), {"stdout": out})()

    return run


def _version(run, **kw):
    with (
        patch.object(system, "_pid_listening_on_port", return_value=4242),
        patch("asiai.collectors.system.subprocess.run", side_effect=run),
    ):
        return system.running_engine_version("http://127.0.0.1:8017", **kw)


def test_running_version_from_the_keg_in_the_command_line():
    cmd = "/opt/homebrew/Cellar/mlx-lm/0.31.3_2/libexec/bin/python -m mlx_lm.server"
    assert _version(_fake_process(cmd), formulas=("mlx-lm",)) == "0.31.3_2"


def test_running_version_from_the_mapped_executable():
    """Launched through a symlink: only the mapped file names the keg."""
    mapped = "p4242\nfcwd\nn/opt/homebrew/Cellar/llama.cpp/0.4.1/bin/llama-server\n"
    run = _fake_process("/opt/homebrew/bin/llama-server --port 8017", mapped)
    assert _version(run, formulas=("llama.cpp",)) == "0.4.1"


def test_running_version_ignores_another_formula_keg():
    mapped = "n/opt/homebrew/Cellar/openssl@3/3.5.0/lib/libssl.dylib\n"
    run = _fake_process("/opt/homebrew/bin/llama-server", mapped)
    assert _version(run, formulas=("llama.cpp",)) == ""


def _venv_with(tmp_path, dist_info):
    site = tmp_path / "venv" / "lib" / "python3.12" / "site-packages"
    (site / dist_info).mkdir(parents=True)
    return tmp_path / "venv", site / dist_info


def test_running_version_from_the_process_virtualenv(tmp_path):
    venv, info = _venv_with(tmp_path, "mlx_vlm-0.8.0.dist-info")
    old = time.mktime(time.strptime("2026-11-01", "%Y-%m-%d"))
    os.utime(info, (old, old))
    run = _fake_process(f"{venv}/bin/python -m mlx_vlm.server --port 8017")
    assert _version(run, dists=("mlx_vlm",)) == "0.8.0"


def test_package_installed_after_the_process_started_proves_nothing(tmp_path):
    venv, info = _venv_with(tmp_path, "mlx_vlm-0.9.0.dist-info")
    new = time.mktime(time.strptime("2026-11-21 19:00:00", "%Y-%m-%d %H:%M:%S"))
    os.utime(info, (new, new))
    run = _fake_process(f"{venv}/bin/python -m mlx_vlm.server --port 8017")
    assert _version(run, dists=("mlx_vlm",)) == ""


def test_running_version_empty_without_a_listener():
    with patch.object(system, "_pid_listening_on_port", return_value=None):
        assert system.running_engine_version("http://127.0.0.1:8017", ("mlx-lm",)) == ""


def test_adapter_prefers_the_running_version_over_the_installed_one():
    brew = type("R", (), {"stdout": "mlx-lm 0.32.2"})()
    with (
        patch("asiai.engines.mlxlm.running_engine_version", return_value="0.31.3_2"),
        patch("asiai.engines.mlxlm.subprocess.run", return_value=brew),
    ):
        assert MlxLmEngine("http://localhost:8017").version() == "0.31.3_2"
    with (
        patch("asiai.engines.mlxlm.running_engine_version", return_value=""),
        patch("asiai.engines.mlxlm.subprocess.run", return_value=brew),
    ):
        assert MlxLmEngine("http://localhost:8017").version() == "0.32.2"


def test_running_version_from_a_virtualenv_named_only_by_mapped_files(tmp_path):
    """A virtualenv interpreter re-executes as the framework Python: the command
    line names the Homebrew Python, the mapped extension modules name the venv."""
    venv, info = _venv_with(tmp_path, "mlx_vlm-0.9.1.dist-info")
    old = time.mktime(time.strptime("2026-11-01", "%Y-%m-%d"))
    os.utime(info, (old, old))
    cmd = "/opt/homebrew/Cellar/python@3.13/3.13.18/Resources/Python.app/Contents/MacOS/Python -m x"
    mapped = f"p4242\nn{venv}/lib/python3.12/site-packages/mlx/core.cpython-312-darwin.so\n"
    assert _version(_fake_process(cmd, mapped), dists=("mlx_vlm",)) == "0.9.1"
    assert _version(_fake_process(cmd), dists=("mlx_vlm",)) == ""


def test_omlx_version_falls_back_to_the_serving_process():
    from asiai.engines.omlx import OmlxEngine

    with (
        patch("asiai.engines.omlx.http_get_json", return_value=(None, {})),
        patch("asiai.engines.omlx.running_engine_version", return_value="0.8.2") as running,
    ):
        assert OmlxEngine("http://127.0.0.1:8017").version() == "0.8.2"
        running.assert_called_once_with("http://127.0.0.1:8017", ("omlx",), ("omlx",))


# --- sampling: not judged is red, temperature 0 must repeat -------------------


def _gate(bench_type, sampling):
    payload = {
        "agentic": {"engine": "e", "model": "m", "runs": [], "phase_stats": {}},
        "standard": {"benchmark": {"model": "m", "engines": {"e": {"median_tok_s": 1.0}}}},
    }[bench_type]
    payload["quality_gates"] = {"sampling": sampling}
    return {g.name: g for g in build_result(bench_type, payload).gates}


def test_positive_temperature_that_no_pair_could_judge_is_red():
    runs = [_run("cold", 0, "aa"), _run("cold", 1, "bb")]
    g = ag._summarize_sampling(runs, {"temperature": 1.0})
    assert g["status"] == "unknown" and g["compared_groups"] == 0
    for bench_type in ("agentic", "standard"):
        gate = _gate(bench_type, g)["sampling_not_applied"]
        assert gate.passed is False and "not judged" in gate.detail


def test_temperature_zero_with_differing_outputs_fails_determinism():
    runs = [_run("cold", 0, "aa"), _run("warm", 0, "bb")]
    g = ag._summarize_sampling(runs, {"temperature": 0})
    assert g["status"] == "greedy" and g["deterministic"] is False
    assert g["differing_groups"][0]["distinct_outputs"] == 2
    gates = _gate("agentic", g)
    assert gates["determinism"].passed is False and gates["sampling_not_applied"].passed


def test_temperature_zero_with_one_output_passes_and_unjudged_emits_no_gate():
    same = ag._summarize_sampling(
        [_run("cold", 0, "aa"), _run("warm", 0, "aa")], {"temperature": 0}
    )
    assert _gate("agentic", same)["determinism"].passed is True
    alone = ag._summarize_sampling([_run("cold", 0, "aa")], {"temperature": 0})
    assert alone["deterministic"] is None and "determinism" not in _gate("agentic", alone)


def test_no_temperature_in_extra_body_means_the_zero_the_bench_sends():
    g = ag._summarize_sampling([_run("cold", 0, "aa"), _run("warm", 0, "bb")], None)
    assert g["status"] == "greedy" and _gate("agentic", g)["determinism"].passed is False


def test_temperature_under_ollama_options_is_not_judged_as_greedy():
    runs = [_run("cold", 0, "aa"), _run("warm", 0, "bb")]
    g = ag._summarize_sampling(runs, {"options": {"temperature": 0.8}})
    assert g["temperature"] == 0.8 and g["status"] == "applied"
    assert "determinism" not in _gate("agentic", g)


def test_ollama_options_without_temperature_are_still_greedy():
    runs = [_run("cold", 0, "aa"), _run("warm", 0, "bb")]
    for body in ({"options": {"num_ctx": 4096}}, {"options": "bad"}, {"options": None}):
        g = ag._summarize_sampling(runs, body)
        assert g["status"] == "greedy" and _gate("agentic", g)["determinism"].passed is False


def test_top_level_temperature_wins_over_options_and_seed_is_read_from_options():
    runs = [_run("cold", 0, "aa"), _run("warm", 0, "aa")]
    top = ag._summarize_sampling(runs, {"temperature": 0, "options": {"temperature": 0.8}})
    assert top["status"] == "greedy"
    seeded = ag._summarize_sampling(runs, {"options": {"temperature": 0.8, "seed": 3}})
    assert seeded["status"] == "seeded" and not seeded["detected"]


def test_determinism_judges_short_outputs_too():
    runs = [_run("cold", 0, "aa", chars=150), _run("warm", 0, "bb", chars=150)]
    assert ag._summarize_sampling(runs, {"temperature": 0})["deterministic"] is False
    hot = ag._summarize_sampling(runs, {"temperature": 1.0})
    assert hot["status"] == "unknown", "short outputs prove nothing about sampling"


def test_standard_unknown_sampling_is_red_through_the_export():
    body = json.dumps({"temperature": 1.0})
    runs = [_std_run(i, text_sha256_16=f"d{i}", text_chars=90, extra_body=body) for i in range(3)]
    from asiai.benchmark.reporter import aggregate_results, build_export_payload

    payload = build_export_payload(runs, aggregate_results(runs), errors=[])
    assert payload["quality_gates"]["sampling"]["status"] == "unknown"
    gates = {g.name: g for g in build_result("standard", payload).gates}
    assert gates["sampling_not_applied"].passed is False


def test_standard_run_records_digest_and_reasoning_length():
    """The standard sampling gate exists only if the runner writes the digest."""
    import hashlib
    from unittest.mock import MagicMock

    from asiai.benchmark import runner
    from asiai.benchmark.prompts import get_prompts
    from asiai.engines.base import GenerateResult

    gen = GenerateResult(text="answer", reasoning_text="think", tokens_generated=5, tok_per_sec=9.0)
    engine = MagicMock()
    engine.name = "mtplx"
    engine.generate.return_value = gen
    run = runner.BenchmarkRun()
    runner._run_single(engine, "m", get_prompts(["code"])[0], 1, 0, run)
    row = run.results[-1]
    assert row["text_sha256_16"] == hashlib.sha256(b"answer").hexdigest()[:16]
    assert row["reasoning_chars"] == 5 and row["text_chars"] == 6


def _std_gates(runs):
    from asiai.benchmark.reporter import aggregate_results, build_export_payload

    return build_export_payload(runs, aggregate_results(runs), errors=[])["quality_gates"]


def test_standard_runs_of_one_prompt_feed_the_sampling_gate():
    body = json.dumps({"temperature": 0})
    runs = [
        _std_run(0, text_sha256_16="aa", extra_body=body),
        _std_run(1, text_sha256_16="bb", extra_body=body),
        _std_run(0, prompt_type="reasoning", text_sha256_16="cc", extra_body=body),
    ]
    g = _std_gates(runs)["sampling"]
    assert g["status"] == "greedy" and g["deterministic"] is False
    assert g["differing_groups"] == [
        {"prompt": "mtplx/m/code", "runs": ["run 0", "run 1"], "distinct_outputs": 2}
    ]
    hot = json.dumps({"temperature": 1.0})
    same = [_std_run(i, text_sha256_16="aa", extra_body=hot) for i in range(2)]
    assert _std_gates(same)["sampling"]["status"] == "not_applied"


def test_standard_export_without_digests_has_no_sampling_block():
    assert "sampling" not in _std_gates([_std_run(0), _std_run(1)])


# --- standard export: cold and warm runs kept apart ---------------------------


def test_cold_and_warm_medians_are_separate_and_cold_prefill_counts_computed_tokens():
    runs = [
        _std_run(0, cached_tokens=0, ttft_ms=10000.0, tok_per_sec=60.0, reasoning_chars=700),
        _std_run(1, cached_tokens=31990, ttft_ms=200.0, tok_per_sec=64.0),
        _std_run(2, cached_tokens=31990, ttft_ms=220.0, tok_per_sec=66.0),
        _std_run(3, cached_tokens=None),
    ]
    data = _export(runs)
    split = data["cache_split"]
    assert split["cold"] == {
        "n": 1,
        "median_tok_s": 60.0,
        "median_ttft_ms": 10000.0,
        "median_prefill_tok_s": 3200.0,
    }
    assert split["warm"]["n"] == 2 and split["warm"]["median_tok_s"] == 65.0
    assert split["warm"]["median_ttft_ms"] == 210.0
    assert split["unreported_n"] == 1
    assert data["raw_runs"][0]["reasoning_chars"] == 700


def test_no_cache_split_when_the_engine_reports_no_cached_tokens():
    assert "cache_split" not in _export([_std_run(0, cached_tokens=None)])
