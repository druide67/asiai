"""Engine auto-detection with 3-layer cascade.

Layer 1: Persistent config (~/.config/asiai/engines.json)
Layer 2: Port scanning (default + extended ports)
Layer 3: Process detection (ps + lsof)

Engines discovered in L2/L3 are auto-persisted to L1 for faster
subsequent detection.
"""

from __future__ import annotations

import json
import logging
import subprocess
from urllib.error import URLError
from urllib.request import Request, urlopen

_LMSTUDIO_APP_PLIST = "/Applications/LM Studio.app/Contents/Info.plist"

logger = logging.getLogger("asiai.engines.detect")

# Max response body size (10 MB) to prevent memory exhaustion from rogue servers.
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024

# Map process command names to engine identifiers.
_PORT_PROCESS_MAP: dict[str, str] = {
    # mlx_vlm before mlx_lm: the names differ by one character and a substring
    # match on the shorter key must never claim the longer project's process.
    "mlx_vlm": "mlxvlm",
    "mlx_lm": "mlxlm",
    "llama-server": "llamacpp",
    "llama_server": "llamacpp",
    "omlx": "omlx",
    "vmlx": "vmlx",
    "vllm": "vllm_mlx",
    "exo": "exo",
    "ollama": "ollama",
    "rapid-mlx": "rapidmlx",
    "mtplx": "mtplx",
    "mlx-serve": "mlxserve",
    "splash": "splash",
}

_TURBO_CACHE_PATTERNS = ["turbo2", "turbo3", "turbo4"]


def detect_kv_cache_type(port: int = 0) -> str:
    """Detect TurboQuant KV cache type from running process arguments.

    Scans ``ps aux`` for llama-server processes and checks for
    ``--cache-type-k`` or ``--cache-type-v`` arguments containing
    turbo2/turbo3/turbo4.

    Returns the most compressed turbo type found, or empty string.
    """
    try:
        ps_out = subprocess.run(
            ["ps", "axo", "pid,command"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""

    for line in ps_out.splitlines():
        if "llama-server" not in line and "llama_server" not in line:
            continue
        if port and f"--port {port}" not in line and f"--port={port}" not in line:
            continue
        for pat in _TURBO_CACHE_PATTERNS:
            if pat in line:
                return pat
    return ""


# Default ports to scan when no explicit URL is given.
DEFAULT_URLS = [
    "http://localhost:11434",  # Ollama default
    "http://localhost:1234",  # LM Studio default
    "http://localhost:8080",  # mlx-lm / llama.cpp default
    "http://localhost:8000",  # oMLX / vllm-mlx / Splash default
    "http://localhost:11234",  # mlx-serve default
    "http://localhost:52415",  # Exo default
]

# Extended ports scanned in L2 to catch non-standard configurations.
EXTENDED_SCAN_PORTS = [
    *range(8000, 8010),  # 8000-8009: oMLX, vllm-mlx, generic
    8080,
    8081,
    8082,  # mlx-lm, llama.cpp variants
]


def http_get_json(
    url: str,
    timeout: int = 5,
    headers: dict[str, str] | None = None,
) -> tuple[dict | None, dict[str, str]]:
    """Generic HTTP GET returning parsed JSON and lowercase headers.

    ``headers`` are extra request headers (e.g. an engine-bound
    Authorization header). Returns (None, {}) on any failure.
    """
    try:
        req = Request(url)
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                logger.warning("Response from %s exceeded %d bytes", url, _MAX_RESPONSE_BYTES)
                return None, {}
            data = json.loads(raw.decode())
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return data, headers
    except (URLError, OSError, ValueError, json.JSONDecodeError) as e:
        logger.debug("http_get_json %s failed: %s", url, e)
        return None, {}


def http_post_json(
    url: str,
    data: dict,
    timeout: int = 300,
    headers: dict[str, str] | None = None,
) -> tuple[dict | None, dict[str, str]]:
    """HTTP POST with JSON body, returning parsed JSON and lowercase headers.

    ``headers`` are extra request headers (e.g. an engine-bound
    Authorization header). Returns (None, {}) on any failure. On error,
    returns a dict with an "error" key describing the failure if possible.
    """
    try:
        body = json.dumps(data).encode()
        req = Request(url, data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            req.add_header(key, value)
        with urlopen(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_RESPONSE_BYTES + 1)
            if len(raw) > _MAX_RESPONSE_BYTES:
                logger.warning("Response from %s exceeded %d bytes", url, _MAX_RESPONSE_BYTES)
                return None, {}
            parsed = json.loads(raw.decode())
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return parsed, headers
    except TimeoutError:
        return {"error": "request timed out"}, {}
    except ConnectionRefusedError:
        return {"error": "connection refused"}, {}
    except URLError as e:
        reason = str(e.reason) if hasattr(e, "reason") else str(e)
        return {"error": f"connection error: {reason}"}, {}
    except (OSError, ValueError, json.JSONDecodeError) as e:
        logger.debug("http_post_json %s failed: %s", url, e)
        return None, {}


def _lmstudio_version_from_app() -> str:
    """Read LM Studio version from the macOS app bundle plist."""
    try:
        out = subprocess.run(
            [
                "/usr/libexec/PlistBuddy",
                "-c",
                "Print :CFBundleShortVersionString",
                _LMSTUDIO_APP_PLIST,
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip().split("+")[0]
    except Exception as e:
        logger.debug("Failed to read LM Studio plist: %s", e)
    return ""


def detect_port_process(port: int) -> str:
    """Identify engine process listening on port via lsof.

    Returns engine name string (e.g. "mlxlm", "llamacpp") or empty string.
    """
    try:
        out = subprocess.run(
            ["lsof", "-i", f":{port}", "-sTCP:LISTEN", "-Fn"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except Exception as e:
        logger.debug("lsof port %d failed: %s", port, e)
        return ""

    for line in out.splitlines():
        if line.startswith("c"):
            cmd = line[1:]  # strip "c" prefix
            for pattern, engine_name in _PORT_PROCESS_MAP.items():
                if pattern in cmd:
                    return engine_name
    return ""


def extract_port(base_url: str) -> int:
    """Extract port number from a base URL."""
    try:
        # "http://localhost:8080" -> "8080"
        host_port = base_url.split("//", 1)[-1].rstrip("/")
        if ":" in host_port:
            return int(host_port.rsplit(":", 1)[-1])
    except (ValueError, IndexError):
        pass
    return 0


def _model_entries(models: object) -> list[dict]:
    """The model objects of a /v1/models payload; empty for any other shape."""
    entries = models.get("data") if isinstance(models, dict) else None
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict)]


def _owned_by_mlx_serve(models: dict | None) -> bool:
    """True when a /v1/models payload carries an ``owned_by: "mlx-serve"`` entry."""
    return any(e.get("owned_by") == "mlx-serve" for e in _model_entries(models))


def _owned_by_splash(models: dict | None) -> bool:
    """True when a /v1/models payload carries an ``owned_by: "splash"`` entry."""
    return any(e.get("owned_by") == "splash" for e in _model_entries(models))


def _answers_any(base_url: str, routes: tuple[str, ...], kw: dict) -> bool:
    """True when one of *routes* returns a JSON document."""
    return any(http_get_json(f"{base_url}{route}", **kw)[0] is not None for route in routes)


def _splash_version(base_url: str) -> str:
    """Splash has no version endpoint: read the Homebrew keg of the serving process."""
    from asiai.collectors.system import running_engine_version

    return running_engine_version(base_url, ("splash",))


def _mlx_serve_version(base_url: str, kw: dict) -> str:
    """mlx-serve reports its version in /props once a model is loaded, and
    under the Ollama-style /api/version at any time."""
    props, _ = http_get_json(f"{base_url}/props", **kw)
    settings = props.get("settings") if isinstance(props, dict) else None
    version = settings.get("version") if isinstance(settings, dict) else None
    if not isinstance(version, str) or not version:
        data, _ = http_get_json(f"{base_url}/api/version", **kw)
        version = data.get("version") if isinstance(data, dict) else None
    return version if isinstance(version, str) else ""


def detect_engine_type(
    base_url: str,
    headers: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Detect which engine is running at the given URL.

    ``headers`` are attached to every probe of ``base_url`` (and only to
    ``base_url``) — used to authenticate against engines that require an
    API key on all routes, which would otherwise answer 401 and stay
    undetected.

    Detection cascade:
      1. GET /api/version answers  -> Ollama, unless /v1/models says
                                      owned_by:"mlx-serve", or lists no model
                                      while /props or /health answers
                                      -> mlx-serve
      2. GET /v1/models responds?
         2a. x-lm-studio-version header or /lms/version -> LM Studio
             owned_by:"mlx-serve"                       -> mlx-serve
             owned_by:"splash"                          -> Splash
         2b. GET /health {"status":"ok"} + /props       -> llama.cpp
         2c. owned_by:"omlx" or /admin/info             -> oMLX
         2d. owned_by:"rapid-mlx"                       -> Rapid-MLX
         2e. owned_by:"mtplx"                           -> MTPLX
         2f. owned_by:"vmlx" / "vllm-mlx" or /version   -> vMLX / vllm-mlx
         2g. detect_port_process(port)                  -> lsof result
         2h. fallback                                   -> mlx-lm
      3. Otherwise -> "unknown"
    """
    base_url = base_url.rstrip("/")
    # Passing the kwarg only when headers exist keeps the no-key path
    # byte-identical to before per-engine API keys existed.
    _kw: dict = {"headers": headers} if headers else {}

    # 1. Ollama: unique /api/version endpoint
    data, _ = http_get_json(f"{base_url}/api/version", **_kw)
    if isinstance(data, dict) and "version" in data:
        # mlx-serve speaks the Ollama wire too; its model list says who it is.
        models, _ = http_get_json(f"{base_url}/v1/models", **_kw)
        if _owned_by_mlx_serve(models):
            return "mlxserve", _mlx_serve_version(base_url, _kw)
        # With no model listed the owner is unknown: Ollama serves neither
        # /props nor /health, mlx-serve serves both.
        if not _model_entries(models) and _answers_any(base_url, ("/props", "/health"), _kw):
            return "mlxserve", _mlx_serve_version(base_url, _kw)
        version = data["version"]
        return "ollama", version if isinstance(version, str) else ""

    # 2. OpenAI-compatible: /v1/models
    data, resp_headers = http_get_json(f"{base_url}/v1/models", **_kw)
    if data is not None:
        # 2a. LM Studio signatures
        version = resp_headers.get("x-lm-studio-version", "")
        if version:
            return "lmstudio", version
        ver_data, _ = http_get_json(f"{base_url}/lms/version", **_kw)
        if ver_data and isinstance(ver_data, dict):
            if "version" in ver_data:
                return "lmstudio", ver_data["version"]
            if "error" in ver_data:
                return "lmstudio", _lmstudio_version_from_app()

        # mlx-serve answers /health and /props the way llama.cpp does, so it
        # has to be recognised before 2b.
        if _owned_by_mlx_serve(data):
            return "mlxserve", _mlx_serve_version(base_url, _kw)

        # Splash answers /health but not /props, so it would fall through to mlx-lm.
        if _owned_by_splash(data):
            return "splash", _splash_version(base_url)

        # 2b. llama.cpp: /health {"status":"ok"} AND /props must respond
        health_data, _ = http_get_json(f"{base_url}/health", **_kw)
        if health_data and isinstance(health_data, dict):
            if health_data.get("status") == "ok":
                props_data, _ = http_get_json(f"{base_url}/props", **_kw)
                if props_data and isinstance(props_data, dict):
                    ver = ""
                    build_info = props_data.get("build_info", "")
                    if isinstance(build_info, str) and build_info:
                        # "b8180-d979f2b17" -> "8180"
                        ver = build_info.lstrip("b").split("-")[0]
                    elif isinstance(build_info, dict):
                        ver = build_info.get("version", "")
                    return "llamacpp", ver

        # 2c. oMLX: check owned_by field first (most reliable), then /admin
        if isinstance(data, dict):
            for model_entry in _model_entries(data):
                if isinstance(model_entry, dict) and model_entry.get("owned_by") == "omlx":
                    # Try to get version from /admin/info
                    admin_data, _ = http_get_json(f"{base_url}/admin/info", **_kw)
                    ver = ""
                    if admin_data and isinstance(admin_data, dict):
                        ver = admin_data.get("version", "")
                    return "omlx", ver

        admin_data, _ = http_get_json(f"{base_url}/admin/info", **_kw)
        if admin_data and isinstance(admin_data, dict):
            ver = admin_data.get("version", "")
            return "omlx", ver
        # Also detect via oMLX admin HTML page (returns non-JSON)
        try:
            from urllib.request import urlopen as _urlopen

            with _urlopen(Request(f"{base_url}/admin", headers=headers or {}), timeout=3) as resp:
                body = resp.read(1024).decode(errors="ignore")
                if "omlx" in body.lower() or "oMLX" in body:
                    return "omlx", ""
        except Exception:
            pass

        # 2d. Rapid-MLX — owned_by="rapid-mlx" in /v1/models entries.
        if isinstance(data, dict):
            for model_entry in _model_entries(data):
                if isinstance(model_entry, dict) and model_entry.get("owned_by") == "rapid-mlx":
                    ver = ""
                    try:
                        out = subprocess.run(
                            ["rapid-mlx", "--version"],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        )
                        if out.returncode == 0 and out.stdout.strip():
                            parts = out.stdout.strip().split()
                            ver = parts[-1] if len(parts) >= 2 else parts[0]
                    except Exception:
                        pass
                    return "rapidmlx", ver

        # 2e. MTPLX — owned_by="mtplx" in /v1/models entries.
        if isinstance(data, dict):
            for model_entry in _model_entries(data):
                if isinstance(model_entry, dict) and model_entry.get("owned_by") == "mtplx":
                    ver = ""
                    try:
                        out = subprocess.run(
                            ["brew", "list", "--versions", "mtplx"],
                            capture_output=True,
                            text=True,
                            timeout=5,
                        ).stdout.strip()
                        # Output: "mtplx 2.0.2" -> "2.0.2"
                        if out:
                            parts = out.split()
                            if len(parts) >= 2:
                                ver = parts[-1]
                    except Exception:
                        pass
                    return "mtplx", ver

        # 2f. vMLX / vllm-mlx — both expose /version, discriminate by name/owned_by.
        # Check /v1/models owned_by first (most reliable signal).
        if isinstance(data, dict):
            for model_entry in _model_entries(data):
                if isinstance(model_entry, dict):
                    if model_entry.get("owned_by") == "vmlx":
                        ver_resp, _ = http_get_json(f"{base_url}/version", **_kw)
                        ver = ""
                        if isinstance(ver_resp, dict):
                            ver = ver_resp.get("version", "")
                        return "vmlx", ver
                    if model_entry.get("owned_by") == "vllm-mlx":
                        return "vllm_mlx", ""

        # Fallback: probe /version and discriminate by an explicit name/engine field.
        ver_resp, _ = http_get_json(f"{base_url}/version", **_kw)
        if ver_resp and isinstance(ver_resp, dict):
            engine_id = (
                str(ver_resp.get("engine", ""))
                + " "
                + str(ver_resp.get("name", ""))
                + " "
                + str(ver_resp.get("server", ""))
            ).lower()
            if "vmlx" in engine_id:
                return "vmlx", ver_resp.get("version", "")
            if "vllm" in engine_id:
                return "vllm_mlx", ver_resp.get("version", "")
            if "version" in ver_resp:
                # Plain /version with no discriminator — historical default to vllm-mlx
                return "vllm_mlx", ver_resp["version"]

        # 2g. Process detection via lsof
        port = extract_port(base_url)
        if port:
            process_engine = detect_port_process(port)
            if process_engine:
                return process_engine, ""

        # 2h. Fallback: mlx-lm
        return "mlxlm", ""

    return "unknown", ""


def _config_auth_headers(base_url: str) -> dict[str, str] | None:
    """Authorization header for probing ``base_url``, from user config.

    Resolved from the ``api_key_file`` configured for that exact URL in
    engines.json; None when no key is configured or the file is unreadable
    (fail-soft — the probe then runs unauthenticated). The header is bound
    to ``base_url``: callers must not reuse it for any other URL.
    """
    from asiai.engines.config import resolve_api_key

    key = resolve_api_key(base_url)
    if key:
        return {"Authorization": f"Bearer {key}"}
    return None


def _detect_with_config_auth(base_url: str) -> tuple[str, str]:
    """``detect_engine_type`` with the user-configured key for that URL.

    Without a configured key the call is identical to the historical
    unauthenticated probe.
    """
    auth = _config_auth_headers(base_url)
    if auth:
        return detect_engine_type(base_url, headers=auth)
    return detect_engine_type(base_url)


def discover_via_processes() -> list[tuple[str, int]]:
    """Discover inference engines via running processes (Layer 3).

    Scans ``ps aux`` for known engine process names, then uses ``lsof``
    to find which port each is listening on.

    Returns:
        List of (engine_name, port) tuples.
    """
    try:
        ps_out = subprocess.run(
            ["ps", "axo", "pid,command"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug("ps failed: %s", e)
        return []

    # Collect PIDs for known engine processes.
    # Use full command line so we catch e.g. "Python .../omlx serve"
    pid_engine: list[tuple[str, str]] = []  # (pid, engine_name)
    for line in ps_out.splitlines()[1:]:  # skip header
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        pid, cmdline = parts
        for pattern, engine_name in _PORT_PROCESS_MAP.items():
            if pattern in cmdline:
                pid_engine.append((pid, engine_name))
                break

    if not pid_engine:
        return []

    results: list[tuple[str, int]] = []
    for pid, engine_name in pid_engine:
        try:
            lsof_out = subprocess.run(
                ["lsof", "-anP", "-p", pid, "-iTCP", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout
        except (OSError, subprocess.SubprocessError) as e:
            logger.debug("lsof for PID %s failed: %s", pid, e)
            continue

        for lsof_line in lsof_out.splitlines()[1:]:  # skip header
            # Parse port from lsof output: ... TCP *:8800 (LISTEN)
            parts = lsof_line.split()
            for part in parts:
                if part.startswith("*:") or part.startswith("localhost:"):
                    try:
                        port = int(part.rsplit(":", 1)[-1])
                        results.append((engine_name, port))
                    except ValueError:
                        pass

    return results


def detect_engines(
    urls: list[str] | None = None,
) -> list[tuple[str, str, str]]:
    """Detect inference engines using 3-layer cascade.

    If ``urls`` is provided (explicit --url flag), only those URLs are
    scanned with no config persistence.  Otherwise the 3-layer cascade
    runs: L1 Config -> L2 Port Scan -> L3 Process Detection, with
    auto-persist of newly discovered engines.

    Args:
        urls: Explicit URLs to scan.  Bypasses config when provided.

    Returns:
        List of (base_url, engine_name, version) for each reachable engine.
    """
    # Explicit URLs: scan only those, no config persistence (a configured
    # api_key_file for the same URL is still honored to authenticate probes)
    if urls is not None:
        found: list[tuple[str, str, str]] = []
        for url in urls:
            engine, version = _detect_with_config_auth(url)
            if engine != "unknown":
                found.append((url, engine, version))
                logger.info("Detected %s %s at %s", engine, version, url)
        return found

    # --- 3-layer cascade ---
    from asiai.engines.config import get_known_urls, prune_stale, upsert_engine

    found_urls: set[str] = set()
    found: list[tuple[str, str, str]] = []

    def _probe_and_add(url: str, persist: bool = False) -> None:
        """Probe a URL and add to results if an engine responds."""
        if url in found_urls:
            return
        engine, version = _detect_with_config_auth(url)
        if engine != "unknown":
            found_urls.add(url)
            found.append((url, engine, version))
            logger.info("Detected %s %s at %s", engine, version, url)
            if persist:
                upsert_engine(url, engine, version)

    # L1: Config — known engines from previous runs
    for url in get_known_urls():
        _probe_and_add(url, persist=True)

    # L2: Port scan — default + extended ports
    for url in DEFAULT_URLS:
        _probe_and_add(url, persist=True)

    # Extended port scan with shorter timeout
    _default_ports = {extract_port(u) for u in DEFAULT_URLS}
    for port in EXTENDED_SCAN_PORTS:
        if port not in _default_ports:
            url = f"http://localhost:{port}"
            if url not in found_urls:
                engine, version = _detect_with_config_auth(url)
                if engine != "unknown":
                    found_urls.add(url)
                    found.append((url, engine, version))
                    upsert_engine(url, engine, version)
                    logger.info("L2 extended: %s %s at %s", engine, version, url)

    # L3: Process detection — find engines on any port
    for engine_name, port in discover_via_processes():
        url = f"http://localhost:{port}"
        _probe_and_add(url, persist=True)

    # Housekeeping
    prune_stale()

    return found
