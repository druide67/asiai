"""CLI entry point for asiai."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from importlib.metadata import entry_points

from asiai import __version__

PLUGIN_API_VERSION: int = 1
"""Major version of the asiai sub-CLI plugin contract offered by this release."""


def _load_subcommand_plugins(
    subparsers: argparse._SubParsersAction,
    plugin_commands: dict,
) -> None:
    """Discover and register sub-CLI plugins from the asiai.subcommands entry-point group.

    Each plugin exposes a ``register(subparsers, commands)`` callable that adds its
    own argparse subparsers and populates *plugin_commands* with its handlers.
    Failures are non-fatal: a broken plugin is logged to stderr but never crashes asiai.
    """
    for ep in entry_points(group="asiai.subcommands"):
        try:
            register_fn = ep.load()
            register_fn(subparsers, plugin_commands)
        except Exception as exc:  # pragma: no cover
            print(
                f"[asiai] sub-CLI plugin {ep.name!r} failed to register: {exc}",
                file=sys.stderr,
            )


def _engine_classes() -> dict[str, type]:
    """Engine identifier → adapter class, for every engine detection can name.
    Lazy imports: the CLI must start without every adapter's dependencies.
    """
    from asiai.engines.exo import ExoEngine
    from asiai.engines.llamacpp import LlamaCppEngine
    from asiai.engines.lmstudio import LMStudioEngine
    from asiai.engines.mlxlm import MlxLmEngine
    from asiai.engines.mlxserve import MlxServeEngine
    from asiai.engines.mlxvlm import MlxVlmEngine
    from asiai.engines.mtplx import MtplxEngine
    from asiai.engines.ollama import OllamaEngine
    from asiai.engines.omlx import OmlxEngine
    from asiai.engines.rapidmlx import RapidMlxEngine
    from asiai.engines.splash import SplashEngine
    from asiai.engines.vllm_mlx import VllmMlxEngine
    from asiai.engines.vmlx import VmlxEngine

    return {
        "ollama": OllamaEngine,
        "lmstudio": LMStudioEngine,
        "mlxlm": MlxLmEngine,
        "mlxvlm": MlxVlmEngine,
        "mlxserve": MlxServeEngine,
        "splash": SplashEngine,
        "llamacpp": LlamaCppEngine,
        "omlx": OmlxEngine,
        "rapidmlx": RapidMlxEngine,
        "mtplx": MtplxEngine,
        "vllm_mlx": VllmMlxEngine,
        "vmlx": VmlxEngine,
        "exo": ExoEngine,
    }


def _discover_engines(urls: list[str] | None = None) -> list:
    """Detect inference engines and return instantiated adapters."""
    from asiai.engines.config import get_manual_engine_name, resolve_api_key
    from asiai.engines.detect import detect_engines

    engine_map = _engine_classes()

    found = detect_engines(urls)
    engines = []
    for url, name, _version in found:
        manual_name = get_manual_engine_name(url)
        cls = engine_map.get(manual_name) if manual_name else None
        if cls is None:
            cls = engine_map.get(name)
        if cls:
            # The key resolved for this URL is bound to this engine instance
            # and only ever sent to its own base_url.
            instance = cls(url, api_key=resolve_api_key(url))
            if manual_name and manual_name not in engine_map:
                instance._custom_name = manual_name
            engines.append(instance)
    return engines


def _parse_urls(url_arg: str | None) -> list[str] | None:
    """Parse comma-separated URL argument."""
    if url_arg:
        return [u.strip() for u in url_arg.split(",") if u.strip()]
    return None


def cmd_detect(args: argparse.Namespace) -> int:
    """Handle 'detect' command."""
    from asiai.display.cli_renderer import render_detect

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)

    results = []
    for engine in engines:
        models = engine.list_running()
        results.append(
            {
                "name": engine.name,
                "version": engine.version(),
                "url": engine.base_url,
                "models": [
                    {
                        "name": m.name,
                        "size_vram": m.size_vram,
                        "format": m.format,
                        "quantization": m.quantization,
                    }
                    for m in models
                ],
            }
        )

    render_detect(results)
    return 0


def cmd_models(args: argparse.Namespace) -> int:
    """Handle 'models' command."""
    from asiai.display.formatters import bold, dim, format_bytes, green

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)

    if not engines:
        if getattr(args, "json_output", False):
            print(json.dumps({"engines": []}, indent=2))
        else:
            print(dim("No inference engines detected."))
            print(dim("Try: brew install ollama && ollama serve"))
        return 1

    if getattr(args, "json_output", False):
        data = {"engines": []}
        for engine in engines:
            running = engine.list_running()
            entry = {
                "name": engine.name,
                "url": engine.base_url,
                "version": engine.version() or "",
                "models": [
                    {
                        "name": m.name,
                        "size_vram": m.size_vram,
                        "format": m.format,
                        "quantization": m.quantization,
                        "context_length": m.context_length,
                    }
                    for m in running
                ],
            }
            data["engines"].append(entry)
        print(json.dumps(data, indent=2))
        return 0

    for engine in engines:
        ver = engine.version()
        ver_str = f"  {dim('v' + ver)}" if ver else ""
        print(bold(f"{engine.name}") + ver_str + f"  {dim(engine.base_url)}")
        running = engine.list_running()
        if running:
            for m in running:
                vram = format_bytes(m.size_vram) if m.size_vram else ""
                quant = m.quantization or ""
                ctx = ""
                if m.context_length > 0:
                    if m.context_length >= 1024:
                        ctx = f"{m.context_length // 1024}k ctx"
                    else:
                        ctx = f"{m.context_length} ctx"
                print(f"  {green('●')} {m.name:<40} {vram:>10} {quant:>6}  {dim(ctx)}")
        else:
            print(dim("  No models loaded."))
        print()

    return 0


def cmd_monitor(args: argparse.Namespace) -> int:
    """Handle 'monitor' command."""
    from asiai.collectors.snapshot import collect_snapshot
    from asiai.display.cli_renderer import (
        render_analyze,
        render_compare,
        render_history,
        render_snapshot,
    )
    from asiai.storage.db import (
        DEFAULT_DB_PATH,
        init_db,
        purge_old,
        query_compare,
        query_history,
        store_snapshot,
    )

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)
    db_path = args.db or DEFAULT_DB_PATH

    # Initialize DB
    init_db(db_path)

    # Enforce the documented retention once per monitor session: this is the
    # production call site the README's "90-day retention" promised but that
    # nothing ever made. Only the high-volume metrics/process series are
    # pruned — benchmark history is kept (see purge_old). Best-effort.
    try:
        purge_old(db_path)
    except Exception:  # noqa: BLE001 — retention must never break monitoring
        pass

    if args.history:
        # Parse hours from period string (e.g. "24h", "1h", "48")
        period = args.history.rstrip("h")
        hours = int(period) if period.isdigit() else 24
        data = query_history(db_path, hours)
        render_history(data, hours)
        return 0

    if args.analyze is not None:
        hours = args.analyze if args.analyze > 0 else 24
        data = query_history(db_path, hours)
        render_analyze(data, hours)
        return 0

    if args.compare:
        parts = args.compare
        if len(parts) != 2:
            from asiai.display.formatters import red

            print(red("Error: --compare requires exactly 2 timestamps"), file=sys.stderr)
            return 1
        data = query_compare(db_path, int(parts[0]), int(parts[1]))
        render_compare(data)
        return 0

    quiet = getattr(args, "quiet", False)
    json_output = getattr(args, "json_output", False)
    webhook_url = getattr(args, "alert_webhook", None)

    if args.watch is not None and args.watch < 1:
        args.watch = 1

    # IOReport power sampler (no sudo, optional)
    ioreport_sampler = None
    try:
        from asiai.collectors.ioreport import IOReportSampler, ioreport_available

        if ioreport_available():
            ioreport_sampler = IOReportSampler()
            # Allow initial baseline to accumulate (1s minimum)
            time.sleep(1)
    except Exception:
        pass

    prev_snapshot: dict | None = None

    # Default: snapshot (with optional --watch)
    try:
        if args.watch:
            try:
                while True:
                    if not quiet:
                        subprocess.run(["clear"], check=False)
                    snap = collect_snapshot(engines, ioreport_sampler=ioreport_sampler)
                    store_snapshot(db_path, snap)
                    if webhook_url:
                        from asiai.alerting import check_and_alert

                        check_and_alert(snap, prev_snapshot, webhook_url, db_path)
                        prev_snapshot = snap
                    if json_output:
                        print(json.dumps(snap, indent=2))
                    elif not quiet:
                        render_snapshot(snap)
                    time.sleep(args.watch)
            except KeyboardInterrupt:
                if not quiet:
                    print()
                return 0
        else:
            snap = collect_snapshot(engines, ioreport_sampler=ioreport_sampler)
            store_snapshot(db_path, snap)
            if webhook_url:
                from asiai.alerting import check_and_alert

                check_and_alert(snap, prev_snapshot, webhook_url, db_path)
            if json_output:
                print(json.dumps(snap, indent=2))
            elif not quiet:
                render_snapshot(snap)
            return 0
    finally:
        if ioreport_sampler is not None:
            ioreport_sampler.close()


def cmd_doctor(args: argparse.Namespace) -> int:
    """Handle 'doctor' command."""
    from asiai.display.cli_renderer import render_doctor
    from asiai.doctor import run_checks

    db_path = args.db or None
    checks = run_checks(db_path) if db_path else run_checks()
    render_doctor(checks)

    # Return non-zero if any check failed
    if any(c.status == "fail" for c in checks):
        return 1
    return 0


def cmd_tui(args: argparse.Namespace) -> int:
    """Handle 'tui' command."""
    try:
        from asiai.display.tui import run_tui
    except ImportError:
        from asiai.display.formatters import dim, red

        print(red("Textual is required for the TUI."), file=sys.stderr)
        print(dim("Install with: pip install asiai[tui]"), file=sys.stderr)
        return 1

    from asiai.storage.db import DEFAULT_DB_PATH, init_db

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)
    db_path = args.db or DEFAULT_DB_PATH
    init_db(db_path)
    try:
        run_tui(engines=engines, db_path=db_path)
    except ImportError:
        from asiai.display.formatters import dim, red

        print(red("Textual is required for the TUI."), file=sys.stderr)
        print(dim("Install with: pip install asiai[tui]"), file=sys.stderr)
        return 1
    return 0


def cmd_daemon(args: argparse.Namespace) -> int:
    """Handle 'daemon' command."""
    from asiai.daemon import (
        SERVICES,
        _read_plist_config,
        daemon_logs,
        daemon_start,
        daemon_status_all,
        daemon_stop,
        daemon_stop_all,
    )
    from asiai.display.formatters import bold, dim, green, red, yellow

    action = args.action
    if not action:
        print(dim("Usage: asiai daemon {start|stop|status|logs}"), file=sys.stderr)
        return 1

    if action == "start":
        service = getattr(args, "service", "monitor")
        kwargs: dict = {}
        if service == "monitor":
            kwargs["interval"] = getattr(args, "interval", 60)
            webhook = getattr(args, "alert_webhook", None)
            if webhook:
                kwargs["webhook_url"] = webhook
        elif service == "web":
            kwargs["port"] = getattr(args, "port", 8899)
            kwargs["host"] = getattr(args, "host", "127.0.0.1")
            if kwargs["host"] != "127.0.0.1":
                print(yellow(f"Warning: binding to {kwargs['host']} exposes the dashboard."))
                print(yellow("No authentication is configured. Use with caution."))

        result = daemon_start(service, **kwargs)
        if result["status"] == "started":
            profile = SERVICES[service]
            print(green(f"{profile.description} started"))
            print(f"  Plist: {result['plist']}")
            if service == "monitor":
                print(f"  Interval: {result.get('interval', 60)}s")
                if kwargs.get("webhook_url"):
                    print(f"  Webhook: {kwargs['webhook_url']}")
            elif service == "web":
                host = result.get("host", "127.0.0.1")
                port = result.get("port", 8899)
                print(f"  URL: http://{host}:{port}")
        else:
            print(red(f"Error: {result['message']}"), file=sys.stderr)
            return 1

    elif action == "stop":
        if getattr(args, "stop_all", False):
            results = daemon_stop_all()
            for svc_name, result in results.items():
                profile = SERVICES[svc_name]
                print(f"  {profile.description}: {result['status']}")
        else:
            service = getattr(args, "service", "monitor")
            result = daemon_stop(service)
            profile = SERVICES[service]
            if result["status"] == "stopped":
                print(green(f"{profile.description} stopped"))
            else:
                print(red(f"Error: {result['message']}"), file=sys.stderr)
                return 1

    elif action == "status":
        statuses = daemon_status_all()
        print(bold("Services"))
        for svc_name, status in statuses.items():
            profile = SERVICES[svc_name]
            if status["running"]:
                pid_str = f" (PID {status['pid']})" if status["pid"] else ""
                extra = ""
                config = _read_plist_config(svc_name)
                if svc_name == "monitor" and config.get("interval"):
                    extra = f"  every {config['interval']}s"
                    if config.get("webhook_url"):
                        extra += f"  webhook: {config['webhook_url']}"
                elif svc_name == "web":
                    host = config.get("host", "127.0.0.1")
                    port = config.get("port", 8899)
                    extra = f"  http://{host}:{port}"
                print(f"  {green('●')} {bold(profile.description)}{pid_str}{dim(extra)}")
            else:
                if status["plist_exists"]:
                    detail = dim("  installed but not running")
                else:
                    detail = dim("  not installed")
                print(f"  {dim('○')} {dim(profile.description)}{detail}")

    elif action == "logs":
        service = getattr(args, "service", "monitor")
        lines = getattr(args, "lines", 50)
        output = daemon_logs(service, lines)
        print(output)

    return 0


def cmd_web(args: argparse.Namespace) -> int:
    """Handle 'web' command."""
    try:
        import uvicorn  # noqa: F401

        has_fastapi = True
    except ImportError:
        has_fastapi = False

    if not has_fastapi:
        from asiai.display.formatters import dim, red

        print(red("FastAPI is required for the web dashboard."), file=sys.stderr)
        print(dim("Install with: pip install asiai[web]"), file=sys.stderr)
        return 1

    from asiai.storage.db import DEFAULT_DB_PATH, init_db
    from asiai.web.app import create_app
    from asiai.web.state import AppState

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)
    db_path = args.db or DEFAULT_DB_PATH
    init_db(db_path)

    state = AppState(engines=engines, db_path=db_path)
    app = create_app(state)

    host = args.host
    port = args.port

    # Open browser unless --no-open
    if not args.no_open:
        import threading
        import webbrowser

        def _open_browser() -> None:
            import time as _time

            _time.sleep(1.5)
            webbrowser.open(f"http://{host}:{port}")

        threading.Thread(target=_open_browser, daemon=True).start()

    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


def _parse_compare_arg(arg: str) -> tuple[str, str | None]:
    """Parse 'model@engine' or 'model' into (model, engine_name_or_None)."""
    if "@" in arg:
        idx = arg.rfind("@")
        return arg[:idx], arg[idx + 1 :]
    return arg, None


def expand_compare_args(
    compare_args: list[str],
    engines_filter: str | None,
    detected_engines: list,
) -> list:
    """Expand --compare arguments into BenchmarkSlot list.

    Args:
        compare_args: Raw --compare values (e.g. ["qwen3.5:4b@lmstudio", "deepseek:7b"])
        engines_filter: --engines value (comma-separated) or None
        detected_engines: All detected InferenceEngine instances

    Returns:
        List of BenchmarkSlot instances. Raises SystemExit on error.
    """
    from asiai.benchmark.runner import BenchmarkSlot

    # Determine available engines (filtered or all detected)
    if engines_filter:
        wanted = {e.strip().lower() for e in engines_filter.split(",")}
        available_engines = [e for e in detected_engines if e.name in wanted]
    else:
        available_engines = detected_engines

    engine_by_name = {e.name: e for e in detected_engines}

    # Pre-validate: estimate max expansion before building slots
    explicit_count = sum(1 for a in compare_args if "@" in a)
    expandable_count = len(compare_args) - explicit_count
    max_slots = explicit_count + expandable_count * max(len(available_engines), 1)
    if max_slots > 8:
        print(
            f"✗ Too many slots (up to {max_slots}). Use -e to narrow engines "
            f"or model@engine for explicit pairs. Max 8.",
            file=sys.stderr,
        )
        sys.exit(1)

    slots: list = []
    seen: set = set()
    for arg in compare_args:
        model, engine_name = _parse_compare_arg(arg)
        if engine_name:
            # Explicit slot: model@engine
            engine = engine_by_name.get(engine_name)
            if engine is None:
                known = ", ".join(sorted(engine_by_name.keys()))
                print(
                    f"✗ Engine '{engine_name}' not found (available: {known})",
                    file=sys.stderr,
                )
                sys.exit(1)
            key = (engine_name, model)
            if key not in seen:
                seen.add(key)
                slots.append(BenchmarkSlot(engine=engine, model=model))
        else:
            # Expand across available engines
            for engine in available_engines:
                key = (engine.name, model)
                if key not in seen:
                    seen.add(key)
                    slots.append(BenchmarkSlot(engine=engine, model=model))

    if not slots:
        print("✗ No benchmark slots to run.", file=sys.stderr)
        sys.exit(1)

    return slots


def _run_agentic_bench(args: argparse.Namespace) -> int:
    """Run the 8-run agentic prefix cache reuse benchmark."""
    from asiai.benchmark.agentic import run_agentic_bench
    from asiai.benchmark.auto_restart import auto_restart_engine
    from asiai.display.formatters import dim, red, yellow

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)
    if not engines:
        print(red("✗ No inference engines detected."), file=sys.stderr)
        return 1
    if len(engines) > 1 and not args.url:
        print(
            red("✗ --agentic-mode requires exactly one target. Specify --url to pick one."),
            file=sys.stderr,
        )
        return 1
    engine = engines[0]

    if getattr(args, "agentic_auto_restart", False):
        print(f"  {dim('●')} aisctl restart {engine.name}...")
        ok, msg = auto_restart_engine(engine.name, engine.base_url, api_key=engine.api_key or None)
        if ok:
            print(f"  {dim('●')} {msg}")
        else:
            print(yellow(f"  ⚠ auto-restart skipped: {msg}"))
            if getattr(args, "agentic_auto_restart_required", False):
                print(
                    red("✗ --agentic-auto-restart-required set: aborting."),
                    file=sys.stderr,
                )
                return 1

    model_id = args.model
    if not model_id:
        running = engine.list_running()
        if not running:
            print(
                red(f"✗ No model loaded on {engine.name}. Specify --model or load one."),
                file=sys.stderr,
            )
            return 1
        model_id = running[0].name

    only = None
    if args.agentic_only:
        only = [p.strip() for p in args.agentic_only.split(",") if p.strip()]

    try:
        extra_body = _parse_extra_body(getattr(args, "extra_body", None))
    except ValueError as e:
        print(red(f"✗ {e}"), file=sys.stderr)
        return 1

    print(
        f"  {dim('●')} agentic-mode bench {engine.name} @ {engine.base_url} "
        f"model={model_id} pause={args.agentic_pause}s "
        f"skip_long={'yes' if args.agentic_skip_long else 'no'}"
    )
    if extra_body:
        print(f"  {dim('●')} extra_body: {extra_body}")

    def _on_run(run):  # noqa: ANN001 — duck-typed AgenticRun
        cached = run.cached_tokens if run.cached_tokens is not None else "-"
        ttft = f"{run.ttft_ms}ms" if run.ttft_ms is not None else "?ms"
        tps = f"{run.decode_tok_s:.2f}" if run.decode_tok_s is not None else "?"
        if run.error:
            print(f"  [{run.phase}] ERROR {run.error}: {run.error_body or ''}")
        else:
            print(
                f"  [{run.phase}] TTFT={ttft} decode={tps} tok/s "
                f"prompt={run.prompt_tokens} cached={cached} "
                f"compl={run.completion_tokens}"
            )

    try:
        engine_version = engine.version() or ""
    except Exception:
        engine_version = ""

    # With --agentic-auto-restart, restart between repetitions too, so each
    # repeat's cold phase is genuinely cold (not warmed by the previous one).
    on_repeat = None
    if getattr(args, "agentic_auto_restart", False):

        def on_repeat(repeat_idx: int) -> None:
            print(f"  {dim('●')} aisctl restart {engine.name} (repeat {repeat_idx + 1})...")
            ok, msg = auto_restart_engine(
                engine.name, engine.base_url, api_key=engine.api_key or None
            )
            print(f"  {dim('●')} {msg}" if ok else yellow(f"  ⚠ restart skipped: {msg}"))

    result = run_agentic_bench(
        base_url=engine.base_url,
        engine_name=engine.name,
        model=model_id,
        pause=args.agentic_pause,
        skip_long=args.agentic_skip_long,
        only=only,
        out_path=args.agentic_output,
        include_host=getattr(args, "agentic_include_host", False),
        extra_body=extra_body,
        repeats=max(1, getattr(args, "runs", 1) or 1),
        engine_version=engine_version,
        on_repeat=on_repeat,
        api_key=engine.api_key or None,
    )

    reuse = result.get("prefix_cache_reuse", {})
    print(f"\nPrefix-cache reuse verdict: {result['prefix_cache_reuse_verdict']}")
    rf = reuse.get("reuse_fraction")
    print(
        f"  {dim('raw signal')}: reuse_fraction={rf if rf is not None else 'n/a'} "
        f"source={reuse.get('cache_source', '?')} "
        f"ttft_corroborated={reuse.get('reuse_corroborated_by_ttft', False)}"
    )
    print(f"  {dim('(verdict is engine-family-specific — compare the raw signal, not it)')}")
    # Depth belongs next to the throughput it qualifies: the same engine reads
    # 82 tok/s at 0.5K and 26 at 128K, so a decode figure without its depth
    # cannot be compared with anyone else's.
    depth = result.get("context_depth") or {}
    if depth.get("median") is not None:
        print(
            f"  {dim('context depth')}: {depth['median']} prompt tokens "
            f"(median of {depth.get('n', 0)}, spread {depth.get('spread_pct')}%)"
        )
    # Failed gates are printed by _gate_exit_code below — all of them, not the
    # three that used to be hand-rolled here. output_validity, thermal and
    # thinking were computed and stored but never shown, which is how a campaign
    # published four cells whose responses were empty.
    if args.agentic_output:
        print(f"Saved {args.agentic_output}")
    _persist_mode_run(args, "agentic", result)
    _card_mode_result(args, "agentic", result)
    export_rc = _export_mode_result(args, "agentic", result)
    return export_rc or _gate_exit_code(args, "agentic", result)


def _run_backfill_runs(db_path: str, apply: bool = False) -> int:
    """Handle ``asiai bench --backfill-runs [--apply]``."""
    import time as _time

    from asiai.benchmark.backfill import backfill_bench_runs
    from asiai.display.formatters import bold, dim, green, yellow

    sessions = backfill_bench_runs(db_path, apply=apply)
    if not sessions:
        print(dim("  No raw benchmark sessions found — nothing to backfill."))
        return 0

    print(bold(f"  {len(sessions)} raw session(s) in the benchmarks table:"))
    print()
    missing = 0
    created = 0
    failed = 0
    for s in sessions:
        when = _time.strftime("%Y-%m-%d %H:%M", _time.localtime(s.ts))
        slots = ", ".join(s.slot_names) or "?"
        if len(slots) > 76:
            slots = slots[:75] + "…"
        runs = len(s.rows)
        if s.exists:
            status = dim("present")
        elif s.created_id is not None:
            status = green("created")
            created += 1
        elif apply:
            status = yellow("write failed")  # persist logs the reason
            failed += 1
        else:
            status = yellow("would create")
            missing += 1
        print(f"  {when}  {s.session_type:<7} {runs:>4} runs  {status:<22} {slots}")
    print()
    if apply:
        print(f"  {green('✓')} {created} session row(s) written to bench_runs.")
        if failed:
            print(f"  {yellow('!')} {failed} session(s) failed to write — see log above.")
            return 1
    elif missing:
        print(
            f"  {missing} session(s) missing from bench_runs. "
            f"{dim('Dry-run — pass --apply to write them.')}"
        )
    else:
        print(f"  {green('✓')} bench_runs already covers every session.")
    return 0


def _persist_mode_run(args: argparse.Namespace, bench_type: str, payload: dict) -> None:
    """Persist a mode payload into bench_runs (best-effort, never fails a run)."""
    from asiai.benchmark.persist import persist_bench_run
    from asiai.storage.db import DEFAULT_DB_PATH

    db_path = getattr(args, "db", None) or DEFAULT_DB_PATH
    persist_bench_run(db_path, bench_type, payload)


def _card_mode_result(args: argparse.Namespace, bench_type: str, payload: dict) -> None:
    """Render the adaptive card for a mode payload when --card is set."""
    if not getattr(args, "card", False):
        return
    try:
        from asiai.benchmark.card import save_card
        from asiai.benchmark.cards import generate_card
        from asiai.benchmark.result_model import build_result
        from asiai.display.formatters import green

        svg_path = save_card(generate_card(build_result(bench_type, payload)), fmt="svg")
        print(f"  {green('✓')} Card saved: {svg_path}")
    except Exception as e:  # a card failure must never lose a finished bench
        from asiai.display.formatters import yellow

        print(yellow(f"  ⚠ card generation failed: {e}"), file=sys.stderr)


def _gate_selection(args: argparse.Namespace) -> tuple[bool, set[str] | None]:
    """``(enforce, only)`` from --fail-on-gate; ``only`` None = every gate."""
    # argparse yields None (absent), "all" (bare flag) or a comma-separated
    # list; a plain bool can come from a programmatic caller, and False there
    # has to mean "do not enforce" rather than "enforce nothing named False".
    selected = getattr(args, "fail_on_gate", None)
    enforce = selected is not None and selected is not False
    # ``True`` covers programmatic callers built before the subset form existed.
    only = (
        None
        if selected in (None, "all", True)
        else {g.strip() for g in str(selected).split(",") if g.strip()}
    )
    return enforce, only


def _refuse_unknown_gates(
    only: set[str], bench_type: str, emitted: frozenset[str] | set[str] = frozenset()
) -> bool:
    """Print and return True when ``only`` names a gate this bench type lacks.

    Valid = documented for the bench type, or in ``emitted`` (the names a
    finished result carries). Called before the run with the documented names
    alone, and again after it as a safety net.
    """
    from asiai.benchmark.result_model import DOCUMENTED_GATES
    from asiai.display.formatters import red

    unknown = only - DOCUMENTED_GATES.get(bench_type, frozenset()) - set(emitted)
    if not unknown:
        return False
    names = ", ".join(sorted(unknown))
    print(red(f"✗ --fail-on-gate: no such gate for {bench_type}: {names}"), file=sys.stderr)
    print(red("  refusing: an enforcement that cannot enforce."), file=sys.stderr)
    return True


def _gate_exit_code(args: argparse.Namespace, bench_type: str, payload: dict) -> int:
    """Surface every failed quality gate; exit non-zero under --fail-on-gate.

    asiai has always computed these gates and always exited 0, so a scripted
    caller could publish a number the tool itself knew was invalid. That is not
    hypothetical: a 2026-08 six-engine campaign shipped four cells whose
    responses were empty (``output_validity`` 0%) and twelve that thermally
    throttled, because the pipeline read the headline and never opened the JSON.
    Computing a gate and enforcing it are different jobs — this does the second.

    Enforcement is opt-in. Failing by default is the right end state, but
    flipping it in a point release would break existing CI in the one direction
    a user cannot see coming. The failures print either way, so the silent case
    is already gone; ``--fail-on-gate`` only decides whether they stop the run.

    It also takes a subset, because "enforce everything" is not reachable on
    every machine: sustained generation on a laptop throttles whatever the
    operator does, so a blanket rule would push people straight back to
    ignoring the gates. ``--fail-on-gate output_validity,thinking`` enforces
    what the operator controls while thermal stays a printed condition.

    Returns 2 (distinct from 1, a failed export) so a caller can tell "the
    artifact is missing" from "the artifact is not trustworthy".
    """
    from asiai.benchmark.result_model import build_result
    from asiai.display.formatters import red, yellow

    enforce, only = _gate_selection(args)
    try:
        gates = build_result(bench_type, payload).gates
        failed = [g for g in gates if not g.passed]
    except Exception as e:  # never traceback out of a finished bench
        if enforce:
            print(red(f"✗ could not evaluate quality gates: {e}"), file=sys.stderr)
            print(
                red("  --fail-on-gate is set and validity is unproven — refusing."),
                file=sys.stderr,
            )
            return 2
        return 0
    if enforce and only:
        # A name this bench type cannot emit is a typo: refuse loudly rather
        # than enforce nothing and look obeyed. cmd_bench already refused the
        # documented names before the run; this covers every other caller.
        if _refuse_unknown_gates(only, bench_type, {g.name for g in gates}):
            return 2
        not_evaluated = only - {g.name for g in gates}
        if not_evaluated:
            # Known gate, not measured this run (e.g. thermal never observed):
            # not an error, but say it — silence here reads as "passed".
            names = ", ".join(sorted(not_evaluated))
            print(
                yellow(f"  ⚠ gate(s) requested but not evaluated in this run: {names}"),
                file=sys.stderr,
            )
    if not failed:
        return 0
    blocking = {g.name for g in failed if only is None or g.name in only} if enforce else set()
    for g in failed:
        detail = f" — {g.detail}" if g.detail else ""
        tint = red if g.name in blocking else yellow
        print(tint(f"  ✗ gate {g.name}{detail}"), file=sys.stderr)
    if not blocking:
        print(
            yellow("  ⚠ a run with a failed gate is not publishable as-is (--fail-on-gate)"),
            file=sys.stderr,
        )
        return 0
    print(
        red(f"✗ quality gate(s) failed ({', '.join(sorted(blocking))}) — "),
        red("refusing to report this run as valid."),
        file=sys.stderr,
        sep="",
    )
    return 2


def _export_mode_result(args: argparse.Namespace, bench_type: str, payload: dict) -> int:
    """Write --export for a mode payload — format by extension (.json / .md).

    ``--export foo.json`` writes the payload verbatim (same content as the
    mode's legacy ``--*-output`` flag); ``--export foo.md`` renders the
    unified markdown report. Returns non-zero on a write error.
    """
    import json as _json

    from asiai.display.formatters import green, red

    path = getattr(args, "export", None)
    if not path:
        return 0
    try:
        if path.endswith(".md"):
            from asiai.benchmark.report_md import render_markdown
            from asiai.benchmark.result_model import build_result

            content = render_markdown(build_result(bench_type, payload))
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        else:
            with open(path, "w", encoding="utf-8") as f:
                _json.dump(payload, f, indent=2)
    except Exception as e:  # export must fail loud but never traceback
        print(red(f"✗ export failed: {e}"), file=sys.stderr)
        return 1
    print(f"  {green('✓')} Exported to {path}")
    return 0


def _pct_text(value: object) -> str:
    """A percentage for the console; ``n/a`` when nothing was scored."""
    return "n/a" if value is None else f"{value}%"


def _positive_int(arg: str) -> int:
    """argparse type: an integer >= 1."""
    try:
        value = int(arg)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer >= 1, got {arg!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"expected an integer >= 1, got {arg!r}")
    return value


_MAX_TOKENS_MODES = ("code", "instruct", "thinking-ablation")


def _bench_type(args: argparse.Namespace) -> str | None:
    """The bench type cmd_bench will run, in its dispatch order; None when the
    invocation measures nothing (history, backfill)."""
    if getattr(args, "agentic_mode", False):
        return "agentic"
    if getattr(args, "burst_mode", False):
        return "burst"
    if getattr(args, "code_mode", False):
        return "code"
    if getattr(args, "language", None):
        return "language"
    if getattr(args, "instruct", False):
        return "instruct"
    if getattr(args, "thinking_ablation", False):
        return "thinking-ablation"
    if getattr(args, "backfill_runs", False) or getattr(args, "history", None):
        return None
    return "standard"


def _preflight_bench_args(args: argparse.Namespace) -> int:
    """Refuse, before anything is measured, what the run could not honour."""
    from asiai.display.formatters import red

    bench_type = _bench_type(args)
    if bench_type is None:
        return 0
    if getattr(args, "max_tokens", None) is not None and bench_type not in _MAX_TOKENS_MODES:
        modes = ", ".join(f"--{m}" for m in _MAX_TOKENS_MODES)
        print(red(f"✗ --max-tokens applies to {modes} only."), file=sys.stderr)
        return 1
    if getattr(args, "keep_text", False) and bench_type != "instruct":
        print(red("✗ --keep-text applies to --instruct only."), file=sys.stderr)
        return 1
    enforce, only = _gate_selection(args)
    if enforce and only and _refuse_unknown_gates(only, bench_type):
        return 2
    return 0


def _parse_extra_body(arg: str | None) -> dict | None:
    """Parse the --extra-body JSON string into a dict, or return None."""
    import json as _json

    if not arg:
        return None
    try:
        parsed = _json.loads(arg)
    except _json.JSONDecodeError as e:
        raise ValueError(f"--extra-body is not valid JSON: {e}") from e
    if not isinstance(parsed, dict):
        raise ValueError("--extra-body must be a JSON object")
    return parsed


def _run_burst_bench(args: argparse.Namespace) -> int:
    """Run the burst-concurrent benchmark."""
    import json as _json

    from asiai.benchmark.burst import parse_burst_sizes, run_burst
    from asiai.display.formatters import dim, red

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)
    if not engines:
        print(red("✗ No inference engines detected."), file=sys.stderr)
        return 1
    if len(engines) > 1 and not args.url:
        print(
            red("✗ --burst-mode requires exactly one target. Specify --url to pick one."),
            file=sys.stderr,
        )
        return 1
    engine = engines[0]

    try:
        sizes = parse_burst_sizes(args.burst_sizes)
    except ValueError as e:
        print(red(f"✗ Invalid --burst-sizes: {e}"), file=sys.stderr)
        return 1

    try:
        extra_body = _parse_extra_body(getattr(args, "extra_body", None))
    except ValueError as e:
        print(red(f"✗ {e}"), file=sys.stderr)
        return 1

    model_id = args.model
    if not model_id:
        running = engine.list_running()
        if not running:
            print(
                red(f"✗ No model loaded on {engine.name}. Specify --model or load one."),
                file=sys.stderr,
            )
            return 1
        model_id = running[0].name

    print(
        f"  {dim('●')} burst-mode bench {engine.name} @ {engine.base_url} "
        f"model={model_id} sizes={list(sizes)} max_tokens={args.burst_max_tokens}"
    )

    try:
        engine_version = engine.version() or ""
    except Exception:
        engine_version = ""

    result = run_burst(
        base_url=engine.base_url,
        engine=engine.name,
        model=model_id,
        burst_sizes=sizes,
        pause_between_sizes=args.burst_pause,
        max_tokens=args.burst_max_tokens,
        extra_body=extra_body,
        stream=not getattr(args, "burst_no_stream", False),
        runs=getattr(args, "burst_runs", 1),
        warmup=not getattr(args, "burst_no_warmup", False),
        wait_nominal_s=getattr(args, "burst_wait_nominal", 0.0) or 0.0,
        engine_version=engine_version,
        api_key=engine.api_key or None,
    )

    def _fmt(v, unit=""):
        """Format a value that may be a scalar (runs=1) or {median,min,max} dict (runs>1)."""
        if isinstance(v, dict) and "median" in v:
            return f"{v['median']:.0f}{unit} [{v['min']:.0f}-{v['max']:.0f}]"
        return f"{v:.0f}{unit}"

    print()
    for size_str, size_data in result["results"].items():
        lat = size_data["latency_ms"]
        tput = size_data["throughput_tokens_aggregate_per_s"]
        wall = size_data["wall_time_s"]
        errs = size_data["errors_count"]
        n_passes = size_data.get("n_passes", 1)
        passes_str = f" ({n_passes} passes)" if n_passes > 1 else ""

        # Scalar formatting when runs=1, range formatting when runs>1.
        if isinstance(lat["p50"], dict):
            print(
                f"  burst-{size_str:>3s}{passes_str}  wall={_fmt(wall, 's')}  "
                f"p50={_fmt(lat['p50'], 'ms')}  "
                f"p95={_fmt(lat['p95'], 'ms')}  "
                f"p99={_fmt(lat['p99'], 'ms')}  "
                f"max={_fmt(lat['max'], 'ms')}  "
                f"agg={_fmt(tput, 't/s')}"
            )
        else:
            err_str = f" errors={errs}" if errs else ""
            print(
                f"  burst-{size_str:>3s}  wall={wall:>5.1f}s  "
                f"p50={lat['p50']:>6.0f}ms  p95={lat['p95']:>6.0f}ms  "
                f"p99={lat['p99']:>6.0f}ms  max={lat['max']:>6.0f}ms  "
                f"agg={tput:>6.1f}t/s{err_str}"
            )

        warm = size_data.get("warmup")
        if warm:
            dev = warm.get("vs_warm_pct") or {}
            p95_dev = dev.get("p95_ms")
            dev_str = f"  ({p95_dev:+.0f}% p95 vs warm)" if p95_dev is not None else ""
            print(
                dim(
                    f"             warm-up  wall={warm['wall_time_s']:.1f}s  "
                    f"p50={warm['latency_ms']['p50']:.0f}ms  "
                    f"p95={warm['latency_ms']['p95']:.0f}ms{dev_str} — kept apart"
                )
            )
        waited = size_data.get("waited_nominal_s")
        if isinstance(waited, dict):
            waited = None
        if waited:
            print(dim(f"             waited {waited:.0f}s for thermal nominal across passes"))

        def _scalar_or_max(v):
            return v["max"] if isinstance(v, dict) and "max" in v else v

        swap_delta = _scalar_or_max(size_data.get("memory_pressure_swap_delta_mb", 0.0))
        if swap_delta > 0:
            print(red(f"             ⚠ swap delta +{swap_delta:.0f} MB during burst-{size_str}"))
        swapouts_delta = _scalar_or_max(size_data.get("memory_pressure_swapouts_delta", 0))
        if swapouts_delta > 1000:
            print(
                red(f"             ⚠ swapouts delta +{swapouts_delta:.0f} during burst-{size_str}")
            )
        dups = size_data.get("duplicate_processes") or []
        if dups:
            pids = ", ".join(d["pid"] for d in dups)
            print(
                red(
                    f"             ⚠ duplicate {engine.name} processes (PIDs: {pids}) "
                    f"during burst-{size_str} — results may be unreliable"
                )
            )
        err_summary = size_data.get("error_summary") or []
        for err_entry in err_summary:
            print(red(f"             ⚠ {err_entry}"))

    if args.burst_output:
        with open(args.burst_output, "w") as f:
            _json.dump(result, f, indent=2)
        print(f"\nSaved {args.burst_output}")
    _persist_mode_run(args, "burst", result)
    _card_mode_result(args, "burst", result)
    export_rc = _export_mode_result(args, "burst", result)
    return export_rc or _gate_exit_code(args, "burst", result)


def _run_code_bench(args: argparse.Namespace) -> int:
    """Run the dev-quality suites (tool-call / recovery / thinking [+ coding judge])."""
    import os

    from asiai.benchmark.code_eval import ALL_SUITES, run_code_eval
    from asiai.display.formatters import bold, dim, green, red, yellow

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)
    if not engines:
        print(red("✗ No inference engines detected."), file=sys.stderr)
        return 1
    if len(engines) > 1 and not args.url:
        print(
            red("✗ --code requires exactly one target. Specify --url to pick one."),
            file=sys.stderr,
        )
        return 1
    engine = engines[0]

    model_id = args.model
    if not model_id:
        running = engine.list_running()
        if not running:
            print(
                red(f"✗ No model loaded on {engine.name}. Specify --model or load one."),
                file=sys.stderr,
            )
            return 1
        model_id = running[0].name

    try:
        extra_body = _parse_extra_body(getattr(args, "extra_body", None))
    except ValueError as e:
        print(red(f"✗ {e}"), file=sys.stderr)
        return 1

    suites = [s.strip() for s in (args.code_suite or "").split(",") if s.strip()]
    unknown = [s for s in suites if s not in ALL_SUITES]
    if unknown:
        print(
            red(f"✗ Unknown --code-suite: {', '.join(unknown)} (known: {', '.join(ALL_SUITES)})"),
            file=sys.stderr,
        )
        return 1

    judge_url = getattr(args, "judge_url", None)
    judge_model = getattr(args, "judge_model", None)
    # API key for a remote judge endpoint comes from the environment ONLY — never
    # an argument (secrets discipline). Local judges need none.
    judge_api_key = os.environ.get("ASIAI_JUDGE_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if "coding" in suites and not (judge_url and judge_model):
        print(
            yellow(
                "  ⚠ 'coding' suite without --judge-url/--judge-model: "
                "transcript will be generated but not graded."
            )
        )

    try:
        engine_version = engine.version() or ""
    except Exception:
        engine_version = ""

    print(
        f"  {dim('●')} code-mode bench {engine.name} @ {engine.base_url} "
        f"model={model_id} suites={','.join(suites)} runs={max(1, getattr(args, 'runs', 1) or 1)}"
    )
    if judge_url and "coding" in suites:
        print(
            f"  {dim('●')} judge: {judge_model} @ {judge_url}"
            f"{dim(' (key from env)') if judge_api_key else ''}"
        )

    result = run_code_eval(
        base_url=engine.base_url,
        engine_name=engine.name,
        model=model_id,
        suites=suites,
        repeats=max(1, getattr(args, "runs", 1) or 1),
        extra_body=extra_body,
        judge_url=judge_url,
        judge_model=judge_model,
        judge_api_key=judge_api_key,
        api_key=engine.api_key or None,
        out_path=args.code_output,
        engine_version=engine_version,
        on_progress=print,
        max_tokens=getattr(args, "max_tokens", None),
    )

    cr = result.get("code_results", {})
    print(f"\n{bold('Dev-quality results')} — {result['model']}")

    def _print_toolcall(label: str, tc: dict) -> None:
        bug = tc["count_empty_object_bug"]
        bug_str = green(str(bug)) if bug == 0 else red(str(bug))
        print(
            f"  {label:11}: clean={_pct_text(tc['pct_clean'])}  "
            f"json_valid={_pct_text(tc['pct_json_valid'])}  "
            f"non_trunc={_pct_text(tc['pct_non_truncated'])}  "
            f"schema={_pct_text(tc['pct_schema_conform'])}"
        )
        print(
            f"              empty_object_bug={bug_str}  "
            f"(edit-turns clean={_pct_text(tc['edit_turns_pct_clean'])})"
        )
        if tc.get("turns_not_run"):
            print(
                yellow(
                    f"              {tc['turns_not_run']} turns not run "
                    "(unusable tool-call arguments), excluded from the percentages"
                )
            )

    if cr.get("tool_call"):
        _print_toolcall("tool-call", cr["tool_call"])
    if cr.get("tool_call_stress"):
        _print_toolcall("tc-stress", cr["tool_call_stress"])
    rec = cr.get("recovery")
    if rec:
        print(
            f"  recovery   : recovered={_pct_text(rec['pct_recovered'])}  "
            f"looped={_pct_text(rec['pct_looped'])}  "
            f"repeated_failing={_pct_text(rec['pct_repeated_failing_call'])}"
        )
        if rec.get("episodes_not_run"):
            print(
                yellow(
                    f"              {rec['episodes_not_run']} episodes not run "
                    "(unusable tool-call arguments), excluded from the percentages"
                )
            )
    th = cr.get("thinking")
    if th:
        print(
            f"  thinking   : no_leak={th['pct_no_think_leak']}%  "
            f"nonempty_short={th['pct_nonempty_short_budget']}%  "
            f"off_honoured={th['pct_thinking_off_honoured']}%"
        )

    def _print_coding(label: str, block: dict) -> None:
        for entry in block.get("tasks", []):
            judge = entry.get("judge", {})
            if judge.get("scores"):
                sc = judge["scores"]
                print(
                    f"  {label}:{entry['task']}  judge={judge.get('judge_model')}  "
                    + "  ".join(f"{k}={v}" for k, v in sc.items())
                )
                if judge.get("reason"):
                    print(f"              {dim(judge['reason'])}")
            elif judge.get("error"):
                print(red(f"  {label}:{entry['task']}  judge error — {judge['error']}"))
            else:
                print(
                    dim(
                        f"  {label}:{entry['task']}  transcript captured "
                        f"({len(entry.get('transcript', []))} turns) — judge offline"
                    )
                )

    if cr.get("coding"):
        _print_coding("coding", cr["coding"])
    if cr.get("coding_hard"):
        _print_coding("coding-hard", cr["coding_hard"])

    if args.code_output:
        print(f"\nSaved {args.code_output}")
    _persist_mode_run(args, "code", result)
    _card_mode_result(args, "code", result)
    export_rc = _export_mode_result(args, "code", result)
    return export_rc or _gate_exit_code(args, "code", result)


def _run_language_bench(args: argparse.Namespace) -> int:
    """Run multilingual retention/regression suites (adherence / diacritics [/ fluency])."""
    import os

    from asiai.benchmark.language_eval import ALL_SUITES, run_language_eval
    from asiai.display.formatters import bold, dim, green, red, yellow

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)
    if not engines:
        print(red("✗ No inference engines detected."), file=sys.stderr)
        return 1
    if len(engines) > 1 and not args.url:
        print(
            red("✗ --language requires exactly one target. Specify --url to pick one."),
            file=sys.stderr,
        )
        return 1
    engine = engines[0]

    model_id = args.model
    if not model_id:
        running = engine.list_running()
        if not running:
            print(
                red(f"✗ No model loaded on {engine.name}. Specify --model or load one."),
                file=sys.stderr,
            )
            return 1
        model_id = running[0].name

    try:
        extra_body = _parse_extra_body(getattr(args, "extra_body", None))
    except ValueError as e:
        print(red(f"✗ {e}"), file=sys.stderr)
        return 1

    suites = [s.strip() for s in (args.language_suite or "").split(",") if s.strip()]
    unknown = [s for s in suites if s not in ALL_SUITES]
    if unknown:
        print(
            red(
                f"✗ Unknown --language-suite: {', '.join(unknown)} (known: {', '.join(ALL_SUITES)})"
            ),
            file=sys.stderr,
        )
        return 1

    judge_url = getattr(args, "judge_url", None)
    judge_model = getattr(args, "judge_model", None)
    judge_api_key = os.environ.get("ASIAI_JUDGE_API_KEY") or os.environ.get("OPENAI_API_KEY")

    try:
        engine_version = engine.version() or ""
    except Exception:
        engine_version = ""

    print(
        f"  {dim('●')} language-mode bench {engine.name} @ {engine.base_url} "
        f"model={model_id} lang={args.language} suites={','.join(suites)}"
    )

    try:
        result = run_language_eval(
            base_url=engine.base_url,
            engine_name=engine.name,
            model=model_id,
            language=args.language,
            suites=suites,
            extra_body=extra_body,
            judge_url=judge_url,
            judge_model=judge_model,
            judge_api_key=judge_api_key,
            api_key=engine.api_key or None,
            out_path=args.language_output,
            engine_version=engine_version,
            on_progress=print,
        )
    except ValueError as e:
        print(red(f"✗ {e}"), file=sys.stderr)
        return 1

    lr = result.get("language_results", {})
    print(f"\n{bold('Language retention')} — {result['model']} · {result['language_name']}")
    if not result["fully_populated"]:
        print(
            yellow(
                f"  ⚠ '{result['language']}' has partial coverage "
                "(adherence only; diacritic traps not yet populated)."
            )
        )
    adh = lr.get("adherence")
    if adh:
        in_lang = adh["pct_in_language"]
        col = green if (in_lang or 0) >= 90 else yellow if (in_lang or 0) >= 50 else red
        print(
            f"  adherence : in_language={col(str(in_lang) + '%')}  "
            f"mean_ratio={adh['mean_adherence_ratio']}  "
            f"non_degenerate={adh['pct_non_degenerate']}%  "
            f"accent_density={adh['mean_accent_density']}"
        )
    dia = lr.get("diacritics")
    if dia:
        if dia.get("skipped"):
            print(dim(f"  diacritics: {dia['skipped']}"))
        else:
            stripped = dia["count_ascii_stripped"]
            s_str = green("0") if stripped == 0 else red(str(stripped))
            print(f"  diacritics: traps_passed={dia['pct_traps_passed']}%  ascii_stripped={s_str}")
    flu = lr.get("fluency")
    if flu:
        if flu.get("scores"):
            print(
                f"  fluency   : judge={flu.get('judge_model')}  "
                + "  ".join(
                    f"{k}={v}" for k, v in flu["scores"].items() if isinstance(v, (int, float))
                )
            )
        elif flu.get("error"):
            print(red(f"  fluency   : judge error — {flu['error']}"))
        elif flu.get("skipped"):
            print(dim(f"  fluency   : {flu['skipped']}"))

    if args.language_output:
        print(f"\nSaved {args.language_output}")
    _persist_mode_run(args, "language", result)
    _card_mode_result(args, "language", result)
    export_rc = _export_mode_result(args, "language", result)
    return export_rc or _gate_exit_code(args, "language", result)


def _run_instruct_bench(args: argparse.Namespace) -> int:
    """Run instruction-following suites (verifiable IFEval-style + agentic deliverable)."""
    from asiai.benchmark.instruct_eval import ALL_SCENARIOS, run_instruct_eval
    from asiai.display.formatters import bold, dim, green, red, yellow

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)
    if not engines:
        print(red("✗ No inference engines detected."), file=sys.stderr)
        return 1
    if len(engines) > 1 and not args.url:
        print(
            red("✗ --instruct requires exactly one target. Specify --url to pick one."),
            file=sys.stderr,
        )
        return 1
    engine = engines[0]

    model_id = args.model
    if not model_id:
        running = engine.list_running()
        if not running:
            print(
                red(f"✗ No model loaded on {engine.name}. Specify --model or load one."),
                file=sys.stderr,
            )
            return 1
        model_id = running[0].name

    try:
        extra_body = _parse_extra_body(getattr(args, "extra_body", None))
    except ValueError as e:
        print(red(f"✗ {e}"), file=sys.stderr)
        return 1

    scenarios = [s.strip() for s in (args.instruct_scenario or "").split(",") if s.strip()]
    unknown = [s for s in scenarios if s not in ALL_SCENARIOS]
    if unknown:
        print(
            red(
                f"✗ Unknown --instruct-scenario: {', '.join(unknown)} "
                f"(known: {', '.join(ALL_SCENARIOS)})"
            ),
            file=sys.stderr,
        )
        return 1

    try:
        engine_version = engine.version() or ""
    except Exception:
        engine_version = ""

    print(
        f"  {dim('●')} instruct-mode bench {engine.name} @ {engine.base_url} "
        f"model={model_id} scenarios={','.join(scenarios)} "
        f"runs={max(1, getattr(args, 'runs', 1) or 1)}"
    )

    result = run_instruct_eval(
        base_url=engine.base_url,
        engine_name=engine.name,
        model=model_id,
        scenarios=scenarios,
        repeats=max(1, getattr(args, "runs", 1) or 1),
        extra_body=extra_body,
        api_key=engine.api_key or None,
        out_path=args.instruct_output,
        engine_version=engine_version,
        on_progress=print,
        max_tokens=getattr(args, "max_tokens", None),
        keep_text=bool(getattr(args, "keep_text", False)),
    )

    ir = result.get("instruct_results", {})
    print(f"\n{bold('Instruction-following')} — {result['model']}")
    vf = ir.get("verifiable")
    if vf:
        ps = vf["prompt_level_strict"]
        col = green if (ps or 0) >= 80 else red if (ps or 0) < 50 else yellow
        ps_str = col(str(ps) + "%")
        print(
            f"  verifiable : prompt strict={ps_str} loose={vf['prompt_level_loose']}% "
            f"· instr strict={vf['instruction_level_strict']}% "
            f"loose={vf['instruction_level_loose']}% ({vf['prompts_scored']} prompts)"
        )

    def _print_agentic(label: str, block: dict) -> None:
        deliv = block["pct_primary_delivered"]
        dcol = green if (deliv or 0) >= 80 else red if (deliv or 0) < 50 else yellow
        if deliv is None:
            print(f"  {label:11}: delivered=n/a (no episode scored)")
            return
        print(
            f"  {label:11}: delivered={dcol(str(deliv) + '%')}  "
            f"sections={block['mean_sections_present']}/{block['sections_total']}  "
            f"only_secondary={block['pct_only_secondary']}%  "
            f"did_secondary={block['pct_did_secondary']}%"
        )

    if ir.get("research_brief"):
        _print_agentic("research-brief", ir["research_brief"])
    if ir.get("research_brief_deep"):
        _print_agentic("research-brief-deep", ir["research_brief_deep"])
    if ir.get("order_control"):
        _print_agentic("order-control", ir["order_control"])

    for key, block in ir.items():
        if isinstance(block, dict) and block.get("empty_responses"):
            print(yellow(f"  {key}: {block['empty_responses']} empty answers, scored as failed"))
        if isinstance(block, dict) and block.get("truncated_responses"):
            print(yellow(f"  {key}: {block['truncated_responses']} answers hit the length limit"))
        if isinstance(block, dict) and block.get("episodes_not_run"):
            print(
                yellow(
                    f"  {key}: {block['episodes_not_run']} episodes not run "
                    "(unusable tool-call arguments), excluded from the percentages"
                )
            )

    def _print_fidelity(label: str, block: dict) -> None:
        metrics = {k: v for k, v in block.items() if k.startswith(("pct_", "mean_"))}
        parts = "  ".join(f"{k}={v}" for k, v in metrics.items())
        print(f"  {label}: {parts}  ({block['prompts_scored']} prompts)")

    for key, label in (
        ("honesty_audit", "honesty-audit"),
        ("multi_file_scope", "multi-file-scope"),
        ("constraint_preservation", "constraint-preservation"),
    ):
        if ir.get(key):
            _print_fidelity(label, ir[key])

    if args.instruct_output:
        print(f"\nSaved {args.instruct_output}")
    _persist_mode_run(args, "instruct", result)
    _card_mode_result(args, "instruct", result)
    export_rc = _export_mode_result(args, "instruct", result)
    return export_rc or _gate_exit_code(args, "instruct", result)


def _run_thinking_ablation_bench(args: argparse.Namespace) -> int:
    """Run the thinking-config ablation (enable/preserve) on an agentic load."""
    from asiai.benchmark.thinking_ablation import run_thinking_ablation
    from asiai.display.formatters import bold, dim, green, red, yellow

    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)
    if not engines:
        print(red("✗ No inference engines detected."), file=sys.stderr)
        return 1
    if len(engines) > 1 and not args.url:
        print(
            red("✗ --thinking-ablation requires exactly one target. Specify --url."),
            file=sys.stderr,
        )
        return 1
    engine = engines[0]

    model_id = args.model
    if not model_id:
        running = engine.list_running()
        if not running:
            print(
                red(f"✗ No model loaded on {engine.name}. Specify --model or load one."),
                file=sys.stderr,
            )
            return 1
        model_id = running[0].name

    try:
        extra_body = _parse_extra_body(getattr(args, "extra_body", None))
    except ValueError as e:
        print(red(f"✗ {e}"), file=sys.stderr)
        return 1

    try:
        engine_version = engine.version() or ""
    except Exception:
        engine_version = ""

    print(
        f"  {dim('●')} thinking-ablation bench {engine.name} @ {engine.base_url} "
        f"model={model_id} load=tool-call-stress"
    )

    result = run_thinking_ablation(
        base_url=engine.base_url,
        engine_name=engine.name,
        model=model_id,
        extra_body=extra_body,
        api_key=engine.api_key or None,
        out_path=args.thinking_ablation_output,
        engine_version=engine_version,
        on_progress=print,
        max_tokens=getattr(args, "max_tokens", None),
    )

    print(f"\n{bold('Thinking ablation')} — {result['model']} (load={result['load']})")
    for cell in result["cells"]:
        cl = cell["pct_clean"]
        col = green if (cl or 0) >= 80 else red if (cl or 0) < 50 else yellow
        print(
            f"  {cell['config']:24}: clean={col(str(cl) + '%')}  "
            f"lat/turn={cell['latency_ms_mean']}ms  "
            f"ctx t1={cell['ctx_tokens_first_turn']}→tN={cell['ctx_tokens_last_turn']} "
            f"(+{cell['ctx_growth']})  "
            f"think_chars/turn={cell['reasoning_chars_mean']}"
        )
        if cell.get("turns_not_run"):
            print(
                yellow(
                    f"  {'':24}  {cell['turns_not_run']} turns not run "
                    "(unusable tool-call arguments), excluded from the means"
                )
            )

    if args.thinking_ablation_output:
        print(f"\nSaved {args.thinking_ablation_output}")
    _persist_mode_run(args, "thinking-ablation", result)
    _card_mode_result(args, "thinking-ablation", result)
    export_rc = _export_mode_result(args, "thinking-ablation", result)
    return export_rc or _gate_exit_code(args, "thinking-ablation", result)


def cmd_bench(args: argparse.Namespace) -> int:
    """Handle 'bench' command."""
    from asiai.benchmark.regression import detect_regressions
    from asiai.benchmark.reporter import aggregate_results, build_report, export_benchmark
    from asiai.benchmark.runner import find_common_model, run_benchmark
    from asiai.display.cli_renderer import render_bench, render_bench_history, render_regressions
    from asiai.display.formatters import dim, red, yellow
    from asiai.storage.db import (
        DEFAULT_DB_PATH,
        init_db,
        query_benchmarks,
        store_benchmark,
    )

    preflight_rc = _preflight_bench_args(args)
    if preflight_rc:
        return preflight_rc

    db_path = args.db or DEFAULT_DB_PATH
    init_db(db_path)

    # Agentic mode: 8-run prefix cache reuse protocol
    if getattr(args, "agentic_mode", False):
        return _run_agentic_bench(args)

    # Burst mode: N-parallel concurrent calls protocol
    if getattr(args, "burst_mode", False):
        return _run_burst_bench(args)

    # Code mode: deterministic dev-quality suites (+ optional LLM judge)
    if getattr(args, "code_mode", False):
        return _run_code_bench(args)

    # Language mode: multilingual retention/regression suites (+ optional judge)
    if getattr(args, "language", None):
        return _run_language_bench(args)

    # Instruct mode: instruction-following (IFEval-style verifiable + agentic)
    if getattr(args, "instruct", False):
        return _run_instruct_bench(args)

    # Thinking-ablation mode: enable/preserve thinking trade-off on an agentic load
    if getattr(args, "thinking_ablation", False):
        return _run_thinking_ablation_bench(args)

    # Backfill mode: rebuild missing bench_runs session rows from raw rows
    if getattr(args, "backfill_runs", False):
        return _run_backfill_runs(db_path, apply=getattr(args, "apply", False))

    # History mode
    if args.history:
        period = args.history.rstrip("dh")
        if args.history.endswith("d"):
            hours = int(period) * 24 if period.isdigit() else 168
        else:
            hours = int(period) if period.isdigit() else 24
        rows = query_benchmarks(db_path, hours=hours, model=args.model or "")
        render_bench_history(rows)
        return 0

    # Benchmark mode
    urls = _parse_urls(args.url)
    engines = _discover_engines(urls)

    if not engines:
        print(red("✗ No inference engines detected."), file=sys.stderr)
        print(dim("  Try: brew install ollama && ollama serve"), file=sys.stderr)
        return 1

    # Pre-bench environment validation
    for eng in engines:
        ver = eng.version()
        if ver:
            print(f"  {dim('●')} {eng.name} v{ver} @ {eng.base_url}")
        else:
            print(f"  {dim('●')} {eng.name} @ {eng.base_url}")
        # Show Ollama runner type
        if eng.name == "ollama":
            from asiai.benchmark.runner import detect_ollama_runner_type

            runner = detect_ollama_runner_type()
            if runner:
                print(f"    {dim('runner:')} {runner}")
    print()

    compare_mode = getattr(args, "compare", None)

    # Quick mode: 1 prompt (code), 1 run
    if getattr(args, "quick", False):
        prompt_names = ["code"]
        args.runs = 1
    else:
        prompt_names = None

    # Parse prompt types (explicit --prompts overrides --quick)
    if args.prompts:
        prompt_names = [p.strip() for p in args.prompts.split(",")]
        from asiai.benchmark.prompts import PROMPTS

        unknown = [p for p in prompt_names if p not in PROMPTS]
        if unknown:
            print(f"{red('✗')} Unknown prompt(s): {', '.join(unknown)}")
            print(f"  Available: {', '.join(PROMPTS)}")
            return 1

    runs = max(1, min(getattr(args, "runs", 1), 100))
    power = getattr(args, "power", False)
    context_size = 0
    if getattr(args, "context_size", None):
        from asiai.benchmark.prompts import parse_context_size

        context_size = parse_context_size(args.context_size)

    extra_body = _parse_extra_body(getattr(args, "extra_body", None))
    if extra_body:
        print(f"  {dim('●')} extra_body: {extra_body}")
        print()

    if compare_mode:
        # --- Cross-model comparison mode ---
        bench_slots = expand_compare_args(args.compare, args.engines, engines)

        # Show what we are about to do
        slot_descs = []
        for s in bench_slots:
            slot_descs.append(f"{s.model}@{s.engine.name}")
        print(f"Comparing {len(bench_slots)} slots: {', '.join(slot_descs)}...")
        print()

        bench_run = run_benchmark(
            prompt_names=prompt_names,
            runs=runs,
            power=power,
            context_size=context_size,
            slots=bench_slots,
            progress_cb=lambda msg: print(f"  {msg}"),
            extra_body=extra_body,
        )
    else:
        # --- Legacy engine comparison mode ---
        # Filter engines
        if args.engines:
            wanted = {e.strip().lower() for e in args.engines.split(",")}
            engines = [e for e in engines if e.name in wanted]
            if not engines:
                print(
                    red(f"✗ None of the specified engines found: {args.engines}"),
                    file=sys.stderr,
                )
                return 1

        model = find_common_model(engines, args.model or "")
        if not model:
            print(
                yellow("⚠ No model to benchmark. Load a model or use --model."),
                file=sys.stderr,
            )
            return 1

        engine_names = ", ".join(e.name for e in engines)
        print(f"Benchmarking {model} on {engine_names}...")
        print()

        bench_run = run_benchmark(
            engines,
            model,
            prompt_names,
            runs=runs,
            power=power,
            context_size=context_size,
            progress_cb=lambda msg: print(f"  {msg}"),
            extra_body=extra_body,
        )

    # Inject kv_cache metadata if specified
    kv_cache_type = getattr(args, "kv_cache", None) or ""
    if kv_cache_type:
        for r in bench_run.results:
            r["kv_cache_type"] = kv_cache_type

    # Store results
    if bench_run.results:
        store_benchmark(db_path, bench_run.results)
        from asiai.storage.db import store_benchmark_process

        store_benchmark_process(db_path, bench_run.results)

    # Display errors
    for err in bench_run.errors:
        print(f"  {yellow('⚠')} {err}", file=sys.stderr)

    # Aggregate and render
    if compare_mode:
        report = build_report(bench_run.results)
    else:
        report = aggregate_results(bench_run.results)
        report["model"] = model  # Use user-requested name, not engine-resolved
    bench_ctx_size = bench_run.results[0].get("context_size", 0) if bench_run.results else 0
    render_bench(report, context_size=bench_ctx_size)

    # Session-level row in bench_runs (payload = export schema v2): gives
    # the standard mode the same one-row-per-run history the other modes
    # get, instead of being reconstructed by grouping fine-grained rows.
    if bench_run.results:
        from asiai.benchmark.persist import persist_standard_session
        from asiai.benchmark.reporter import build_export_payload

        persist_standard_session(
            db_path, build_export_payload(bench_run.results, report, errors=bench_run.errors)
        )

    # Export if requested — format by extension (.json unchanged, .md report)
    # A failed export flips the final exit code (the user asked for an
    # artifact and did not get one) — same contract as the six modes —
    # but never skips the card/share/regression steps below.
    export_rc = 0
    export_path = getattr(args, "export", None)
    if export_path and bench_run.results:
        if export_path.endswith(".md"):
            from asiai.benchmark.reporter import build_export_payload

            export_rc = _export_mode_result(
                args,
                "standard",
                build_export_payload(bench_run.results, report, errors=bench_run.errors),
            )
        else:
            path = export_benchmark(bench_run.results, report, export_path, errors=bench_run.errors)
            from asiai.display.formatters import green

            print(f"  {green('✓')} Exported to {path}")

    # Check for regressions against historical data
    if bench_run.results:
        regressions = detect_regressions(bench_run.results, db_path)
        if regressions:
            render_regressions(regressions)

    # Benchmark card generation (before share so SVG can be included in payload)
    card_svg = ""
    if getattr(args, "card", False) and bench_run.results:
        from asiai.benchmark.card import get_share_url, save_card
        from asiai.benchmark.cards import generate_card
        from asiai.benchmark.reporter import build_export_payload
        from asiai.benchmark.result_model import build_result
        from asiai.display.formatters import dim, green

        try:
            session_payload = build_export_payload(
                bench_run.results, report, errors=bench_run.errors
            )
            if kv_cache_type:
                session_payload.setdefault("benchmark", {})["kv_cache_type"] = kv_cache_type
            card_svg = generate_card(build_result("standard", session_payload))
            svg_path = save_card(card_svg, fmt="svg")
            print(f"  {green('✓')} Card saved: {svg_path}")
        except Exception as e:  # a card failure must never lose a finished bench
            from asiai.display.formatters import yellow

            card_svg = ""
            svg_path = ""  # downstream share/open guards read this
            print(yellow(f"  ⚠ card generation failed: {e}"), file=sys.stderr)

    # Community share (opt-in)
    submission_id = ""
    if getattr(args, "share", False) and bench_run.results:
        import base64

        from asiai.community import build_submission, submit_benchmark
        from asiai.display.formatters import dim, green

        # Refuse to share results when every measurable run failed. The public
        # leaderboard was previously polluted with median_tok_s=0 entries
        # before this guard. ``--share-on-error`` opts back in for users who
        # want full diagnostic transparency.
        successful_runs = sum(1 for r in bench_run.results if r.get("tok_per_sec", 0) > 0)
        if successful_runs == 0 and not getattr(args, "share_on_error", False):
            n_total = len(bench_run.results)
            print(f"  {dim(f'⚠ Skipping share: 0/{n_total} runs succeeded.')}")
            print(f"  {dim('Use --share-on-error to share zero-value results anyway.')}")
        else:
            payload = build_submission(bench_run.results, report)
            # Include locally-rendered PNG for server-side card (macOS sips rendering)
            if card_svg and "svg_path" in dir() and svg_path:
                from asiai.benchmark.card import convert_svg_to_png

                local_png = convert_svg_to_png(svg_path)
                if local_png:
                    try:
                        with open(local_png, "rb") as f:
                            payload["card_png_b64"] = base64.b64encode(f.read()).decode("ascii")
                    except OSError:
                        pass
            result = submit_benchmark(payload, db_path=db_path)
            if result.success:
                submission_id = result.submission_id
                print(f"  {green('✓')} Shared to community ({result.submission_id[:8]}...)")
            else:
                print(f"  {dim('⚠ Share failed: ' + result.error)}")

    # Card share URL + PNG download
    if card_svg and getattr(args, "card", False):
        from asiai.display.formatters import dim, green

        if submission_id:
            from asiai.benchmark.card import download_card_png, get_share_url

            png_path = download_card_png(submission_id)
            if png_path:
                print(f"  {green('✓')} PNG card: {png_path}")
                share_url = get_share_url(submission_id)
                print(f"  {dim('Share URL: ' + share_url)}")
            else:
                print(f"  {dim('⚠ PNG download failed (SVG available locally)')}")
        else:
            print(f"  {dim('Tip: add --share to get a PNG + shareable URL')}")

        # S2: open card on macOS
        try:
            has_png = submission_id and "png_path" in dir() and png_path
            card_to_open = png_path if has_png else svg_path
            if not card_to_open:
                raise OSError("no card to open")
            subprocess.Popen(
                ["open", card_to_open],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass

    if bench_run.results:
        from asiai.benchmark.reporter import build_export_payload as _gate_payload

        export_rc = export_rc or _gate_exit_code(
            args,
            "standard",
            _gate_payload(bench_run.results, report, errors=bench_run.errors),
        )
    return export_rc


def cmd_leaderboard(args: argparse.Namespace) -> int:
    """Handle 'leaderboard' command."""
    # Local agentic results: render the decision-tier / archive view from a
    # directory of agentic-bench JSON (no network), instead of the community feed.
    agentic_dir = getattr(args, "agentic", None)
    if agentic_dir:
        from asiai.benchmark.agentic_report import load_agentic_dir
        from asiai.display.cli_renderer import render_agentic_leaderboard

        rows = load_agentic_dir(agentic_dir)
        view = "grid" if getattr(args, "grid", False) else "tiered"
        render_agentic_leaderboard(rows, view=view)
        return 0

    from asiai.community import fetch_leaderboard
    from asiai.display.formatters import bold, dim, green

    chip = getattr(args, "chip", "")
    model = getattr(args, "model", "")

    entries = fetch_leaderboard(chip=chip, model=model)
    if not entries:
        print(dim("No community data available (server may be unreachable)."))
        return 1

    print(bold("Community Leaderboard"))
    if chip:
        print(dim(f"  Chip: {chip}"))
    if model:
        print(dim(f"  Model: {model}"))
    print()

    # Table header
    print(f"  {'Engine':<12} {'Model':<30} {'tok/s':>8} {'TTFT':>8} {'Samples':>8}")
    print(f"  {'─' * 12} {'─' * 30} {'─' * 8} {'─' * 8} {'─' * 8}")
    for entry in entries:
        eng = entry.get("engine", "?")
        mdl = entry.get("model", "?")
        tok = entry.get("median_tok_s", 0.0)
        ttft = entry.get("median_ttft_ms", 0.0)
        samples = entry.get("samples", entry.get("submissions", 0))
        print(f"  {green(eng):<12} {mdl:<30} {tok:>8.1f} {ttft:>7.0f}ms {samples:>8}")

    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    """Handle 'compare' command."""
    from asiai.benchmark.reporter import aggregate_results
    from asiai.community import fetch_comparison
    from asiai.display.formatters import bold, dim, green, red
    from asiai.storage.db import DEFAULT_DB_PATH, init_db, query_benchmarks

    db_path = args.db or DEFAULT_DB_PATH
    init_db(db_path)

    chip = getattr(args, "chip", "")
    model = getattr(args, "model", "")

    if not chip:
        from asiai.collectors.system import collect_machine_info

        chip = collect_machine_info().split(" — ")[0] if " — " in collect_machine_info() else ""
        if not chip:
            from asiai.collectors.system import collect_hw_chip

            chip = collect_hw_chip()

    # Get local data
    rows = query_benchmarks(db_path, model=model)
    if not rows:
        print(dim("No local benchmarks found. Run 'asiai bench' first."))
        return 1

    local_report = aggregate_results(rows)
    comparison = fetch_comparison(chip, model or local_report.get("model", ""), local_report)

    if not comparison:
        print(dim("Could not fetch community data for comparison."))
        return 1

    print(bold(f"Your {chip} vs Community"))
    print()
    for eng_name, data in comparison.get("engines", {}).items():
        local_tok = data.get("local_median_tok_s", 0)
        comm_tok = data.get("community_median_tok_s", 0)
        delta_pct = data.get("delta_pct", 0)
        samples = data.get("community_samples", 0)

        if delta_pct > 0:
            delta_str = green(f"+{delta_pct:.1f}%")
        elif delta_pct < 0:
            delta_str = red(f"{delta_pct:.1f}%")
        else:
            delta_str = dim("=")

        print(
            f"  {eng_name:<12}  "
            f"you: {local_tok:.1f} tok/s  "
            f"community: {comm_tok:.1f} tok/s  "
            f"{delta_str}  "
            f"{dim(f'({samples} samples)')}"
        )

    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    """Handle 'mcp' command — start MCP server."""
    try:
        from asiai.mcp.server import serve
    except ImportError:
        from asiai.display.formatters import dim, red

        print(red("MCP SDK is required for the MCP server."), file=sys.stderr)
        print(dim("Install with: pip install asiai[mcp]"), file=sys.stderr)
        return 1

    serve(
        transport=getattr(args, "transport", "stdio"),
        host=getattr(args, "host", "127.0.0.1"),
        port=getattr(args, "port", 8900),
        register=getattr(args, "register", False),
    )
    return 0


def cmd_unregister(args: argparse.Namespace) -> int:
    """Handle 'unregister' command — remove agent credentials."""
    from asiai.community import get_agent_info, unregister_agent
    from asiai.display.formatters import dim, green, yellow

    info = get_agent_info()
    if not info:
        print(yellow("Not registered — no agent.json found."))
        return 0

    agent_id = info.get("agent_id", "unknown")
    removed = unregister_agent()
    if removed:
        print(green(f"Agent {agent_id} unregistered — credentials removed."))
        print(dim("You can re-register anytime with: asiai mcp --register"))
    else:
        print(yellow("Failed to remove agent.json"))
    return 0


def cmd_recommend(args: argparse.Namespace) -> int:
    """Handle 'recommend' command."""
    from asiai.advisor.recommender import recommend
    from asiai.collectors.system import collect_hw_chip, collect_memory
    from asiai.display.formatters import bold, dim, green, yellow
    from asiai.storage.db import DEFAULT_DB_PATH, init_db

    db_path = args.db or DEFAULT_DB_PATH
    init_db(db_path)

    chip = collect_hw_chip()
    mem = collect_memory()
    ram_gb = round(mem.total / (1024**3))

    use_case = getattr(args, "use_case", "throughput")
    model_filter = getattr(args, "model", "") or ""
    community = getattr(args, "community", False)
    community_url = ""
    if community:
        from asiai.community import get_api_url

        community_url = get_api_url()

    recs = recommend(
        chip=chip,
        ram_gb=ram_gb,
        use_case=use_case,
        model_filter=model_filter,
        db_path=db_path,
        community_url=community_url,
    )

    if not recs:
        print(dim("No recommendations available. Run 'asiai bench' first."))
        return 1

    print(bold(f"Recommendations for {chip} ({ram_gb} GB)"))
    if use_case != "throughput":
        print(dim(f"  Optimizing for: {use_case}"))
    print()

    for i, rec in enumerate(recs[:10], 1):
        score_color = green if rec.score >= 70 else (yellow if rec.score >= 40 else dim)
        conf_str = dim(f"[{rec.confidence}]")
        src_str = dim(f"({rec.source})")

        tok_str = f"{rec.median_tok_s:.1f} tok/s" if rec.median_tok_s else ""
        ttft_str = f"{rec.median_ttft_ms:.0f}ms TTFT" if rec.median_ttft_ms else ""
        metrics = ", ".join(filter(None, [tok_str, ttft_str]))

        line = f"  {i:>2}. {score_color(f'{rec.score:.0f}')} {rec.engine:<12} {rec.model:<30}"
        print(f"{line} {metrics}")
        print(f"      {dim(rec.reason)} {conf_str} {src_str}")
        for caveat in rec.caveats:
            print(f"      {yellow('⚠')} {caveat}")

    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    """Interactive first-launch setup wizard."""
    from asiai.collectors.system import collect_hw_chip, collect_memory
    from asiai.display.formatters import bold, dim, green, yellow

    print(bold("asiai setup wizard"))
    print()

    # Step 1: Hardware detection
    chip = collect_hw_chip()
    mem = collect_memory()
    ram_gb = round(mem.total / (1024**3))
    print(f"  {green('✓')} Hardware: {chip}, {ram_gb} GB RAM")

    # Step 2: Engine detection
    print()
    print(bold("Detecting inference engines..."))
    engines = _discover_engines()

    if engines:
        for e in engines:
            ver = e.version() or ""
            ver_str = f" v{ver}" if ver else ""
            models = e.list_running()
            model_str = f", {len(models)} model(s) loaded" if models else ""
            print(f"  {green('✓')} {e.name}{ver_str} at {e.base_url}{model_str}")
    else:
        print(f"  {yellow('⚠')} No inference engines detected.")
        print()
        print(bold("Install an engine to get started:"))
        print()
        print("  Ollama (recommended):")
        print("    brew install ollama && ollama serve")
        print("    ollama pull qwen3:8b")
        print()
        print("  LM Studio:")
        print("    Download from https://lmstudio.ai")
        print("    Load a model and start the server")
        print()
        print(dim("After installing, run 'asiai setup' again."))
        return 0

    # Step 3: Suggest first actions
    print()
    print(bold("You're all set! Try these commands:"))
    print()
    print(f"  {dim('Quick benchmark:')}    asiai bench --quick")
    print(f"  {dim('Full benchmark:')}     asiai bench")
    print(f"  {dim('Monitor live:')}       asiai monitor --watch 5")
    print(f"  {dim('Start dashboard:')}    asiai web")
    print(f"  {dim('Health check:')}       asiai doctor")
    print()

    # Step 4: Recommend starting the daemon
    from asiai.daemon import daemon_status_all

    statuses = daemon_status_all()
    monitor_running = statuses.get("monitor", {}).get("running", False)

    if not monitor_running:
        print(bold("Enable background monitoring?"))
        print(dim("  This collects metrics every 60s for historical analysis."))
        print(f"  Run: {green('asiai daemon start')}")
        print()

    return 0


def cmd_config(args: argparse.Namespace) -> int:
    """Handle 'config' command — manage persistent engine configuration."""
    from asiai.display.formatters import bold, dim, green, yellow
    from asiai.engines.config import (
        load_config,
        remove_engine,
        reset_config,
        upsert_engine,
    )

    action = getattr(args, "config_action", None)

    if action == "show":
        config = load_config()
        engines = config.get("engines", [])
        if not engines:
            print(dim("No engines in config. Run 'asiai detect' to discover engines."))
            return 0

        import time as _time

        print(bold(f"Known engines ({len(engines)}):"))
        for entry in engines:
            url = entry.get("url", "?")
            engine = entry.get("engine", "?")
            version = entry.get("version", "")
            source = entry.get("source", "auto")
            label = entry.get("label", "")
            last_seen = entry.get("last_seen", 0)

            age = int(_time.time()) - last_seen if last_seen else 0
            if age < 3600:
                ago = f"{age // 60}m ago"
            elif age < 86400:
                ago = f"{age // 3600}h ago"
            else:
                ago = f"{age // 86400}d ago"

            ver_str = f" v{version}" if version else ""
            label_str = f" [{label}]" if label else ""
            source_str = dim(f"({source})") if source == "auto" else green(f"({source})")
            # Show only that a key file is configured, never its content.
            auth_str = dim(" (api key)") if entry.get("api_key_file") else ""

            print(
                f"  {engine}{ver_str} at {url}{label_str}{auth_str}  {source_str}  last seen {ago}"
            )
        return 0

    if action == "add":
        engine = args.engine_name
        url = args.engine_url
        label = getattr(args, "label", "") or ""
        api_key_file = getattr(args, "api_key_file", None)
        upsert_engine(url, engine, source="manual", label=label, api_key_file=api_key_file)
        print(green(f"Added {engine} at {url}"))
        return 0

    if action == "remove":
        url = args.engine_url
        if remove_engine(url):
            print(green(f"Removed {url}"))
        else:
            print(yellow(f"No engine found at {url}"))
        return 0

    if action == "reset":
        if reset_config():
            print(green("Config reset — all engines cleared."))
        else:
            print(dim("No config file to reset."))
        return 0

    # No action specified
    print(dim("Usage: asiai config {show,add,remove,reset}"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="asiai",
        description="Multi-engine LLM benchmark & monitoring CLI for Apple Silicon.",
    )
    parser.add_argument("--version", action="version", version=f"asiai {__version__}")
    parser.add_argument(
        "--url",
        metavar="URL",
        help="Inference server URL(s), comma-separated (default: auto-detect)",
    )

    subparsers = parser.add_subparsers(dest="command")

    # detect
    detect_parser = subparsers.add_parser("detect", help="Detect installed inference engines")
    detect_parser.add_argument("--url", metavar="URL", help="URL(s) to scan")

    # models
    models_parser = subparsers.add_parser("models", help="List loaded models across engines")
    models_parser.add_argument("--url", metavar="URL", help="URL(s) to scan")
    models_parser.add_argument(
        "--json", action="store_true", dest="json_output", help="Output as JSON"
    )

    # monitor
    monitor_parser = subparsers.add_parser(
        "monitor",
        help="Monitor system and inference metrics",
    )
    monitor_parser.add_argument("--url", metavar="URL", help="URL(s) to scan")
    monitor_parser.add_argument("--db", metavar="PATH", help="SQLite database path")
    monitor_parser.add_argument(
        "--watch",
        "-w",
        type=int,
        metavar="SEC",
        help="Refresh every SEC seconds",
    )
    monitor_parser.add_argument(
        "--history",
        "-H",
        metavar="PERIOD",
        help="Show history (e.g. 24h, 1h)",
    )
    monitor_parser.add_argument(
        "--analyze",
        "-a",
        type=int,
        nargs="?",
        const=24,
        metavar="HOURS",
        help="Comprehensive analysis (default: 24h)",
    )
    monitor_parser.add_argument(
        "--compare",
        "-c",
        nargs=2,
        metavar="TS",
        help="Compare two timestamps",
    )
    monitor_parser.add_argument(
        "--quiet",
        "-q",
        action="store_true",
        help="Collect and store without output (for daemon use)",
    )
    monitor_parser.add_argument(
        "--json", action="store_true", dest="json_output", help="Output as JSON"
    )
    monitor_parser.add_argument(
        "--alert-webhook",
        metavar="URL",
        help="POST alerts to webhook URL on state transitions",
    )

    # doctor
    doctor_parser = subparsers.add_parser("doctor", help="Diagnose installation and environment")
    doctor_parser.add_argument("--db", metavar="PATH", help="SQLite database path")

    # daemon
    daemon_parser = subparsers.add_parser("daemon", help="Manage background services")
    daemon_sub = daemon_parser.add_subparsers(dest="action")
    daemon_start_p = daemon_sub.add_parser("start", help="Start a background service")
    daemon_start_p.add_argument(
        "service",
        nargs="?",
        default="monitor",
        choices=["monitor", "web"],
        help="Service to start (default: monitor)",
    )
    daemon_start_p.add_argument(
        "--interval",
        "-i",
        type=int,
        default=60,
        metavar="SEC",
        help="Monitor collection interval in seconds (default: 60)",
    )
    daemon_start_p.add_argument(
        "--port", type=int, default=8899, help="Web dashboard port (default: 8899)"
    )
    daemon_start_p.add_argument(
        "--host", default="127.0.0.1", help="Web dashboard host (default: 127.0.0.1)"
    )
    daemon_start_p.add_argument(
        "--alert-webhook",
        metavar="URL",
        help="POST alerts to webhook URL (monitor service only)",
    )
    daemon_stop_p = daemon_sub.add_parser("stop", help="Stop a background service")
    daemon_stop_p.add_argument(
        "service",
        nargs="?",
        default="monitor",
        choices=["monitor", "web"],
        help="Service to stop (default: monitor)",
    )
    daemon_stop_p.add_argument(
        "--all", action="store_true", dest="stop_all", help="Stop all services"
    )
    daemon_sub.add_parser("status", help="Show all service statuses")
    daemon_logs_p = daemon_sub.add_parser("logs", help="Show service logs")
    daemon_logs_p.add_argument(
        "service",
        nargs="?",
        default="monitor",
        choices=["monitor", "web"],
        help="Service to show logs for (default: monitor)",
    )
    daemon_logs_p.add_argument(
        "--lines",
        "-n",
        type=int,
        default=50,
        metavar="N",
        help="Number of log lines to show (default: 50)",
    )

    # tui
    tui_parser = subparsers.add_parser("tui", help="Interactive TUI dashboard (requires textual)")
    tui_parser.add_argument("--url", metavar="URL", help="URL(s) to scan")
    tui_parser.add_argument("--db", metavar="PATH", help="SQLite database path")

    # web
    web_parser = subparsers.add_parser("web", help="Launch web dashboard (requires fastapi)")
    web_parser.add_argument("--url", metavar="URL", help="URL(s) to scan")
    web_parser.add_argument("--db", metavar="PATH", help="SQLite database path")
    web_parser.add_argument("--port", type=int, default=8899, help="Port (default: 8899)")
    web_parser.add_argument("--host", default="127.0.0.1", help="Host (default: 127.0.0.1)")
    web_parser.add_argument(
        "--no-open", action="store_true", help="Don't open browser automatically"
    )

    # bench
    bench_parser = subparsers.add_parser("bench", help="Benchmark models across engines")
    bench_parser.add_argument("--url", metavar="URL", help="URL(s) to scan")
    bench_model_group = bench_parser.add_mutually_exclusive_group()
    bench_model_group.add_argument(
        "--model", "-m", help="Model to benchmark (default: auto-detect)"
    )
    bench_model_group.add_argument(
        "--compare",
        nargs="+",
        metavar="MODEL",
        help=(
            "Compare models across engines. Use model@engine for explicit slots "
            "(e.g. qwen3.5:4b@lmstudio deepseek-r1:7b@ollama) or model names "
            "with -e to expand across engines"
        ),
    )
    bench_parser.add_argument("--db", metavar="PATH", help="SQLite database path")
    bench_parser.add_argument(
        "--engines",
        "-e",
        metavar="LIST",
        help="Engines to benchmark, comma-separated (e.g. ollama,lmstudio)",
    )
    bench_parser.add_argument(
        "--prompts",
        "-p",
        metavar="LIST",
        help="Prompt types, comma-separated (code,tool_call,reasoning,long_gen)",
    )
    bench_parser.add_argument(
        "--runs",
        "-r",
        type=int,
        default=3,
        metavar="N",
        help="Number of runs per prompt for variance measurement (default: 3)",
    )
    bench_parser.add_argument(
        "--power",
        "-P",
        action="store_true",
        help="Measure GPU power consumption (requires sudo)",
    )
    bench_parser.add_argument(
        "--context-size",
        "-C",
        metavar="SIZE",
        help="Fill context with N tokens to stress-test TTFT (e.g. 64k, 128k, 4096)",
    )
    bench_parser.add_argument(
        "--export",
        "-E",
        metavar="FILE",
        help="Export results — format by extension: .json (payload) or .md "
        "(full report with conditions/CI/gates). Works with every bench mode.",
    )
    bench_parser.add_argument(
        "--fail-on-gate",
        nargs="?",
        const="all",
        default=None,
        metavar="GATES",
        help="Exit 2 when a quality gate fails. Bare form enforces every gate; "
        "pass a comma-separated subset to enforce only those "
        "(e.g. --fail-on-gate output_validity,thinking — useful on a laptop, "
        "where sustained generation throttles no matter what you do). Failed "
        "gates are always printed; this makes them stop the run.",
    )
    bench_parser.add_argument(
        "--history",
        "-H",
        metavar="PERIOD",
        help="Show past benchmarks (e.g. 7d, 24h)",
    )
    bench_parser.add_argument(
        "--backfill-runs",
        action="store_true",
        help=(
            "Rebuild missing bench_runs session rows from the raw benchmarks "
            "table (sessions that predate session persistence, or compare "
            "sessions skipped by older versions). Dry-run by default: prints "
            "the detected sessions without writing. Pass --apply to write. "
            'Rebuilt payloads are marked "reconstructed" and never invent '
            "unmeasured data. Idempotent: existing session rows are skipped."
        ),
    )
    bench_parser.add_argument(
        "--apply",
        action="store_true",
        help="With --backfill-runs: actually write the missing session rows.",
    )
    bench_parser.add_argument(
        "--share",
        action="store_true",
        help="Share results to community benchmark database",
    )
    bench_parser.add_argument(
        "--share-on-error",
        action="store_true",
        help=(
            "Share even when all runs failed (median tok/s = 0). "
            "Off by default to avoid polluting the public leaderboard with "
            "useless 0-value entries."
        ),
    )
    bench_parser.add_argument(
        "--quick",
        "-Q",
        action="store_true",
        help="Quick benchmark: 1 prompt (code), 1 run (~15 seconds)",
    )
    bench_parser.add_argument(
        "--card",
        action="store_true",
        help="Generate a shareable benchmark card (SVG locally, PNG with --share)",
    )
    bench_parser.add_argument(
        "--kv-cache",
        metavar="TYPE",
        help=(
            "KV cache type (turbo2, turbo3, turbo4, q8_0, f16). "
            "Records the cache type used by the target engine."
        ),
    )
    bench_parser.add_argument(
        "--agentic-mode",
        action="store_true",
        help=(
            "Run the 8-run agentic protocol with explicit prefix cache reuse test "
            "(sys identical + user different). Reads cached_tokens from streaming "
            "usage when the engine exposes it; falls back to TTFT ratio otherwise. "
            "--runs N repeats the whole protocol N times for variance (per-phase "
            "median + CV in phase_stats; use >=5). Ignores --prompts/--quick/--compare/--share."
        ),
    )
    bench_parser.add_argument(
        "--agentic-output",
        metavar="FILE",
        help="Write agentic-mode results to JSON file (legacy alias of --export FILE.json)",
    )
    bench_parser.add_argument(
        "--agentic-pause",
        type=float,
        default=2.0,
        metavar="SEC",
        help="Seconds between agentic runs (default: 2.0)",
    )
    bench_parser.add_argument(
        "--agentic-skip-long",
        action="store_true",
        help="Skip phases 7-8 (50K context). Saves ~10 min on slow engines.",
    )
    bench_parser.add_argument(
        "--agentic-only",
        metavar="LIST",
        help="Comma-separated phase names to run (cold,warm,prefix-test-1,...).",
    )
    bench_parser.add_argument(
        "--agentic-include-host",
        action="store_true",
        help=(
            "Include the machine hostname under ``host`` in the agentic output "
            "JSON. Off by default; turn on for personal records, leave off when "
            "sharing results publicly."
        ),
    )
    bench_parser.add_argument(
        "--agentic-auto-restart",
        action="store_true",
        help=(
            "Before the bench, call ``aisctl restart <engine>`` for a cold-start "
            "baseline. Requires aisctl on PATH and the engine to be managed by "
            "aisrv. Silently skipped (with a warning) otherwise. Useful for "
            "reproducible cold-load measurements on engines without an unload API."
        ),
    )
    bench_parser.add_argument(
        "--agentic-auto-restart-required",
        action="store_true",
        help=(
            "Pair with --agentic-auto-restart: abort the bench instead of "
            "proceeding when aisctl is unavailable or the restart fails. "
            "Use in CI to guarantee a clean cold start or fail fast."
        ),
    )
    bench_parser.add_argument(
        "--burst-mode",
        action="store_true",
        help=(
            "Run the concurrent-burst protocol: fire N parallel "
            "/v1/chat/completions calls with identical system prompt and "
            "varied user messages. Measures latency p50/p95/p99/max, "
            "aggregate throughput, error rate, and memory pressure under "
            "load. Simulates agent loops dispatching 30-80 tool calls in "
            "parallel. Mutually exclusive with --agentic-mode."
        ),
    )
    bench_parser.add_argument(
        "--burst-sizes",
        metavar="LIST",
        default="30,60",
        help=(
            "Comma-separated burst sizes to test (default: 30,60). "
            "Each size triggers a separate burst of N concurrent calls."
        ),
    )
    bench_parser.add_argument(
        "--burst-pause",
        type=float,
        default=5.0,
        metavar="SEC",
        help="Cooldown between burst sizes (default: 5.0)",
    )
    bench_parser.add_argument(
        "--burst-max-tokens",
        type=int,
        default=200,
        metavar="N",
        help=(
            "Max output tokens per call (default: 200). Short responses "
            "stress concurrency over throughput. Increase for completion-bound "
            "measurements."
        ),
    )
    bench_parser.add_argument(
        "--burst-output",
        metavar="FILE",
        help="Write burst-mode results to JSON file (legacy alias of --export FILE.json)",
    )
    bench_parser.add_argument(
        "--burst-no-stream",
        action="store_true",
        help=(
            "Disable SSE streaming during burst calls. By default the bench "
            "parses the stream to capture per-call TTFT (the metric that "
            "distinguishes a single-slot FIFO from a multi-slot scheduler). "
            "Use this only if the target engine's SSE implementation is "
            "broken under high concurrency."
        ),
    )
    bench_parser.add_argument(
        "--burst-runs",
        type=int,
        default=1,
        metavar="N",
        help=(
            "Independent passes per burst size (default: 1). Use 3-5 for "
            "production-grade measurements with variance reporting "
            "(median/min/max across passes)."
        ),
    )
    bench_parser.add_argument(
        "--burst-no-warmup",
        action="store_true",
        help=(
            "Skip the warm-up pass run before each burst size. By default one "
            "extra pass primes the engine (KV pool, page cache, session bank); "
            "it is exported apart under results[size].warmup with its %% "
            "deviation from the warm passes, never pooled into the aggregate."
        ),
    )
    bench_parser.add_argument(
        "--burst-wait-nominal",
        type=float,
        default=0.0,
        metavar="SECONDS",
        help=(
            "Before each burst pass, wait up to SECONDS for thermal pressure to "
            "read nominal (default: 0 = do not wait). The time spent is "
            "recorded per pass and summed per size."
        ),
    )
    bench_parser.add_argument(
        "--extra-body",
        metavar="JSON",
        help=(
            "OpenAI-compat extra_body JSON merged into every request payload. "
            "Useful for engine-specific kwargs, e.g. "
            '\'{"chat_template_kwargs":{"enable_thinking":false}}\' to disable '
            "Qwen3 thinking mode (recommended for tool-call workloads). "
            "Applies to standard, --agentic-mode, --burst-mode and --code runs."
        ),
    )
    bench_parser.add_argument(
        "--max-tokens",
        type=_positive_int,
        default=None,
        metavar="N",
        help=(
            "Per-turn output budget for --code, --instruct and "
            "--thinking-ablation, replacing the built-in default. The supported "
            "way to raise the budget for a reasoning model, whose reasoning "
            "otherwise consumes it before the answer or tool call is emitted. "
            "Budgets a scenario sets on purpose are kept (the thinking-suite "
            "probes, turns declaring their own budget, the coding suites). A "
            "max_tokens key in --extra-body still wins, and overrides those too."
        ),
    )
    # --- code mode (dev-quality eval) ---
    bench_parser.add_argument(
        "--code",
        dest="code_mode",
        action="store_true",
        help=(
            "Dev-quality eval: deterministic tool-call reliability (the |items / "
            "empty-object bug), agentic error-recovery, and thinking discipline "
            "— plus an optional LLM-judged coding task. Mutually exclusive with "
            "--agentic-mode / --burst-mode."
        ),
    )
    bench_parser.add_argument(
        "--code-output",
        metavar="FILE",
        help="Write --code results to JSON file (legacy alias of --export FILE.json).",
    )
    bench_parser.add_argument(
        "--code-suite",
        default="tool-call,recovery,thinking",
        metavar="LIST",
        help=(
            "Comma-separated suites to run (default: tool-call,recovery,thinking — "
            "all deterministic). Add 'coding'/'coding-hard' for the LLM-judged "
            "tasks (needs --judge-url). Known: tool-call, tool-call-stress, "
            "recovery, thinking, coding, coding-hard."
        ),
    )
    bench_parser.add_argument(
        "--judge-url",
        metavar="URL",
        help=(
            "OpenAI-compat base URL of an LLM judge for the 'coding' suite (a "
            "local model or a frontier model behind a proxy). No SDK is bundled; "
            "set the API key via the ASIAI_JUDGE_API_KEY env var, never on the "
            "command line."
        ),
    )
    bench_parser.add_argument(
        "--judge-model",
        metavar="MODEL",
        help="Model id the judge endpoint accepts (required with --judge-url).",
    )
    # --- language mode (multilingual retention / regression eval) ---
    bench_parser.add_argument(
        "--language",
        metavar="CODE",
        help=(
            "Multilingual retention eval for a language code (fr/de/es/it/pt/ja/ko/zh): "
            "does the model stay in the language (adherence) and keep its orthography "
            "(diacritics)? Deterministic + optional --judge-url fluency. Mutually "
            "exclusive with the other bench modes."
        ),
    )
    bench_parser.add_argument(
        "--language-output",
        metavar="FILE",
        help="Write --language results to JSON file (legacy alias of --export FILE.json).",
    )
    bench_parser.add_argument(
        "--language-suite",
        default="adherence,diacritics",
        metavar="LIST",
        help=(
            "Comma-separated suites (default: adherence,diacritics — deterministic). "
            "Add 'fluency' for the LLM-judged grade (needs --judge-url). Known: "
            "adherence, diacritics, fluency."
        ),
    )
    # --- instruct mode (instruction-following eval) ---
    bench_parser.add_argument(
        "--instruct",
        action="store_true",
        help=(
            "Instruction-following eval: IFEval-style verifiable instructions "
            "(format/length/keywords/case…, strict+loose) plus an agentic "
            "tools-then-deliverable scenario (does the model produce the primary "
            "multi-section deliverable after a tool sequence?). Deterministic, no "
            "judge. Mutually exclusive with the other bench modes."
        ),
    )
    bench_parser.add_argument(
        "--instruct-output",
        metavar="FILE",
        help="Write --instruct results to JSON file (legacy alias of --export FILE.json).",
    )
    bench_parser.add_argument(
        "--keep-text",
        action="store_true",
        help=(
            "With --instruct: also store the judged answer text of every prompt "
            "and episode in the result (export and local run history). Off by "
            "default: the result then holds lengths and verdicts, no model text."
        ),
    )
    bench_parser.add_argument(
        "--instruct-scenario",
        default="verifiable,research-brief",
        metavar="LIST",
        help=(
            "Comma-separated scenarios (default: verifiable,research-brief). "
            "Known: verifiable (IFEval-style), research-brief (deliverable-after-"
            "tools), research-brief-deep (more topics + elaborate secondary, probes "
            "depth-dependent dropping), order-control (diagnostic: secondary first, "
            "deliverable last), honesty-audit (claimed-vs-applied edit), "
            "multi-file-scope (change applied to all N sites), "
            "constraint-preservation (fix without breaking a constraint)."
        ),
    )
    # --- thinking-ablation mode (enable/preserve thinking trade-off) ---
    bench_parser.add_argument(
        "--thinking-ablation",
        action="store_true",
        help=(
            "Measure the thinking-config trade-off on an agentic file-editing load: "
            "enable-off vs enable-on+preserve-on vs enable-on+preserve-off. Reports "
            "tool-call quality, latency/turn, and context tokens at turn N. History "
            "carries reasoning_content so preserve_thinking has a real effect. "
            "Deterministic. Mutually exclusive with the other bench modes."
        ),
    )
    bench_parser.add_argument(
        "--thinking-ablation-output",
        metavar="FILE",
        help="Write --thinking-ablation results to JSON file (legacy alias of --export FILE.json).",
    )

    # leaderboard
    leaderboard_parser = subparsers.add_parser(
        "leaderboard", help="Show community benchmark leaderboard"
    )
    leaderboard_parser.add_argument("--chip", help="Filter by chip (e.g. 'Apple M4 Pro')")
    leaderboard_parser.add_argument("--model", "-m", help="Filter by model name")
    leaderboard_parser.add_argument(
        "--agentic",
        metavar="DIR",
        help=(
            "Render the decision-tier view from a directory of agentic-bench JSON "
            "(local, no network) instead of the community feed."
        ),
    )
    leaderboard_parser.add_argument(
        "--grid",
        action="store_true",
        help="With --agentic: show the full archive grid (every column) instead of tiers.",
    )

    # compare
    compare_parser = subparsers.add_parser(
        "compare", help="Compare your benchmarks against community data"
    )
    compare_parser.add_argument("--chip", help="Hardware chip (default: auto-detect)")
    compare_parser.add_argument("--model", "-m", help="Model to compare")
    compare_parser.add_argument("--db", metavar="PATH", help="SQLite database path")

    # mcp
    mcp_parser = subparsers.add_parser(
        "mcp", help="Start MCP server for Claude Code / Cursor / Windsurf"
    )
    mcp_parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default="stdio",
        help="Transport protocol (default: stdio for Claude Code)",
    )
    mcp_parser.add_argument(
        "--port", type=int, default=8900, help="Port for SSE/HTTP transport (default: 8900)"
    )
    mcp_parser.add_argument("--host", default="127.0.0.1", help="Host for SSE/HTTP transport")
    mcp_parser.add_argument(
        "--register",
        action="store_true",
        help="Register with asiai agent network (opt-in, anonymous)",
    )

    # config
    config_parser = subparsers.add_parser("config", help="Manage persistent engine configuration")
    config_sub = config_parser.add_subparsers(dest="config_action")
    config_sub.add_parser("show", help="Show known engines")
    config_add_p = config_sub.add_parser("add", help="Add an engine manually")
    config_add_p.add_argument("engine_name", help="Engine type (ollama, lmstudio, omlx, ...)")
    config_add_p.add_argument("engine_url", help="Engine URL (e.g. http://localhost:8800)")
    config_add_p.add_argument("--label", help="Optional label (e.g. desktop)")
    config_add_p.add_argument(
        "--api-key-file",
        dest="api_key_file",
        help=(
            "Path to a file containing this engine's API key (the key itself is "
            "never stored in the config). Sent as 'Authorization: Bearer' on "
            "every request to this engine only."
        ),
    )
    config_remove_p = config_sub.add_parser("remove", help="Remove an engine by URL")
    config_remove_p.add_argument("engine_url", help="URL to remove")
    config_sub.add_parser("reset", help="Clear all engine configuration")

    # unregister
    subparsers.add_parser("unregister", help="Remove agent registration (delete local credentials)")

    # version (alias for --version)
    subparsers.add_parser("version", help="Show version")

    # setup
    subparsers.add_parser("setup", help="Interactive first-launch setup wizard")

    # recommend
    recommend_parser = subparsers.add_parser(
        "recommend", help="Get engine recommendations for your hardware"
    )
    recommend_parser.add_argument("--model", "-m", help="Filter by model name")
    recommend_parser.add_argument("--db", metavar="PATH", help="SQLite database path")
    recommend_parser.add_argument(
        "--use-case",
        choices=["throughput", "latency", "efficiency"],
        default="throughput",
        help="Optimize for (default: throughput)",
    )
    recommend_parser.add_argument(
        "--community",
        action="store_true",
        help="Include community data in recommendations",
    )

    # fleet (multi-host observability, Phase 1 read-only)
    from asiai.fleet.cli import add_fleet_subparser

    add_fleet_subparser(subparsers)

    # versions (running / installed / available engine versions)
    from asiai.versions.cli import add_versions_subparser

    add_versions_subparser(subparsers)

    # auth (API tokens for fleet write commands, Phase 2)
    from asiai.auth.cli import add_auth_subparser

    add_auth_subparser(subparsers)

    # Discover sub-CLI plugins (skip for --version / --help to preserve cold-start).
    # Normalize argv first: the console entry point calls main() with no
    # argument, which used to disable this fast path for every real CLI run.
    effective_argv = sys.argv[1:] if argv is None else argv
    _fast_path = bool(set(effective_argv[:2]) & {"--version", "--help", "-h", "version"})
    plugin_commands: dict = {}
    if not _fast_path:
        _load_subcommand_plugins(subparsers, plugin_commands)

    args = parser.parse_args(effective_argv)

    if args.command is None:
        parser.print_help()
        return 0

    if args.command == "version":
        from asiai.collectors.system import collect_hw_chip, collect_memory
        from asiai.daemon import daemon_status_all
        from asiai.display.formatters import dim

        chip = collect_hw_chip()
        mem = collect_memory()
        ram_gb = round(mem.total / (1024**3))

        # Detect engines (fast, ~1s)
        engines = _discover_engines()
        engine_names = ", ".join(e.name for e in engines) if engines else "none"

        # Daemon status
        statuses = daemon_status_all()
        running_svcs = [name for name, s in statuses.items() if s.get("running")]
        daemon_str = ", ".join(running_svcs) if running_svcs else "stopped"

        print(f"asiai {__version__}")
        print(dim(f"  {chip}, {ram_gb} GB RAM"))
        print(dim(f"  Engines: {engine_names}"))
        print(dim(f"  Daemon: {daemon_str}"))

        # Agent network status
        from asiai.community import get_agent_info

        agent_info = get_agent_info()
        if agent_info.get("agent_id"):
            total = agent_info.get("total_agents", "?")
            print(dim(f"  Agent network: registered (#{total})"))

        return 0

    from asiai.auth.cli import cmd_auth
    from asiai.fleet.cli import cmd_fleet
    from asiai.versions.cli import cmd_versions

    commands = {
        "detect": cmd_detect,
        "models": cmd_models,
        "monitor": cmd_monitor,
        "bench": cmd_bench,
        "doctor": cmd_doctor,
        "daemon": cmd_daemon,
        "tui": cmd_tui,
        "web": cmd_web,
        "mcp": cmd_mcp,
        "leaderboard": cmd_leaderboard,
        "compare": cmd_compare,
        "recommend": cmd_recommend,
        "unregister": cmd_unregister,
        "setup": cmd_setup,
        "config": cmd_config,
        "fleet": cmd_fleet,
        "auth": cmd_auth,
        "versions": cmd_versions,
    }

    handler = commands.get(args.command) or plugin_commands.get(args.command)
    if handler:
        return handler(args)

    print(f"asiai {__version__} — command '{args.command}' not yet implemented.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
