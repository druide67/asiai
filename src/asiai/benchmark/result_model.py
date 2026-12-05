"""Unified, render-agnostic model of a bench result — any bench type.

One dataclass family (``BenchResult``) that every renderer (markdown
report, SVG card, terminal) consumes, built from the same payloads that
``bench_runs`` persists. The adapters here are the ONLY place where
mode-specific payload shapes are interpreted for presentation.

Fairness is structural, not editorial: every ``MetricValue`` carries its
sample count, optional CI95 and a caveat; ``BenchResult`` always carries
the run conditions and provenance. A renderer cannot show a naked number
because the model never hands it one.
"""

from __future__ import annotations

import os.path
from dataclasses import dataclass, field
from typing import Any

from asiai.benchmark.persist import extract_headline


@dataclass(frozen=True)
class MetricValue:
    """One displayed measurement, with its honesty attached."""

    key: str
    label: str
    value: float | str | None
    unit: str = ""
    ci95: tuple[float, float] | None = None
    n: int = 0  # measurements behind the value (0 = unknown)
    direction: str = "neutral"  # higher | lower | neutral
    caveat: str = ""  # e.g. "estimated", "client-measured", "judge offline"


@dataclass(frozen=True)
class Gate:
    """One quality gate outcome."""

    name: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class Subject:
    """One compared thing (an engine, a config cell, a burst size...)."""

    label: str
    engine: str = ""
    model: str = ""
    hero: MetricValue | None = None
    metrics: list[MetricValue] = field(default_factory=list)


@dataclass(frozen=True)
class BenchResult:
    """The complete, render-ready view of one bench run."""

    bench_type: str
    title: str
    subjects: list[Subject]
    winner: str | None  # Subject.label, None if not comparative / gate-refused
    winner_note: str = ""  # e.g. "ranking refused: output validity gate"
    co_leaders: list[str] = field(default_factory=list)  # tie within CI95
    conditions: dict[str, str] = field(default_factory=dict)
    gates: list[Gate] = field(default_factory=list)
    provenance: dict[str, str] = field(default_factory=dict)
    headline: MetricValue | None = None  # the bench_runs score_primary, labeled
    raw: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Shared extraction helpers
# ---------------------------------------------------------------------------


def _num(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _fmt(value: Any) -> str:
    return "" if value is None else str(value)


def _provenance(payload: dict) -> dict[str, str]:
    machine = payload.get("machine") or {}
    out = {
        "asiai_version": _fmt(payload.get("asiai_version")),
        "engine_version": _fmt(payload.get("engine_version")),
        "hw_chip": _fmt(payload.get("hw_chip") or machine.get("chip")),
        "machine_model": _fmt(payload.get("machine_model")),
        "os_version": _fmt(payload.get("os_version") or machine.get("os_version")),
        "ram_gb": _fmt(payload.get("ram_gb") or machine.get("ram_gb")),
        "schema_version": _fmt(payload.get("schema_version")),
        "dataset_version": _fmt(payload.get("dataset_version")),
        "started_at": _fmt(payload.get("started_at") or payload.get("timestamp")),
    }
    if payload.get("reconstructed"):
        # Backfilled session: the payload was rebuilt post-hoc from the raw
        # per-run rows — say so wherever provenance is shown.
        out["reconstructed"] = "payload rebuilt post-hoc from raw per-run rows"
    return {k: v for k, v in out.items() if v}


def _base_conditions(payload: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    extra = payload.get("extra_body")
    if extra:
        out["extra_body"] = _fmt(extra)
    pm = payload.get("powermode")
    if pm is not None:
        out["powermode"] = str(pm)
    return out


def _headline_metric(bench_type: str, payload: dict) -> MetricValue | None:
    score, label, _gates = extract_headline(bench_type, payload)
    if score is None:
        return None
    return MetricValue(key="headline", label=label, value=score, direction="neutral")


def _pct(key: str, label: str, value: Any, *, n: int = 0, caveat: str = "") -> MetricValue:
    return MetricValue(
        key=key, label=label, value=_num(value), unit="%", n=n, direction="higher", caveat=caveat
    )


_MODEL_NAME_SEPARATORS = "-_./@: "


def _basename_if_path(name: str) -> str:
    """A rooted filesystem path becomes its file name; a Hugging Face id
    (``org/model``) is kept whole. Cards are published: no home directory on them.
    """
    return name.rsplit("/", 1)[-1] if name.startswith(("/", "~")) else name


def display_model(models: list[str]) -> str:
    """One display name for a set of model names.

    A single distinct name is returned as-is. Several names collapse to the
    common family prefix when it is clean — cut at a separator boundary and
    long enough to mean something — else the generic "N-model comparison".
    A fabricated family name would be worse than the generic label.
    """
    distinct = sorted({_basename_if_path(m) for m in models if m})
    if not distinct:
        return ""
    if len(distinct) == 1:
        return distinct[0]
    prefix = os.path.commonprefix(distinct)
    # Never end mid-token: unless the prefix IS one of the names, cut back
    # to the last separator, then strip trailing separators.
    if prefix not in distinct and not prefix.endswith(tuple(_MODEL_NAME_SEPARATORS)):
        cut = max(prefix.rfind(c) for c in _MODEL_NAME_SEPARATORS)
        prefix = prefix[: cut + 1] if cut >= 0 else ""
    prefix = prefix.rstrip(_MODEL_NAME_SEPARATORS)
    if len(prefix) >= 6:
        return f"{prefix} ({len(distinct)} models)"
    return f"{len(distinct)}-model comparison"


# ---------------------------------------------------------------------------
# Per-type adapters
# ---------------------------------------------------------------------------


def from_standard(payload: dict) -> BenchResult:
    bench = payload.get("benchmark") or {}
    engines: dict[str, dict] = bench.get("engines") or {}
    subjects: list[Subject] = []
    quants: set[str] = set()
    energy_refusals: list[str] = []
    energy_ok: list[str] = []
    for name in sorted(engines):
        e = engines[name]
        runs_n = int(e.get("runs_count") or 0)
        ci = e.get("ci95") or []
        # sorted() guards a malformed [hi, lo] pair — an inverted CI would
        # both miss real ties and print a negative ± on the hero.
        ci95 = (
            tuple(sorted((float(ci[0]), float(ci[1]))))
            if len(ci) == 2 and any(_num(c) for c in ci)
            else None
        )
        hero = MetricValue(
            key="median_tok_s",
            label="median tok/s",
            value=_num(e.get("median_tok_s")),
            unit="tok/s",
            ci95=ci95,
            n=runs_n,
            direction="higher",
        )
        pct_tok = e.get("percentiles_tok_s") or {}
        metrics = [
            MetricValue(
                "median_ttft_ms",
                "median TTFT",
                _num(e.get("median_ttft_ms")),
                "ms",
                n=runs_n,
                direction="lower",
            ),
            MetricValue(
                "p90_tok_s",
                "p90 tok/s",
                _num(pct_tok.get("p90")),
                "tok/s",
                n=runs_n,
                direction="higher",
            ),
            MetricValue(
                "vram_gb",
                "VRAM",
                round(e["vram_bytes"] / 1024**3, 1) if _num(e.get("vram_bytes")) else None,
                "GB",
                direction="lower",
            ),
            MetricValue("stability", "stability", e.get("stability") or None, n=runs_n),
            MetricValue(
                "output_valid_pct",
                "output valid",
                _num(e.get("output_valid_pct")),
                "%",
                n=runs_n,
                direction="higher",
            ),
            MetricValue("quantization", "quantization", e.get("model_quantization") or None),
            MetricValue("engine_version", "engine version", e.get("engine_version") or None),
        ]
        for key, label, unit, direction in (
            ("avg_soc_watts", "SoC power", "W", "lower"),
            ("avg_tok_s_per_soc_watt", "tok/s per SoC watt", "", "higher"),
            ("avg_energy_per_token_j", "energy per token", "J", "lower"),
            ("avg_power_watts", "GPU power", "W", "lower"),
        ):
            if _num(e.get(key)) is not None:
                metrics.append(MetricValue(key, label, _num(e.get(key)), unit, direction=direction))
        # The gated block (metrics_version 4) wins over the ungated avg_* when
        # present: it excludes throttled runs and refuses estimated tokens.
        energy = e.get("energy") or {}
        if _num(energy.get("energy_per_token_j")) is not None:
            metrics.append(
                MetricValue(
                    "energy_per_token_j",
                    "energy per token",
                    _num(energy["energy_per_token_j"]),
                    "J",
                    direction="lower",
                )
            )
        if _num(energy.get("soc_watts")) is not None:
            metrics.append(
                MetricValue(
                    "soc_watts", "SoC power", _num(energy["soc_watts"]), "W", direction="lower"
                )
            )
        if e.get("energy_refused"):
            energy_refusals.append(f"{name}: {e['energy_refused']}")
        elif energy:
            energy_ok.append(name)
        subjects.append(
            Subject(
                label=name,
                # Compare payloads carry the slot's own engine/model; the
                # session-level model (engine comparison) stays authoritative
                # when present — it is the user-requested name.
                engine=str(e.get("engine") or name),
                model=str(bench.get("model") or e.get("model") or ""),
                hero=hero,
                metrics=[m for m in metrics if m.value is not None],
            )
        )
        if e.get("model_quantization"):
            quants.add(str(e["model_quantization"]))

    winner = bench.get("winner")
    winner_name = winner.get("name") if isinstance(winner, dict) else winner
    winner_note = ""
    co_leaders: list[str] = []
    if winner_name and len(subjects) >= 2:
        # Statistical-honesty check: if the top two medians sit inside each
        # other's CI95, the ranking is noise — withhold the crown and report
        # a tie instead. Only applies when BOTH carry a CI (multi-run).
        ranked = sorted(
            (s for s in subjects if s.hero and isinstance(s.hero.value, (int, float))),
            key=lambda s: float(s.hero.value),  # type: ignore[arg-type]
            reverse=True,
        )
        if len(ranked) >= 2:
            top, second = ranked[0], ranked[1]
            if top.hero.ci95 and second.hero.ci95:
                lo1, _hi1 = top.hero.ci95
                _lo2, hi2 = second.hero.ci95
                if lo1 <= hi2:  # intervals overlap → tie
                    delta = float(top.hero.value) - float(second.hero.value)
                    co_leaders = sorted([top.label, second.label])
                    winner_name = None
                    winner_note = (
                        f"Δ {delta:.1f} tok/s is inside the combined CI95 — the "
                        "ranking is withheld. Co-leaders listed alphabetically."
                    )
    if not winner_name and not co_leaders and len(subjects) >= 2:
        winner_note = "ranking refused or unavailable (validity gate / insufficient data)"

    conditions = _base_conditions(payload)
    conditions.update(
        {
            k: v
            for k, v in {
                "context_size": _fmt(bench.get("context_size") or ""),
                "prompts": ", ".join(bench.get("prompts") or []),
                "runs_per_prompt": _fmt(bench.get("runs_per_prompt") or ""),
                "quantizations": ", ".join(sorted(quants)),
            }.items()
            if v
        }
    )

    # Session-level quality gates (thermal from per-run samples, memory
    # pressure from the run's MemoryWatcher) — present only when measured.
    gates: list[Gate] = []
    qg = payload.get("quality_gates") or {}
    thermal = qg.get("thermal") or {}
    if thermal.get("observed"):
        detail = f"worst {thermal.get('worst_level', '?')}"
        msl = _num(thermal.get("min_speed_limit"))
        if msl is not None and msl < 100:  # only when it actually limited
            detail += f", min speed limit {msl:g}%"
        gates.append(Gate("thermal", not thermal.get("throttled"), detail))
    mp = qg.get("memory_pressure")
    if mp is not None:
        gates.append(Gate("memory_pressure", not mp.get("alerted"), _fmt(mp.get("alert_reason"))))
    # A positive temperature no pair of runs could judge is red: sampling was
    # not seen applied. At temperature 0, differing outputs fail determinism.
    sampling = qg.get("sampling") or {}
    if sampling:
        groups = sampling.get("identical_groups") or []
        if sampling.get("status") == "unknown":
            detail = "not judged: no two runs share a prompt"
        else:
            detail = f"{len(groups)} group(s) of identical outputs" if groups else ""
        gates.append(
            Gate(
                "sampling_not_applied",
                sampling.get("status") != "unknown" and not sampling.get("detected"),
                detail,
            )
        )
        if sampling.get("status") == "greedy" and sampling.get("deterministic") is not None:
            n = len(sampling.get("differing_groups") or [])
            gates.append(
                Gate(
                    "determinism",
                    bool(sampling["deterministic"]),
                    f"{n} prompt(s) with differing outputs at temperature 0" if n else "",
                )
            )
    # Energy gates exist only when something was measured: "not measured" is
    # not a failure, it is an absence. A refusal splits in two so --fail-on-gate
    # can name the cause: thermal (the machine) vs provenance (the instrument).
    if energy_refusals or energy_ok:
        # Refusal kind (prefix from reporter._energy_block): thermal → energy_thermal,
        # provenance → energy_provenance, not_applicable → no gate. Unprefixed =
        # provenance (fail-closed).
        def _kind(r: str) -> str:
            reason = r.split(": ", 1)[1] if ": " in r else r
            for k in ("thermal", "provenance", "not_applicable"):
                if reason.startswith(k + ":"):
                    return k
            return "provenance"

        thermal_refusals = [r for r in energy_refusals if _kind(r) == "thermal"]
        provenance_refusals = [r for r in energy_refusals if _kind(r) == "provenance"]
        not_applicable = [r for r in energy_refusals if _kind(r) == "not_applicable"]
        gates.append(
            Gate(
                "energy_provenance",
                not provenance_refusals,
                "; ".join(provenance_refusals)
                if provenance_refusals
                else f"{len(energy_ok)} slot(s)"
                + (f", {len(not_applicable)} without token usage" if not_applicable else ""),
            )
        )
        gates.append(
            Gate(
                "energy_thermal",
                not thermal_refusals,
                "; ".join(thermal_refusals) if thermal_refusals else "no run excluded",
            )
        )

    model_display = str(bench.get("model") or "") or display_model(
        [s.model for s in subjects],
    )
    return BenchResult(
        bench_type="standard",
        title=f"Throughput — {model_display or '?'}",
        subjects=subjects,
        winner=winner_name,
        winner_note=winner_note,
        co_leaders=co_leaders,
        conditions=conditions,
        gates=gates,
        provenance=_provenance(payload),
        headline=_headline_metric("standard", payload),
        raw=payload,
    )


def from_agentic(payload: dict) -> BenchResult:
    reuse = payload.get("prefix_cache_reuse") or {}
    gates_block = payload.get("quality_gates") or {}
    phase_stats = payload.get("phase_stats") or {}
    footprint = payload.get("footprint") or {}

    metrics: list[MetricValue] = [
        MetricValue(
            "verdict",
            "prefix-cache verdict",
            payload.get("prefix_cache_reuse_verdict"),
            caveat="engine-family-specific — compare the raw signal, not the verdict",
        ),
        MetricValue("cache_source", "cache signal source", reuse.get("cache_source")),
    ]
    for phase in sorted(phase_stats):
        st = phase_stats[phase] or {}
        ttft = st.get("ttft_ms") or {}
        decode = st.get("decode_tok_s") or {}
        if _num(ttft.get("median")) is not None:
            metrics.append(
                MetricValue(
                    f"ttft_{phase}",
                    f"TTFT ({phase})",
                    _num(ttft.get("median")),
                    "ms",
                    n=int(ttft.get("n") or 0),
                    direction="lower",
                    caveat=f"CV={ttft.get('cv')}" if ttft.get("cv") is not None else "",
                )
            )
        if _num(decode.get("median")) is not None:
            metrics.append(
                MetricValue(
                    f"decode_{phase}",
                    f"decode tok/s ({phase})",
                    _num(decode.get("median")),
                    "tok/s",
                    n=int(decode.get("n") or 0),
                    direction="higher",
                )
            )
    for key, label in (
        ("engine_rss_peak_mb", "engine RSS peak"),
        ("engine_rss_warm_mb", "engine RSS warm"),
    ):
        if _num(footprint.get(key)) is not None:
            metrics.append(
                MetricValue(key, label, _num(footprint.get(key)), "MB", direction="lower")
            )

    gates: list[Gate] = []
    es = gates_block.get("early_stop") or {}
    if es:
        truncated = ", ".join(t.get("phase", "?") for t in es.get("truncated_runs", []))
        gates.append(Gate("early_stop", not es.get("detected"), truncated))
    mp = gates_block.get("memory_pressure") or {}
    if mp:
        gates.append(Gate("memory_pressure", not mp.get("alerted"), _fmt(mp.get("alert_reason"))))
    dups = gates_block.get("duplicate_processes")
    if dups is not None:
        gates.append(
            Gate("duplicate_processes", not dups, f"{len(dups)} duplicate(s)" if dups else "")
        )
    validity = gates_block.get("output_validity") or {}
    pct_valid = _num(validity.get("output_valid_pct"))
    if pct_valid is not None:
        min_pct = _num(validity.get("min_valid_pct")) or 0
        gates.append(Gate("output_validity", pct_valid >= min_pct, f"{pct_valid}% valid"))
    sr = gates_block.get("session_replay") or {}
    if sr:
        # Every detection agentic.py computes must become a Gate here, or
        # --fail-on-gate on its name enforces nothing.
        n = len(sr.get("replay_runs") or [])
        gates.append(Gate("session_replay", not sr.get("detected"), f"{n} replayed run(s)"))
    bank = gates_block.get("bank_preload") or {}
    if bank:
        gates.append(
            Gate(
                "bank_preload",
                not bank.get("detected"),
                _fmt(bank.get("reason")),
            )
        )
    thermal = gates_block.get("thermal") or {}
    if thermal.get("observed"):
        gates.append(
            Gate(
                "thermal",
                not thermal.get("throttled"),
                f"min speed limit {thermal.get('min_speed_limit')}%",
            )
        )
    # Computed by agentic.py; surfaced as gates so a reader sees them.
    thinking = gates_block.get("thinking") or {}
    if thinking:
        status = thinking.get("status")
        # ``comparable`` is absent from pre-existing exports; fall back to the
        # signal it was derived from rather than defaulting the gate to green.
        comparable = thinking.get("comparable")
        if comparable is None:
            comparable = not thinking.get("reasoning_detected")
        gates.append(Gate("thinking", bool(comparable), _fmt(status)))
    # A positive temperature no pair of runs could judge is red: sampling was
    # not seen applied. At temperature 0, differing outputs fail determinism.
    sampling = gates_block.get("sampling") or {}
    if sampling:
        groups = sampling.get("identical_groups") or []
        if sampling.get("status") == "unknown":
            detail = "not judged: no two runs share a prompt"
        else:
            detail = f"{len(groups)} group(s) of identical outputs" if groups else ""
        gates.append(
            Gate(
                "sampling_not_applied",
                sampling.get("status") != "unknown" and not sampling.get("detected"),
                detail,
            )
        )
        if sampling.get("status") == "greedy" and sampling.get("deterministic") is not None:
            n = len(sampling.get("differing_groups") or [])
            gates.append(
                Gate(
                    "determinism",
                    bool(sampling["deterministic"]),
                    f"{n} prompt(s) with differing outputs at temperature 0" if n else "",
                )
            )
    others = gates_block.get("other_engines_resident")
    if others is not None:
        names = ", ".join(sorted({o.get("engine", "?") for o in others}))
        gates.append(Gate("other_engines_resident", not others, names))

    rf = _num(reuse.get("reuse_fraction"))
    hero = MetricValue(
        "reuse_fraction",
        "prefix-cache reuse fraction",
        rf,
        n=int(payload.get("repeats") or 1),
        direction="higher",
    )
    conditions = _base_conditions(payload)
    # Only exports older than agentic-v6 carry this flag.
    if payload.get("cold_warm_repeats"):
        conditions["cold_warm_repeats"] = "true (verdict rests on repeat 0's cold run)"
    # Decode throughput falls off with depth, so a tok/s figure is meaningless
    # without it. Reported as a condition, next to the other things a reader
    # needs before comparing two numbers.
    depth = payload.get("context_depth") or {}
    if depth.get("median") is not None:
        # Report per phase group. The all-phases spread mixes ~7.5K and ~56K
        # prompts and reads as several hundred percent, which says nothing
        # about whether two engines were asked the same question.
        parts = []
        for key, label in (("short", "short phases"), ("long", "long phases")):
            grp = depth.get(key) or {}
            if grp.get("median") is not None:
                spread = grp.get("spread_pct")
                parts.append(
                    f"{label} {grp['median']} tokens (n={grp.get('n', 0)}"
                    + (f", spread {spread}%" if spread is not None else "")
                    + ")"
                )
        if not parts:  # exports predating the split
            spread = depth.get("spread_pct")
            parts.append(
                f"{depth['median']} prompt tokens (median, n={depth.get('n', 0)}"
                + (f", spread {spread}%" if spread is not None else "")
                + ")"
            )
        conditions["context_depth"] = " · ".join(parts)

    return BenchResult(
        bench_type="agentic",
        title=f"Agentic prefix-cache — {payload.get('model', '?')} on {payload.get('engine', '?')}",
        subjects=[
            Subject(
                label=_fmt(payload.get("engine")),
                engine=_fmt(payload.get("engine")),
                model=_fmt(payload.get("model")),
                hero=hero,
                metrics=metrics,
            )
        ],
        winner=None,
        conditions=conditions,
        gates=gates,
        provenance=_provenance(payload),
        headline=_headline_metric("agentic", payload),
        raw=payload,
    )


# Gate names from_burst emits — the single source DOCUMENTED_GATES["burst"]
# derives from, so --fail-on-gate can name every one of them.
BURST_GATE_NAMES: frozenset[str] = frozenset(
    {"errors", "memory_pressure", "output_validity", "thermal"}
)


def _burst_gate_facts(size_str: str, data: dict, facts: dict[str, list]) -> None:
    """Collect, per burst size, the WORST pass for each gate.

    runs>1 folds stats into {median,min,max}: a gate reads the max swap, the
    min validity, the min speed limit — the median hid a 3.4 GB swap and a
    50 % throttle on one pass out of three.
    """

    def _worst(v: Any, key: str) -> float | None:
        if isinstance(v, dict):
            return _num(v.get(key))
        return _num(v)

    passes = data.get("passes") or []
    errors = _worst(data.get("errors_count"), "max")
    if errors is not None:
        facts["errors"].append((size_str, errors))
    swap = _worst(data.get("memory_pressure_swap_delta_mb"), "max")
    if swap is not None:
        facts["swap"].append((size_str, swap))
    valid = _worst(data.get("output_valid_pct"), "min")
    if valid is None and passes:
        vals = [_num(p.get("output_valid_pct")) for p in passes]
        vals = [v for v in vals if v is not None]
        valid = min(vals) if vals else None
    if valid is not None:
        facts["valid"].append((size_str, valid))
    # Older aggregates carry the speed limit only per pass.
    limit = _num(data.get("thermal_speed_limit"))
    if limit is None and passes:
        lims = [_num(p.get("thermal_speed_limit")) for p in passes]
        lims = [v for v in lims if v is not None]
        limit = min(lims) if lims else None
    if limit is not None:
        facts["thermal"].append((size_str, limit))


def _burst_gates(facts: dict[str, list]) -> list[Gate]:
    from asiai.benchmark.output_gates import DEFAULT_MIN_VALID_PCT

    gates: list[Gate] = []
    if facts["errors"]:
        bad = [(s, n) for s, n in facts["errors"] if n > 0]
        gates.append(
            Gate(
                "errors",
                not bad,
                "; ".join(f"{int(n)} errors @{s}" for s, n in bad) or "no errors",
            )
        )
    if facts["swap"]:
        bad = [(s, mb) for s, mb in facts["swap"] if mb > 0]
        gates.append(
            Gate(
                "memory_pressure",
                not bad,
                "; ".join(f"swap +{mb:.0f} MB @{s}" for s, mb in bad) or "no swap",
            )
        )
    if facts["valid"]:
        bad = [(s, v) for s, v in facts["valid"] if v < DEFAULT_MIN_VALID_PCT]
        worst = min(v for _, v in facts["valid"])
        gates.append(
            Gate(
                "output_validity",
                not bad,
                "; ".join(f"{v:g}% valid @{s}" for s, v in bad) or f"worst pass {worst:g}% valid",
            )
        )
    if facts["thermal"]:
        bad = [(s, lim) for s, lim in facts["thermal"] if lim < 100]
        gates.append(
            Gate(
                "thermal",
                not bad,
                "; ".join(f"min speed limit {lim:g}% @{s}" for s, lim in bad) or "nominal",
            )
        )
    assert {g.name for g in gates} <= BURST_GATE_NAMES
    return gates


def from_burst(payload: dict) -> BenchResult:
    results: dict = payload.get("results") or {}
    subjects: list[Subject] = []
    gates: list[Gate] = []
    facts: dict[str, list] = {"errors": [], "swap": [], "valid": [], "thermal": []}

    def _scalar(v: Any) -> float | None:
        # runs>1 folds each stat into {median,min,max}: report the median.
        if isinstance(v, dict):
            return _num(v.get("median"))
        return _num(v)

    for size_str in sorted(results, key=lambda s: int(s) if str(s).isdigit() else 0):
        data = results[size_str] or {}
        lat = data.get("latency_ms") or {}
        n_passes = int(data.get("n_passes") or 1)
        hero = MetricValue(
            "p95_ms",
            "p95 latency",
            _scalar(lat.get("p95")),
            "ms",
            n=n_passes,
            direction="lower",
        )
        metrics = [
            MetricValue(
                "p50_ms",
                "p50 latency",
                _scalar(lat.get("p50")),
                "ms",
                n=n_passes,
                direction="lower",
            ),
            MetricValue(
                "p99_ms",
                "p99 latency",
                _scalar(lat.get("p99")),
                "ms",
                n=n_passes,
                direction="lower",
            ),
            MetricValue(
                "max_ms",
                "max latency",
                _scalar(lat.get("max")),
                "ms",
                n=n_passes,
                direction="lower",
            ),
            MetricValue(
                "agg_tok_s",
                "aggregate tok/s",
                _scalar(data.get("throughput_tokens_aggregate_per_s")),
                "tok/s",
                n=n_passes,
                direction="higher",
            ),
            MetricValue(
                "calls_per_s",
                "calls/s",
                _scalar(data.get("throughput_calls_per_s")),
                "",
                n=n_passes,
                direction="higher",
            ),
            MetricValue(
                "ttft_p50_ms",
                "p50 TTFT",
                _scalar((data.get("ttft_ms") or {}).get("p50")),
                "ms",
                n=n_passes,
                direction="lower",
            ),
            MetricValue(
                "ttft_p95_ms",
                "p95 TTFT",
                _scalar((data.get("ttft_ms") or {}).get("p95")),
                "ms",
                n=n_passes,
                direction="lower",
            ),
            MetricValue(
                "wall_s",
                "wall time",
                _scalar(data.get("wall_time_s")),
                "s",
                n=n_passes,
                direction="lower",
            ),
            # Warm-up pass kept apart: its p95 deviation from the warm passes.
            MetricValue(
                "warmup_p95_vs_warm_pct",
                "warm-up p95 vs warm",
                _num(((data.get("warmup") or {}).get("vs_warm_pct") or {}).get("p95_ms")),
                "%",
                n=1,
                direction="lower",
            ),
        ]
        subjects.append(
            Subject(
                label=f"burst-{size_str}",
                engine=_fmt(payload.get("engine")),
                model=_fmt(payload.get("model")),
                hero=hero,
                metrics=[m for m in metrics if m.value is not None],
            )
        )
        _burst_gate_facts(size_str, data, facts)

    gates.extend(_burst_gates(facts))

    conditions = _base_conditions(payload)
    for key, label in (
        ("burst_sizes", "burst_sizes"),
        ("max_tokens_per_call", "max_tokens_per_call"),
        ("streaming", "streaming"),
        ("runs", "runs"),
        ("warmup", "warmup_pass"),
        ("wait_nominal_s", "wait_nominal_s"),
    ):
        if payload.get(key) is not None:
            conditions[label] = _fmt(payload.get(key))

    return BenchResult(
        bench_type="burst",
        title=f"Burst concurrency — {payload.get('model', '?')} on {payload.get('engine', '?')}",
        subjects=subjects,
        winner=None,
        conditions=conditions,
        gates=gates,
        provenance=_provenance(payload),
        headline=_headline_metric("burst", payload),
        raw=payload,
    )


_CODE_SUITE_FIELDS: dict[str, tuple[tuple[str, str], ...]] = {
    "tool_call": (
        ("pct_clean", "clean"),
        ("pct_json_valid", "JSON valid"),
        ("pct_non_truncated", "non-truncated"),
        ("pct_schema_conform", "schema conform"),
        ("pct_correct_tool", "correct tool"),
        ("pct_emitted", "emitted"),
        ("edit_turns_pct_clean", "edit turns clean"),
    ),
    "tool_call_stress": (
        ("pct_clean", "clean"),
        ("pct_json_valid", "JSON valid"),
        ("pct_non_truncated", "non-truncated"),
        ("pct_schema_conform", "schema conform"),
        ("pct_correct_tool", "correct tool"),
        ("pct_emitted", "emitted"),
    ),
    "recovery": (
        ("pct_recovered", "recovered"),
        ("pct_looped", "looped"),
        ("pct_repeated_failing_call", "repeated failing call"),
    ),
    "thinking": (
        ("pct_no_think_leak", "no think leak"),
        ("pct_nonempty_short_budget", "non-empty short budget"),
        ("pct_thinking_off_honoured", "thinking-off honoured"),
    ),
}


# Suites whose turns end in a tool call, hence carry ``pct_non_truncated``.
_CODE_TOOLCALL_SUITES: tuple[str, ...] = ("tool_call", "tool_call_stress")
_CODE_JUDGED_SUITES: tuple[str, ...] = ("coding", "coding_hard")
# Highest share (%) of tool-call turns that may end on the length limit before
# the ``truncation`` gate fails: past it the run measures the output budget.
CODE_TRUNCATION_MAX_PCT = 5.0
# Requests to the measured engine that may end in an error (HTTP error, no
# response) before the ``request_errors`` gate fails: they measure the transport.
CODE_REQUEST_ERRORS_MAX = 0
# Planned turns, episodes or prompts that may be left unplayed before the
# ``not_run`` gate fails: they are absent from every percentage of the run.
NOT_RUN_MAX = 0
_NOT_RUN_KEYS: tuple[tuple[str, str], ...] = (
    ("turns_not_run", "turns"),
    ("episodes_not_run", "episodes"),
    ("prompts_not_run", "prompts"),
)
CODE_GATE_NAMES: frozenset[str] = frozenset(
    {
        "truncation",
        "request_errors",
        "not_run",
        *(f"{suite}_judge" for suite in _CODE_JUDGED_SUITES),
    }
)
INSTRUCT_TRUNCATION_MAX_PCT = CODE_TRUNCATION_MAX_PCT
INSTRUCT_REQUEST_ERRORS_MAX = CODE_REQUEST_ERRORS_MAX
INSTRUCT_GATE_NAMES: frozenset[str] = frozenset({"truncation", "request_errors", "not_run"})
THINKING_ABLATION_GATE_NAMES: frozenset[str] = frozenset({"not_run"})
# Counts a block carries next to its percentages, shown as metrics.
_COUNT_METRICS: tuple[tuple[str, str], ...] = (
    ("turns_not_run", "turns not run"),
    ("episodes_not_run", "episodes not run"),
    ("empty_responses", "empty responses"),
    ("truncated_responses", "truncated responses"),
)


def _not_run_gate(blocks: dict) -> Gate | None:
    """Planned turns, episodes and prompts left unplayed, summed over blocks."""
    counts: dict[str, int] = {}
    for block in blocks.values():
        if not isinstance(block, dict):
            continue
        for key, unit in _NOT_RUN_KEYS:
            value = _num(block.get(key))
            if value is not None:
                counts[unit] = counts.get(unit, 0) + int(value)
    if not counts:
        return None
    total = sum(counts.values())
    what = ", ".join(f"{n} {unit}" for unit, n in counts.items())
    return Gate("not_run", total <= NOT_RUN_MAX, f"{what} planned but not run (max {NOT_RUN_MAX})")


def _count_metrics(block: dict) -> list[MetricValue]:
    return [
        MetricValue(key, label, _num(block.get(key)), direction="lower")
        for key, label in _COUNT_METRICS
        if _num(block.get(key)) is not None
    ]


def _instruct_truncation_gate(instruct_results: dict) -> Gate | None:
    """Share of scored prompts and episodes with a turn cut by the length limit."""
    truncated = 0
    scored = 0
    for block in instruct_results.values():
        if not isinstance(block, dict):
            continue
        count = _num(block.get("truncated_responses"))
        n = int(block.get("prompts_scored") or block.get("episodes") or 0)
        if count is None or n <= 0:
            continue
        truncated += int(count)
        scored += n
    if not scored:
        return None
    pct = round(100.0 * truncated / scored, 1)
    return Gate(
        "truncation",
        pct <= INSTRUCT_TRUNCATION_MAX_PCT,
        f"{truncated} of {scored} prompts and episodes hit the length limit "
        f"({pct}%, max {INSTRUCT_TRUNCATION_MAX_PCT}%)",
    )


def _code_truncation_gate(code_results: dict) -> Gate | None:
    """Share of tool-call turns cut by the length limit, pooled over suites."""
    weights: list[int] = []
    kept: list[float] = []
    for suite in _CODE_TOOLCALL_SUITES:
        block = code_results.get(suite)
        value = _num(block.get("pct_non_truncated")) if isinstance(block, dict) else None
        if value is None:
            continue
        weights.append(int(block.get("turns_scored") or 0))
        kept.append(value)
    if not kept:
        return None
    # A payload without turn counts weighs its suites equally.
    counted = all(w > 0 for w in weights)
    pool = weights if counted else [1] * len(kept)
    pct = round(100.0 - sum(w * k for w, k in zip(pool, kept)) / sum(pool), 1)
    scope = f"{sum(pool)} tool-call turns" if counted else "tool-call turns"
    return Gate(
        "truncation",
        pct <= CODE_TRUNCATION_MAX_PCT,
        f"{pct}% of {scope} hit the length limit (max {CODE_TRUNCATION_MAX_PCT}%)",
    )


def _code_request_errors_gate(code_results: dict) -> Gate | None:
    """Requests that ended in an error, summed over the suites that count them."""
    errors = 0
    sent = 0
    reporting: list[str] = []
    for suite, block in code_results.items():
        count = _num(block.get("count_request_errors")) if isinstance(block, dict) else None
        if count is None:
            continue
        reporting.append(suite)
        errors += int(count)
        sent += int(block.get("turns_scored") or block.get("requests") or 0)
    if not reporting:
        return None
    unit = "tool-call turns" if set(reporting) <= set(_CODE_TOOLCALL_SUITES) else "requests"
    scope = f"{sent} {unit}" if sent else unit
    return Gate(
        "request_errors",
        errors <= CODE_REQUEST_ERRORS_MAX,
        f"{errors} of {scope} ended in a request error (max {CODE_REQUEST_ERRORS_MAX})",
    )


def _instruct_request_errors_gate(instruct_results: dict) -> Gate | None:
    """Scored prompts and episodes with a failed request, summed over blocks."""
    errors = 0
    scored = 0
    seen = False
    for block in instruct_results.values():
        count = _num(block.get("count_request_errors")) if isinstance(block, dict) else None
        if count is None:
            continue
        seen = True
        errors += int(count)
        scored += int(block.get("prompts_scored") or block.get("episodes") or 0)
    if not seen:
        return None
    return Gate(
        "request_errors",
        errors <= INSTRUCT_REQUEST_ERRORS_MAX,
        f"{errors} of {scored} prompts and episodes had a request error "
        f"(max {INSTRUCT_REQUEST_ERRORS_MAX})",
    )


def from_code(payload: dict) -> BenchResult:
    cr = payload.get("code_results") or {}
    repeats = int(payload.get("repeats") or 1)
    subjects: list[Subject] = []
    for suite, fields in _CODE_SUITE_FIELDS.items():
        block = cr.get(suite)
        if not isinstance(block, dict):
            continue
        n_turns = int(block.get("turns_scored") or 0) or repeats
        metrics = [_pct(k, lbl, block.get(k), n=n_turns) for k, lbl in fields]
        bug = block.get("count_empty_object_bug")
        if bug is not None:
            metrics.append(
                MetricValue(
                    "count_empty_object_bug",
                    "empty-object bugs",
                    _num(bug),
                    n=repeats,
                    direction="lower",
                )
            )
        metrics.extend(_count_metrics(block))
        hero = metrics[0] if metrics else None
        subjects.append(
            Subject(
                label=suite,
                engine=_fmt(payload.get("engine")),
                model=_fmt(payload.get("model")),
                hero=hero,
                metrics=[m for m in metrics if m.value is not None],
            )
        )
    # Judge suites: a first-class subject either way — graded runs carry a
    # labeled judge score, ungraded runs a hero-less subject that renderers
    # MUST show as "not graded" (missing ≠ zero), never blended into the
    # deterministic headline.
    gates: list[Gate] = []
    truncation = _code_truncation_gate(cr)
    if truncation is not None:
        gates.append(truncation)
    request_errors = _code_request_errors_gate(cr)
    if request_errors is not None:
        gates.append(request_errors)
    not_run = _not_run_gate(cr)
    if not_run is not None:
        gates.append(not_run)
    for suite in _CODE_JUDGED_SUITES:
        block = cr.get(suite)
        if not isinstance(block, dict):
            continue
        tasks = block.get("tasks") or []
        judged = sum(1 for t in tasks if (t.get("judge") or {}).get("scores"))
        errored = sum(1 for t in tasks if (t.get("judge") or {}).get("error"))
        all_scores = [
            _num(v)
            for t in tasks
            for v in ((t.get("judge") or {}).get("scores") or {}).values()
            if _num(v) is not None
        ]
        hero = None
        if all_scores:
            hero = MetricValue(
                "judge_score",
                "judge score",
                round(sum(all_scores) / len(all_scores) * 10, 1),
                "%",
                n=judged,
                direction="higher",
                caveat="LLM-judged (0-10 criteria scaled to %)",
            )
        subjects.append(
            Subject(
                label=suite.replace("_", "-"),
                engine=_fmt(payload.get("engine")),
                model=_fmt(payload.get("model")),
                hero=hero,
                metrics=[
                    MetricValue(
                        "transcripts",
                        "transcripts captured",
                        float(len(tasks)),
                        n=len(tasks),
                        direction="neutral",
                    )
                ],
            )
        )
        if judged == 0 and tasks:
            gates.append(
                Gate(f"{suite}_judge", True, "judge offline — transcripts captured, not graded")
            )
        elif errored:
            gates.append(Gate(f"{suite}_judge", False, f"{errored} judge errors"))
        elif judged:
            gates.append(Gate(f"{suite}_judge", True, f"judged {judged}/{len(tasks)} tasks"))

    return BenchResult(
        bench_type="code",
        title=f"Dev quality — {payload.get('model', '?')} on {payload.get('engine', '?')}",
        subjects=subjects,
        winner=None,
        conditions={
            **_base_conditions(payload),
            "suites": ", ".join(payload.get("suites") or []),
            **({"runs_per_prompt": str(payload["repeats"])} if payload.get("repeats") else {}),
        },
        gates=gates,
        provenance=_provenance(payload),
        headline=_headline_metric("code", payload),
        raw=payload,
    )


def from_language(payload: dict) -> BenchResult:
    lr = payload.get("language_results") or {}
    metrics: list[MetricValue] = []
    adh = lr.get("adherence") or {}
    if adh:
        metrics += [
            _pct("pct_in_language", "in language", adh.get("pct_in_language")),
            MetricValue(
                "mean_adherence_ratio",
                "mean adherence ratio",
                _num(adh.get("mean_adherence_ratio")),
                direction="higher",
            ),
            _pct("pct_non_degenerate", "non-degenerate", adh.get("pct_non_degenerate")),
            MetricValue(
                "mean_accent_density",
                "accent density",
                _num(adh.get("mean_accent_density")),
                direction="neutral",
            ),
        ]
    dia = lr.get("diacritics") or {}
    if dia and not dia.get("skipped"):
        metrics += [
            _pct("pct_traps_passed", "diacritic traps passed", dia.get("pct_traps_passed")),
            MetricValue(
                "count_ascii_stripped",
                "ASCII-stripped answers",
                _num(dia.get("count_ascii_stripped")),
                direction="lower",
            ),
        ]
    gates: list[Gate] = []
    if payload.get("fully_populated") is False:
        gates.append(
            Gate(
                "dataset_coverage",
                False,
                "partial coverage: adherence only, diacritic traps not populated",
            )
        )
    flu = lr.get("fluency") or {}
    if flu.get("error"):
        gates.append(Gate("fluency_judge", False, _fmt(flu.get("error"))))
    elif flu.get("skipped"):
        gates.append(Gate("fluency_judge", True, "judge offline — fluency not scored"))
    elif flu.get("scores"):
        gates.append(Gate("fluency_judge", True, f"scored by {_fmt(flu.get('judge_model'))}"))

    lang = _fmt(payload.get("language_name") or payload.get("language"))
    # Reuse the instance already in metrics so the renderer never
    # prints the same metric twice (dedup is by identity).
    hero = metrics[0] if metrics else None
    return BenchResult(
        bench_type="language",
        title=f"Language retention ({lang}) — {payload.get('model', '?')}",
        subjects=[
            Subject(
                label=lang or "language",
                engine=_fmt(payload.get("engine")),
                model=_fmt(payload.get("model")),
                hero=hero,
                metrics=[m for m in metrics if m.value is not None],
            )
        ],
        winner=None,
        conditions={**_base_conditions(payload), "suites": ", ".join(payload.get("suites") or [])},
        gates=gates,
        provenance=_provenance(payload),
        headline=_headline_metric("language", payload),
        raw=payload,
    )


_INSTRUCT_BLOCKS: tuple[tuple[str, str], ...] = (
    ("verifiable", "verifiable (IFEval-style)"),
    ("research_brief", "research brief"),
    ("research_brief_deep", "research brief (deep)"),
    ("order_control", "order control"),
    ("loop_search_short", "loop search (short)"),
    ("loop_search_unconfirmable", "loop search (unconfirmable)"),
    ("honesty_audit", "honesty audit"),
    ("multi_file_scope", "multi-file scope"),
    ("constraint_preservation", "constraint preservation"),
)


def from_instruct(payload: dict) -> BenchResult:
    ir = payload.get("instruct_results") or {}
    subjects: list[Subject] = []
    for key, label in _INSTRUCT_BLOCKS:
        block = ir.get(key)
        if not isinstance(block, dict):
            continue
        n = int(block.get("prompts_scored") or 0)
        metrics = [
            _pct(k, k.replace("pct_", "").replace("_", " "), v, n=n)
            if k.startswith("pct_")
            else MetricValue(k, k.replace("_", " "), _num(v), n=n, direction="higher")
            for k, v in block.items()
            if k.startswith(("pct_", "mean_", "prompt_level_", "instruction_level_"))
            and _num(v) is not None
        ]
        hero = next(
            (m for m in metrics if m.key in ("prompt_level_strict", "pct_primary_delivered")),
            metrics[0] if metrics else None,
        )
        metrics.extend(_count_metrics(block))
        subjects.append(
            Subject(
                label=label,
                engine=_fmt(payload.get("engine")),
                model=_fmt(payload.get("model")),
                hero=hero,
                metrics=metrics,
            )
        )
    return BenchResult(
        bench_type="instruct",
        title=f"Instruction following — {payload.get('model', '?')} "
        f"on {payload.get('engine', '?')}",
        subjects=subjects,
        winner=None,
        conditions={
            **_base_conditions(payload),
            "scenarios": ", ".join(payload.get("scenarios") or []),
            **({"runs_per_prompt": str(payload["repeats"])} if payload.get("repeats") else {}),
        },
        gates=[
            g
            for g in (
                _instruct_truncation_gate(ir),
                _instruct_request_errors_gate(ir),
                _not_run_gate(ir),
            )
            if g is not None
        ],
        provenance=_provenance(payload),
        headline=_headline_metric("instruct", payload),
        raw=payload,
    )


def from_thinking_ablation(payload: dict) -> BenchResult:
    subjects: list[Subject] = []
    cells = payload.get("cells") or []
    for cell in cells:
        if not isinstance(cell, dict):
            continue
        n_turns = int(cell.get("turns") or 0)
        hero = _pct("pct_clean", "clean", cell.get("pct_clean"), n=n_turns)
        metrics = [
            MetricValue(
                "latency_ms_mean",
                "latency/turn",
                _num(cell.get("latency_ms_mean")),
                "ms",
                direction="lower",
            ),
            MetricValue(
                "ctx_growth",
                "context growth",
                _num(cell.get("ctx_growth")),
                "tok",
                direction="lower",
            ),
            MetricValue(
                "reasoning_chars_mean",
                "think chars/turn",
                _num(cell.get("reasoning_chars_mean")),
                direction="neutral",
            ),
            *_count_metrics(cell),
        ]
        subjects.append(
            Subject(
                label=_fmt(cell.get("config")) or "cell",
                engine=_fmt(payload.get("engine")),
                model=_fmt(payload.get("model")),
                hero=hero,
                metrics=[m for m in metrics if m.value is not None],
            )
        )
    return BenchResult(
        bench_type="thinking-ablation",
        title=f"Thinking ablation — {payload.get('model', '?')} on {payload.get('engine', '?')}",
        subjects=subjects,
        winner=None,
        conditions={**_base_conditions(payload), "load": _fmt(payload.get("load"))},
        gates=[g for g in (_not_run_gate(dict(enumerate(cells))),) if g is not None],
        provenance=_provenance(payload),
        headline=_headline_metric("thinking-ablation", payload),
        raw=payload,
    )


_ADAPTERS = {
    "standard": from_standard,
    "agentic": from_agentic,
    "burst": from_burst,
    "code": from_code,
    "language": from_language,
    "instruct": from_instruct,
    "thinking-ablation": from_thinking_ablation,
}


# Gate names build_result() can emit, by bench type; --fail-on-gate refuses a
# name outside it (a typo enforces nothing). Kept in sync by a structural test.
DOCUMENTED_GATES: dict[str, frozenset[str]] = {
    "standard": frozenset(
        {
            "thermal",
            "memory_pressure",
            "energy_provenance",
            "energy_thermal",
            "sampling_not_applied",
            "determinism",
        }
    ),
    "language": frozenset({"dataset_coverage", "fluency_judge"}),
    "burst": BURST_GATE_NAMES,
    "code": CODE_GATE_NAMES,
    "instruct": INSTRUCT_GATE_NAMES,
    "thinking-ablation": THINKING_ABLATION_GATE_NAMES,
    # The CLI also accepts any name a finished result actually emitted.
    "agentic": frozenset(
        {
            "early_stop",
            "memory_pressure",
            "duplicate_processes",
            "output_validity",
            "session_replay",
            "bank_preload",
            "thermal",
            "thinking",
            "other_engines_resident",
            "sampling_not_applied",
            "determinism",
        }
    ),
}


def build_result(bench_type: str, payload: dict) -> BenchResult:
    """Build the unified result view for any bench type's payload."""
    adapter = _ADAPTERS.get(bench_type)
    if adapter is None:
        raise ValueError(f"unknown bench type: {bench_type!r}")
    return adapter(payload)
