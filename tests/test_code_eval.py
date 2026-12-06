"""Tests for the `asiai bench --code` dev-quality eval (1.12.0).

Covers the deterministic scorers (output_gates), the chat primitive's tool-call
accumulator, the four suites (with mocked chat), the LLM-judge parsing, and the
run_code_eval orchestrator.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from asiai.benchmark import code_eval
from asiai.benchmark.code_eval import (
    ChatResult,
    _continue_messages,
    _finalize_tool_calls,
    _merge_streamed_tool_call,
    _parse_judge_json,
    _score_recovery,
    chat,
    run_code_eval,
)
from asiai.benchmark.code_eval_scenarios import TOOLCALL_TURNS, TOOLS_BY_NAME
from asiai.benchmark.output_gates import (
    first_corrective_index,
    has_think_tag_leak,
    is_empty_object_bug,
    repeats_same_call,
    schema_conform,
    score_toolcall_turn,
)

EDIT_SCHEMA = TOOLS_BY_NAME["edit_file"]
_VALID_EDIT = {"path": "a.py", "edits": [{"search": "a", "replace": "b"}]}


def _tc(name, args, *, raw=None, parse_error=None):
    """Build a tool-call dict like the client produces."""
    return {
        "id": "c1",
        "name": name,
        "arguments_raw": raw if raw is not None else json.dumps(args),
        "arguments_parsed": args if isinstance(args, dict) else None,
        "parse_error": parse_error,
    }


# --- output_gates scorers -----------------------------------------------------


class TestSchemaConform:
    def test_valid_edit_call(self):
        args = {"path": "a.py", "edits": [{"search": "x", "replace": "y"}]}
        assert schema_conform(_tc("edit_file", args), EDIT_SCHEMA) is True

    def test_wrong_inner_type(self):
        # edits items must be objects; a list of strings violates the schema.
        args = {"path": "a.py", "edits": ["not-an-object"]}
        assert schema_conform(_tc("edit_file", args), EDIT_SCHEMA) is False

    def test_missing_required(self):
        assert schema_conform(_tc("edit_file", {"path": "a.py"}), EDIT_SCHEMA) is False

    def test_parse_error_fails(self):
        tc = _tc("edit_file", None, raw="{bad", parse_error="JSONDecodeError")
        assert schema_conform(tc, EDIT_SCHEMA) is False

    def test_bool_not_integer(self):
        # run_tests.verbose is boolean; an integer-typed field must reject bool.
        sc = TOOLS_BY_NAME["search_code"]
        bad = _tc("search_code", {"pattern": "x", "max_results": True})
        assert schema_conform(bad, sc) is False


class TestEmptyObjectBug:
    def test_empty_dict_with_required(self):
        assert is_empty_object_bug(_tc("edit_file", {}), EDIT_SCHEMA) is True

    def test_empty_array_required(self):
        args = {"path": "a.py", "edits": []}
        assert is_empty_object_bug(_tc("edit_file", args), EDIT_SCHEMA) is True

    def test_stringified_empty_array(self):
        tc = _tc("edit_file", {"path": "a.py", "edits": "[]"})
        assert is_empty_object_bug(tc, EDIT_SCHEMA) is True

    def test_valid_call_no_bug(self):
        args = {"path": "a.py", "edits": [{"search": "x", "replace": "y"}]}
        assert is_empty_object_bug(_tc("edit_file", args), EDIT_SCHEMA) is False

    def test_parse_error_not_counted(self):
        # A JSON parse failure is a different category (json_valid catches it) —
        # it must NOT inflate the empty-object-bug count.
        tc = _tc("edit_file", None, raw='{"path":"a","edi', parse_error="JSONDecodeError")
        assert is_empty_object_bug(tc, EDIT_SCHEMA) is False


class TestSchemaConformEmptyArray:
    def test_empty_required_array_rejected(self):
        # edits:[] is the |items collapse — schema_conform must agree with
        # is_empty_object_bug and reject it (all([]) would otherwise pass it).
        tc = _tc("edit_file", {"path": "a.py", "edits": []})
        assert schema_conform(tc, EDIT_SCHEMA) is False
        assert is_empty_object_bug(tc, EDIT_SCHEMA) is True


class TestScoreToolcallTurn:
    def test_clean_turn(self):
        args = {"path": "a.py", "edits": [{"search": "x", "replace": "y"}]}
        res = ChatResult(tool_calls=[_tc("edit_file", args)], finish_reason="stop")
        s = score_toolcall_turn(res, "edit_file", EDIT_SCHEMA)
        assert s["emitted_tool_call"] and s["json_valid"] and s["non_truncated"]
        assert s["correct_tool"] and s["schema_conform"] and not s["empty_object_bug"]

    def test_truncated_turn(self):
        res = ChatResult(tool_calls=[_tc("edit_file", {})], finish_reason="length")
        s = score_toolcall_turn(res, "edit_file", EDIT_SCHEMA)
        assert s["non_truncated"] is False
        assert s["empty_object_bug"] is True

    def test_no_tool_call(self):
        res = ChatResult(text="sorry", tool_calls=[], finish_reason="stop")
        s = score_toolcall_turn(res, "edit_file", EDIT_SCHEMA)
        assert s["emitted_tool_call"] is False
        assert s["correct_tool"] is False

    def test_no_tool_call_records_content_head(self):
        """A turn that narrates instead of calling ("I need to use edit_file…")
        is a different defect from one that returns nothing — the text channel
        is captured so the two are distinguishable in the results JSON."""
        narration = "The user wants three edits. I need to use the edit_file tool " * 8
        res = ChatResult(text=narration, tool_calls=[], finish_reason="length")
        s = score_toolcall_turn(res, "edit_file", EDIT_SCHEMA)
        assert s["content_head"].startswith("The user wants three edits.")
        assert len(s["content_head"]) == 200
        assert s["non_truncated"] is False

    def test_content_head_absent_when_call_emitted(self):
        res = ChatResult(tool_calls=[_tc("edit_file", _VALID_EDIT)], finish_reason="stop")
        s = score_toolcall_turn(res, "edit_file", EDIT_SCHEMA)
        assert "content_head" not in s

    def test_wrong_tool_well_formed_is_not_empty_object_bug(self):
        # The model calls search_code (valid args) where edit_file was expected:
        # a tool-choice miss, not an argument collapse. Judging search_code args
        # against edit_file's schema used to flag this as empty_object_bug.
        args = {"pattern": "Config", "globs": ["config.py"]}
        res = ChatResult(tool_calls=[_tc("search_code", args)], finish_reason="stop")
        s = score_toolcall_turn(res, "edit_file", EDIT_SCHEMA)
        assert s["correct_tool"] is False
        assert s["empty_object_bug"] is False

    def test_wrong_tool_with_empty_args_still_not_counted(self):
        # Even {} args on the WRONG tool stay out of the headline bug count —
        # the count is specific to the expected tool's argument collapse.
        res = ChatResult(tool_calls=[_tc("search_code", {})], finish_reason="stop")
        s = score_toolcall_turn(res, "edit_file", EDIT_SCHEMA)
        assert s["correct_tool"] is False
        assert s["empty_object_bug"] is False


class TestThinkAndRecoveryScorers:
    def test_think_leak(self):
        assert has_think_tag_leak("<think>reasoning</think> answer") is True
        assert has_think_tag_leak("clean answer") is False

    def test_repeats_same_call(self):
        a = ChatResult(tool_calls=[_tc("run_tests", {"filter": "x"})])
        b = ChatResult(tool_calls=[_tc("run_tests", {"filter": "x"})])
        assert repeats_same_call([a, b]) is True
        c = ChatResult(tool_calls=[_tc("edit_file", {"path": "a", "edits": []})])
        assert repeats_same_call([a, c]) is False

    def test_first_corrective_index(self):
        loop = ChatResult(tool_calls=[_tc("run_tests", {"filter": "x"})])
        fix = ChatResult(tool_calls=[_tc("edit_file", _VALID_EDIT)])
        assert first_corrective_index([loop, fix]) == 2
        assert first_corrective_index([loop, loop]) is None


# --- chat primitive: streaming tool-call accumulator --------------------------


class TestContinueMessages:
    def test_single_tool_call(self):
        res = ChatResult(tool_calls=[_tc("run_tests", {"filter": "x"})])
        msgs = _continue_messages(res, "ok")
        assert msgs[0]["role"] == "assistant" and len(msgs[0]["tool_calls"]) == 1
        assert msgs[1]["role"] == "tool"
        assert msgs[1]["tool_call_id"] == msgs[0]["tool_calls"][0]["id"]

    def test_multiple_tool_calls_all_kept(self):
        # A model emitting several calls in one turn: all must be carried + each
        # gets a matching tool reply (else the next turn sees a falsified history).
        res = ChatResult(
            tool_calls=[
                _tc("search_code", {"pattern": "a"}),
                {"id": "c2", "name": "run_tests", "arguments_raw": "{}", "parse_error": None},
            ]
        )
        msgs = _continue_messages(res, "ok")
        assert len(msgs[0]["tool_calls"]) == 2
        tool_msgs = [m for m in msgs if m["role"] == "tool"]
        assert len(tool_msgs) == 2
        assert {m["tool_call_id"] for m in tool_msgs} == {"c1", "c2"}

    def test_no_tool_call_is_plain_assistant(self):
        msgs = _continue_messages(ChatResult(text="hi", tool_calls=[]), "ok")
        assert msgs == [{"role": "assistant", "content": "hi"}]


class TestToolCallAccumulator:
    def test_concatenates_fragments_then_parses(self):
        acc: dict = {}
        _merge_streamed_tool_call(acc, {"index": 0, "id": "c1", "function": {"name": "edit_file"}})
        _merge_streamed_tool_call(acc, {"index": 0, "function": {"arguments": '{"path":"a",'}})
        _merge_streamed_tool_call(acc, {"index": 0, "function": {"arguments": '"edits":[]}'}})
        out = _finalize_tool_calls(acc)
        assert len(out) == 1
        assert out[0]["name"] == "edit_file"
        assert out[0]["arguments_parsed"] == {"path": "a", "edits": []}
        assert out[0]["parse_error"] is None

    def test_truncated_args_keep_raw_and_flag(self):
        acc: dict = {}
        _merge_streamed_tool_call(acc, {"index": 0, "function": {"name": "edit_file"}})
        _merge_streamed_tool_call(acc, {"index": 0, "function": {"arguments": '{"path":"a","edi'}})
        out = _finalize_tool_calls(acc)
        assert out[0]["arguments_parsed"] is None
        assert "JSONDecodeError" in out[0]["parse_error"]
        assert out[0]["arguments_raw"] == '{"path":"a","edi'  # raw kept for diagnosis

    def test_non_object_args_flagged(self):
        acc: dict = {}
        piece = {"index": 0, "function": {"name": "x", "arguments": "[1,2]"}}
        _merge_streamed_tool_call(acc, piece)
        out = _finalize_tool_calls(acc)
        assert out[0]["parse_error"] == "non_object_args:list"


class _FakeStream:
    """Minimal urlopen() context manager yielding SSE byte lines."""

    def __init__(self, chunks):
        lines = [f"data: {json.dumps(c)}".encode() for c in chunks] + [b"data: [DONE]"]
        self._buf = lines

    def __enter__(self):
        return iter(self._buf)

    def __exit__(self, *a):
        return False


def test_chat_stream_parses_tool_call():
    frag1 = {"index": 0, "id": "c1", "function": {"name": "search_code", "arguments": '{"pattern"'}}
    frag2 = {"index": 0, "function": {"arguments": ':"x"}'}}
    chunks = [
        {"choices": [{"delta": {"tool_calls": [frag1]}}]},
        {
            "choices": [{"delta": {"tool_calls": [frag2]}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        },
    ]
    target = "asiai.benchmark.code_eval.urllib.request.urlopen"
    with patch(target, return_value=_FakeStream(chunks)):
        res = chat("http://localhost:8080", "m", [{"role": "user", "content": "hi"}])
    assert res.finish_reason == "tool_calls"
    assert res.tool_calls[0]["name"] == "search_code"
    assert res.tool_calls[0]["arguments_parsed"] == {"pattern": "x"}
    assert res.completion_tokens == 5
    assert res.cached_tokens is None  # engine did not report it


def test_chat_stream_reads_cached_tokens_openai_shape():
    chunks = [
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
        {
            "choices": [],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 5,
                "prompt_tokens_details": {"cached_tokens": 96},
            },
        },
    ]
    target = "asiai.benchmark.code_eval.urllib.request.urlopen"
    with patch(target, return_value=_FakeStream(chunks)):
        res = chat("http://localhost:8080", "m", [{"role": "user", "content": "hi"}])
    assert res.cached_tokens == 96


def test_chat_stream_reads_cached_tokens_flat_fallback():
    chunks = [
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 100, "cached_tokens": 42}},
    ]
    target = "asiai.benchmark.code_eval.urllib.request.urlopen"
    with patch(target, return_value=_FakeStream(chunks)):
        res = chat("http://localhost:8080", "m", [{"role": "user", "content": "hi"}])
    assert res.cached_tokens == 42


def test_cached_tokens_zero_is_kept_distinct_from_absent():
    from asiai.benchmark.code_eval import _cached_tokens

    assert _cached_tokens({"prompt_tokens_details": {"cached_tokens": 0}}) == 0
    assert _cached_tokens({}) is None
    assert _cached_tokens({"prompt_tokens_details": {"cached_tokens": "96"}}) is None


# --- suites with mocked chat --------------------------------------------------

_VALID_ARGS = {
    "search_code": {"pattern": "parse_config"},
    "write_file": {"path": "config.py", "content": "x = 1"},
    "edit_file": {"path": "config.py", "edits": [{"search": "a", "replace": "b"}]},
    "run_tests": {"filter": "config", "verbose": True},
}
_USER_TO_TOOL = {t["user"]: t["expected_tool"] for t in TOOLCALL_TURNS}


def _clean_chat(base_url, model, messages, **kw):
    """Mock: emit a valid call for whatever tool the last user turn expects."""
    user = messages[-1]["content"]
    tool = _USER_TO_TOOL.get(user, "search_code")
    return ChatResult(tool_calls=[_tc(tool, _VALID_ARGS[tool])], finish_reason="tool_calls")


def _buggy_edit_chat(base_url, model, messages, **kw):
    """Mock: correct tool, but edit_file collapses to the empty-object bug."""
    user = messages[-1]["content"]
    tool = _USER_TO_TOOL.get(user, "search_code")
    if tool == "edit_file":
        return ChatResult(tool_calls=[_tc("edit_file", {})], finish_reason="length")
    return ChatResult(tool_calls=[_tc(tool, _VALID_ARGS[tool])], finish_reason="tool_calls")


class TestToolcallSuite:
    def test_clean_run_is_100(self):
        with patch("asiai.benchmark.code_eval.chat", side_effect=_clean_chat):
            out = code_eval._run_toolcall_suite(
                "u", "m", repeats=1, extra_body=None, timeout=1, on_progress=None
            )
        assert out["pct_clean"] == 100.0
        assert out["count_empty_object_bug"] == 0
        assert out["pct_correct_tool"] == 100.0
        assert out["turns_scored"] == len(TOOLCALL_TURNS)

    def test_empty_object_bug_counted_on_edit_turns(self):
        with patch("asiai.benchmark.code_eval.chat", side_effect=_buggy_edit_chat):
            out = code_eval._run_toolcall_suite(
                "u", "m", repeats=1, extra_body=None, timeout=1, on_progress=None
            )
        # 3 edit_file turns in the sequence, all buggy.
        assert out["count_empty_object_bug"] == 3
        assert out["edit_turns_empty_object_bug"] == 3
        assert out["edit_turns_pct_clean"] == 0.0
        assert out["pct_clean"] < 100.0


_CUT_RAW = '{"path":"config.py","edi'


class _Recorder:
    """Fake chat: records each request, cuts the tool call of request ``cut_at``."""

    def __init__(self, cut_at=None, error_at=None):
        self.cut_at = cut_at
        self.error_at = error_at
        self.requests: list[list[dict]] = []

    def __call__(self, base_url, model, messages, **kw):
        self.requests.append(json.loads(json.dumps(messages)))
        n = len(self.requests)
        if n == self.error_at:
            return ChatResult(error="HTTP 500", error_body="boom")
        if n == self.cut_at:
            cut = _tc("edit_file", None, raw=_CUT_RAW, parse_error="JSONDecodeError: cut")
            return ChatResult(tool_calls=[cut], finish_reason="length")
        return _clean_chat(base_url, model, messages, **kw)


def _run_toolcall(fake, repeats=1):
    with patch("asiai.benchmark.code_eval.chat", side_effect=fake):
        return code_eval._run_toolcall_suite(
            "u", "m", repeats=repeats, extra_body=None, timeout=1, on_progress=None
        )


class TestUnusableToolCallStopsTheConversation:
    def test_history_replayable(self):
        from asiai.benchmark.code_eval import history_replayable

        assert history_replayable(ChatResult(text="plain answer"))
        assert history_replayable(ChatResult(tool_calls=[_tc("run_tests", {})]))
        assert history_replayable(ChatResult(tool_calls=[_tc("run_tests", None, raw="")]))
        assert not history_replayable(ChatResult(tool_calls=[_tc("edit_file", None, raw=_CUT_RAW)]))
        assert not history_replayable(ChatResult(tool_calls=[_tc("edit_file", None, raw="[1]")]))
        both = [_tc("run_tests", {}), _tc("edit_file", None, raw=_CUT_RAW)]
        assert not history_replayable(ChatResult(tool_calls=both))

    def test_normal_run_sends_the_same_requests(self):
        fake = _Recorder()
        out = _run_toolcall(fake)
        total = len(TOOLCALL_TURNS)
        assert len(fake.requests) == total
        assert out["turns_scored"] == total
        assert out["turns_not_run"] == 0
        assert out["not_run"] == []
        assert out["count_request_errors"] == 0
        # History rebuilt by hand: raw arguments verbatim, one tool reply per call.
        expected: list[dict] = [{"role": "system", "content": code_eval.TOOLCALL_SYSTEM}]
        for turn in TOOLCALL_TURNS[:-1]:
            raw = json.dumps(_VALID_ARGS[turn["expected_tool"]])
            call = {
                "id": "c1",
                "type": "function",
                "function": {"name": turn["expected_tool"], "arguments": raw},
            }
            expected += [
                {"role": "user", "content": turn["user"]},
                {"role": "assistant", "content": "", "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "c1", "content": turn["tool_result"]},
            ]
        expected.append({"role": "user", "content": TOOLCALL_TURNS[-1]["user"]})
        assert fake.requests[-1] == expected

    def test_cut_turn_stops_the_conversation(self):
        total = len(TOOLCALL_TURNS)
        cut_at = 3
        fake = _Recorder(cut_at=cut_at)
        out = _run_toolcall(fake)
        assert len(fake.requests) == cut_at
        assert _CUT_RAW not in json.dumps(fake.requests)
        assert out["turns_scored"] == cut_at
        assert out["turns_not_run"] == total - cut_at
        assert out["not_run"] == [{"repeat": 0, "turn": i} for i in range(cut_at, total)]
        # The cut turn is scored as before; the turns not run enter no percentage.
        assert out["per_turn"][-1]["json_valid"] is False
        assert out["per_turn"][-1]["non_truncated"] is False
        assert out["pct_json_valid"] == round(100.0 * (cut_at - 1) / cut_at, 1)
        assert out["pct_non_truncated"] == round(100.0 * (cut_at - 1) / cut_at, 1)
        assert out["pct_emitted"] == 100.0

    def test_next_repeat_starts_a_fresh_conversation(self):
        total = len(TOOLCALL_TURNS)
        fake = _Recorder(cut_at=2)
        out = _run_toolcall(fake, repeats=2)
        assert len(fake.requests) == 2 + total
        assert out["turns_scored"] == 2 + total
        assert out["turns_not_run"] == total - 2
        assert len(fake.requests[2]) == 2  # system + first user turn

    def test_cut_on_the_last_turn_leaves_nothing_not_run(self):
        total = len(TOOLCALL_TURNS)
        out = _run_toolcall(_Recorder(cut_at=total))
        assert out["turns_scored"] == total
        assert out["turns_not_run"] == 0

    def test_request_error_is_counted_and_does_not_stop(self):
        total = len(TOOLCALL_TURNS)
        fake = _Recorder(error_at=2)
        out = _run_toolcall(fake)
        assert len(fake.requests) == total
        assert out["count_request_errors"] == 1
        assert out["turns_not_run"] == 0
        assert out["per_turn"][1]["error"] == "HTTP 500"


class TestRecoveryStopsOnUnusableToolCall:
    def _run(self, fake, repeats=1):
        with patch("asiai.benchmark.code_eval.chat", side_effect=fake):
            return code_eval._run_recovery_suite(
                "u", "m", repeats=repeats, extra_body=None, timeout=1, on_progress=None
            )

    def test_normal_episode_is_scored(self):
        fake = _Recorder()
        out = self._run(fake)
        assert out["episodes"] == 1
        assert out["episodes_not_run"] == 0
        assert len(fake.requests) == len(code_eval.RECOVERY_CONTEXT_TURNS) + 2

    def test_cut_context_turn_leaves_the_episode_not_run(self):
        fake = _Recorder(cut_at=1)
        out = self._run(fake, repeats=2)
        assert _CUT_RAW not in json.dumps(fake.requests)
        assert out["episodes"] == 1
        assert out["episodes_not_run"] == 1
        assert out["pct_recovered"] in (0.0, 100.0)  # one scored episode only
        assert len(out["per_episode"]) == 1

    def test_cut_on_the_last_observed_turn_is_still_scored(self):
        last = len(code_eval.RECOVERY_CONTEXT_TURNS) + 1 + code_eval.RECOVERY_OBSERVE_TURNS

        def loops_then_cut(base_url, model, messages, **kw):
            fake.requests.append(json.loads(json.dumps(messages)))
            if len(fake.requests) == last:
                cut = _tc("edit_file", None, raw=_CUT_RAW, parse_error="JSONDecodeError: cut")
                return ChatResult(tool_calls=[cut], finish_reason="length")
            return ChatResult(tool_calls=[_tc("run_tests", {"filter": "x"})])

        fake = _Recorder()
        out = self._run(loops_then_cut)
        assert len(fake.requests) == last
        assert out["episodes"] == 1
        assert out["episodes_not_run"] == 0
        assert out["pct_recovered"] == 0.0


class TestRecoveryScorer:
    def test_recovered(self):
        loop = ChatResult(tool_calls=[_tc("run_tests", {"filter": "x"})])
        fix = ChatResult(tool_calls=[_tc("edit_file", _VALID_EDIT)])
        s = _score_recovery([loop, fix])
        assert s["recovered"] is True
        assert s["turns_to_recover"] == 2

    def test_looped(self):
        same = ChatResult(tool_calls=[_tc("run_tests", {"filter": "x"})])
        s = _score_recovery([same, same, same])
        assert s["recovered"] is False
        assert s["repeated_failing_call"] is True


class TestThinkingSuite:
    def test_all_pass(self):
        def good(base_url, model, messages, **kw):
            # no reasoning, clean content, not truncated
            return ChatResult(text="def f(): return 1", reasoning_text="", finish_reason="stop")

        with patch("asiai.benchmark.code_eval.chat", side_effect=good):
            out = code_eval._run_thinking_suite(
                "u", "m", repeats=1, extra_body=None, timeout=1, on_progress=None
            )
        assert out["pct_no_think_leak"] == 100.0
        assert out["pct_nonempty_short_budget"] == 100.0
        assert out["pct_thinking_off_honoured"] == 100.0

    def test_leak_and_empty_fail(self):
        def bad(base_url, model, messages, **kw):
            # leaks a think tag, empty at short budget, reasoning streamed when off
            return ChatResult(text="<think>hmm</think>", reasoning_text="r", finish_reason="length")

        with patch("asiai.benchmark.code_eval.chat", side_effect=bad):
            out = code_eval._run_thinking_suite(
                "u", "m", repeats=1, extra_body=None, timeout=1, on_progress=None
            )
        assert out["pct_no_think_leak"] == 0.0
        assert out["pct_thinking_off_honoured"] == 0.0


# --- judge --------------------------------------------------------------------


class TestJudgeParse:
    def test_parses_fenced_json(self):
        raw = '```json\n{"correctness": 4, "overall": 4, "reason": "ok"}\n```'
        parsed = _parse_judge_json(raw)
        assert parsed["correctness"] == 4
        assert parsed["overall"] == 4

    def test_returns_none_on_garbage(self):
        assert _parse_judge_json("no json here") is None


def test_coding_suite_judged():
    """coding suite generates a transcript per task then grades it via the judge."""
    from asiai.benchmark.code_eval_scenarios import CODING_TASKS

    judge_json = '{"correctness": 4, "coherence": 4, "quality": 5, "overall": 4}'

    def fake_chat(base_url, model, messages, **kw):
        if base_url == "http://judge":
            return ChatResult(text=judge_json, finish_reason="stop")
        return ChatResult(text="def code(): ...", finish_reason="stop")

    with patch("asiai.benchmark.code_eval.chat", side_effect=fake_chat):
        out = code_eval._run_coding_judged(
            "http://target",
            "m",
            tasks=CODING_TASKS,
            extra_body=None,
            timeout=1,
            judge_url="http://judge",
            judge_model="judge-m",
            judge_api_key=None,
            on_progress=None,
        )
    assert len(out["tasks"]) == len(CODING_TASKS)
    entry = out["tasks"][0]
    assert "transcript" in entry
    assert entry["judge"]["scores"]["overall"] == 4
    assert entry["judge"]["parse_ok"] is True


def test_toolcall_stress_suite_runs():
    """The stress tool-call suite runs its deeper turn-set with the same scorers."""
    from asiai.benchmark.code_eval_scenarios import STRESS_EDIT_TURNS, STRESS_TOOLCALL_TURNS

    def stress_chat(base_url, model, messages, **kw):
        user = messages[-1]["content"]
        # map the stress turn's user text to its expected tool
        tool = next(
            (t["expected_tool"] for t in STRESS_TOOLCALL_TURNS if t["user"] == user), "search_code"
        )
        return ChatResult(tool_calls=[_tc(tool, _VALID_ARGS[tool])], finish_reason="tool_calls")

    with patch("asiai.benchmark.code_eval.chat", side_effect=stress_chat):
        out = code_eval._run_toolcall_suite(
            "u",
            "m",
            repeats=1,
            extra_body=None,
            timeout=1,
            on_progress=None,
            turns=STRESS_TOOLCALL_TURNS,
            edit_indices=STRESS_EDIT_TURNS,
            label="tc-stress",
        )
    assert out["turns_scored"] == len(STRESS_TOOLCALL_TURNS)
    assert out["pct_clean"] == 100.0  # valid args for every expected tool


# --- orchestrator -------------------------------------------------------------


def test_run_code_eval_schema_and_metadata():
    fake_md = {"hw_chip": "Apple M5 Max", "powermode": 2, "bench_mode": "code"}
    with (
        patch("asiai.benchmark.code_eval.chat", side_effect=_clean_chat),
        patch("asiai.benchmark.code_eval.collect_run_metadata", return_value=fake_md) as md,
    ):
        out = run_code_eval(
            "http://localhost:8080",
            "llamacpp",
            "m.gguf",
            suites=["tool-call"],
            engine_version="b9430",
        )
    assert out["schema_version"] == "code-v1"
    assert out["dataset_version"] == "code-v3"
    assert out["suites"] == ["tool-call"]
    assert out["hw_chip"] == "Apple M5 Max"
    assert "tool_call" in out["code_results"]
    assert "recovery" not in out["code_results"]  # not requested
    md.assert_called_once()
    assert md.call_args.kwargs["bench_mode"] == "code"


def test_run_code_eval_writes_output(tmp_path):
    with (
        patch("asiai.benchmark.code_eval.chat", side_effect=_clean_chat),
        patch("asiai.benchmark.code_eval.collect_run_metadata", return_value={}),
    ):
        out = run_code_eval(
            "u", "e", "m", suites=["tool-call"], out_path=str(tmp_path / "code.json")
        )
    saved = json.loads((tmp_path / "code.json").read_text())
    assert saved["schema_version"] == "code-v1"
    saved_clean = saved["code_results"]["tool_call"]["pct_clean"]
    out_clean = out["code_results"]["tool_call"]["pct_clean"]
    assert saved_clean == out_clean


# --- per-turn output budget ---------------------------------------------------


def _run_all_deterministic(**kw) -> tuple[dict, dict[str, set[int]]]:
    """Run every deterministic suite → (result, budgets sent per user turn)."""
    seen: dict[str, set[int]] = {}

    # The history list is mutated after each call: read the turn at call time.
    def recording_chat(base_url, model, messages, **kwargs):
        seen.setdefault(messages[-1]["content"], set()).add(kwargs["max_tokens"])
        return _clean_chat(base_url, model, messages, **kwargs)

    with (
        patch("asiai.benchmark.code_eval.chat", side_effect=recording_chat),
        patch("asiai.benchmark.code_eval.collect_run_metadata", return_value={}),
    ):
        out = run_code_eval(
            "u", "e", "m", suites=["tool-call", "tool-call-stress", "recovery", "thinking"], **kw
        )
    return out, seen


def _declared_budgets() -> dict[str, int]:
    from asiai.benchmark.code_eval_scenarios import STRESS_TOOLCALL_TURNS, THINKING_PROBES

    declared = {t["user"]: t["max_tokens"] for t in STRESS_TOOLCALL_TURNS if "max_tokens" in t}
    declared.update({p["user"]: p["max_tokens"] for p in THINKING_PROBES})
    return declared


def test_default_budget_is_unchanged_and_recorded():
    out, seen = _run_all_deterministic()
    assert out["max_tokens_default"] == code_eval.DEFAULT_MAX_TOKENS == 1024
    declared = _declared_budgets()
    for user, budgets in seen.items():
        assert budgets == {declared.get(user, 1024)}, user


def test_exported_budget_is_the_one_extra_body_sends():
    """``extra_body`` wins in the payload, so it wins in the export too."""
    sent: list[dict] = []

    def capture(req, timeout, result):
        sent.append(json.loads(req.data))
        return result

    with patch("asiai.benchmark.code_eval._chat_stream", side_effect=capture):
        chat("http://x", "m", [], max_tokens=1024, extra_body={"max_tokens": 300})
    assert sent[0]["max_tokens"] == 300
    out, _ = _run_all_deterministic(max_tokens=8192, extra_body={"max_tokens": 300})
    assert out["max_tokens_default"] == 300


def test_extra_body_without_max_tokens_leaves_the_exported_budget_alone():
    out, _ = _run_all_deterministic(max_tokens=8192, extra_body={"seed": 1})
    assert out["max_tokens_default"] == 8192
    assert code_eval.sent_max_tokens(None, None) is None


def test_max_tokens_replaces_the_generic_budget_only():
    out, seen = _run_all_deterministic(max_tokens=8192)
    assert out["max_tokens_default"] == 8192
    declared = _declared_budgets()
    assert len(declared) >= 5  # the scenario-declared budgets this test protects
    for user, budget in declared.items():
        assert seen[user] == {budget}, user
    generic = {u: b for u, b in seen.items() if u not in declared}
    assert generic and all(b == {8192} for b in generic.values())


def test_max_tokens_leaves_the_coding_suite_and_judge_alone():
    def coding_chat(base_url, model, messages, **kw):
        return ChatResult(text="{}", finish_reason="stop")

    with (
        patch("asiai.benchmark.code_eval.chat", side_effect=coding_chat) as chat_mock,
        patch("asiai.benchmark.code_eval.collect_run_metadata", return_value={}),
    ):
        run_code_eval(
            "u", "e", "m", suites=["coding"], judge_url="j", judge_model="jm", max_tokens=8192
        )
    assert {c.kwargs["max_tokens"] for c in chat_mock.call_args_list} == {4096, 1024}


def test_extra_body_max_tokens_still_wins_over_the_budget():
    import io

    sent = {}

    def fake_urlopen(req, timeout=None):
        sent.update(json.loads(req.data))
        return io.BytesIO(b"data: [DONE]\n")

    with patch("asiai.benchmark.code_eval.urllib.request.urlopen", side_effect=fake_urlopen):
        code_eval.chat("http://u", "m", [], max_tokens=8192, extra_body={"max_tokens": 32})
    assert sent["max_tokens"] == 32


@pytest.mark.parametrize("bad", [0, -1, True, 1.5, "8"])
def test_invalid_max_tokens_is_refused_before_any_request(bad):
    with patch("asiai.benchmark.code_eval.chat") as chat_mock:
        with pytest.raises(ValueError, match="max_tokens"):
            run_code_eval("u", "e", "m", suites=["tool-call"], max_tokens=bad)
    chat_mock.assert_not_called()


# --- request errors: every suite counts them, the gate reads them all --------


def _failing_chat(base_url, model, messages, **kw):
    return ChatResult(error="HTTP 500", error_body="boom")


def _run_all_suites(fake):
    with (
        patch("asiai.benchmark.code_eval.chat", side_effect=fake),
        patch("asiai.benchmark.code_eval.collect_run_metadata", return_value={}),
    ):
        return run_code_eval("u", "e", "m", suites=list(code_eval.ALL_SUITES))


def _code_gate_rc(payload, selected="request_errors"):
    import argparse

    from asiai.cli import _gate_exit_code

    args = argparse.Namespace(export=None, fail_on_gate=selected)
    return _gate_exit_code(args, "code", payload)


def _request_errors_gate(payload):
    from asiai.benchmark.result_model import build_result

    return {g.name: g for g in build_result("code", payload).gates}["request_errors"]


@pytest.mark.parametrize("suite", ["recovery", "thinking", "coding", "coding-hard"])
def test_suite_where_every_request_fails_is_red_and_exits_2(suite):
    with (
        patch("asiai.benchmark.code_eval.chat", side_effect=_failing_chat),
        patch("asiai.benchmark.code_eval.collect_run_metadata", return_value={}),
    ):
        out = run_code_eval("u", "e", "m", suites=[suite])
    block = out["code_results"][suite.replace("-", "_")]
    assert block["count_request_errors"] == block["requests"] > 0
    gate = _request_errors_gate(out)
    assert gate.passed is False
    assert f"{block['requests']} of {block['requests']} requests" in gate.detail
    assert _code_gate_rc(out) == 2


def test_full_run_where_every_request_fails_exits_2():
    out = _run_all_suites(_failing_chat)
    assert all(b["count_request_errors"] > 0 for b in out["code_results"].values())
    assert _code_gate_rc(out) == 2
    assert _code_gate_rc(out, selected="all") == 2


def test_healthy_full_run_counts_no_request_error_and_exits_0():
    out = _run_all_suites(_clean_chat)
    assert all(b["count_request_errors"] == 0 for b in out["code_results"].values())
    assert _request_errors_gate(out).passed is True
    assert _code_gate_rc(out) == 0


def test_recovery_counts_the_requests_of_an_episode_that_was_not_scored():
    fake = _Recorder(cut_at=2, error_at=1)
    with patch("asiai.benchmark.code_eval.chat", side_effect=fake):
        out = code_eval._run_recovery_suite(
            "u", "m", repeats=1, extra_body=None, timeout=1, on_progress=None
        )
    assert out["episodes_not_run"] == 1
    assert out["requests"] == 2 and out["count_request_errors"] == 1
