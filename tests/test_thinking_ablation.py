"""Tests for `asiai bench --thinking-ablation` (enable/preserve trade-off)."""

from __future__ import annotations

from unittest.mock import patch

from asiai.benchmark.code_eval import ChatResult
from asiai.benchmark.code_eval_scenarios import (
    ABLATION_TOOLCALL_TURNS,
    STRESS_TOOLCALL_TURNS,
)
from asiai.benchmark.thinking_ablation import (
    _ablation_extra,
    _continue_with_reasoning,
    run_thinking_ablation,
)


def _tc(name="search_code"):
    return {
        "id": "c1",
        "name": name,
        "arguments_raw": '{"pattern":"x"}',
        "arguments_parsed": {"pattern": "x"},
        "parse_error": None,
    }


def test_ablation_extra_sets_flags():
    eb = _ablation_extra(None, True, False)
    assert eb["chat_template_kwargs"]["enable_thinking"] is True
    assert eb["chat_template_kwargs"]["preserve_thinking"] is False
    # preserve None → flag not sent (moot when no reasoning generated)
    eb2 = _ablation_extra(None, False, None)
    assert eb2["chat_template_kwargs"]["enable_thinking"] is False
    assert "preserve_thinking" not in eb2["chat_template_kwargs"]


def test_continue_carries_reasoning_into_history():
    res = ChatResult(text="ok", reasoning_text="because reasons", tool_calls=[])
    assert _continue_with_reasoning(res, "tool ok")[0]["reasoning_content"] == "because reasons"
    res2 = ChatResult(text="ok", reasoning_text="", tool_calls=[])
    assert "reasoning_content" not in _continue_with_reasoning(res2, "x")[0]


def _responder(base_url, model, messages, **kw):
    # reasoning only when enable_thinking is on (mirrors a real engine)
    eb = kw.get("extra_body") or {}
    enable = (eb.get("chat_template_kwargs") or {}).get("enable_thinking")
    return ChatResult(
        text="",
        reasoning_text=("thinking..." if enable else ""),
        tool_calls=[_tc()],
        finish_reason="tool_calls",
        prompt_tokens=100,
        completion_tokens=20,
        latency_ms=50,
    )


class TestRun:
    def _run(self):
        with (
            patch("asiai.benchmark.thinking_ablation.chat", side_effect=_responder),
            patch("asiai.benchmark.thinking_ablation.collect_run_metadata", return_value={}),
        ):
            return run_thinking_ablation("u", "e", "m")

    def test_three_cells_with_metrics(self):
        out = self._run()
        assert out["schema_version"] == "thinking-ablation-v2"
        cells = {c["config"]: c for c in out["cells"]}
        assert set(cells) == {"enable-off", "enable-on-preserve-on", "enable-on-preserve-off"}
        for c in cells.values():
            assert c["turns"] == len(ABLATION_TOOLCALL_TURNS)
            assert c["turns_not_run"] == 0
            for k in (
                "pct_clean",
                "latency_ms_mean",
                "ctx_tokens_first_turn",
                "ctx_tokens_last_turn",
                "reasoning_chars_mean",
            ):
                assert k in c

    def test_reasoning_only_when_enabled(self):
        cells = {c["config"]: c for c in self._run()["cells"]}
        assert cells["enable-off"]["reasoning_chars_mean"] == 0
        assert cells["enable-on-preserve-on"]["reasoning_chars_mean"] > 0
        assert cells["enable-on-preserve-off"]["reasoning_chars_mean"] > 0

    def test_cut_tool_call_stops_the_conversation(self):
        sent: list[int] = []

        def cut_second(base_url, model, messages, **kw):
            sent.append(len(messages))
            res = _responder(base_url, model, messages, **kw)
            if len(sent) == 2:
                res.tool_calls = [{**_tc(), "arguments_raw": '{"pattern":"x'}]
                res.finish_reason = "length"
            return res

        with (
            patch("asiai.benchmark.thinking_ablation.chat", side_effect=cut_second),
            patch("asiai.benchmark.thinking_ablation.collect_run_metadata", return_value={}),
        ):
            out = run_thinking_ablation("u", "e", "m")
        total = len(ABLATION_TOOLCALL_TURNS)
        first, second = out["cells"][0], out["cells"][1]
        assert first["turns"] == 2
        assert first["turns_not_run"] == total - 2
        assert first["pct_clean"] == 50.0
        # The next config starts a fresh conversation and runs in full.
        assert sent[2] == 2
        assert second["turns"] == total
        assert second["turns_not_run"] == 0

    def test_writes_output(self, tmp_path):
        import json

        with (
            patch("asiai.benchmark.thinking_ablation.chat", side_effect=_responder),
            patch("asiai.benchmark.thinking_ablation.collect_run_metadata", return_value={}),
        ):
            run_thinking_ablation("u", "e", "m", out_path=str(tmp_path / "a.json"))
        saved = json.loads((tmp_path / "a.json").read_text())
        assert saved["schema_version"] == "thinking-ablation-v2"
        assert len(saved["cells"]) == 3


class TestAblationWorkloadIsolation:
    """The ablation must vary reasoning and nothing else.

    A turn carrying a per-turn ``max_tokens`` override would break that: under
    ``enable_thinking=True`` the reasoning tokens come out of the same
    completion budget, so the thinking-on arm would hit the ceiling earlier and
    the run would measure budget pressure rather than reasoning. These asserts
    fail if such a turn ever reaches the ablation workload.
    """

    def test_ablation_workload_carries_no_budget_override(self):
        offenders = [i for i, t in enumerate(ABLATION_TOOLCALL_TURNS) if "max_tokens" in t]
        assert offenders == [], (
            f"turns {offenders} carry a max_tokens override and must be excluded "
            "from the ablation workload"
        )

    def test_ablation_workload_is_a_strict_subset_of_the_stress_suite(self):
        assert len(ABLATION_TOOLCALL_TURNS) <= len(STRESS_TOOLCALL_TURNS)
        assert all(t in STRESS_TOOLCALL_TURNS for t in ABLATION_TOOLCALL_TURNS)

    def test_stress_suite_still_carries_the_large_payload_cell(self):
        # Guards the other direction: the exclusion must not silently drop the
        # large-payload turns from the stress suite they were added for.
        budgeted = [t for t in STRESS_TOOLCALL_TURNS if "max_tokens" in t]
        assert len(budgeted) >= 2
        assert all(t["max_tokens"] > 1024 for t in budgeted)


class TestOutputBudget:
    def _run(self, **kw):
        with (
            patch("asiai.benchmark.thinking_ablation.chat", side_effect=_responder) as chat_mock,
            patch("asiai.benchmark.thinking_ablation.collect_run_metadata", return_value={}),
        ):
            out = run_thinking_ablation("u", "e", "m", **kw)
        return out, {c.kwargs["max_tokens"] for c in chat_mock.call_args_list}

    def test_default_budget_is_unchanged_and_recorded(self):
        out, budgets = self._run()
        assert budgets == {1024}
        assert out["max_tokens_default"] == 1024

    def test_exported_budget_is_the_one_extra_body_sends(self):
        out, _ = self._run(max_tokens=4096, extra_body={"max_tokens": 300})
        assert out["max_tokens_default"] == 300

    def test_max_tokens_replaces_the_budget(self):
        out, budgets = self._run(max_tokens=4096)
        assert budgets == {4096}
        assert out["max_tokens_default"] == 4096


class TestNotRunGate:
    """A stopped conversation fails ``not_run``; a full one passes it."""

    def _result(self, cut: bool):
        calls = {"n": 0}

        def responder(base_url, model, messages, **kw):
            calls["n"] += 1
            res = _responder(base_url, model, messages, **kw)
            if cut and calls["n"] == 2:
                res.tool_calls = [{**_tc(), "arguments_raw": '{"pattern":"x'}]
                res.finish_reason = "length"
            return res

        with (
            patch("asiai.benchmark.thinking_ablation.chat", side_effect=responder),
            patch("asiai.benchmark.thinking_ablation.collect_run_metadata", return_value={}),
        ):
            return run_thinking_ablation("u", "e", "m")

    def _gate_rc(self, payload):
        import argparse

        from asiai.cli import _gate_exit_code

        args = argparse.Namespace(export=None, fail_on_gate="not_run")
        return _gate_exit_code(args, "thinking-ablation", payload)

    def test_stopped_conversation_fails_the_gate_and_exits_2(self):
        from asiai.benchmark.result_model import build_result

        payload = self._result(cut=True)
        gates = {g.name: g for g in build_result("thinking-ablation", payload).gates}
        assert gates["not_run"].passed is False
        assert f"{len(ABLATION_TOOLCALL_TURNS) - 2} turns" in gates["not_run"].detail
        assert self._gate_rc(payload) == 2

    def test_full_run_passes_the_gate_and_exits_0(self):
        from asiai.benchmark.result_model import DOCUMENTED_GATES, build_result

        payload = self._result(cut=False)
        gates = build_result("thinking-ablation", payload).gates
        assert [(g.name, g.passed) for g in gates] == [("not_run", True)]
        assert {g.name for g in gates} == DOCUMENTED_GATES["thinking-ablation"]
        assert self._gate_rc(payload) == 0

    def test_stopped_config_shows_its_unplayed_turns_as_a_metric(self):
        from asiai.benchmark.result_model import build_result

        subject = build_result("thinking-ablation", self._result(cut=True)).subjects[0]
        not_run = {m.key: m.value for m in subject.metrics}["turns_not_run"]
        assert not_run == len(ABLATION_TOOLCALL_TURNS) - 2
