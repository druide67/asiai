"""Benchmark result aggregation and winner determination."""

from __future__ import annotations

import json
import math
import statistics
from collections import defaultdict

from asiai.benchmark.output_gates import DEFAULT_MIN_VALID_PCT
from asiai.benchmark.quality_gates import summarize_sampling

# Two-sided 95% Student-t critical values by degrees of freedom (df = n-1).
# A bench run has very few samples (n=3-5), where the z=2 normal approximation
# gives a too-narrow interval; the t-quantile widens it for the real df.
_T95 = {
    1: 12.706,
    2: 4.303,
    3: 3.182,
    4: 2.776,
    5: 2.571,
    6: 2.447,
    7: 2.365,
    8: 2.306,
    9: 2.262,
    10: 2.228,
    11: 2.201,
    12: 2.179,
    13: 2.160,
    14: 2.145,
    15: 2.131,
    16: 2.120,
    17: 2.110,
    18: 2.101,
    19: 2.093,
    20: 2.086,
    21: 2.080,
    22: 2.074,
    23: 2.069,
    24: 2.064,
    25: 2.060,
    26: 2.056,
    27: 2.052,
    28: 2.048,
    29: 2.045,
    30: 2.042,
}


def _t95(df: int) -> float:
    """Two-sided 95% Student-t critical value for ``df`` degrees of freedom."""
    if df <= 0:
        return 0.0
    return _T95.get(df, 1.96)  # 1.96 = large-sample normal limit


def aggregate_results(results: list[dict]) -> dict:
    """Aggregate per-prompt results into per-engine summaries.

    Returns:
        {
            "model": str,
            "engines": {
                "engine_name": {
                    "avg_tok_s": float,
                    "std_dev_tok_s": float,
                    "runs_count": int,
                    "stability": str,          # "stable", "variable", "unstable"
                    "avg_ttft_ms": float,
                    "vram_bytes": int,
                    "thermal_level": str,
                    "prompt_results": [...]
                },
                ...
            },
            "winner": {"name": str, "tok_s_delta": str, "vram_delta": str} | None
        }
    """
    if not results:
        return {"model": "", "engines": {}, "winner": None}

    model = results[0]["model"]
    engines: dict[str, dict] = {}

    for r in results:
        name = r["engine"]
        if name not in engines:
            engines[name] = {
                "prompt_results": [],
                "vram_bytes": r.get("vram_bytes", 0),
                "thermal_level": r.get("thermal_level", ""),
            }
        engines[name]["prompt_results"].append(r)

    # Compute aggregated stats per engine
    for data in engines.values():
        _compute_stats(data["prompt_results"], data)

    # Determine winner by median tok/s (falls back to avg if single run)
    winner = _determine_winner(engines)

    return {"model": model, "engines": engines, "winner": winner}


def _group_tok_by_prompt(results: list[dict]) -> dict[str, list[float]]:
    """Positive tok/s values grouped by prompt_type (shared by the pooled
    stddev and the CI95 degrees of freedom, which must agree)."""
    by_prompt: dict[str, list[float]] = {}
    for r in results:
        pt = r.get("prompt_type", "unknown")
        tok_s = r.get("tok_per_sec", 0.0)
        if tok_s > 0:
            by_prompt.setdefault(pt, []).append(tok_s)
    return by_prompt


def _pooled_stddev(results: list[dict]) -> float:
    """Compute pooled intra-prompt standard deviation.

    Groups results by prompt_type, computes variance within each group,
    then returns sqrt(mean(variances)). This captures run-to-run noise
    without mixing in inter-prompt variance.
    """
    by_prompt = _group_tok_by_prompt(results)

    variances: list[float] = []
    for values in by_prompt.values():
        if len(values) < 2:
            continue
        mean = sum(values) / len(values)
        var = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
        variances.append(var)

    if not variances:
        return 0.0

    pooled_var = sum(variances) / len(variances)
    return round(math.sqrt(pooled_var), 2)


def _percentile(values: list[float], p: int) -> float:
    """Compute the p-th percentile using linear interpolation."""
    if not values:
        return 0.0
    sorted_v = sorted(values)
    n = len(sorted_v)
    if n == 1:
        return sorted_v[0]
    k = (p / 100) * (n - 1)
    lo = int(k)
    hi = min(lo + 1, n - 1)
    frac = k - lo
    return sorted_v[lo] + frac * (sorted_v[hi] - sorted_v[lo])


def _detect_outliers(values: list[float]) -> list[dict]:
    """Detect outliers using the IQR method.

    Returns list of {"index": int, "value": float} for values outside
    [Q1 - 1.5*IQR, Q3 + 1.5*IQR].
    """
    if len(values) < 4:
        return []
    q1 = _percentile(values, 25)
    q3 = _percentile(values, 75)
    iqr = q3 - q1
    if iqr <= 0:
        return []
    lower = q1 - 1.5 * iqr
    upper = q3 + 1.5 * iqr
    return [
        {"index": i, "value": round(v, 1)} for i, v in enumerate(values) if v < lower or v > upper
    ]


def _count_runs(results: list[dict]) -> int:
    """Count distinct run indices."""
    indices = {r.get("run_index", 0) for r in results}
    return len(indices)


def _classify_stability(avg: float, stddev: float) -> str:
    """Classify tok/s stability based on coefficient of variation."""
    if avg <= 0 or stddev <= 0:
        return "stable"
    cv = (stddev / avg) * 100
    if cv < 5:
        return "stable"
    if cv < 10:
        return "variable"
    return "unstable"


def _compute_stats(prompt_results: list[dict], data: dict) -> dict:
    """Compute aggregated statistics from raw per-run results into data dict.

    Shared between aggregate_results() (groups by engine) and
    aggregate_slots() (groups by engine+model).
    """
    pr = prompt_results
    tok_values = [p["tok_per_sec"] for p in pr if p["tok_per_sec"] > 0]
    ttft_values = [p["ttft_ms"] for p in pr if p["ttft_ms"] > 0]
    ttft_client_values = [p["ttft_client_ms"] for p in pr if p.get("ttft_client_ms", 0) > 0]
    cpu_values = [p["proc_cpu_pct"] for p in pr if p.get("proc_cpu_pct", 0) > 0]
    rss_values = [p["proc_rss_bytes"] for p in pr if p.get("proc_rss_bytes", 0) > 0]

    data["avg_tok_s"] = round(sum(tok_values) / len(tok_values), 1) if tok_values else 0.0
    data["median_tok_s"] = round(statistics.median(tok_values), 1) if tok_values else 0.0
    data["avg_ttft_ms"] = round(sum(ttft_values) / len(ttft_values), 1) if ttft_values else 0.0
    data["median_ttft_ms"] = round(statistics.median(ttft_values), 1) if ttft_values else 0.0
    data["avg_ttft_client_ms"] = (
        round(sum(ttft_client_values) / len(ttft_client_values), 1) if ttft_client_values else 0.0
    )
    data["median_ttft_client_ms"] = (
        round(statistics.median(ttft_client_values), 1) if ttft_client_values else 0.0
    )
    data["avg_proc_cpu"] = round(sum(cpu_values) / len(cpu_values), 1) if cpu_values else 0.0
    data["proc_rss_bytes"] = max(rss_values) if rss_values else 0

    tok_gen_values = [p["tokens_generated"] for p in pr if p.get("tokens_generated", 0) > 0]
    duration_values = [p["total_duration_ms"] for p in pr if p.get("total_duration_ms", 0) > 0]
    data["avg_tokens_generated"] = (
        round(sum(tok_gen_values) / len(tok_gen_values)) if tok_gen_values else 0
    )
    data["avg_total_duration_ms"] = (
        round(sum(duration_values) / len(duration_values), 1) if duration_values else 0.0
    )

    data["std_dev_tok_s"] = _pooled_stddev(pr)
    data["runs_count"] = _count_runs(pr)
    data["stability"] = _classify_stability(data["avg_tok_s"], data["std_dev_tok_s"])

    # CI95 on the mean, consistent with the POOLED stddev above: the degrees
    # of freedom are sum over prompt groups of (n_g - 1), not n - 1. With no
    # repeated runs there is no noise estimate — emit null rather than a
    # zero-width interval that fakes perfect precision.
    pooled_df = sum(len(g) - 1 for g in _group_tok_by_prompt(pr).values() if len(g) >= 2)
    if tok_values and pooled_df >= 1 and data["std_dev_tok_s"] > 0:
        n = len(tok_values)
        se = data["std_dev_tok_s"] / math.sqrt(n)
        t = _t95(pooled_df)
        data["ci95_lower"] = round(data["avg_tok_s"] - t * se, 1)
        data["ci95_upper"] = round(data["avg_tok_s"] + t * se, 1)
    else:
        data["ci95_lower"] = None
        data["ci95_upper"] = None

    data["p50_tok_s"] = data["median_tok_s"]
    data["p90_tok_s"] = round(_percentile(tok_values, 90), 1) if tok_values else 0.0
    data["p99_tok_s"] = round(_percentile(tok_values, 99), 1) if tok_values else 0.0
    data["p50_ttft_ms"] = data["median_ttft_ms"]
    data["p90_ttft_ms"] = round(_percentile(ttft_values, 90), 1) if ttft_values else 0.0
    data["p99_ttft_ms"] = round(_percentile(ttft_values, 99), 1) if ttft_values else 0.0
    data["p90_ttft_client_ms"] = (
        round(_percentile(ttft_client_values, 90), 1) if ttft_client_values else 0.0
    )
    data["outliers"] = _detect_outliers(tok_values) if tok_values else []

    # Deterministic output validity: share of timed runs whose generated text
    # is not degenerate (empty / repetition-loop / low-diversity). Engines below
    # DEFAULT_MIN_VALID_PCT are refused a ranking by _determine_winner.
    timed = [p for p in pr if p.get("tok_per_sec", 0) > 0]
    if timed:
        clean = sum(1 for p in timed if not p.get("output_degenerate", False))
        data["output_valid_pct"] = round(100.0 * clean / len(timed), 1)

    return data


def _determine_winner(engines: dict[str, dict]) -> dict | None:
    """Pick winner by median tok/s (more robust than mean) and compute deltas."""

    def _primary_tok_s(data: dict) -> float:
        """Use median when available (multi-run), fallback to avg."""
        return data.get("median_tok_s", 0.0) or data.get("avg_tok_s", 0.0)

    # Refuse to crown an engine whose output failed the deterministic validity
    # gate — fast garbage is not a win. Results without validity data (older
    # runs) are treated as rankable for back-compat.
    rankable = {
        n: d
        for n, d in engines.items()
        if d.get("output_valid_pct") is None or d["output_valid_pct"] >= DEFAULT_MIN_VALID_PCT
    }
    if len(rankable) < 2:
        return None

    ranked = sorted(rankable.items(), key=lambda x: _primary_tok_s(x[1]), reverse=True)
    best_name, best = ranked[0]
    second_name, second = ranked[1]

    best_tok = _primary_tok_s(best)
    second_tok = _primary_tok_s(second)
    if best_tok <= 0 or second_tok <= 0:
        return None

    tok_ratio = best_tok / second_tok
    if tok_ratio >= 1.5:
        tok_s_delta = f"{tok_ratio:.1f}x faster"
    else:
        tok_pct = (tok_ratio - 1) * 100
        tok_s_delta = f"+{tok_pct:.0f}% tok/s"

    vram_delta = ""
    if best["vram_bytes"] > 0 and second["vram_bytes"] > 0:
        vram_pct = ((best["vram_bytes"] - second["vram_bytes"]) / second["vram_bytes"]) * 100
        sign = "+" if vram_pct >= 0 else ""
        vram_delta = f"{sign}{vram_pct:.0f}% VRAM"

    return {"name": best_name, "tok_s_delta": tok_s_delta, "vram_delta": vram_delta}


def export_benchmark(
    raw_results: list[dict],
    report: dict,
    output_path: str,
    errors: list[str] | None = None,
) -> str:
    """Export benchmark results to a standardized JSON file.

    Args:
        raw_results: Raw per-run result dicts from BenchmarkRun.results.
        report: Aggregated report from aggregate_results().
        output_path: File path to write the JSON.
        errors: Optional run-level warnings (``BenchmarkRun.errors``).

    Returns:
        The path written to.
    """
    export = build_export_payload(raw_results, report, errors=errors)
    with open(output_path, "w") as f:
        json.dump(export, f, indent=2)

    return output_path


def _session_quality_gates(raw_results: list[dict], errors: list[str] | None) -> dict:
    """Derive session-level quality gates from measured data only.

    Thermal comes from the per-run samples; memory pressure comes from the
    MemoryWatcher alert surfaced in ``BenchmarkRun.errors``. When ``errors``
    is None (payload rebuilt without run context) the memory gate is
    *omitted* — unknown is never reported as passed.
    """
    gates: dict = {}
    order = {"nominal": 0, "fair": 1, "serious": 2, "critical": 3}
    levels = [str(r.get("thermal_level")) for r in raw_results if r.get("thermal_level")]
    if levels:
        worst = max(levels, key=lambda level: order.get(level, 0))
        speed_limits = [
            r["thermal_speed_limit"]
            for r in raw_results
            if isinstance(r.get("thermal_speed_limit"), (int, float))
            and 0 < r["thermal_speed_limit"] <= 100
        ]
        throttled = order.get(worst, 0) >= order["serious"] or (
            bool(speed_limits) and min(speed_limits) < 100
        )
        gates["thermal"] = {
            "observed": True,
            "worst_level": worst,
            "throttled": throttled,
        }
        if speed_limits:
            gates["thermal"]["min_speed_limit"] = min(speed_limits)
    if errors is not None:
        alerts = [e for e in errors if "memory pressure" in e.lower()]
        gates["memory_pressure"] = {
            "alerted": bool(alerts),
            "alert_reason": alerts[0] if alerts else "",
        }
    # Runs of one prompt on one engine and model were sent the same request.
    digested = [r for r in raw_results if r.get("text_sha256_16") is not None]
    if digested:
        try:
            body = json.loads(digested[0].get("extra_body") or "{}")
        except (TypeError, ValueError):
            body = {}
        samples = [
            (
                f"{r.get('engine', '')}/{r.get('model', '')}/{r.get('prompt_type', '')}",
                f"run {r.get('run_index', 0)}",
                r.get("text_chars") or 0,
                r["text_sha256_16"],
            )
            for r in digested
        ]
        gates["sampling"] = summarize_sampling(samples, body if isinstance(body, dict) else {})
    return gates


# A run counts as cold when the engine reported (almost) nothing from cache.
_COLD_CACHED_TOKENS = 32


def _cache_split(runs: list[dict]) -> dict | None:
    """Medians over cold and warm runs kept apart, or ``None`` when no run
    reports ``cached_tokens``. Cold prefill counts only the tokens computed."""
    cold = [r for r in runs if r.get("cached_tokens") is not None]
    if not cold:
        return None
    warm = [r for r in cold if r["cached_tokens"] > _COLD_CACHED_TOKENS]
    cold = [r for r in cold if r["cached_tokens"] <= _COLD_CACHED_TOKENS]

    def block(group: list[dict]) -> dict:
        tok = [r["tok_per_sec"] for r in group if r.get("tok_per_sec", 0) > 0]
        ttft = [r["ttft_ms"] for r in group if r.get("ttft_ms", 0) > 0]
        prefill = [
            (r.get("prompt_tokens", 0) - r["cached_tokens"]) / (r["ttft_ms"] / 1000.0)
            for r in group
            if r.get("ttft_ms", 0) >= 10 and r.get("prompt_tokens", 0) - r["cached_tokens"] > 0
        ]
        return {
            "n": len(group),
            "median_tok_s": round(statistics.median(tok), 1) if tok else None,
            "median_ttft_ms": round(statistics.median(ttft), 1) if ttft else None,
            "median_prefill_tok_s": round(statistics.median(prefill), 1) if prefill else None,
        }

    return {
        "cold": block(cold),
        "warm": block(warm),
        "unreported_n": len(runs) - len(cold) - len(warm),
    }


def build_export_payload(
    raw_results: list[dict],
    report: dict,
    errors: list[str] | None = None,
) -> dict:
    """Build the standardized session payload (export schema v2) as a dict.

    Shared by ``export_benchmark`` (writes it to a file) and the
    ``bench_runs`` session persistence, so both surfaces stay one format.

    Works for every session type: engine comparison (legacy shape, keyed by
    engine name) and model/matrix comparison (keyed by the slot label the CLI
    table uses, each entry carrying its own ``engine`` and ``model``).
    """
    from asiai import __version__

    # Extract machine info from first result
    first = raw_results[0] if raw_results else {}
    hw_chip = first.get("hw_chip", "")
    os_version = first.get("os_version", "")

    # Distinct prompt types
    prompts = sorted({r.get("prompt_type", "") for r in raw_results if r.get("prompt_type")})

    # Runs per prompt
    run_indices = {r.get("run_index", 0) for r in raw_results}
    runs_per_prompt = len(run_indices)

    # Build per-slot export. report_to_slots() unifies the legacy engine
    # report and the compare report — a model/matrix session must not export
    # an empty engines dict (that was the "unknown model / empty card" bug).
    slots = report_to_slots(report)
    session_type = report.get("session_type") or detect_session_type(slots)

    engines_export: dict[str, dict] = {}
    for data in slots:
        engine_name = slot_label(data, session_type)
        engine_data: dict = {
            "engine": data.get("engine", ""),
            "model": data.get("model", ""),
            "median_tok_s": data.get("median_tok_s", 0.0),
            "avg_tok_s": data.get("avg_tok_s", 0.0),
            "std_dev_tok_s": data.get("std_dev_tok_s", 0.0),
            "stability": data.get("stability", ""),
            "runs_count": data.get("runs_count", 1),
            "ci95": [data.get("ci95_lower", 0.0), data.get("ci95_upper", 0.0)],
            "percentiles_tok_s": {
                "p50": data.get("p50_tok_s", 0.0),
                "p90": data.get("p90_tok_s", 0.0),
                "p99": data.get("p99_tok_s", 0.0),
            },
            "median_ttft_ms": data.get("median_ttft_ms", 0.0),
            "median_ttft_client_ms": data.get("median_ttft_client_ms", 0.0),
            "percentiles_ttft_ms": {
                "p50": data.get("p50_ttft_ms", 0.0),
                "p90": data.get("p90_ttft_ms", 0.0),
                "p99": data.get("p99_ttft_ms", 0.0),
            },
            "percentiles_ttft_client_ms": {
                "p90": data.get("p90_ttft_client_ms", 0.0),
            },
            "vram_bytes": data.get("vram_bytes", 0),
        }
        # Validity gate result — the no-winner card/report must be able to
        # say WHICH engines were refused, not fabricate a gate.
        if data.get("output_valid_pct") is not None:
            engine_data["output_valid_pct"] = data["output_valid_pct"]

        # Engine version and model metadata from this slot's raw runs.
        # The slot carries them directly — filtering raw_results by engine
        # name alone would mix models in a matrix session.
        engine_results = data.get("prompt_results") or [
            r
            for r in raw_results
            if r.get("engine") == data.get("engine") and r.get("model") == data.get("model")
        ]
        if engine_results:
            er = engine_results[0]
            engine_data["engine_version"] = er.get("engine_version", "")
            engine_data["model_format"] = er.get("model_format", "")
            engine_data["model_quantization"] = er.get("model_quantization", "")

        # Power data (if available)
        power_vals = [
            r.get("power_watts", 0) for r in engine_results if r.get("power_watts", 0) > 0
        ]
        if power_vals:
            engine_data["avg_power_watts"] = round(sum(power_vals) / len(power_vals), 1)
            eff_vals = [
                r["tok_per_sec_per_watt"]
                for r in engine_results
                if r.get("tok_per_sec_per_watt", 0) > 0
            ]
            if eff_vals:
                engine_data["avg_tok_per_sec_per_watt"] = round(sum(eff_vals) / len(eff_vals), 2)

        # SoC power + energy: the honest package figure (gpu+cpu+ane+dram+dcs) and
        # its efficiency, the headline for a memory-bound decode where GPU-only
        # undercounts. avg_power_watts (GPU) is kept above as a diagnostic.
        soc_vals = [r.get("soc_watts", 0) for r in engine_results if r.get("soc_watts", 0) > 0]
        if soc_vals:
            engine_data["avg_soc_watts"] = round(sum(soc_vals) / len(soc_vals), 1)
            soc_eff = [
                r["tok_s_per_soc_watt"]
                for r in engine_results
                if r.get("tok_s_per_soc_watt", 0) > 0
            ]
            if soc_eff:
                engine_data["avg_tok_s_per_soc_watt"] = round(sum(soc_eff) / len(soc_eff), 2)
            ept_vals = [
                r["energy_per_token_j"]
                for r in engine_results
                if r.get("energy_per_token_j", 0) > 0
            ]
            if ept_vals:
                engine_data["avg_energy_per_token_j"] = round(sum(ept_vals) / len(ept_vals), 4)

        # Gated energy block (metrics_version 4): built from per-run slices,
        # exclusions visible; the avg_* above average whatever was there.
        energy, refused = _energy_block(engine_results)
        if energy is not None:
            engine_data["energy"] = energy
        if refused:
            engine_data["energy_refused"] = refused
            if refused.startswith("provenance:"):
                # The instrument is not trusted: no per-token or per-watt figure
                # may outlive the refusal in the averaged fields.
                for key in _ENERGY_DERIVED_AVERAGES:
                    engine_data.pop(key, None)

        # Outliers
        outliers = data.get("outliers", [])
        if outliers:
            engine_data["outliers"] = outliers

        # Raw per-run data (stripped to essential fields)
        engine_data["raw_runs"] = [
            {
                "run_index": r.get("run_index", 0),
                "prompt_type": r.get("prompt_type", ""),
                "tok_per_sec": r.get("tok_per_sec", 0.0),
                "ttft_ms": r.get("ttft_ms", 0.0),
                "tokens_generated": r.get("tokens_generated", 0),
                "total_duration_ms": r.get("total_duration_ms", 0.0),
                "prompt_tokens": r.get("prompt_tokens", 0),
                "cached_tokens": r.get("cached_tokens"),
                "text_chars": r.get("text_chars"),
                "reasoning_chars": r.get("reasoning_chars"),
                "text_sha256_16": r.get("text_sha256_16"),
            }
            for r in engine_results
        ]
        split = _cache_split(engine_results)
        if split:
            engine_data["cache_split"] = split

        engines_export[engine_name] = engine_data

    export = {
        "schema_version": 2,
        "asiai_version": __version__,
        "timestamp": first.get("ts", 0),
        "machine": {
            "chip": hw_chip,
            "os_version": os_version,
            "ram_gb": first.get("ram_gb", 0),
            "gpu_cores": first.get("gpu_cores", 0),
        },
        "benchmark": {
            "model": report.get("model", ""),
            "session_type": session_type,
            "runs_per_prompt": runs_per_prompt,
            "prompts": prompts,
            "context_size": first.get("context_size", 0),
            "engines": engines_export,
            "winner": report.get("winner"),
        },
    }
    quality_gates = _session_quality_gates(raw_results, errors)
    if quality_gates:
        export["quality_gates"] = quality_gates
    return export


# ---------------------------------------------------------------------------
# Cross-model / matrix comparison support
# ---------------------------------------------------------------------------


def aggregate_slots(results: list[dict]) -> list[dict]:
    """Group results by (engine, model) and compute stats per slot.

    Returns a list of slot dicts ordered by median tok/s descending.
    Each slot contains engine, model, and all aggregated stats.
    """
    if not results:
        return []

    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in results:
        key = (r.get("engine", ""), r.get("model", ""))
        groups[key].append(r)

    slots = []
    for (engine, model), runs in groups.items():
        data: dict = {
            "engine": engine,
            "model": model,
            "prompt_results": runs,
            "vram_bytes": runs[0].get("vram_bytes", 0),
            "thermal_level": runs[0].get("thermal_level", ""),
        }
        _compute_stats(runs, data)
        slots.append(data)

    return sorted(slots, key=lambda s: s.get("median_tok_s", 0), reverse=True)


def detect_session_type(slots: list[dict]) -> str:
    """Derive session type from slot data.

    Returns:
        "engine" — all slots share the same model (current behavior)
        "model"  — all slots share the same engine
        "matrix" — mixed models and engines
    """
    if not slots:
        return "engine"
    models = {s["model"] for s in slots}
    engines = {s["engine"] for s in slots}
    if len(models) == 1:
        return "engine"
    if len(engines) == 1:
        return "model"
    return "matrix"


def slot_label(slot: dict, session_type: str) -> str:
    """Display label for a slot — the same naming the CLI table uses.

    engine session → engine name (legacy shape), model session → model name,
    matrix session → "model / engine". One scheme everywhere so winner names,
    export keys and rendered labels always match.
    """
    if session_type == "model":
        return str(slot.get("model", ""))
    if session_type == "matrix":
        return f"{slot.get('model', '')} / {slot.get('engine', '')}"
    return str(slot.get("engine", ""))


def _determine_winner_slots(slots: list[dict]) -> dict | None:
    """Pick winner by median tok/s from a list of slots."""

    def _primary_tok_s(data: dict) -> float:
        return data.get("median_tok_s", 0.0) or data.get("avg_tok_s", 0.0)

    # Refuse to crown a slot whose output failed the deterministic validity gate
    # (parity with _determine_winner). Slots without validity data stay rankable.
    rankable = [
        s
        for s in slots
        if s.get("output_valid_pct") is None or s["output_valid_pct"] >= DEFAULT_MIN_VALID_PCT
    ]
    if len(rankable) < 2:
        return None

    # slots already sorted by median_tok_s desc from aggregate_slots()
    best = rankable[0]
    second = rankable[1]

    best_tok = _primary_tok_s(best)
    second_tok = _primary_tok_s(second)
    if best_tok <= 0 or second_tok <= 0:
        return None

    tok_ratio = best_tok / second_tok
    if tok_ratio >= 1.5:
        tok_s_delta = f"{tok_ratio:.1f}x faster"
    else:
        tok_pct = (tok_ratio - 1) * 100
        tok_s_delta = f"+{tok_pct:.0f}% tok/s"

    vram_delta = ""
    if best.get("vram_bytes", 0) > 0 and second.get("vram_bytes", 0) > 0:
        vram_pct = ((best["vram_bytes"] - second["vram_bytes"]) / second["vram_bytes"]) * 100
        sign = "+" if vram_pct >= 0 else ""
        vram_delta = f"{sign}{vram_pct:.0f}% VRAM"

    # Winner label follows the session-wide slot naming (not just what
    # differs between best and second): the name must match the export keys
    # and the CLI/card row labels, or the crown silently detaches.
    winner_name = slot_label(best, detect_session_type(slots))

    return {"name": winner_name, "tok_s_delta": tok_s_delta, "vram_delta": vram_delta}


def build_report(results: list[dict]) -> dict:
    """Unified report builder for all session types.

    Detects session_type from the data and returns a report with
    a "slots" list. For session_type == "engine", also populates
    legacy "model" and "engines" fields for backward compatibility.
    """
    if not results:
        return {
            "session_type": "engine",
            "slots": [],
            "winner": None,
            "model": "",
            "engines": {},
        }

    slots = aggregate_slots(results)
    session_type = detect_session_type(slots)
    winner = _determine_winner_slots(slots)

    report: dict = {
        "session_type": session_type,
        "slots": slots,
        "winner": winner,
    }

    # Backward compat: populate legacy fields for engine comparison
    if session_type == "engine":
        report["model"] = slots[0]["model"] if slots else ""
        report["engines"] = {s["engine"]: s for s in slots}

    return report


def report_to_slots(report: dict) -> list[dict]:
    """Convert any report format to a list of slot dicts.

    Works with both legacy reports (from aggregate_results) and
    new reports (from build_report). Code downstream can always
    call this to get a uniform list.
    """
    if "slots" in report:
        return report["slots"]
    # Legacy engine report: convert engines dict to slots list
    model = report.get("model", "")
    engines = report.get("engines", {})
    slots = [{"engine": name, "model": model, **stats} for name, stats in engines.items()]
    return sorted(slots, key=lambda s: s.get("median_tok_s", 0), reverse=True)


_ENERGY_REQUIRED_RAILS = frozenset({"gpu", "cpu", "dram", "dcs"})
_ENERGY_DERIVED_AVERAGES = (
    "avg_energy_per_token_j",
    "avg_tok_s_per_soc_watt",
    "avg_tok_per_sec_per_watt",
)


def _energy_block(runs: list[dict]) -> tuple[dict | None, str]:
    """Aggregate per-run IOReport slices into one publishable ``energy`` block.

    Returns ``(block, refused_reason)``: reason "" when nothing was measured,
    else prefixed ``provenance:`` / ``thermal:`` / ``not_applicable:``.
    """
    from statistics import median

    # Reasons carry their kind as a prefix; result_model routes gates on it.
    refused = [r for r in runs if r.get("energy_refused_run")]
    if refused:
        return None, f"provenance: {refused[0]['energy_refused_run']} on a run"
    measured = [r for r in runs if r.get("run_energy_joules") is not None]
    if not measured:
        return None, ""
    for r in measured:
        if (r.get("run_energy_joules") or 0) <= 0:
            # A slice of zero joules over a real window is a dead counter, not
            # a free decode. Published, it would sort first on every energy
            # column. Refuse; never let 0 stand for "measured".
            return None, "provenance: zero-energy slice on a run (counter not advancing)"
        rails = set(r.get("energy_rails") or [])
        gpu_ok = "gpu" in rails or "gpu_nj" in rails
        if not gpu_ok or not (_ENERGY_REQUIRED_RAILS - {"gpu"}) <= rails:
            return (
                None,
                f"provenance: required IOReport rail missing on a run (rails={sorted(rails)})",
            )
        if r.get("tokens_source") != "usage":
            # No token usage → no J/token can exist. Not a fault: no gate fails.
            return None, "not_applicable: token count is an estimate (tokens_source != usage)"
    # Excluded, not refused: throttled runs (joules not the engine's) and
    # sub-second windows (too coarse for the counter). Counts are published.
    included, throttled, short = [], [], []
    for r in measured:
        if 0 < (r.get("thermal_speed_limit") or 100) < 100:
            throttled.append(r)
        elif (r.get("interval_s") or 0) < 1.0:
            short.append(r)
        else:
            included.append(r)
    if not included:
        if throttled and not short:
            return None, f"thermal: all {len(measured)} measured run(s) thermally throttled"
        return None, (
            f"provenance: no usable run: {len(throttled)} thermally throttled, "
            f"{len(short)} with an energy window under 1 s"
        )

    joules = sum(r["run_energy_joules"] for r in included)
    dt = sum(r["interval_s"] for r in included)
    ept = [r["energy_per_token_j"] for r in included if r.get("energy_per_token_j") is not None]
    active = [
        r["energy_per_token_active_j"]
        for r in included
        if r.get("energy_per_token_active_j") is not None
    ]
    idles = [r["idle_soc_watts"] for r in included if r.get("idle_soc_watts") is not None]
    rails_union = sorted(set().union(*(set(r.get("energy_rails") or []) for r in included)))
    block: dict = {
        "v": 1,
        # Published base stays the five named rails until the soc5/soc7 decision
        # is taken on measurements under load; the rails list says what was read.
        "base": "soc5",
        "rails": rails_union,
        "window": "turn",
        "source": included[0].get("power_source") or "ioreport",
        "soc_watts": round(joules / dt, 2) if dt else None,
        "energy_joules": round(joules, 3),
        "tokens_source": "usage",
        "runs_included": len(included),
        "runs_excluded_thermal": len(throttled),
        "runs_excluded_short": len(short),
    }
    if ept:
        block["energy_per_token_j"] = round(median(ept), 4)
    if active:
        block["energy_per_token_active_j"] = round(median(active), 4)
    if idles:
        block["idle"] = {"kind": "loaded", "soc_watts": round(median(idles), 2)}
    conditions = {}
    for key in ("powermode", "power_supply"):
        vals = {r.get(key) for r in included if r.get(key) is not None}
        if len(vals) == 1:
            conditions[key] = vals.pop()
    limits = [r.get("thermal_speed_limit") for r in included if r.get("thermal_speed_limit")]
    if limits:
        conditions["min_speed_limit"] = min(limits)
    if conditions:
        block["conditions"] = conditions
    return block, ""
