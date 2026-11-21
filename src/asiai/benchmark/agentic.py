"""Agentic-mode benchmark — 8-run protocol with explicit prefix cache reuse test.

Validates how well an engine reuses cached prefix tokens across consecutive
requests with shared system prompts but different user messages — the
characteristic load pattern of multi-turn agent workflows (60-80 tool calls
per task, each with the same long system prompt and a different user message).

Protocol:

    Run 1 (cold)          sys=SYS_A   user=USER_X   max=400
    Run 2 (warm)          sys=SYS_A   user=USER_X   max=400   (re-uses cache)
    Run 3 (prefix-test-1) sys=SYS_A   user=USER_Y   max=400   (sys hit, user new)
    Run 4 (prefix-test-2) sys=SYS_A   user=USER_X   max=400   (full re-use)
    Run 5 (prefix-test-3) sys=SYS_A   user=USER_Y   max=400   (sys hit, user new again)
    Run 6 (cold-prefix)   sys=SYS_B   user=USER_X   max=400   (sys differs => cold)
    Run 7 (long-context)  sys=SYS_A   user=USER_L   max=200
    Run 8 (long-prefix)   sys=SYS_A   user=USER_L   max=200   (cache hit on USER_L)

Every system message starts with a session line unique to the repetition, so
repetitions never share a cache entry; within one repetition the prompts above
are sent as written.

The protocol relies on cached_tokens reported by the engine's streaming
``usage.prompt_tokens_details.cached_tokens`` field when available (llama.cpp
and mlx-lm expose it; vllm-mlx, omlx, LM Studio do not — for those a TTFT
ratio proxy is used).

Verdict for prefix_cache_reuse:
    yes     — average cached / prompt on prefix-test runs >= 0.5
    partial — average cached / prompt on prefix-test runs >= 0.1
    no      — neither (or no cached_tokens reported AND TTFT_prefix > TTFT_cold/2)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from typing import Any

from asiai.benchmark.output_gates import (
    DEFAULT_MIN_VALID_PCT,
    check_degenerate,
    output_valid_pct,
    truncate_text,
)
from asiai.benchmark.prompts import (
    SYS_A,
    SYS_B,
    USER_L,
    USER_X,
    USER_Y,
    USER_Z,
)
from asiai.benchmark.quality_gates import (
    EngineMemorySampler,
    KVCacheSampler,
    MemoryWatcher,
    PowerThermalProbe,
    check_duplicate_processes,
    check_other_engines_resident,
    detect_bank_preload,
    detect_early_stop,
    detect_session_replay,
    summarize_thermal,
)
from asiai.collectors.system import collect_run_metadata
from asiai.engines.base import reasoning_delta

logger = logging.getLogger("asiai.benchmark.agentic")

# v4 (2026-06): self-describing runs — top-level machine_model, hw_chip,
# os_version, ram_gb, cpu_cores, powermode, engine_version, bench_mode (via
# collect_run_metadata) + a `footprint` summary (peak/warm engine RSS). v3
# readers ignore the extra keys; no field was removed or renamed.
SCHEMA_VERSION = "agentic-v5"

# Caveat on token counts: other tokenizers compress differently. Llama-3
# averages ~4.0 chars/token on the same prose; the long-context phase
# (USER_L) would expand to ~66K tokens and may overflow a 32K context
# window. When benchmarking non-Qwen architectures, either pass
# ``--agentic-skip-long`` or verify the engine's max context against the
# actual token counts reported on the cold run.


@dataclass(frozen=True)
class AgenticPhase:
    name: str
    sys_msg: str
    user_msg: str
    max_tokens: int


PHASES: tuple[AgenticPhase, ...] = (
    AgenticPhase("cold", SYS_A, USER_X, 400),
    AgenticPhase("warm", SYS_A, USER_X, 400),
    AgenticPhase("prefix-test-1", SYS_A, USER_Y, 400),
    AgenticPhase("prefix-test-2", SYS_A, USER_X, 400),
    # A never-seen user message (agentic-v5): SYS_A prefix hit, no full-prompt
    # replay. With USER_Y a session-bank engine served this turn from its bank
    # and the phase measured session restore instead of prefix reuse.
    AgenticPhase("prefix-test-3", SYS_A, USER_Z, 400),
    AgenticPhase("cold-prefix", SYS_B, USER_X, 400),
    AgenticPhase("long-context", SYS_A, USER_L, 200),
    AgenticPhase("long-prefix", SYS_A, USER_L, 200),
)


@dataclass
class AgenticRun:
    phase: str
    ttft_ms: int | None = None
    wall_total_ms: int = 0
    completion_tokens: int = 0
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    decode_tok_s: float | None = None
    gpu_watts: float | None = None
    tok_s_per_watt: float | None = None
    soc_watts: float | None = None  # decode-window package power (gpu+cpu+ane+dram+dcs)
    prefill_watts: float | None = None  # package power over the prefill window
    tok_s_per_soc_watt: float | None = None  # headline efficiency (≈ tokens/Joule)
    energy_per_token_j: float | None = None  # decode SoC energy per token
    thermal_speed_limit: int | None = None
    engine_rss_mb: float | None = None  # true RSS peak (headline, cross-family RAM)
    engine_phys_footprint_mb: float | None = None  # phys_footprint peak (KV+runtime for GGUF)
    kv_cache_tokens: int | None = None  # KV occupancy via /slots (≠ cached_tokens prefix-hit)
    finish_reason: str | None = None  # SSE finish_reason ('stop' | 'length' | None)
    repeat: int = 0  # 0-based protocol repetition index (for >=5-run variance)
    text: str = ""  # truncated user-facing content (for output-validity gates)
    text_chars: int = 0  # content length before truncation
    text_sha256_16: str = ""  # digest of the untruncated content (sampling gate)
    reasoning_chars: int = 0  # reasoning_content streamed (for the enable_thinking guard)
    sys_chars: int = 0
    user_chars: int = 0
    max_tokens_requested: int = 0
    error: str | None = None
    error_body: str | None = None


def _do_single_run(
    base_url: str,
    model: str,
    phase_name: str,
    sys_msg: str,
    user_msg: str,
    max_tokens: int,
    timeout: int = 900,
    extra_body: dict[str, Any] | None = None,
    probe: PowerThermalProbe | None = None,
    api_key: str | None = None,
) -> AgenticRun:
    """Send a single chat completion and parse SSE stream for usage.

    ``phase_name`` is recorded on the returned ``AgenticRun`` so error
    branches stay traceable without relying on the caller to backfill
    the field after the function returns.

    ``extra_body`` is merged into the request payload (caller keys override
    the defaults below). Use it for engine-specific kwargs like
    ``chat_template_kwargs={"enable_thinking": False}`` on Qwen3 family,
    which is mandatory to avoid the thinking-mode loop on Qwopus finetunes.
    """
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": user_msg},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if extra_body:
        payload.update(extra_body)
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/v1/chat/completions",
        data=body,
        headers=headers,
    )

    t0 = time.perf_counter()
    first_token_time: float | None = None
    completion_chunks = 0
    last_usage: dict[str, Any] | None = None
    prefill_power: dict[str, Any] | None = None
    finish_reason: str | None = None
    content_parts: list[str] = []
    reasoning_chars = 0

    run = AgenticRun(
        phase=phase_name,
        sys_chars=len(sys_msg),
        user_chars=len(user_msg),
        max_tokens_requested=max_tokens,
    )

    # Reset the power/energy baseline right before the request so the window
    # measured by ``probe.read()`` covers this run's prefill + decode only.
    # KVCacheSampler polls /slots during the stream to capture the KV peak.
    kv_auth = {"Authorization": f"Bearer {api_key}"} if api_key else None
    kv_sampler = KVCacheSampler(base_url, headers=kv_auth) if probe is not None else None
    # base_url enables the port-based RAM fallback even when the engine_name
    # doesn't match the process by name (versioned/custom labels).
    mem_sampler = (
        EngineMemorySampler(probe.engine_name, base_url=base_url) if probe is not None else None
    )

    # An ExitStack guarantees both samplers are stopped (and their daemon
    # threads joined) on every exit path — success, HTTPError, or any other
    # exception — so a failed run can't leak a sampler thread into the next
    # engine's measurement window. The probe's lifecycle is owned by the caller
    # (read() below, close() upstream), so it is started here but not registered
    # with the stack.
    with contextlib.ExitStack() as stack:
        if probe is not None:
            probe.start()
        if kv_sampler is not None:
            stack.enter_context(kv_sampler)
        if mem_sampler is not None:
            stack.enter_context(mem_sampler)

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                for raw in resp:
                    line = raw.decode("utf-8", errors="replace").strip()
                    if not line.startswith("data:"):
                        continue
                    payload_str = line[len("data:") :].strip()
                    if payload_str == "[DONE]":
                        break
                    try:
                        chunk = json.loads(payload_str)
                    except json.JSONDecodeError:
                        continue
                    if chunk.get("usage"):
                        last_usage = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    if choices[0].get("finish_reason"):
                        finish_reason = choices[0]["finish_reason"]
                    delta = choices[0].get("delta", {}) or {}
                    # Qwen3.x thinking mode emits reasoning BEFORE content.
                    # llama.cpp uses `reasoning_content`, mlx-lm uses `reasoning`.
                    # Both contribute to TTFT (first token emitted server-side);
                    # only the user-facing content is kept for the output gate.
                    text_content = delta.get("content") or ""
                    reasoning_chunk = reasoning_delta(delta)
                    content = text_content + reasoning_chunk
                    if text_content:
                        content_parts.append(text_content)
                    if reasoning_chunk:
                        reasoning_chars += len(reasoning_chunk)
                    if content:
                        if first_token_time is None:
                            first_token_time = time.perf_counter() - t0
                            # Split the power window at first-token: this call
                            # captures the prefill slice and rebaselines IOReport
                            # so the final read() measures decode power only.
                            if probe is not None:
                                prefill_power = probe.read_power()
                        completion_chunks += 1
        except urllib.error.HTTPError as e:
            body_text = e.read().decode("utf-8", errors="replace")[:500]
            run.error = f"HTTP {e.code}"
            run.error_body = body_text
            return run
        except Exception as e:  # noqa: BLE001 — network/json/timeout grab bag
            run.error = type(e).__name__
            run.error_body = str(e)[:300]
            return run

        # Capture the end time while the samplers are still running: the
        # ExitStack join (up to join_timeout each) fires when this block closes
        # and must not be folded into the decode window computed below.
        t_end = time.perf_counter() - t0

    run.wall_total_ms = int(t_end * 1000)
    run.ttft_ms = int(first_token_time * 1000) if first_token_time else None
    run.finish_reason = finish_reason
    full_text = "".join(content_parts)
    run.text = truncate_text(full_text)
    run.text_chars = len(full_text)
    run.text_sha256_16 = hashlib.sha256(full_text.encode()).hexdigest()[:16] if full_text else ""
    run.reasoning_chars = reasoning_chars

    completion_tokens = (last_usage or {}).get("completion_tokens", completion_chunks)
    run.completion_tokens = completion_tokens
    run.prompt_tokens = (last_usage or {}).get("prompt_tokens")

    cached: int | None = None
    if last_usage:
        details = last_usage.get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens")
        if cached is None:
            cached = last_usage.get("cached_tokens")
    run.cached_tokens = cached

    if (
        first_token_time
        and completion_tokens
        and t_end > first_token_time
        and completion_tokens > 1
    ):
        run.decode_tok_s = round((completion_tokens - 1) / (t_end - first_token_time), 2)

    # Power is decode-scoped: the window was rebaselined at first-token (above),
    # so soc_watts/energy_joules here cover decode only and pair cleanly with
    # decode_tok_s. gpu_watts stays a diagnostic; soc_watts (full package incl.
    # the DRAM controller) is the headline for a memory-bound decode on UMA.
    if probe is not None:
        reading = probe.read()
        run.gpu_watts = reading["gpu_watts"]
        run.soc_watts = reading["soc_watts"]
        run.thermal_speed_limit = reading["thermal_speed_limit"]
        if prefill_power is not None:
            run.prefill_watts = prefill_power["soc_watts"]
        # RAM footprint: prefer the peak sampled mid-generation (GGUF clean
        # weight pages are reclaimable, so the post-run snapshot can dip);
        # fall back to the snapshot when the sampler caught nothing.
        mem_rss = mem_sampler.result.max_rss_mb if mem_sampler else 0.0
        mem_phys = mem_sampler.result.max_phys_footprint_mb if mem_sampler else 0.0
        run.engine_rss_mb = mem_rss or reading["engine_rss_mb"]
        run.engine_phys_footprint_mb = mem_phys or reading["engine_phys_footprint_mb"]
        # KV-cache occupancy peak sampled during the run via /slots (llama.cpp).
        # None for MLX engines (no /slots). No synchronous /metrics fallback:
        # the kv_cache counter was removed from modern llama.cpp and the call
        # only added up to 2 s of inter-run dead-time.
        kv_peak = kv_sampler.result.max_kv_tokens if kv_sampler else 0
        run.kv_cache_tokens = kv_peak or None
        # Energy per token over the decode window. Divide by (completion_tokens
        # - 1) so the token count matches decode_tok_s's numerator over the SAME
        # window (rebaselined at first-token), keeping
        # energy_per_token_j ≈ soc_watts / decode_tok_s.
        decode_energy_j = reading["energy_joules"]
        if decode_energy_j and run.completion_tokens and run.completion_tokens > 1:
            run.energy_per_token_j = round(decode_energy_j / (run.completion_tokens - 1), 4)
        if run.gpu_watts and run.decode_tok_s:
            run.tok_s_per_watt = round(run.decode_tok_s / run.gpu_watts, 3)
        if run.soc_watts and run.decode_tok_s:
            run.tok_s_per_soc_watt = round(run.decode_tok_s / run.soc_watts, 3)

    return run


def _compute_verdict(runs: list[AgenticRun]) -> str:
    """Decide prefix_cache_reuse verdict from completed runs."""
    cold_runs = [r for r in runs if r.phase == "cold" and r.error is None]
    prefix_runs = [
        r for r in runs if r.phase in ("prefix-test-1", "prefix-test-3") and r.error is None
    ]
    if not cold_runs or not prefix_runs:
        return "unknown"

    # Pair (cached, prompt) per run so the ratio is computed on matching
    # samples — averaging cached_vals and prompt_vals independently would
    # mix sample sets of different sizes if an engine reports cached_tokens
    # on some runs but not others.
    paired = [
        (r.cached_tokens, r.prompt_tokens)
        for r in prefix_runs
        if r.cached_tokens is not None and r.prompt_tokens
    ]
    if paired:
        avg_cached = sum(c for c, _ in paired) / len(paired)
        avg_prompt = sum(p for _, p in paired) / len(paired)
        ratio = avg_cached / avg_prompt if avg_prompt else 0
        if ratio >= 0.5:
            return "yes"
        if ratio >= 0.1:
            return "partial"
        return "no"

    ttft_cold = cold_runs[0].ttft_ms
    ttft_prefix_vals = [r.ttft_ms for r in prefix_runs if r.ttft_ms is not None]
    if ttft_cold and ttft_prefix_vals:
        ttft_prefix = sum(ttft_prefix_vals) / len(ttft_prefix_vals)
        if ttft_prefix < ttft_cold / 5:
            return "yes"
        if ttft_prefix < ttft_cold / 2:
            return "partial"
        return "no"

    return "unknown"


def _compute_reuse(runs: list[AgenticRun]) -> dict[str, Any]:
    """Cross-family-safe prefix-cache reuse signal.

    The categorical verdict ('yes'/'no') is NOT comparable across engine
    families: llama.cpp does not surface ``usage.cached_tokens`` the way mlx-lm
    does, so a reusing llama.cpp scores 'no' on the cached ratio while a weaker
    MLX engine scores 'yes'. So this publishes the RAW signal — the cached/prompt
    fraction when reported, the detection source, and whether a TTFT collapse
    independently corroborates reuse — and tags the categorical verdict with its
    source so consumers never compare the verdict itself across families.

    Early-stop runs are excluded from the vote (a truncated run's tokens are
    unreliable). reuse_fraction is RAW cached/prompt clamped to [0,1]; on a
    prefix-test only SYS_A is cacheable, so a perfect prefix hit ceilings around
    0.8 (USER_Y is never cached) — see docs/bench-modes.md, do not read it as a
    fraction of a 1.0 ideal.
    """

    def _ok(r: AgenticRun) -> bool:
        if r.error is not None:
            return False
        requested = r.max_tokens_requested or 0
        return not (requested and r.completion_tokens < requested * 0.5)

    cold_runs = [r for r in runs if r.phase == "cold" and _ok(r)]
    prefix_runs = [r for r in runs if r.phase in ("prefix-test-1", "prefix-test-3") and _ok(r)]

    per_phase: dict[str, dict[str, Any]] = {}
    for r in prefix_runs:
        if r.cached_tokens is not None and r.prompt_tokens:
            frac = round(max(0.0, min(1.0, r.cached_tokens / r.prompt_tokens)), 3)
            entry = per_phase.setdefault(r.phase, {"cached_tokens": [], "reuse_fraction": []})
            entry["cached_tokens"].append(r.cached_tokens)
            entry["reuse_fraction"].append(frac)

    paired = [
        (r.cached_tokens, r.prompt_tokens)
        for r in prefix_runs
        if r.cached_tokens is not None and r.prompt_tokens
    ]
    reuse_fraction: float | None = None
    if paired:
        avg_cached = sum(c for c, _ in paired) / len(paired)
        avg_prompt = sum(p for _, p in paired) / len(paired)
        reuse_fraction = (
            round(max(0.0, min(1.0, avg_cached / avg_prompt)), 3) if avg_prompt else None
        )
        cache_source = "usage_cached"
    elif prefix_runs:
        cache_source = "ttft_proxy"
    else:
        cache_source = "absent"

    # TTFT corroboration: a >=5x first-token speedup on prefix-test vs the cold
    # median is independent evidence of reuse, available even when the engine
    # reports no cached_tokens (the llama.cpp case the categorical verdict misses).
    import statistics

    cold_ttfts = [r.ttft_ms for r in cold_runs if r.ttft_ms]
    prefix_ttfts = [r.ttft_ms for r in prefix_runs if r.ttft_ms]
    reuse_corroborated_by_ttft = bool(
        cold_ttfts
        and prefix_ttfts
        and statistics.median(cold_ttfts)
        and statistics.median(prefix_ttfts) <= statistics.median(cold_ttfts) / 5
    )

    return {
        "verdict": _compute_verdict(runs),
        "verdict_source": cache_source,
        "reuse_fraction": reuse_fraction,
        "cache_source": cache_source,
        "reuse_corroborated_by_ttft": reuse_corroborated_by_ttft,
        "per_phase": per_phase,
        "note": (
            "Categorical verdict is engine-family-specific (cached_tokens reporting "
            "differs); compare reuse_fraction + reuse_corroborated_by_ttft across "
            "families, never the verdict itself. reuse_fraction is raw cached/prompt: "
            "on a prefix-test only SYS_A is cacheable, so a perfect hit ceilings near "
            "0.8 (USER_Y is never cached), not 1.0."
        ),
    }


def _phase_stats(runs: list[AgenticRun]) -> dict[str, dict[str, Any]]:
    """Per-phase median + CV across repeats for the headline metrics.

    Only error-free runs contribute. CV (coefficient of variation = stdev/mean)
    is the variance signal a single run (n=1) cannot provide; it is None when a
    phase has fewer than 2 clean samples.
    """
    import statistics

    by_phase: dict[str, list[AgenticRun]] = {}
    for r in runs:
        if getattr(r, "error", None):
            continue
        by_phase.setdefault(r.phase, []).append(r)

    def _stat(values: list[float | None]) -> dict[str, Any]:
        clean = [v for v in values if v is not None]
        if not clean:
            return {"n": 0, "median": None, "cv": None}
        cv = None
        if len(clean) >= 2:
            mean = statistics.fmean(clean)
            cv = round(statistics.stdev(clean) / mean, 3) if mean else None
        return {"n": len(clean), "median": round(statistics.median(clean), 2), "cv": cv}

    return {
        phase: {
            "decode_tok_s": _stat([r.decode_tok_s for r in phase_runs]),
            "ttft_ms": _stat(
                [float(r.ttft_ms) if r.ttft_ms is not None else None for r in phase_runs]
            ),
            "soc_watts": _stat([r.soc_watts for r in phase_runs]),
            # Computed per run since 1.11 but never summarised: a card or an
            # export reader had the raw runs and no per-phase figure to compare.
            "prefill_watts": _stat([r.prefill_watts for r in phase_runs]),
            "energy_per_token_j": _stat([r.energy_per_token_j for r in phase_runs]),
            "tok_s_per_soc_watt": _stat([r.tok_s_per_soc_watt for r in phase_runs]),
        }
        for phase, phase_runs in by_phase.items()
    }


def _summarize_output(runs: list[AgenticRun]) -> dict[str, Any]:
    """Deterministic output-validity gate across runs.

    Flags degenerate generations (empty / repetition-loop / low-diversity) and
    reports the share of clean runs, so a mis-quantised model or thinking-loop
    that streams garbage fast can be refused a ranking below ``min_valid_pct``.
    """
    valid_flags: list[bool] = []
    degenerate: list[dict[str, Any]] = []
    for r in runs:
        if r.error is not None:
            continue
        result = check_degenerate(r.text or "")
        valid_flags.append(not result["degenerate"])
        if result["degenerate"]:
            degenerate.append({"phase": r.phase, "repeat": r.repeat, "reason": result["reason"]})
    return {
        "output_valid_pct": output_valid_pct(valid_flags),
        "degenerate_runs": degenerate,
        "min_valid_pct": DEFAULT_MIN_VALID_PCT,
    }


def _summarize_footprint(runs: list[AgenticRun]) -> dict[str, Any]:
    """Peak + warm engine RAM across the protocol (the memory-fit figures, MB).

    ``engine_rss_peak_mb`` (max per-run RSS peak) is the figure that governs
    whether a model fits; ``engine_rss_warm_mb`` (median over the warm phase) is
    the steady-state. They diverge on lazy-KV engines (mlx-lm ~14.5 GB warm vs
    ~26 GB peak), so both are published — use the peak for fit decisions. A
    >500 MB floor drops spurious sub-engine matches. ``None`` when unmeasured.
    """
    import statistics

    rss_all = [r.engine_rss_mb for r in runs if (r.engine_rss_mb or 0) > 500]
    rss_warm = [
        r.engine_rss_mb
        for r in runs
        if r.phase == "warm" and r.error is None and (r.engine_rss_mb or 0) > 500
    ]
    phys_all = [r.engine_phys_footprint_mb for r in runs if (r.engine_phys_footprint_mb or 0) > 500]
    return {
        "engine_rss_peak_mb": round(max(rss_all), 1) if rss_all else None,
        "engine_rss_warm_mb": round(statistics.median(rss_warm), 1) if rss_warm else None,
        "engine_phys_footprint_peak_mb": round(max(phys_all), 1) if phys_all else None,
    }


def _summarize_context_depth(runs: list[AgenticRun]) -> dict[str, Any]:
    """Prompt depth the protocol actually reached, in tokens.

    Decode throughput is a function of context depth, so a tok/s figure without
    the depth it was measured at cannot be compared with anything. The numbers
    are already in every run; summarizing them here means a reader never has to
    reconstruct the depth from raw runs to know what the headline refers to.

    ``spread_pct`` matters when comparing engines: the same prompt tokenizes
    differently per chat template, and a few percent is normal. A large spread
    means the engines were not asked the same question.

    It is therefore computed **per phase group**, never across all phases. The
    protocol runs short phases (~7.5K) and long ones (~56K); mixing them yields
    a spread of several hundred percent that is arithmetically correct and
    tells the reader nothing — it measures the protocol's own design rather
    than any disagreement between engines. Observed at 641% before the split.
    """
    import statistics

    def summarize(values: list[int]) -> dict[str, Any]:
        if not values:
            return {"median": None, "min": None, "max": None, "spread_pct": None, "n": 0}
        lo, hi = min(values), max(values)
        return {
            "median": int(statistics.median(values)),
            "min": lo,
            "max": hi,
            "spread_pct": round((hi - lo) / lo * 100, 2) if lo else None,
            "n": len(values),
        }

    ok = [r for r in runs if r.error is None and (r.prompt_tokens or 0) > 0]
    long_names = {p.name for p in PHASES if "long" in p.name}
    out = summarize([r.prompt_tokens for r in ok])
    out["short"] = summarize([r.prompt_tokens for r in ok if r.phase not in long_names])
    out["long"] = summarize([r.prompt_tokens for r in ok if r.phase in long_names])
    # The top-level spread spans both groups and is kept only for schema
    # continuity; `short`/`long` are the ones to read.
    return out


def _thinking_requested_off(extra_body: dict[str, Any] | None) -> bool:
    """True if extra_body asked the model to disable thinking.

    Recognises the OpenAI chat-template form
    (``chat_template_kwargs.enable_thinking = False``) and the Ollama form
    (``think = False``).
    """
    if not extra_body:
        return False
    ctk = extra_body.get("chat_template_kwargs") or {}
    return ctk.get("enable_thinking") is False or extra_body.get("think") is False


def _summarize_thinking(
    runs: list[AgenticRun], extra_body: dict[str, Any] | None
) -> dict[str, Any]:
    """Guard: is this run's reasoning regime known, and is it comparable?

    If thinking was requested off but the engine still streamed reasoning tokens,
    it silently ignored the key (e.g. Ollama's OpenAI endpoint wants
    ``{"think": false}`` but got the chat_template_kwargs form). Such a run's
    tok/s and TTFT are reasoning-polluted and NOT comparable to engines that
    honoured the request.

    ``honoured`` alone cannot express that, because it is vacuously true when
    nothing was requested: ``(not requested_off) or ...`` short-circuits before
    looking at a single run. A caller who never passed ``extra_body`` therefore
    got a green light computed from no measurement at all. ``status`` splits the
    four real cases apart, and ``comparable`` is the one a consumer should read:

    ==============  =========================================================
    ``status``      meaning
    ==============  =========================================================
    off_honoured    asked off, none streamed — comparable
    off_ignored     asked off, streamed anyway — the engine ignored the key
    unrequested     nothing asked, reasoning streamed — regime not controlled
    absent          nothing asked, none streamed — comparable
    ==============  =========================================================

    ``unrequested`` is not comparable even though nothing malfunctioned: a run
    that spends its token budget reasoning is not measuring the same thing as a
    run that answers. Ranking one against the other compares an engine that
    replies with an engine that thinks.
    """
    requested_off = _thinking_requested_off(extra_body)
    reasoning_detected = any((r.reasoning_chars or 0) > 0 for r in runs if r.error is None)
    if requested_off:
        status = "off_ignored" if reasoning_detected else "off_honoured"
    else:
        status = "unrequested" if reasoning_detected else "absent"
    return {
        "requested_off": requested_off,
        "reasoning_detected": reasoning_detected,
        # Kept for schema compatibility; prefer ``comparable``, which is never
        # vacuous. See the table above for why the two differ on `unrequested`.
        "honoured": (not requested_off) or (not reasoning_detected),
        "status": status,
        "comparable": not reasoning_detected,
    }


# Runs sent the exact same prompt: within one repetition, phases sharing a
# (system, user) pair. Identical outputs there at temperature > 0 mean the
# engine did not sample.
_SAMPLING_MIN_CHARS = 200


def _summarize_sampling(
    runs: list[AgenticRun], extra_body: dict[str, Any] | None
) -> dict[str, Any]:
    """Gate: was a positive temperature actually applied?

    status: ``greedy`` (temperature 0), ``seeded`` (a seed makes identical
    outputs legitimate), ``not_applied`` (same prompt, identical long outputs),
    ``applied`` otherwise, ``unknown`` when no pair of runs shares a prompt.
    """
    body = extra_body or {}
    try:
        temperature = float(body.get("temperature", 0.0) or 0.0)
    except (TypeError, ValueError):
        temperature = 0.0
    out: dict[str, Any] = {"temperature": temperature, "identical_groups": []}
    if temperature <= 0:
        return {**out, "status": "greedy", "detected": False}
    if body.get("seed") is not None:
        return {**out, "status": "seeded", "detected": False}

    prompt_of = {p.name: (p.sys_msg, p.user_msg) for p in PHASES}
    groups: dict[tuple[Any, ...], list[AgenticRun]] = {}
    for r in runs:
        if r.error is None and r.text_chars >= _SAMPLING_MIN_CHARS and r.text_sha256_16:
            groups.setdefault((r.repeat, prompt_of.get(r.phase, r.phase)), []).append(r)
    compared = 0
    for (repeat, _), members in groups.items():
        if len(members) < 2:
            continue
        compared += 1
        by_digest: dict[str, list[str]] = {}
        for r in members:
            by_digest.setdefault(r.text_sha256_16, []).append(r.phase)
        for phases in by_digest.values():
            if len(phases) > 1:
                out["identical_groups"].append({"repeat": repeat, "phases": phases})
    detected = bool(out["identical_groups"])
    status = "not_applied" if detected else ("applied" if compared else "unknown")
    return {**out, "status": status, "detected": detected}


def _session_tag(nonce: str, repeat_idx: int) -> str:
    """Line prepended to the system message: one distinct session per repetition."""
    return f"[bench session {nonce}-{repeat_idx}]\n"


def run_agentic_bench(
    base_url: str,
    engine_name: str,
    model: str,
    pause: float = 2.0,
    skip_long: bool = False,
    only: list[str] | None = None,
    timeout: int = 900,
    out_path: str | None = None,
    on_run: Any = None,
    include_host: bool = False,
    skip_quality_gates: bool = False,
    extra_body: dict[str, Any] | None = None,
    repeats: int = 1,
    engine_version: str = "",
    on_repeat: Any = None,
    api_key: str | None = None,
    session_nonce: str | None = None,
) -> dict[str, Any]:
    """Execute the 8-run agentic protocol against ``base_url``.

    Args:
        base_url: HTTP base URL of an OpenAI-compatible engine.
        engine_name: Label written to results (e.g. ``llamacpp-b9200``).
        model: Model identifier the engine accepts in ``messages.model``.
        pause: Seconds between consecutive runs (default 2.0).
        skip_long: Skip phases 7-8 (50K user) to shorten total runtime.
        only: Optional list of phase names to run (default: all).
        timeout: Per-run HTTP timeout in seconds (default 900).
        out_path: If provided, write JSON results to this path.
        on_run: Optional callback ``on_run(AgenticRun)`` invoked after each run.
        include_host: When True, record the machine hostname in the result
            JSON under ``host``. Off by default since the JSON is often
            shared publicly and the hostname is not relevant for engine
            comparison.
        skip_quality_gates: Disable early-stop / memory pressure / duplicate
            process checks. Off by default. Useful for unit tests that mock
            ``_do_single_run`` and don't want a real thread or ``ps`` call.
        repeats: Number of times to repeat the whole protocol (default 1). Use
            >=5 for variance: each repetition's runs are tagged with ``repeat``
            and ``phase_stats`` reports per-phase median + CV across them.
        on_repeat: Optional callback ``on_repeat(repeat_idx)`` invoked at the
            START of each repetition AFTER the first (idx >= 1). The caller
            wires this to an engine restart when ``--agentic-auto-restart`` is
            set, so the ``cold`` phase of every repetition is genuinely cold —
            otherwise repeats 2..N start with the prefix cache already warmed
            by the previous repetition, biasing the cold/prefix verdict. When
            no restart is wired, ``cold_warm_repeats`` flags the contamination.
        session_nonce: Token mixed into every system message, with the
            repetition index, so no repetition (or earlier campaign) can be
            served from a cache entry left by another. Random when None; pin it
            only to measure a cache surviving a restart on purpose.

    Returns the result dict with ``schema_version``, ``runs``, ``repeats``,
    ``phase_stats``, ``prefix_cache_reuse_verdict``, ``quality_gates``, and
    engine metadata.
    """
    selected = list(PHASES)
    if skip_long:
        selected = [p for p in selected if "long" not in p.name]
    if only:
        allowed = set(only)
        selected = [p for p in selected if p.name in allowed]

    duplicates = [] if skip_quality_gates else check_duplicate_processes(engine_name)
    other_engines = (
        [] if skip_quality_gates else check_other_engines_resident(engine_name, base_url=base_url)
    )
    nonce = session_nonce or uuid.uuid4().hex[:12]

    runs: list[AgenticRun] = []
    started = int(time.time())

    watcher = None if skip_quality_gates else MemoryWatcher()
    probe = (
        None
        if skip_quality_gates
        else PowerThermalProbe(engine_name=engine_name, base_url=base_url)
    )
    # Equivalent to ``with watcher`` but lets us skip cleanly when None.
    if watcher is not None:
        watcher.__enter__()
    try:
        cold_warm_repeats = False
        for repeat_idx in range(max(1, repeats)):
            if repeat_idx >= 1:
                if on_repeat is not None:
                    # Caller restarts the engine here (auto-restart): keeps the
                    # cold phase genuinely cold across repetitions.
                    on_repeat(repeat_idx)
                else:
                    # No restart wired — repeats 2..N start warm. Flag it so
                    # downstream consumers don't read the later cold runs as cold.
                    cold_warm_repeats = True
            for phase in selected:
                logger.info("[%s] starting (repeat %d/%d)", phase.name, repeat_idx + 1, repeats)
                run = _do_single_run(
                    base_url=base_url,
                    model=model,
                    phase_name=phase.name,
                    sys_msg=_session_tag(nonce, repeat_idx) + phase.sys_msg,
                    user_msg=phase.user_msg,
                    max_tokens=phase.max_tokens,
                    timeout=timeout,
                    extra_body=extra_body,
                    probe=probe,
                    api_key=api_key,
                )
                run.repeat = repeat_idx
                runs.append(run)
                if on_run:
                    try:
                        on_run(run)
                    except Exception:  # noqa: BLE001 — never let observer break bench
                        logger.exception("on_run callback failed")
                time.sleep(pause)
    finally:
        if watcher is not None:
            watcher.__exit__(None, None, None)
        if probe is not None:
            probe.close()

    reuse = _compute_reuse(runs)
    quality_gates: dict[str, Any] = {
        "early_stop": detect_early_stop(runs),
        "session_replay": detect_session_replay(runs),
        "bank_preload": detect_bank_preload(runs),
        "duplicate_processes": duplicates,
        "other_engines_resident": other_engines,
        "thermal": summarize_thermal(runs),
        "output_validity": _summarize_output(runs),
        "thinking": _summarize_thinking(runs, extra_body),
        "sampling": _summarize_sampling(runs, extra_body),
    }
    if watcher is not None:
        mw = watcher.result
        quality_gates["memory_pressure"] = {
            "baseline_swap_mb": mw.baseline_swap_mb,
            "baseline_swapouts": mw.baseline_swapouts,
            "max_swap_delta_mb": round(mw.max_swap_delta_mb, 2),
            "max_swapouts_delta": mw.max_swapouts_delta,
            "alerted": mw.alerted,
            "alert_reason": mw.alert_reason,
            "swap_delta_threshold_mb": mw.swap_delta_threshold_mb,
            "swapouts_delta_threshold": mw.swapouts_delta_threshold,
            "samples_count": len(mw.samples),
        }

    out = {
        "schema_version": SCHEMA_VERSION,
        "engine": engine_name,
        "model": model,
        "base_url": base_url,
        "started_at": started,
        "finished_at": int(time.time()),
        "prefix_cache_reuse_verdict": reuse["verdict"],
        "prefix_cache_reuse": reuse,
        "quality_gates": quality_gates,
        "extra_body": extra_body or {},
        "repeats": max(1, repeats),
        "session_nonce": nonce,
        # True when repeats>1 ran without an inter-repeat restart: the cold
        # phase of repeats 2..N was warmed by the previous repetition, so the
        # prefix-cache verdict rests on repeat 0's cold run only.
        "cold_warm_repeats": cold_warm_repeats,
        "phase_stats": _phase_stats(runs),
        "footprint": _summarize_footprint(runs),
        "context_depth": _summarize_context_depth(runs),
        "runs": [asdict(r) for r in runs],
    }
    # Self-describing metadata (machine/chip/os/ram/cores/powermode/version/mode);
    # hostname only when include_host (it is identifying and the JSON is shared).
    out.update(
        collect_run_metadata(
            engine_version=engine_version,
            bench_mode="agentic",
            include_host=include_host,
        )
    )
    if out_path:
        with open(out_path, "w") as f:
            json.dump(out, f, indent=2)
    return out


__all__ = [
    "AgenticPhase",
    "AgenticRun",
    "PHASES",
    "SCHEMA_VERSION",
    "SYS_A",
    "SYS_B",
    "USER_X",
    "USER_Y",
    "USER_L",
    "run_agentic_bench",
]
