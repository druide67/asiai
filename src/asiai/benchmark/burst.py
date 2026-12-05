"""Burst-concurrent benchmark — measures engine behavior under N parallel calls.

This module complements ``asiai.benchmark.agentic`` which measures single-call
performance across an agentic orchestrator prefix cache reuse pattern. Burst
mode fires N simultaneous ``/v1/chat/completions`` calls and reports the
latency distribution, aggregate throughput, and error rate.

The pattern simulates a real agentic loop dispatching multiple MCP/tool calls
in parallel within a short window (~200ms), which is the actual production
load for an agentic orchestrator dispatching many tool calls per turn. A
single-slot engine (e.g. Rapid-MLX 0.6.x) will serialize the requests
internally; a multi-slot engine (e.g. llama.cpp ``--parallel N``) will process
them concurrently — the bench exposes the difference quantitatively.

Schema:

    {
      "schema_version": "burst-v1",
      "engine": "rapidmlx",
      "model": "...",
      "base_url": "...",
      "burst_sizes": [30, 60, 80],
      "results": {
        "30": {
          "n": 30,
          "wall_time_s": 12.3,
          "latency_ms": {"p50": 1200, "p95": 4500, "p99": 5800, "max": 6200},
          "ttft_ms": {"p50": 110, "p95": 450, "p99": 800},
          "throughput_calls_per_s": 2.4,
          "throughput_tokens_aggregate_per_s": 480.0,
          "errors_count": 0,
          "error_summary": [],
          "memory_pressure_swap_delta_mb": 12.5,
          "memory_pressure_swapouts_delta": 0,
          "duplicate_processes": []
        },
        "60": {...},
        "80": {...}
      }
    }
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any

from asiai.benchmark.output_gates import check_arithmetic, output_valid_pct
from asiai.benchmark.prompts import SYS_A
from asiai.benchmark.quality_gates import (
    EngineMemorySampler,
    MemoryWatcher,
    PowerThermalProbe,
    check_duplicate_processes,
)
from asiai.collectors.system import collect_run_metadata, collect_thermal
from asiai.engines.base import reasoning_delta

logger = logging.getLogger("asiai.benchmark.burst")

# v2 (2026-06): self-describing runs — top-level machine_model, hw_chip,
# os_version, ram_gb, cpu_cores, powermode, engine_version, bench_mode (via
# collect_run_metadata). v1 readers ignore the extra keys; nothing was removed.
SCHEMA_VERSION = "burst-v2"

# Per-call defaults: short generations to stress concurrency over throughput.
DEFAULT_MAX_TOKENS = 200
DEFAULT_TIMEOUT = 600
DEFAULT_BURST_SIZES = (30, 60)
DEFAULT_PAUSE_BETWEEN_SIZES = 5.0

# Max body size accepted from the engine, in bytes. Mirrors detect.py's
# limit so a rogue or buggy engine cannot inflate the bench process RSS.
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024  # 10 MB

# Hard cap on a single burst size. macOS user thread limit is ~10k and the
# default ulimit -n is 256 — well above this cap stops being meaningful for
# concurrency measurement and starts being a foot-gun.
MAX_BURST_SIZE = 500


@dataclass
class BurstCallResult:
    """Result of a single call within a burst."""

    call_index: int
    ok: bool
    status_code: int
    latency_ms: float
    ttft_ms: float | None
    completion_tokens: int
    prompt_tokens: int | None
    error: str | None
    output_valid: bool = True  # deterministic arithmetic answer matched


@dataclass
class BurstSizeResult:
    """Aggregated stats for one burst size."""

    n: int
    wall_time_s: float
    latency_ms: dict[str, float]
    ttft_ms: dict[str, float]
    throughput_calls_per_s: float
    throughput_tokens_aggregate_per_s: float
    errors_count: int
    error_summary: list[str]
    memory_pressure_swap_delta_mb: float
    memory_pressure_swapouts_delta: int
    duplicate_processes: list[dict[str, str]] = field(default_factory=list)
    gpu_watts: float | None = None
    tok_s_per_gpu_watt: float | None = None  # token rate over the GPU rail alone
    tok_s_per_watt: float | None = None  # deprecated alias of tok_s_per_gpu_watt
    soc_watts: float | None = None  # package power over the burst (gpu+cpu+ane+dram+dcs)
    tok_s_per_soc_watt: float | None = None  # headline efficiency (≈ tokens/Joule)
    energy_per_token_j: float | None = None  # SoC energy per token over the burst
    output_valid_pct: float | None = None  # % of ok calls whose arithmetic answer matched
    thermal_speed_limit: int | None = None
    engine_rss_mb: float | None = None  # true RSS peak (headline, cross-family RAM)
    engine_phys_footprint_mb: float | None = None  # phys_footprint peak (KV+runtime for GGUF)


def _expected_answer(call_index: int) -> int:
    """Deterministic answer to ``_make_user_prompt(call_index)`` — (12345+i)*7.

    Used as a free correctness gate: the model's output must contain this exact
    integer regardless of sampling temperature.
    """
    return (12345 + call_index) * 7


def _make_user_prompt(call_index: int) -> str:
    """Generate a user prompt unique to this call_index.

    All N calls share the same ``SYS_A`` system prompt (long ~6K tokens),
    only the user message differs. This simulates the orchestrator pattern
    where the agent dispatches N tool calls with the same context but
    different parameters.
    """
    return (
        f"Burst call #{call_index}. Compute (12345 + {call_index}) * 7 and answer "
        f"with the resulting number as a single integer. Do not show any "
        f"intermediate steps, only the final integer."
    )


def _do_one_call(
    base_url: str,
    model: str,
    sys_msg: str,
    user_msg: str,
    call_index: int,
    max_tokens: int,
    timeout: int,
    extra_body: dict[str, Any] | None = None,
    stream: bool = True,
    api_key: str | None = None,
) -> BurstCallResult:
    """Single chat-completions POST. Returns latency, TTFT, token counts.

    When ``stream=True`` (the default), parses the SSE stream to capture
    per-call TTFT (time-to-first-token), which is the metric that
    distinguishes a single-slot FIFO queue from a multi-slot scheduler:
    on a single-slot engine TTFT scales linearly with call_index, on a
    multi-slot engine TTFT stays flat across calls.

    When ``stream=False``, only total latency and final usage are returned;
    ``ttft_ms`` is left as ``None``. Use this for engines whose SSE
    implementation is broken under high concurrency.
    """
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {"role": "system", "content": sys_msg},
            {"role": "user", "content": user_msg},
        ],
        "max_tokens": max_tokens,
        "temperature": 0.7,
        "stream": stream,
    }
    if stream:
        payload["stream_options"] = {"include_usage": True}
    if extra_body:
        # Merge engine-specific kwargs (e.g. chat_template_kwargs to disable
        # thinking mode, structured output schemas, sampler overrides).
        # Caller-provided keys override the defaults above.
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
    if not stream:
        return _do_one_call_buffered(req, call_index, timeout, t0)
    return _do_one_call_streaming(req, call_index, timeout, t0)


def _do_one_call_buffered(
    req: urllib.request.Request,
    call_index: int,
    timeout: int,
    t0: float,
) -> BurstCallResult:
    """Buffered (non-streaming) variant — used when ``stream=False``."""
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                return BurstCallResult(
                    call_index=call_index,
                    ok=False,
                    status_code=200,
                    latency_ms=(time.perf_counter() - t0) * 1000,
                    ttft_ms=None,
                    completion_tokens=0,
                    prompt_tokens=None,
                    error=f"response exceeded {_MAX_RESPONSE_BYTES} bytes",
                )
            data = json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        return BurstCallResult(
            call_index=call_index,
            ok=False,
            status_code=e.code,
            latency_ms=(time.perf_counter() - t0) * 1000,
            ttft_ms=None,
            completion_tokens=0,
            prompt_tokens=None,
            error=f"HTTP {e.code}",
        )
    except Exception as e:  # noqa: BLE001 — network/timeout/json grab bag
        return BurstCallResult(
            call_index=call_index,
            ok=False,
            status_code=0,
            latency_ms=(time.perf_counter() - t0) * 1000,
            ttft_ms=None,
            completion_tokens=0,
            prompt_tokens=None,
            error=type(e).__name__,
        )

    latency_ms = (time.perf_counter() - t0) * 1000
    usage = data.get("usage") or {}
    msg = (data.get("choices") or [{}])[0].get("message", {}) or {}
    text = msg.get("content") or ""
    return BurstCallResult(
        call_index=call_index,
        ok=True,
        status_code=200,
        latency_ms=latency_ms,
        ttft_ms=None,
        completion_tokens=usage.get("completion_tokens", 0),
        prompt_tokens=usage.get("prompt_tokens"),
        error=None,
        output_valid=check_arithmetic(text, _expected_answer(call_index)),
    )


def _do_one_call_streaming(
    req: urllib.request.Request,
    call_index: int,
    timeout: int,
    t0: float,
) -> BurstCallResult:
    """Streaming variant — captures per-call TTFT from the SSE stream."""
    first_token_time: float | None = None
    bytes_read = 0
    last_usage: dict[str, Any] | None = None
    content_parts: list[str] = []
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for raw in resp:
                bytes_read += len(raw)
                if bytes_read > _MAX_RESPONSE_BYTES:
                    return BurstCallResult(
                        call_index=call_index,
                        ok=False,
                        status_code=200,
                        latency_ms=(time.perf_counter() - t0) * 1000,
                        ttft_ms=None,
                        completion_tokens=0,
                        prompt_tokens=None,
                        error=f"response exceeded {_MAX_RESPONSE_BYTES} bytes",
                    )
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
                delta = choices[0].get("delta", {}) or {}
                # Qwen3 family emits reasoning_content before content under
                # thinking mode; both count toward first-token-emitted, but only
                # user-facing content is kept for the arithmetic gate.
                text_content = delta.get("content") or ""
                content = text_content + reasoning_delta(delta)
                if text_content:
                    content_parts.append(text_content)
                if content and first_token_time is None:
                    first_token_time = time.perf_counter() - t0
    except urllib.error.HTTPError as e:
        return BurstCallResult(
            call_index=call_index,
            ok=False,
            status_code=e.code,
            latency_ms=(time.perf_counter() - t0) * 1000,
            ttft_ms=None,
            completion_tokens=0,
            prompt_tokens=None,
            error=f"HTTP {e.code}",
        )
    except Exception as e:  # noqa: BLE001 — network/timeout/SSE parse grab bag
        return BurstCallResult(
            call_index=call_index,
            ok=False,
            status_code=0,
            latency_ms=(time.perf_counter() - t0) * 1000,
            ttft_ms=None,
            completion_tokens=0,
            prompt_tokens=None,
            error=type(e).__name__,
        )

    latency_ms = (time.perf_counter() - t0) * 1000
    usage = last_usage or {}
    return BurstCallResult(
        call_index=call_index,
        ok=True,
        status_code=200,
        latency_ms=latency_ms,
        ttft_ms=(first_token_time * 1000) if first_token_time else None,
        completion_tokens=usage.get("completion_tokens", 0),
        prompt_tokens=usage.get("prompt_tokens"),
        error=None,
        output_valid=check_arithmetic("".join(content_parts), _expected_answer(call_index)),
    )


def _quantile(values: list[float], q: float, *, presorted: bool = False) -> float:
    """Compute quantile q ∈ [0,1] of a non-empty list (linear interpolation).

    Pass ``presorted=True`` when calling repeatedly on the same data to skip
    the sort cost — caller is responsible for passing an already-sorted list.
    """
    if not values:
        return 0.0
    sorted_vals = values if presorted else sorted(values)
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_vals) - 1)
    frac = pos - lo
    return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac


def _aggregate_size(
    call_results: list[BurstCallResult],
    wall_time_s: float,
    swap_delta_mb: float,
    swapouts_delta: int,
    duplicates: list[dict[str, str]],
    gpu_watts: float | None = None,
    soc_watts: float | None = None,
    energy_joules: float | None = None,
    thermal_speed_limit: int | None = None,
    engine_rss_mb: float | None = None,
    engine_phys_footprint_mb: float | None = None,
) -> BurstSizeResult:
    """Compute per-size aggregate stats from N call results."""
    n = len(call_results)
    ok_results = [r for r in call_results if r.ok]
    err_results = [r for r in call_results if not r.ok]
    latencies = [r.latency_ms for r in ok_results]
    ttfts = [r.ttft_ms for r in ok_results if r.ttft_ms is not None]
    total_tokens = sum(r.completion_tokens for r in ok_results)

    if latencies:
        sorted_lat = sorted(latencies)
        latency_stats = {
            "p50": _quantile(sorted_lat, 0.50, presorted=True),
            "p95": _quantile(sorted_lat, 0.95, presorted=True),
            "p99": _quantile(sorted_lat, 0.99, presorted=True),
            "max": sorted_lat[-1],
        }
    else:
        latency_stats = {"p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}

    if ttfts:
        sorted_ttft = sorted(ttfts)
        ttft_stats = {
            "p50": _quantile(sorted_ttft, 0.50, presorted=True),
            "p95": _quantile(sorted_ttft, 0.95, presorted=True),
            "p99": _quantile(sorted_ttft, 0.99, presorted=True),
        }
    else:
        ttft_stats = {"p50": 0.0, "p95": 0.0, "p99": 0.0}

    error_summary: dict[str, int] = {}
    for r in err_results:
        key = r.error or "unknown"
        error_summary[key] = error_summary.get(key, 0) + 1
    err_summary_list = [f"{k}: {v}" for k, v in sorted(error_summary.items())]

    throughput_calls_per_s = (len(ok_results) / wall_time_s) if wall_time_s > 0 else 0.0
    throughput_tokens_per_s = (total_tokens / wall_time_s) if wall_time_s > 0 else 0.0
    tok_s_per_watt = (
        round(throughput_tokens_per_s / gpu_watts, 3)
        if gpu_watts and throughput_tokens_per_s
        else None
    )
    tok_s_per_soc_watt = (
        round(throughput_tokens_per_s / soc_watts, 3)
        if soc_watts and throughput_tokens_per_s
        else None
    )
    # Decode intervals, as in agentic: energy is spent between tokens, and each
    # of the N concurrent calls contributes (tokens − 1) intervals → total − N.
    intervals = total_tokens - len(ok_results)
    energy_per_token_j = (
        round(energy_joules / intervals, 4) if energy_joules and intervals > 0 else None
    )
    valid_pct = output_valid_pct([r.output_valid for r in ok_results]) if ok_results else None

    return BurstSizeResult(
        n=n,
        wall_time_s=wall_time_s,
        latency_ms=latency_stats,
        ttft_ms=ttft_stats,
        throughput_calls_per_s=throughput_calls_per_s,
        throughput_tokens_aggregate_per_s=throughput_tokens_per_s,
        errors_count=len(err_results),
        error_summary=err_summary_list,
        memory_pressure_swap_delta_mb=swap_delta_mb,
        memory_pressure_swapouts_delta=swapouts_delta,
        duplicate_processes=duplicates,
        gpu_watts=gpu_watts,
        tok_s_per_gpu_watt=tok_s_per_watt,
        tok_s_per_watt=tok_s_per_watt,
        soc_watts=soc_watts,
        tok_s_per_soc_watt=tok_s_per_soc_watt,
        energy_per_token_j=energy_per_token_j,
        output_valid_pct=valid_pct,
        thermal_speed_limit=thermal_speed_limit,
        engine_rss_mb=engine_rss_mb,
        engine_phys_footprint_mb=engine_phys_footprint_mb,
    )


def _run_one_burst_pass(
    *,
    base_url: str,
    engine: str,
    model: str,
    size: int,
    sys_msg: str,
    max_tokens: int,
    timeout: int,
    extra_body: dict[str, Any] | None,
    stream: bool,
    api_key: str | None = None,
) -> dict[str, Any]:
    """One pass of N concurrent calls. Returns aggregated stats as a dict."""
    duplicates_before = check_duplicate_processes(engine)
    probe = PowerThermalProbe(engine_name=engine, base_url=base_url)

    probe.start()
    # try/finally guarantees the probe is torn down even if the concurrent block
    # raises — parity with the standard runner and agentic, whose probe.close()
    # is finally-protected too.
    try:
        mem_sampler = EngineMemorySampler(engine, base_url=base_url)
        with MemoryWatcher() as mem_watcher, mem_sampler:
            t0 = time.perf_counter()
            call_results: list[BurstCallResult] = []
            # No `with` on the pool: the context manager's shutdown(wait=True)
            # would re-block on the very futures the defensive timeout just
            # gave up on, hanging the bench it exists to protect.
            pool = concurrent.futures.ThreadPoolExecutor(max_workers=size)
            timed_out = False
            try:
                futures = [
                    pool.submit(
                        _do_one_call,
                        base_url,
                        model,
                        sys_msg,
                        _make_user_prompt(i),
                        i,
                        max_tokens,
                        timeout,
                        extra_body,
                        stream,
                        api_key,
                    )
                    for i in range(size)
                ]
                # Defensive timeout: per-call urlopen has its own timeout, but a
                # silently-dropped TCP connection (no FIN received) can leave a
                # future never-completing. Cap the wait at per-call timeout + 30s
                # margin so the bench never hangs indefinitely.
                consumed: set[concurrent.futures.Future] = set()
                try:
                    for fut in concurrent.futures.as_completed(futures, timeout=timeout + 30):
                        consumed.add(fut)
                        call_results.append(fut.result())
                except concurrent.futures.TimeoutError:
                    timed_out = True
                    logger.warning(
                        "burst size=%d: as_completed hit %.0fs timeout, collecting partial results",
                        size,
                        timeout + 30,
                    )
                    for i, fut in enumerate(futures):
                        if fut in consumed:
                            continue
                        if fut.done():
                            try:
                                call_results.append(fut.result())
                            except Exception as e:  # noqa: BLE001
                                logger.debug("future raised: %s", e)
                        else:
                            # Never-completing call: count it as an error so n
                            # and errors_count reflect what really happened
                            # instead of silently shrinking the sample.
                            fut.cancel()
                            call_results.append(
                                BurstCallResult(
                                    call_index=i,
                                    ok=False,
                                    status_code=0,
                                    latency_ms=0.0,
                                    ttft_ms=None,
                                    completion_tokens=0,
                                    prompt_tokens=None,
                                    error="timeout/never-completed",
                                    output_valid=False,
                                )
                            )
            finally:
                # On timeout, abandon the stuck worker threads (daemonic
                # enough for a CLI: they hold no state worth waiting for).
                pool.shutdown(wait=not timed_out, cancel_futures=True)
            wall_time_s = time.perf_counter() - t0
        reading = probe.read()
    finally:
        probe.close()

    call_results.sort(key=lambda r: r.call_index)
    size_result = _aggregate_size(
        call_results,
        wall_time_s=wall_time_s,
        swap_delta_mb=mem_watcher.result.max_swap_delta_mb,
        swapouts_delta=mem_watcher.result.max_swapouts_delta,
        duplicates=duplicates_before,
        gpu_watts=reading["gpu_watts"],
        soc_watts=reading["soc_watts"],
        energy_joules=reading["energy_joules"],
        thermal_speed_limit=reading["thermal_speed_limit"],
        engine_rss_mb=mem_sampler.result.max_rss_mb or reading["engine_rss_mb"],
        engine_phys_footprint_mb=(
            mem_sampler.result.max_phys_footprint_mb or reading["engine_phys_footprint_mb"]
        ),
    )
    return asdict(size_result)


def _wait_for_nominal(max_wait_s: float, poll_s: float = 5.0) -> dict[str, Any]:
    """Block until thermal pressure reads nominal, or ``max_wait_s`` elapses.

    Returns what a reader needs to judge the pass: the level seen at first
    poll, the level when the pass actually starts, and the seconds spent.
    """
    t0 = time.perf_counter()
    first = collect_thermal().level
    level = first
    while level != "nominal" and (time.perf_counter() - t0) < max_wait_s:
        time.sleep(poll_s)
        level = collect_thermal().level
    waited = round(time.perf_counter() - t0, 1)
    if level != "nominal":
        logger.warning("thermal still %s after %.0fs — pass starts throttled", level, waited)
    elif waited > 0:
        logger.info("waited %.0fs for thermal nominal (was %s)", waited, first)
    return {"thermal_at_first_poll": first, "thermal_at_start": level, "waited_nominal_s": waited}


_WARMUP_COMPARED_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("p50_ms", ("latency_ms", "p50")),
    ("p95_ms", ("latency_ms", "p95")),
    ("wall_time_s", ("wall_time_s",)),
    ("agg_tok_s", ("throughput_tokens_aggregate_per_s",)),
)


def _compare_warmup(warmup: dict[str, Any], warm: dict[str, Any]) -> dict[str, float | None]:
    """Signed % deviation of the warm-up pass from the warm passes' median.

    A cold first pass is a fact about the engine (bank, page cache, KV
    pool) — it is kept, shown, and never pooled with the warm passes.
    """

    def _get(d: dict[str, Any], path: tuple[str, ...]) -> float | None:
        v: Any = d
        for k in path:
            v = v.get(k) if isinstance(v, dict) else None
        if isinstance(v, dict):
            v = v.get("median")
        return float(v) if isinstance(v, (int, float)) else None

    out: dict[str, float | None] = {}
    for label, path in _WARMUP_COMPARED_KEYS:
        w, ref = _get(warmup, path), _get(warm, path)
        out[label] = round((w - ref) / ref * 100.0, 1) if w is not None and ref else None
    return out


def _aggregate_passes(passes: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate multiple burst passes into a single result with variance.

    For each numeric metric, reports median + min + max across passes.
    Per-pass details are preserved under ``passes`` for full traceability.
    """
    n = len(passes)
    if n == 0:
        return {"passes": []}

    def _agg(values: list[float]) -> dict[str, float]:
        if not values:
            return {"median": 0.0, "min": 0.0, "max": 0.0}
        sorted_vals = sorted(values)
        return {
            "median": _quantile(sorted_vals, 0.50, presorted=True),
            "min": sorted_vals[0],
            "max": sorted_vals[-1],
        }

    def _extract(path: list[str]) -> list[float]:
        out: list[float] = []
        for p in passes:
            v = p
            for key in path:
                v = v.get(key, 0.0) if isinstance(v, dict) else 0.0
            if isinstance(v, (int, float)):
                out.append(float(v))
        return out

    def _extract_present(key: str) -> list[float]:
        """Like _extract but skips passes where the metric is None/absent
        (power probe unavailable, footprint sampler off)."""
        return [float(p[key]) for p in passes if isinstance(p.get(key), (int, float))]

    def _agg_optional(key: str) -> dict[str, float] | None:
        values = _extract_present(key)
        return _agg(values) if values else None

    # Warnings must survive aggregation: union of duplicate processes (by
    # pid) and merged error summaries, otherwise --burst-runs > 1 hides
    # everything the gates caught.
    seen_pids: set[str] = set()
    duplicate_processes: list[dict[str, str]] = []
    for p in passes:
        for proc in p.get("duplicate_processes") or []:
            if proc.get("pid") not in seen_pids:
                seen_pids.add(proc.get("pid", ""))
                duplicate_processes.append(proc)
    error_summary = sorted({e for p in passes for e in (p.get("error_summary") or [])})

    return {
        "n_passes": n,
        "n": passes[0]["n"],
        "wall_time_s": _agg(_extract(["wall_time_s"])),
        "latency_ms": {
            "p50": _agg(_extract(["latency_ms", "p50"])),
            "p95": _agg(_extract(["latency_ms", "p95"])),
            "p99": _agg(_extract(["latency_ms", "p99"])),
            "max": _agg(_extract(["latency_ms", "max"])),
        },
        "ttft_ms": {
            "p50": _agg(_extract(["ttft_ms", "p50"])),
            "p95": _agg(_extract(["ttft_ms", "p95"])),
            "p99": _agg(_extract(["ttft_ms", "p99"])),
        },
        "throughput_calls_per_s": _agg(_extract(["throughput_calls_per_s"])),
        "throughput_tokens_aggregate_per_s": _agg(_extract(["throughput_tokens_aggregate_per_s"])),
        "errors_count": _agg(_extract(["errors_count"])),
        "error_summary": error_summary,
        "memory_pressure_swap_delta_mb": _agg(_extract(["memory_pressure_swap_delta_mb"])),
        "memory_pressure_swapouts_delta": _agg(_extract(["memory_pressure_swapouts_delta"])),
        "duplicate_processes": duplicate_processes,
        "gpu_watts": _agg_optional("gpu_watts"),
        "soc_watts": _agg_optional("soc_watts"),
        "tok_s_per_gpu_watt": _agg_optional("tok_s_per_watt"),
        "tok_s_per_watt": _agg_optional("tok_s_per_watt"),
        "tok_s_per_soc_watt": _agg_optional("tok_s_per_soc_watt"),
        "energy_per_token_j": _agg_optional("energy_per_token_j"),
        "output_valid_pct": _agg_optional("output_valid_pct"),
        # Worst reading across passes: a gate reads the throttled pass, not the median.
        "thermal_speed_limit": (
            int(min(v)) if (v := _extract_present("thermal_speed_limit")) else None
        ),
        "waited_nominal_s": round(sum(_extract_present("waited_nominal_s")), 1),
        "engine_rss_mb": _agg_optional("engine_rss_mb"),
        "engine_phys_footprint_mb": _agg_optional("engine_phys_footprint_mb"),
        "passes": passes,
    }


def run_burst(
    *,
    base_url: str,
    engine: str,
    model: str,
    burst_sizes: tuple[int, ...] = DEFAULT_BURST_SIZES,
    pause_between_sizes: float = DEFAULT_PAUSE_BETWEEN_SIZES,
    max_tokens: int = DEFAULT_MAX_TOKENS,
    timeout: int = DEFAULT_TIMEOUT,
    sys_msg: str | None = None,
    extra_body: dict[str, Any] | None = None,
    stream: bool = True,
    runs: int = 1,
    warmup: bool = True,
    wait_nominal_s: float = 0.0,
    engine_version: str = "",
    include_host: bool = False,
    api_key: str | None = None,
) -> dict[str, Any]:
    """Run the burst-mode benchmark over multiple burst sizes.

    Args:
        base_url: Engine OpenAI-compat base URL (e.g. ``http://127.0.0.1:8004``)
        engine: Engine name string for the output JSON (e.g. ``rapidmlx``)
        model: Model id to send in API requests
        burst_sizes: Tuple of concurrent-call counts to test (default (30, 60))
        pause_between_sizes: Seconds to sleep between size measurements (cooldown)
        max_tokens: Per-call max_tokens (default 200 — short to focus on throughput)
        timeout: Per-call HTTP timeout in seconds
        sys_msg: Override system prompt (default uses prompts.SYS_A, ~6K tokens)
        extra_body: OpenAI-compat extra_body kwargs merged into the payload.
            Useful for engine-specific options like
            ``{"chat_template_kwargs": {"enable_thinking": False}}`` to
            disable Qwen3 thinking mode, or sampler overrides.
        stream: When True (default), capture per-call TTFT from SSE stream.
        runs: Number of independent passes per burst size (default 1).
            Use 3-5 for production-grade measurements with variance reporting.
            Per-run results are stored under ``results[<size>]["passes"]``,
            and aggregate p50/min/max across passes under ``results[<size>]``.
        warmup: Run one extra pass per size first, stored apart under
            ``results[<size>]["warmup"]`` with its % deviation from the warm
            passes (``vs_warm_pct``); never pooled into the aggregate.
        wait_nominal_s: Before each pass, wait up to this many seconds for
            thermal pressure to read nominal; the wait is recorded per pass
            (``waited_nominal_s``) and summed per size. 0 disables.

    Returns:
        dict matching the burst-v1 schema, ready for ``json.dump``.

    Note on dispatch simultaneity: the ThreadPoolExecutor pool spins up
    workers as ``pool.submit()`` is called, so on a cold burst the actual
    dispatch span can be 50ms-1s for size=60-80 depending on OS scheduling.
    For sub-200ms dispatch precision, a ``threading.Barrier``-coordinated
    release would be required (planned for a future revision).
    """
    if runs < 1:
        raise ValueError(f"runs must be >= 1, got {runs}")
    if not burst_sizes:
        raise ValueError("burst_sizes must be a non-empty tuple")
    if min(burst_sizes) < 1:
        raise ValueError("burst sizes must be >= 1")

    if sys_msg is None:
        sys_msg = SYS_A

    started_at = int(time.time())
    results: dict[str, Any] = {}

    for size in burst_sizes:
        logger.info("burst size=%d starting (runs=%d)", size, runs)

        def _one_pass(run_idx: int) -> dict[str, Any]:
            thermal_wait = _wait_for_nominal(wait_nominal_s) if wait_nominal_s > 0 else {}
            pass_dict = _run_one_burst_pass(
                base_url=base_url,
                engine=engine,
                model=model,
                size=size,
                sys_msg=sys_msg,
                max_tokens=max_tokens,
                timeout=timeout,
                extra_body=extra_body,
                stream=stream,
                api_key=api_key,
            )
            pass_dict.update(thermal_wait)
            pass_dict["run_index"] = run_idx
            pass_dict["is_warmup"] = run_idx < 0
            logger.info(
                "burst size=%d %s wall=%.1fs p50=%.0fms p95=%.0fms errors=%d",
                size,
                "warmup" if run_idx < 0 else f"run={run_idx + 1}/{runs}",
                pass_dict["wall_time_s"],
                pass_dict["latency_ms"]["p50"],
                pass_dict["latency_ms"]["p95"],
                pass_dict["errors_count"],
            )
            return pass_dict

        warmup_pass: dict[str, Any] | None = None
        if warmup:
            warmup_pass = _one_pass(-1)
            if pause_between_sizes > 0:
                time.sleep(pause_between_sizes)

        pass_results: list[dict[str, Any]] = []
        for run_idx in range(runs):
            pass_results.append(_one_pass(run_idx))
            if run_idx < runs - 1 and pause_between_sizes > 0:
                time.sleep(pause_between_sizes)

        if len(pass_results) == 1:
            results[str(size)] = pass_results[0]
        else:
            results[str(size)] = _aggregate_passes(pass_results)
        if warmup_pass is not None:
            warmup_pass["vs_warm_pct"] = _compare_warmup(warmup_pass, results[str(size)])
            results[str(size)]["warmup"] = warmup_pass

        # Cooldown between sizes (let engine flush KV pool / reclaim memory)
        if size != burst_sizes[-1] and pause_between_sizes > 0:
            time.sleep(pause_between_sizes)

    finished_at = int(time.time())

    out = {
        "schema_version": SCHEMA_VERSION,
        "engine": engine,
        "model": model,
        "base_url": base_url,
        "started_at": started_at,
        "finished_at": finished_at,
        "burst_sizes": list(burst_sizes),
        "max_tokens_per_call": max_tokens,
        "system_prompt_chars": len(sys_msg),
        "extra_body": extra_body or {},
        "streaming": stream,
        "runs": runs,
        "warmup": warmup,
        "wait_nominal_s": wait_nominal_s,
        "results": results,
    }
    out.update(
        collect_run_metadata(
            engine_version=engine_version, bench_mode="burst", include_host=include_host
        )
    )
    return out


def parse_burst_sizes(value: str) -> tuple[int, ...]:
    """Parse comma-separated burst sizes string (e.g. ``"30,60,80"``).

    Each size must be in [1, MAX_BURST_SIZE] to avoid foot-gun thread
    explosions (macOS user thread limit ~10k, default ulimit -n 256).
    """
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts:
        raise ValueError("empty burst sizes")
    sizes = tuple(int(p) for p in parts)
    for s in sizes:
        if s < 1:
            raise ValueError(f"burst size must be >= 1, got {s}")
        if s > MAX_BURST_SIZE:
            raise ValueError(
                f"burst size {s} exceeds MAX_BURST_SIZE={MAX_BURST_SIZE} "
                "(macOS thread/FD limit foot-gun)"
            )
    return sizes
