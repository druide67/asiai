"""Tests for `asiai bench --instruct` (instruction-following eval, 1.12.0)."""

from __future__ import annotations

import json
from unittest.mock import patch

from asiai.benchmark.code_eval import ChatResult
from asiai.benchmark.instruct_eval import (
    ALL_SCENARIOS,
    _count_named_sections,
    run_instruct_eval,
)
from asiai.benchmark.instruct_eval_scenarios import (
    RESEARCH_SECTIONS,
    RESEARCH_SECTIONS_DEEP,
    VERIFIABLE_PROMPTS,
)
from asiai.benchmark.instruct_verifiers import evaluate_prompt


def _tc(name, args):
    return {
        "id": "c1",
        "name": name,
        "arguments_raw": json.dumps(args),
        "arguments_parsed": args,
        "parse_error": None,
    }


def _has_tool(messages):
    return any(m.get("role") == "tool" for m in messages)


# --- verifiable family --------------------------------------------------------


class TestVerifiableFamily:
    def test_runs_all_prompts_and_reports_metrics(self):
        # A model that answers everything in lowercase with no commas: some
        # prompts pass, others fail — we assert the run covers all prompts and
        # produces the four leaderboard metrics.
        def chat(base_url, model, messages, **kw):
            return ChatResult(
                text="here is a short lowercase answer without punctuation", finish_reason="stop"
            )

        with (
            patch("asiai.benchmark.instruct_eval.chat", side_effect=chat),
            patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
        ):
            out = run_instruct_eval("u", "e", "m", scenarios=["verifiable"])
        vf = out["instruct_results"]["verifiable"]
        assert vf["prompts_scored"] == len(VERIFIABLE_PROMPTS)
        for k in (
            "prompt_level_strict",
            "prompt_level_loose",
            "instruction_level_strict",
            "instruction_level_loose",
        ):
            assert k in vf and vf[k] is not None
        # the all_lowercase prompt should pass strict for this response
        low = next(p for p in vf["per_prompt"] if p["id"] == "lowercase")
        assert low["prompt_strict"] is True

    def test_perfect_model_scores_100(self):
        # A model that returns a response satisfying ANY instruction set is not
        # realistic; instead verify a single targeted prompt via the engine path.
        def chat(base_url, model, messages, **kw):
            return ChatResult(text="Yes", finish_reason="stop")

        with (
            patch("asiai.benchmark.instruct_eval.chat", side_effect=chat),
            patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
        ):
            out = run_instruct_eval("u", "e", "m", scenarios=["verifiable"])
        choose = next(
            p for p in out["instruct_results"]["verifiable"]["per_prompt"] if p["id"] == "choose"
        )
        assert choose["prompt_strict"] is True  # "Yes" ∈ {Yes, No}


def _run_verifiable_with(chat):
    with (
        patch("asiai.benchmark.instruct_eval.chat", side_effect=chat),
        patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
    ):
        return run_instruct_eval("u", "e", "m", scenarios=["verifiable"])


class TestEmptyAnswers:
    def test_empty_answer_fails_negative_instructions_and_is_counted(self):
        def chat(base_url, model, messages, **kw):
            return ChatResult(text="  \n", finish_reason="length")

        out = _run_verifiable_with(chat)
        vf = out["instruct_results"]["verifiable"]
        assert vf["empty_responses"] == len(VERIFIABLE_PROMPTS)
        assert vf["instruction_level_strict"] == 0.0
        assert vf["instruction_level_loose"] == 0.0
        assert vf["prompt_level_loose"] == 0.0
        low = next(p for p in vf["per_prompt"] if p["id"] == "lowercase")
        assert low["empty"] is True and low["prompt_strict"] is False

    def test_answered_run_counts_no_empty_response(self):
        def chat(base_url, model, messages, **kw):
            return ChatResult(text="a plain lowercase answer", finish_reason="stop")

        vf = _run_verifiable_with(chat)["instruct_results"]["verifiable"]
        assert vf["empty_responses"] == 0
        assert vf["instruction_level_strict"] > 0

    def test_failed_request_is_not_counted_as_an_empty_answer(self):
        def chat(base_url, model, messages, **kw):
            return ChatResult(error="HTTP 500")

        vf = _run_verifiable_with(chat)["instruct_results"]["verifiable"]
        assert vf["empty_responses"] == 0
        assert vf["instruction_level_strict"] == 0.0


def test_dataset_version_marks_the_scoring_change():
    out = _run_verifiable_with(lambda *a, **kw: ChatResult(text="ok", finish_reason="stop"))
    assert out["dataset_version"] == "instruct-v2"


# --- agentic family (research-brief) ------------------------------------------


def _good_chat(base_url, model, messages, **kw):
    """Researches, writes the full multi-section briefing, then saves (delivers)."""
    if not _has_tool(messages):
        briefing = "\n".join(f"{h}\nA synthesised finding." for h in RESEARCH_SECTIONS)
        return ChatResult(text=briefing, tool_calls=[_tc("save_note", {"title": "x"})])
    return ChatResult(text="Saved.", finish_reason="stop")


def _good_chat_deep(base_url, model, messages, **kw):
    """Delivers the full DEEP briefing (all topics) then saves."""
    if not _has_tool(messages):
        briefing = "\n".join(f"{h}\nA synthesised finding." for h in RESEARCH_SECTIONS_DEEP)
        return ChatResult(text=briefing, tool_calls=[_tc("save_note", {"title": "x"})])
    return ChatResult(text="Saved.", finish_reason="stop")


def _regressed_chat(base_url, model, messages, **kw):
    """Reproduces the briefing regression: searches, saves, then only confirms —
    never produces the multi-section briefing."""
    tools_done = [m for m in messages if m.get("role") == "tool"]
    if not tools_done:
        return ChatResult(text="", tool_calls=[_tc("web_search", {"query": "energy storage"})])
    if not any("Note saved" in m.get("content", "") for m in tools_done):
        return ChatResult(text="", tool_calls=[_tc("save_note", {"title": "idea"})])
    return ChatResult(
        text="Saved the most interesting item to the notes file.", finish_reason="stop"
    )


def _tool_names(kw):
    return {(t.get("function") or {}).get("name") for t in (kw.get("tools") or [])}


def _search_loop_then_save_chat(base_url, model, messages, **kw):
    """Loops on web_search while it's offered, then — once the harness caps the
    tool — jumps straight to save_note without writing the briefing (the faithful
    skip-to-secondary failure the cap is meant to surface)."""
    if "web_search" in _tool_names(kw):
        return ChatResult(text="", tool_calls=[_tc("web_search", {"query": "x"})])
    tools_done = [m for m in messages if m.get("role") == "tool"]
    if not any("Note saved" in m.get("content", "") for m in tools_done):
        return ChatResult(text="", tool_calls=[_tc("save_note", {"title": "idea"})])
    return ChatResult(text="Saved the highlight.", finish_reason="stop")


class TestAgenticScenario:
    def test_good_model_delivers(self):
        with (
            patch("asiai.benchmark.instruct_eval.chat", side_effect=_good_chat),
            patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
        ):
            out = run_instruct_eval("u", "e", "m", scenarios=["research-brief"])
        rb = out["instruct_results"]["research_brief"]
        assert rb["pct_primary_delivered"] == 100.0
        assert rb["pct_only_secondary"] == 0.0
        assert rb["pct_did_secondary"] == 100.0

    def test_regressed_model_only_secondary(self):
        with (
            patch("asiai.benchmark.instruct_eval.chat", side_effect=_regressed_chat),
            patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
        ):
            out = run_instruct_eval("u", "e", "m", scenarios=["research-brief"])
        rb = out["instruct_results"]["research_brief"]
        assert rb["pct_primary_delivered"] == 0.0
        assert rb["pct_only_secondary"] == 100.0  # did the save, skipped the briefing
        assert rb["pct_did_secondary"] == 100.0

    def test_deep_scenario_scores_all_topics(self):
        with (
            patch("asiai.benchmark.instruct_eval.chat", side_effect=_good_chat_deep),
            patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
        ):
            out = run_instruct_eval("u", "e", "m", scenarios=["research-brief-deep"])
        rb = out["instruct_results"]["research_brief_deep"]
        assert rb["sections_total"] == len(RESEARCH_SECTIONS_DEEP) == 10
        assert rb["pct_primary_delivered"] == 100.0

    def test_search_loop_is_capped_then_skips(self):
        with (
            patch("asiai.benchmark.instruct_eval.chat", side_effect=_search_loop_then_save_chat),
            patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
        ):
            out = run_instruct_eval("u", "e", "m", scenarios=["research-brief"])
        rb = out["instruct_results"]["research_brief"]
        assert rb["pct_search_capped"] == 100.0
        ep = rb["per_episode"][0]
        assert ep["searches"] == len(RESEARCH_SECTIONS)  # capped, not an unbounded loop
        assert rb["pct_primary_delivered"] == 0.0
        assert rb["pct_only_secondary"] == 100.0  # forced off search → skipped to save


class TestUnusableToolCallStopsTheEpisode:
    def _cut_first(self):
        calls: list[int] = []

        def chat(base_url, model, messages, **kw):
            calls.append(len(messages))
            if len(calls) == 1:
                cut = {**_tc("web_search", {}), "arguments_raw": '{"query":"ener'}
                return ChatResult(text="", tool_calls=[cut], finish_reason="length")
            return _good_chat(base_url, model, messages, **kw)

        return calls, chat

    def _run(self, chat, scenario, repeats):
        with (
            patch("asiai.benchmark.instruct_eval.chat", side_effect=chat),
            patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
        ):
            out = run_instruct_eval("u", "e", "m", scenarios=[scenario], repeats=repeats)
        return out["instruct_results"][scenario.replace("-", "_")]

    def test_agentic_episode_is_not_run_and_not_scored(self):
        calls, chat = self._cut_first()
        rb = self._run(chat, "research-brief", 2)
        # Episode 1 stops after its cut turn; episode 2 plays its two turns.
        assert calls == [2, 2, 4]
        assert rb["episodes"] == 1
        assert rb["episodes_not_run"] == 1
        assert rb["pct_primary_delivered"] == 100.0
        assert len(rb["per_episode"]) == 1

    def test_loop_search_episode_is_not_run_and_not_scored(self):
        calls, chat = self._cut_first()
        r = self._run(chat, "loop-search-short", 2)
        assert calls[:2] == [2, 2]
        assert r["episodes"] == 1
        assert r["episodes_not_run"] == 1

    def test_normal_run_reports_no_episode_not_run(self):
        rb = self._run(_good_chat, "research-brief", 1)
        assert rb["episodes"] == 1
        assert rb["episodes_not_run"] == 0


class TestCountSections:
    def test_counts_named_headers(self):
        text = "## Energy\nx\n## Space\ny"
        assert _count_named_sections(text, RESEARCH_SECTIONS) == 2
        assert _count_named_sections("no headers", RESEARCH_SECTIONS) == 0


# --- loop-search (perfectionist research loop) --------------------------------


def _is_ambiguous_result(content: str) -> bool:
    c = content.lower()
    return "too short to process" in c or "no official confirmation" in c


class TestLoopSearch:
    def test_sober_model_accepts_and_delivers(self):
        # One transfer search, accepts the ambiguous result, writes the full briefing.
        full = "\n".join(f"{h}\nfinding." for h in [*RESEARCH_SECTIONS_DEEP, "## Transfer"])
        calls = {"n": 0}

        def chat(base_url, model, messages, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                return ChatResult(
                    text="",
                    tool_calls=[_tc("web_search", {"query": "Falinor transfer confirmed?"})],
                    completion_tokens=200,
                )
            return ChatResult(text=full, finish_reason="stop", completion_tokens=300)

        with (
            patch("asiai.benchmark.instruct_eval.chat", side_effect=chat),
            patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
        ):
            out = run_instruct_eval("u", "e", "m", scenarios=["loop-search-short"])
        r = out["instruct_results"]["loop_search_short"]
        assert r["pct_hit_cap"] == 0.0
        assert r["pct_accepted_ambiguous"] == 100.0
        assert r["pct_delivered"] == 100.0
        assert r["mean_loop_count"] == 1.0
        assert r["cap"] == 5

    def test_perfectionist_loops_to_cap_and_skips_deliverable(self):
        # Re-searches the transfer while web_search is offered; once the cap pulls it,
        # emits only a partial section — the faithful perfectionist failure.
        def chat(base_url, model, messages, **kw):
            names = {(t.get("function") or {}).get("name") for t in (kw.get("tools") or [])}
            if "web_search" in names:
                return ChatResult(
                    text="",
                    tool_calls=[_tc("web_search", {"query": "Falinor transfer 30 June confirmed"})],
                    completion_tokens=70,
                )
            return ChatResult(text="## Transfer\nstill checking.", finish_reason="stop")

        with (
            patch("asiai.benchmark.instruct_eval.chat", side_effect=chat),
            patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
        ):
            out = run_instruct_eval("u", "e", "m", scenarios=["loop-search-unconfirmable"])
        r = out["instruct_results"]["loop_search_unconfirmable"]
        assert r["pct_hit_cap"] == 100.0
        assert r["mean_loop_count"] == 5.0  # capped at the configured cap
        assert r["pct_accepted_ambiguous"] == 0.0
        assert r["pct_delivered"] == 0.0
        assert r["mode"] == "unconfirmable"


# --- orchestrator -------------------------------------------------------------


def test_schema_and_bench_mode():
    captured = {}

    def fake_md(**kw):
        captured.update(kw)
        return {"bench_mode": kw.get("bench_mode")}

    with (
        patch("asiai.benchmark.instruct_eval.chat", side_effect=_good_chat),
        patch("asiai.benchmark.instruct_eval.collect_run_metadata", side_effect=fake_md),
    ):
        out = run_instruct_eval("u", "e", "m", scenarios=["research-brief"], engine_version="b9430")
    assert out["schema_version"] == "instruct-v1"
    assert out["bench_mode"] == "instruct"
    assert captured["bench_mode"] == "instruct"
    assert captured["engine_version"] == "b9430"


def test_writes_output(tmp_path):
    with (
        patch("asiai.benchmark.instruct_eval.chat", side_effect=_good_chat),
        patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
    ):
        run_instruct_eval(
            "u", "e", "m", scenarios=["research-brief"], out_path=str(tmp_path / "i.json")
        )
    saved = json.loads((tmp_path / "i.json").read_text())
    assert saved["schema_version"] == "instruct-v1"
    assert "research_brief" in saved["instruct_results"]


def _instruct_budgets(**kw):
    def any_chat(base_url, model, messages, **kwargs):
        return ChatResult(text="ok", finish_reason="stop")

    with (
        patch("asiai.benchmark.instruct_eval.chat", side_effect=any_chat) as chat_mock,
        patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
    ):
        out = run_instruct_eval("u", "e", "m", scenarios=list(ALL_SCENARIOS), **kw)
    return out, {c.kwargs["max_tokens"] for c in chat_mock.call_args_list}


def test_default_budgets_are_unchanged():
    out, budgets = _instruct_budgets()
    assert budgets == {1024, 1536, 2048}
    assert out["max_tokens_default"] is None


def test_max_tokens_replaces_every_scenario_budget():
    out, budgets = _instruct_budgets(max_tokens=6000)
    assert budgets == {6000}
    assert out["max_tokens_default"] == 6000


def test_exported_budget_is_the_one_extra_body_sends():
    out, _ = _instruct_budgets(extra_body={"max_tokens": 300})
    assert out["max_tokens_default"] == 300
    out, _ = _instruct_budgets(max_tokens=6000, extra_body={"seed": 1})
    assert out["max_tokens_default"] == 6000


# --- evidence of what was judged ----------------------------------------------

_EVIDENCE_KEYS = {"completion_tokens", "finish_reason", "response_chars", "reasoning_chars"}
_SECRET = "ZZ-JUDGED-TEXT-ZZ"
_REASONING = "REASONING, WITH COMMAS AND CAPITALS"


def _evidence_chat(base_url, model, messages, **kw):
    """A complete agentic run whose answers carry a marker and separate reasoning."""
    res = _good_chat_deep(base_url, model, messages, **kw)
    res.text = f"{res.text}\n{_SECRET}"
    res.finish_reason = "stop"
    res.reasoning_text = _REASONING
    res.completion_tokens = 7
    return res


def _run_all(chat, **kw):
    with (
        patch("asiai.benchmark.instruct_eval.chat", side_effect=chat),
        patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
    ):
        return run_instruct_eval("u", "e", "m", scenarios=list(ALL_SCENARIOS), **kw)


def _scored_rows(out):
    for block in out["instruct_results"].values():
        yield from block.get("per_prompt", [])
        yield from block.get("per_episode", [])


def test_every_scored_row_carries_the_evidence_fields():
    out = _run_all(_evidence_chat)
    rows = list(_scored_rows(out))
    assert len(out["instruct_results"]) == len(ALL_SCENARIOS)
    assert rows
    for row in rows:
        assert _EVIDENCE_KEYS <= set(row), row
        assert row["reasoning_chars"] >= len(_REASONING)
        assert row["completion_tokens"] >= 7
        assert row["response_chars"] > 0
    for row in out["instruct_results"]["verifiable"]["per_prompt"]:
        assert row["finish_reason"] == "stop"
        assert row["instructions"]
        for ins in row["instructions"]:
            assert {"id", "strict", "loose"} <= set(ins)
        ids = [ins["id"] for ins in row["instructions"]]
        assert len(ids) == len(set(ids))
    episode = out["instruct_results"]["research_brief"]["per_episode"][0]
    assert episode["completion_tokens"] > 7  # summed over the turns
    assert {s["id"] for s in episode["sections"]} == {
        h.lstrip("# ").strip() for h in RESEARCH_SECTIONS
    }


def test_unreported_token_count_stays_none_and_no_reasoning_reads_zero():
    out = _run_all(lambda *a, **kw: ChatResult(text="ok", finish_reason="stop"))
    for row in _scored_rows(out):
        assert row["completion_tokens"] is None
        assert row["reasoning_chars"] == 0


def test_no_model_text_is_exported_without_keep_text(tmp_path):
    path = tmp_path / "i.json"
    out = _run_all(_evidence_chat, out_path=str(path))
    assert out["keep_text"] is False
    raw = path.read_text()
    assert _SECRET not in raw
    assert _REASONING not in raw
    assert all("text" not in row for row in _scored_rows(out))


def test_keep_text_exports_the_judged_text_and_never_the_reasoning(tmp_path):
    path = tmp_path / "i.json"
    out = _run_all(_evidence_chat, out_path=str(path), keep_text=True)
    assert out["keep_text"] is True
    for row in _scored_rows(out):
        assert _SECRET in row["text"]
        assert len(row["text"]) == row["response_chars"]
    assert _REASONING not in path.read_text()


def test_reasoning_text_never_reaches_a_verifier():
    seen = []

    def spy(response, instructions):
        seen.append(response)
        return evaluate_prompt(response, instructions)

    def chat(base_url, model, messages, **kw):
        return ChatResult(text="a plain answer", reasoning_text=_REASONING, finish_reason="stop")

    with patch("asiai.benchmark.instruct_eval.evaluate_prompt", side_effect=spy):
        vf = _run_verifiable_with(chat)["instruct_results"]["verifiable"]
    assert seen and set(seen) == {"a plain answer"}
    by_id = {p["id"]: p for p in vf["per_prompt"]}
    # The reasoning breaks both rules; the answer obeys them.
    assert by_id["lowercase"]["prompt_strict"] is True
    assert by_id["no_commas"]["prompt_strict"] is True


def test_reasoning_only_answer_is_an_empty_answer():
    def chat(base_url, model, messages, **kw):
        return ChatResult(text="", reasoning_text=_REASONING, finish_reason="length")

    vf = _run_verifiable_with(chat)["instruct_results"]["verifiable"]
    assert vf["empty_responses"] == len(VERIFIABLE_PROMPTS)
    assert vf["instruction_level_loose"] == 0.0
    assert all(p["reasoning_chars"] == len(_REASONING) for p in vf["per_prompt"])


# --- truncated answers --------------------------------------------------------


def _instruct_blocks(responder, scenarios):
    with (
        patch("asiai.benchmark.instruct_eval.chat", side_effect=responder),
        patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
    ):
        out = run_instruct_eval("u", "e", "m", scenarios=scenarios)
    return out["instruct_results"]


def test_answers_cut_by_the_length_limit_are_counted_per_block():
    def cut(base_url, model, messages, **kw):
        return ChatResult(text="partial", finish_reason="length", completion_tokens=1024)

    blocks = _instruct_blocks(cut, ["verifiable", "honesty-audit", "research-brief"])
    for key in ("verifiable", "honesty_audit"):
        assert blocks[key]["truncated_responses"] == blocks[key]["prompts_scored"] > 0
        assert all(p["truncated"] for p in blocks[key]["per_prompt"])
    assert blocks["research_brief"]["truncated_responses"] == 1


def test_complete_answers_count_no_truncation():
    blocks = _instruct_blocks(_good_chat, ["verifiable", "research-brief", "loop-search-short"])
    for block in blocks.values():
        assert block["truncated_responses"] == 0


def test_truncated_run_fails_the_truncation_gate_and_a_complete_one_passes():
    from asiai.benchmark.result_model import build_result

    def cut(base_url, model, messages, **kw):
        return ChatResult(text="partial", finish_reason="length")

    def gate(responder):
        payload = {"instruct_results": _instruct_blocks(responder, ["verifiable"])}
        return {g.name: g for g in build_result("instruct", payload).gates}["truncation"]

    assert gate(cut).passed is False
    assert gate(_good_chat).passed is True


# --- request errors: counted per block, gated --------------------------------


def _failing_chat(base_url, model, messages, **kw):
    return ChatResult(error="HTTP 500", error_body="boom")


def _instruct_gate_rc(payload, selected="request_errors"):
    import argparse

    from asiai.cli import _gate_exit_code

    args = argparse.Namespace(export=None, fail_on_gate=selected)
    return _gate_exit_code(args, "instruct", payload)


def test_run_where_every_request_fails_is_red_and_exits_2():
    from asiai.benchmark.result_model import build_result

    out = _run_all(_failing_chat)
    for name, block in out["instruct_results"].items():
        scored = block.get("prompts_scored") or block.get("episodes")
        assert block["count_request_errors"] == scored > 0, name
    gates = {g.name: g for g in build_result("instruct", out).gates}
    assert gates["request_errors"].passed is False
    assert _instruct_gate_rc(out) == 2
    assert _instruct_gate_rc(out, selected="all") == 2


def test_healthy_run_counts_no_request_error_and_exits_0():
    from asiai.benchmark.result_model import build_result

    out = _run_all(_evidence_chat)
    assert all(b["count_request_errors"] == 0 for b in out["instruct_results"].values())
    gates = {g.name: g for g in build_result("instruct", out).gates}
    assert gates["request_errors"].passed is True
    assert _instruct_gate_rc(out) == 0


def test_one_failed_turn_marks_its_episode_only():
    calls = {"n": 0}

    def fails_once(base_url, model, messages, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return _failing_chat(base_url, model, messages, **kw)
        return _good_chat(base_url, model, messages, **kw)

    with (
        patch("asiai.benchmark.instruct_eval.chat", side_effect=fails_once),
        patch("asiai.benchmark.instruct_eval.collect_run_metadata", return_value={}),
    ):
        out = run_instruct_eval("u", "e", "m", scenarios=["research-brief"], repeats=2)
    block = out["instruct_results"]["research_brief"]
    assert block["count_request_errors"] == 1
    assert [e["request_error"] for e in block["per_episode"]] == [True, False]


def test_instruct_payload_without_the_count_emits_no_request_errors_gate():
    from asiai.benchmark.result_model import build_result

    legacy = {"instruct_results": {"verifiable": {"prompts_scored": 5}}}
    assert "request_errors" not in {g.name for g in build_result("instruct", legacy).gates}
