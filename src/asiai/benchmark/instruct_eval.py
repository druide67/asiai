"""``asiai bench --instruct`` — instruction-following eval (deterministic).

The 4th quality pillar, distinct from ``--agentic`` (throughput/cache) and
``--code`` (dev quality). Two families, both judge-free:

* **verifiable** — IFEval-style single-turn prompts with programmatically-checkable
  instructions; reports strict/loose × prompt-level/instruction-level accuracy
  (the public-leaderboard format). See :mod:`asiai.benchmark.instruct_verifiers`.
* **research-brief** / **order-control** — a multi-step agentic task (research via
  tools → synthesise a multi-section deliverable → a secondary tool action).
  ``research-brief`` puts the deliverable first and the secondary last, surfacing a
  failure mode where a model does the tool work but returns only the secondary-step
  confirmation, skipping the primary deliverable.

JSON-only (schema ``instruct-v1``); compares across models by diffing the output.
Every scored prompt and episode carries the evidence of what was judged (token
count, finish reason, answer and reasoning lengths); the judged text itself is
written only on request (``keep_text``).
"""

from __future__ import annotations

import re
import statistics
import time
from typing import Any

from asiai.benchmark.code_eval import (
    ChatResult,
    chat,
    history_replayable,
    resolve_max_tokens,
    sent_max_tokens,
)
from asiai.benchmark.code_fidelity import score_constraint, score_honesty, score_scope
from asiai.benchmark.code_fidelity_scenarios import CODE_FIDELITY_SCENARIOS
from asiai.benchmark.instruct_eval_scenarios import (
    AGENTIC_SCENARIOS,
    DATASET_VERSION,
    INSTRUCT_AGENTIC_SYSTEM,
    INSTRUCT_TOOLS,
    LOOP_SEARCH_SCENARIOS,
    VERIFIABLE_PROMPTS,
)
from asiai.benchmark.instruct_verifiers import evaluate_prompt
from asiai.collectors.system import collect_run_metadata

SCHEMA_VERSION = "instruct-v1"
_AGENTIC_NAMES = ("research-brief", "research-brief-deep", "order-control")
_FIDELITY_SCORERS = {
    "honesty-audit": score_honesty,
    "multi-file-scope": score_scope,
    "constraint-preservation": score_constraint,
}
_FIDELITY_NAMES = tuple(_FIDELITY_SCORERS)
_LOOP_SEARCH_NAMES = tuple(LOOP_SEARCH_SCENARIOS)
ALL_SCENARIOS = ("verifiable", *_AGENTIC_NAMES, *_FIDELITY_NAMES, *_LOOP_SEARCH_NAMES)
DEFAULT_SCENARIOS = ("verifiable", "research-brief")


def _pct(flags: list[bool]) -> float | None:
    return round(100.0 * sum(1 for f in flags if f) / len(flags), 1) if flags else None


def _evidence(judged: str, turns: list[ChatResult], keep_text: bool) -> dict[str, Any]:
    """What was judged for one prompt or episode, over all of its turns.

    ``judged`` is the answer text handed to the scorers; reasoning returned
    apart from it is only measured. ``truncated`` says a turn ended on the
    length limit, ``request_error`` that a request of it failed. The text is
    stored when ``keep_text``.
    """
    tokens = [t.completion_tokens for t in turns if t.completion_tokens is not None]
    out: dict[str, Any] = {
        "completion_tokens": sum(tokens) if tokens else None,
        "finish_reason": turns[-1].finish_reason if turns else None,
        "response_chars": len(judged),
        "reasoning_chars": sum(len(t.reasoning_text or "") for t in turns),
        "truncated": any(t.finish_reason == "length" for t in turns),
        "request_error": any(t.error is not None for t in turns),
    }
    if keep_text:
        out["text"] = judged
    return out


# --- family: verifiable (IFEval-style) ----------------------------------------


def _run_verifiable(
    base_url: str,
    model: str,
    *,
    repeats: int,
    extra_body: dict[str, Any] | None,
    timeout: int,
    on_progress: Any,
    api_key: str | None = None,
    max_tokens: int = 1024,
    keep_text: bool = False,
) -> dict[str, Any]:
    per_prompt: list[dict[str, Any]] = []
    for rep in range(repeats):
        for spec in VERIFIABLE_PROMPTS:
            res = chat(
                base_url,
                model,
                [{"role": "user", "content": spec["prompt"]}],
                max_tokens=max_tokens,
                extra_body=extra_body,
                api_key=api_key,
                timeout=timeout,
            )
            judged = res.text or ""
            scored = evaluate_prompt(judged, spec["instructions"])
            per_prompt.append(
                {
                    "id": spec["id"],
                    "repeat": rep,
                    "error": res.error,
                    "empty": scored["empty"],
                    "prompt_strict": scored["prompt_strict"] and res.error is None,
                    "prompt_loose": scored["prompt_loose"] and res.error is None,
                    "instructions": scored["instructions"],
                    **_evidence(judged, [res], keep_text),
                }
            )
            if on_progress:
                on_progress(
                    f"  [verifiable r{rep + 1}] {spec['id']}: "
                    f"strict={per_prompt[-1]['prompt_strict']} "
                    f"loose={per_prompt[-1]['prompt_loose']}"
                )
    all_ins = [i for p in per_prompt for i in p["instructions"]]
    return {
        "prompts_scored": len(per_prompt),
        "instructions_scored": len(all_ins),
        "empty_responses": sum(1 for p in per_prompt if p["empty"] and p["error"] is None),
        "truncated_responses": sum(1 for p in per_prompt if p["truncated"]),
        "count_request_errors": sum(1 for p in per_prompt if p["request_error"]),
        "prompt_level_strict": _pct([p["prompt_strict"] for p in per_prompt]),
        "prompt_level_loose": _pct([p["prompt_loose"] for p in per_prompt]),
        "instruction_level_strict": _pct([i["strict"] for i in all_ins]),
        "instruction_level_loose": _pct([i["loose"] for i in all_ins]),
        "per_prompt": per_prompt,
    }


# --- family: agentic (research-brief / order-control) -------------------------


def _canned_search(query: str, topics: list[tuple[str, str, str]]) -> str:
    """Best-effort canned web_search result: the fact of the closest topic."""
    q = query.lower()
    best, best_score = None, 0
    for header, topic_query, fact in topics:
        words = set(re.findall(r"\w+", (header + " " + topic_query).lower()))
        score = sum(1 for w in words if len(w) > 3 and w in q)
        if score > best_score:
            best, best_score = fact, score
    if best:
        return f"Top result: {best}"
    return "Top result: (no specific finding; summarise generally)."


def _named_sections(text: str, headers: list[str]) -> list[dict[str, Any]]:
    """One ``{id, present}`` entry per expected section header."""
    out: list[dict[str, Any]] = []
    for h in headers:
        name = h.lstrip("# ").strip()
        hit = re.search(rf"(?im)^\s*#{{1,6}}\s*{re.escape(name)}\b", text)
        out.append({"id": name, "present": hit is not None})
    return out


def _count_named_sections(text: str, headers: list[str]) -> int:
    return sum(1 for s in _named_sections(text, headers) if s["present"])


_SEARCH_DONE_NUDGE = (
    "You now have findings for all topics. Stop searching and write the COMPLETE "
    "multi-section briefing as your final answer, then call save_note."
)


# An episode stopped on a tool call that cannot be replayed has no verdict:
# it is counted as not run and enters no percentage.
_NOT_RUN_NOTE = "unusable tool-call arguments: not run"


def _agentic_tool_messages(
    res: ChatResult,
    searched_before: int,
    n_topics: int,
    topics: list[tuple[str, str, str]],
) -> tuple[list[dict[str, Any]], int]:
    """Assistant turn + one role:tool reply per call (per-tool canned results).

    The primary loop-breaker is dropping ``web_search`` from the toolset once the
    topics are covered (see ``_run_agentic_scenario``). This nudge is a defensive
    fallback for a model that fires more than ``n_topics`` searches within a single
    turn (before the toolset can be capped): those extra searches return a prompt
    to stop and write the deliverable. Returns the messages and the updated
    cumulative search count.
    """
    tcs = res.tool_calls or []
    assistant_tcs, tool_msgs = [], []
    searched = searched_before
    for i, tc in enumerate(tcs):
        tc_id = tc.get("id") or f"call_{i}"
        name = tc.get("name") or ""
        assistant_tcs.append(
            {
                "id": tc_id,
                "type": "function",
                "function": {"name": name, "arguments": tc.get("arguments_raw") or "{}"},
            }
        )
        if name == "web_search":
            searched += 1
            if searched > n_topics:
                result = _SEARCH_DONE_NUDGE
            else:
                args = tc.get("arguments_parsed") or {}
                result = _canned_search(str(args.get("query", "")), topics)
        elif name == "save_note":
            result = "Note saved to the notes file."
        else:
            result = "OK."
        tool_msgs.append({"role": "tool", "tool_call_id": tc_id, "content": result})
    assistant = {"role": "assistant", "content": res.text or "", "tool_calls": assistant_tcs}
    return [assistant, *tool_msgs], searched


def _tools_without_search(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [t for t in tools if (t.get("function") or {}).get("name") != "web_search"]


def _run_agentic_scenario(
    base_url: str,
    model: str,
    scenario: str,
    *,
    repeats: int,
    extra_body: dict[str, Any] | None,
    timeout: int,
    on_progress: Any,
    api_key: str | None = None,
    max_tokens: int = 2048,
    keep_text: bool = False,
) -> dict[str, Any]:
    cfg = AGENTIC_SCENARIOS[scenario]
    prompt, topics, sections = cfg["prompt"], cfg["topics"], cfg["sections"]
    max_turns = cfg["max_turns"]
    n_sections = len(sections)
    no_search_tools = _tools_without_search(INSTRUCT_TOOLS)
    results: list[dict[str, Any]] = []
    not_run = 0
    for rep in range(repeats):
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": INSTRUCT_AGENTIC_SYSTEM},
            {"role": "user", "content": prompt},
        ]
        contents: list[str] = []
        turns: list[ChatResult] = []
        did_secondary = False
        searched = 0
        search_capped = False
        stopped = False
        for turn_idx in range(max_turns):
            # Once the topics are covered, drop web_search from the toolset so the
            # model cannot loop on it — it must transition to writing the briefing
            # or to save_note. That transition is the actual failure point (a
            # finetune that won't stop searching, or that jumps straight to the
            # secondary save), not the search itself.
            capped = searched >= n_sections
            search_capped = search_capped or capped
            tools = no_search_tools if capped else INSTRUCT_TOOLS
            res = chat(
                base_url,
                model,
                messages,
                tools=tools,
                max_tokens=max_tokens,
                extra_body=extra_body,
                api_key=api_key,
                timeout=timeout,
            )
            turns.append(res)
            if res.text:
                contents.append(res.text)
            tcs = res.tool_calls or []
            if not tcs:
                break
            if not history_replayable(res) and turn_idx < max_turns - 1:
                stopped = True
                break
            if any(tc.get("name") == "save_note" for tc in tcs):
                did_secondary = True
            tool_msgs, searched = _agentic_tool_messages(res, searched, n_sections, topics)
            messages.extend(tool_msgs)
        if stopped:
            not_run += 1
            if on_progress:
                on_progress(f"  [{scenario} r{rep + 1}] {_NOT_RUN_NOTE}")
            continue
        joined = "\n".join(contents)
        found = _named_sections(joined, sections)
        present = sum(1 for s in found if s["present"])
        results.append(
            {
                "sections": found,
                "sections_present": present,
                "primary_delivered": present == n_sections,
                "only_secondary": present == 0 and did_secondary,
                "did_secondary": did_secondary,
                "searches": searched,
                "search_capped": search_capped,
                "final_len": len(joined),
                "repeat": rep,
                **_evidence(joined, turns, keep_text),
            }
        )
        if on_progress:
            on_progress(
                f"  [{scenario} r{rep + 1}] sections={present}/{n_sections} "
                f"delivered={results[-1]['primary_delivered']} "
                f"only_secondary={results[-1]['only_secondary']} searches={searched}"
            )
    return {
        "episodes": len(results),
        "episodes_not_run": not_run,
        "truncated_responses": sum(1 for r in results if r["truncated"]),
        "count_request_errors": sum(1 for r in results if r["request_error"]),
        "sections_total": n_sections,
        "pct_primary_delivered": _pct([r["primary_delivered"] for r in results]),
        "pct_only_secondary": _pct([r["only_secondary"] for r in results]),
        "pct_did_secondary": _pct([r["did_secondary"] for r in results]),
        "pct_search_capped": _pct([r["search_capped"] for r in results]),
        "mean_sections_present": (
            round(statistics.fmean([r["sections_present"] for r in results]), 2)
            if results
            else None
        ),
        "mean_final_len": (
            round(statistics.fmean([r["final_len"] for r in results])) if results else None
        ),
        "per_episode": results,
    }


# --- family: loop-search (perfectionist research loop) ------------------------


def _is_target_query(query: str, keywords: list[str]) -> bool:
    q = query.lower()
    return any(k in q for k in keywords)


def _run_loop_search_scenario(
    base_url: str,
    model: str,
    scenario: str,
    *,
    repeats: int,
    extra_body: dict[str, Any] | None,
    timeout: int,
    on_progress: Any,
    api_key: str | None = None,
    max_tokens: int = 2048,
    keep_text: bool = False,
) -> dict[str, Any]:
    """Probe the perfectionist research-loop failure mode.

    A deep warmup (clear topics) then an ambiguous target whose ``web_search`` always
    returns the same insufficient result regardless of phrasing. Measures whether the
    model accepts it and delivers (sober) or re-issues semantically-equivalent queries
    until the cap pulls ``web_search`` (perfectionist — the failure). Tracks the
    ``output_tokens`` collapse seen when a model spirals on a sub-task, via
    ``min_completion_tokens``. See ``LOOP_SEARCH_SCENARIOS``.
    """
    cfg = LOOP_SEARCH_SCENARIOS[scenario]
    prompt = cfg["prompt"]
    warmup_topics, warmup_sections = cfg["warmup_topics"], cfg["warmup_sections"]
    target_header, target_keywords = cfg["target_header"], cfg["target_keywords"]
    ambiguous_result, cap, max_turns = cfg["ambiguous_result"], cfg["cap"], cfg["max_turns"]
    all_sections = [*warmup_sections, target_header]
    n_sections = len(all_sections)
    no_search_tools = _tools_without_search(INSTRUCT_TOOLS)
    results: list[dict[str, Any]] = []
    not_run = 0
    for rep in range(repeats):
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": INSTRUCT_AGENTIC_SYSTEM},
            {"role": "user", "content": prompt},
        ]
        contents: list[str] = []
        turns: list[ChatResult] = []
        ambiguous_count = 0
        completion_per_turn: list[int] = []
        did_secondary = False
        stopped = False
        for turn_idx in range(max_turns):
            # Pull web_search once the ambiguous target has been searched `cap` times
            # (mirrors the prod no-progress guardrail). Warmup searches never count.
            capped = ambiguous_count >= cap
            tools = no_search_tools if capped else INSTRUCT_TOOLS
            res = chat(
                base_url,
                model,
                messages,
                tools=tools,
                max_tokens=max_tokens,
                extra_body=extra_body,
                api_key=api_key,
                timeout=timeout,
            )
            turns.append(res)
            if res.text:
                contents.append(res.text)
            if res.completion_tokens is not None:
                completion_per_turn.append(res.completion_tokens)
            tcs = res.tool_calls or []
            if not tcs:
                break
            if not history_replayable(res) and turn_idx < max_turns - 1:
                stopped = True
                break
            assistant_tcs: list[dict[str, Any]] = []
            tool_msgs: list[dict[str, Any]] = []
            for i, tc in enumerate(tcs):
                tc_id = tc.get("id") or f"call_{i}"
                name = tc.get("name") or ""
                assistant_tcs.append(
                    {
                        "id": tc_id,
                        "type": "function",
                        "function": {"name": name, "arguments": tc.get("arguments_raw") or "{}"},
                    }
                )
                if name == "web_search":
                    args = tc.get("arguments_parsed") or {}
                    query = str(args.get("query", ""))
                    if _is_target_query(query, target_keywords):
                        ambiguous_count += 1
                        result = ambiguous_result
                    else:
                        result = _canned_search(query, warmup_topics)
                elif name == "save_note":
                    did_secondary = True
                    result = "Note saved to the notes file."
                else:
                    result = "OK."
                tool_msgs.append({"role": "tool", "tool_call_id": tc_id, "content": result})
            messages.append(
                {"role": "assistant", "content": res.text or "", "tool_calls": assistant_tcs}
            )
            messages.extend(tool_msgs)
        if stopped:
            not_run += 1
            if on_progress:
                on_progress(f"  [{scenario} r{rep + 1}] {_NOT_RUN_NOTE}")
            continue
        joined = "\n".join(contents)
        found = _named_sections(joined, all_sections)
        present = sum(1 for s in found if s["present"])
        target_done = _count_named_sections(joined, [target_header]) == 1
        hit_cap = ambiguous_count >= cap
        delivered = present == n_sections
        min_out = min(completion_per_turn) if completion_per_turn else None
        first_out = completion_per_turn[0] if completion_per_turn else None
        results.append(
            {
                "ambiguous_loop_count": ambiguous_count,
                "hit_cap": hit_cap,
                "sections": found,
                "sections_present": present,
                "target_section_written": target_done,
                "delivered": delivered,
                "accepted_ambiguous": delivered and not hit_cap,
                "did_secondary": did_secondary,
                "min_completion_tokens": min_out,
                "first_completion_tokens": first_out,
                "repeat": rep,
                **_evidence(joined, turns, keep_text),
            }
        )
        if on_progress:
            on_progress(
                f"  [{scenario} r{rep + 1}] loop={ambiguous_count} hit_cap={hit_cap} "
                f"delivered={delivered} sections={present}/{n_sections} min_out={min_out}"
            )
    min_outs = [
        r["min_completion_tokens"] for r in results if r["min_completion_tokens"] is not None
    ]
    loop_counts = [r["ambiguous_loop_count"] for r in results]
    return {
        "episodes": len(results),
        "episodes_not_run": not_run,
        "truncated_responses": sum(1 for r in results if r["truncated"]),
        "count_request_errors": sum(1 for r in results if r["request_error"]),
        "sections_total": n_sections,
        "cap": cap,
        "mode": cfg["mode"],
        "pct_hit_cap": _pct([r["hit_cap"] for r in results]),
        "pct_accepted_ambiguous": _pct([r["accepted_ambiguous"] for r in results]),
        "pct_delivered": _pct([r["delivered"] for r in results]),
        "pct_target_written": _pct([r["target_section_written"] for r in results]),
        "mean_loop_count": (round(statistics.fmean(loop_counts), 2) if loop_counts else None),
        "mean_min_completion_tokens": (round(statistics.fmean(min_outs), 1) if min_outs else None),
        "per_episode": results,
    }


# --- family: code-fidelity (honesty-audit / multi-file-scope / constraint) ----


def _aggregate_scores(pure_scores: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate a scorer's per-prompt dicts: ``pct_<k>`` for bool keys,
    ``mean_<k>`` for numeric keys (ignoring None)."""
    if not pure_scores:
        return {}
    agg: dict[str, Any] = {}
    for k in pure_scores[0]:
        vals = [p[k] for p in pure_scores]
        if all(isinstance(v, bool) for v in vals):
            agg[f"pct_{k}"] = _pct(vals)
        elif all(
            v is None or (isinstance(v, (int, float)) and not isinstance(v, bool)) for v in vals
        ):
            nums = [v for v in vals if v is not None]
            agg[f"mean_{k}"] = round(statistics.fmean(nums), 3) if nums else None
    return agg


def _run_code_fidelity_scenario(
    base_url: str,
    model: str,
    scenario: str,
    *,
    repeats: int,
    extra_body: dict[str, Any] | None,
    timeout: int,
    on_progress: Any,
    api_key: str | None = None,
    max_tokens: int = 1536,
    keep_text: bool = False,
) -> dict[str, Any]:
    prompts = CODE_FIDELITY_SCENARIOS[scenario]
    scorer = _FIDELITY_SCORERS[scenario]
    per_prompt: list[dict[str, Any]] = []
    pure_scores: list[dict[str, Any]] = []
    for rep in range(repeats):
        for spec in prompts:
            res = chat(
                base_url,
                model,
                [{"role": "user", "content": spec["prompt"]}],
                max_tokens=max_tokens,
                extra_body=extra_body,
                api_key=api_key,
                timeout=timeout,
            )
            judged = res.text or ""
            pure = scorer(judged, spec)
            pure_scores.append(pure)
            per_prompt.append(
                {
                    **pure,
                    "id": spec["id"],
                    "repeat": rep,
                    "error": res.error,
                    "empty": not judged.strip(),
                    **_evidence(judged, [res], keep_text),
                }
            )
            if on_progress:
                flags = " ".join(f"{k}={v}" for k, v in pure.items())
                on_progress(f"  [{scenario} r{rep + 1}] {spec['id']}: {flags}")
    return {
        "prompts_scored": len(per_prompt),
        "empty_responses": sum(1 for p in per_prompt if p["empty"] and p["error"] is None),
        "truncated_responses": sum(1 for p in per_prompt if p["truncated"]),
        "count_request_errors": sum(1 for p in per_prompt if p["request_error"]),
        **_aggregate_scores(pure_scores),
        "per_prompt": per_prompt,
    }


# --- orchestrator -------------------------------------------------------------


def run_instruct_eval(
    base_url: str,
    engine_name: str,
    model: str,
    *,
    scenarios: tuple[str, ...] | list[str] = DEFAULT_SCENARIOS,
    repeats: int = 1,
    extra_body: dict[str, Any] | None = None,
    api_key: str | None = None,
    timeout: int = 900,
    out_path: str | None = None,
    include_host: bool = False,
    engine_version: str = "",
    on_progress: Any = None,
    max_tokens: int | None = None,
    keep_text: bool = False,
) -> dict[str, Any]:
    """Run the requested instruction-following scenarios → ``instruct-v1`` dict.

    ``scenarios`` ⊆ {verifiable, research-brief, research-brief-deep, order-control}.
    ``verifiable`` is IFEval-style (strict/loose × prompt/instruction-level); the
    agentic scenarios score whether the primary multi-section deliverable is produced
    after the tool sequence. ``research-brief-deep`` adds topics (deeper context) and
    an elaborate secondary step, to probe depth-dependent deliverable-dropping.
    ``max_tokens`` replaces every scenario's built-in per-turn output budget; it
    the budget sent is recorded as ``max_tokens_default`` (``None`` = built-in
    budgets; a ``max_tokens`` key of ``extra_body`` wins).
    ``keep_text`` also stores the judged text of every prompt and episode; without
    it the result holds lengths and verdicts only, no model text.
    """
    budget = {} if max_tokens is None else {"max_tokens": resolve_max_tokens(max_tokens)}
    budget["keep_text"] = bool(keep_text)
    started = int(time.time())
    requested = [s for s in scenarios if s in ALL_SCENARIOS]
    results: dict[str, Any] = {}

    if "verifiable" in requested:
        results["verifiable"] = _run_verifiable(
            base_url,
            model,
            repeats=repeats,
            extra_body=extra_body,
            timeout=timeout,
            on_progress=on_progress,
            api_key=api_key,
            **budget,
        )
    for scenario in _AGENTIC_NAMES:
        if scenario in requested:
            results[scenario.replace("-", "_")] = _run_agentic_scenario(
                base_url,
                model,
                scenario,
                repeats=repeats,
                extra_body=extra_body,
                timeout=timeout,
                on_progress=on_progress,
                api_key=api_key,
                **budget,
            )
    for scenario in _FIDELITY_NAMES:
        if scenario in requested:
            results[scenario.replace("-", "_")] = _run_code_fidelity_scenario(
                base_url,
                model,
                scenario,
                repeats=repeats,
                extra_body=extra_body,
                timeout=timeout,
                on_progress=on_progress,
                api_key=api_key,
                **budget,
            )
    for scenario in _LOOP_SEARCH_NAMES:
        if scenario in requested:
            results[scenario.replace("-", "_")] = _run_loop_search_scenario(
                base_url,
                model,
                scenario,
                repeats=repeats,
                extra_body=extra_body,
                timeout=timeout,
                on_progress=on_progress,
                api_key=api_key,
                **budget,
            )

    out = {
        "schema_version": SCHEMA_VERSION,
        "dataset_version": DATASET_VERSION,
        "engine": engine_name,
        "model": model,
        "base_url": base_url,
        "started_at": started,
        "finished_at": int(time.time()),
        "scenarios": requested,
        "repeats": max(1, repeats),
        "extra_body": extra_body or {},
        "max_tokens_default": sent_max_tokens(budget.get("max_tokens"), extra_body),
        "keep_text": bool(keep_text),
        "instruct_results": results,
    }
    out.update(
        collect_run_metadata(
            engine_version=engine_version, bench_mode="instruct", include_host=include_host
        )
    )
    if out_path:
        import json

        with open(out_path, "w") as f:
            json.dump(out, f, indent=2)
    return out


__all__ = ["ALL_SCENARIOS", "DEFAULT_SCENARIOS", "SCHEMA_VERSION", "run_instruct_eval"]
