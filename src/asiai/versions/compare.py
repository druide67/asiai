"""Version normalization and comparison.

The hard part is reconciling the live representations of a llama.cpp
version that flow through asiai:

- ``"b8180-d979f2b17"`` — raw ``build_info`` string from ``/props``
- ``"8180"`` — bare build number returned by ``detect_engine_type``
- ``"0.0.8180"`` — the adapter's parsed ``build_info.version``
- ``"b8200"`` — a GitHub release tag
- ``"1.0.0"``, ``"0.5.0"`` — a release number, as a package manager reports it

Under the ``llamacpp_build`` scheme the first four collapse to the single
build integer ``(8180,)`` / ``(8200,)``. A release number is a different
coordinate: it normalizes as semver and is never ordered against a build
counter (see :func:`comparable`). The ``semver`` and ``git_tag`` schemes
handle the common ``1.2.3`` / ``v1.2.3`` shapes.
"""

from __future__ import annotations

import re

from asiai.versions.models import EngineVersionReport, VersionStatus

RUNNING_UNVERIFIED_NOTE = "running process not verified against installed version"

# A leading numeric component, tolerating a ``v`` or ``b`` prefix
# (``v1.2.3``, ``b8200``). Splits on ``.``, ``-``, ``+``, ``_``.
_SPLIT_RE = re.compile(r"[.\-+_]")
_LEADING_INT_RE = re.compile(r"^(\d+)")
# Three dotted fields. Only ``0.0.N`` is the legacy spelling of build N;
# every other ``X.Y.Z`` is a release number.
_THREE_FIELDS_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def normalize(raw: str | None, scheme: str = "semver") -> tuple[int, ...]:
    """Normalize a raw version string into a comparable integer tuple.

    Returns an empty tuple for unparseable / empty input, which compares
    as "lowest" and lets callers treat it as UNKNOWN.

    Examples::

        normalize("v1.2.3")                         -> (1, 2, 3)
        normalize("0.30.7")                         -> (0, 30, 7)
        normalize("b8180-d979f2b17", "llamacpp_build") -> (8180,)
        normalize("8180", "llamacpp_build")            -> (8180,)
        normalize("0.0.8180", "llamacpp_build")        -> (8180,)
        normalize("1.0.0", "llamacpp_build")           -> (1, 0, 0)
        normalize("0.5.0", "llamacpp_build")           -> (0, 5, 0)
        normalize("latest")                         -> ()
    """
    if not raw:
        return ()
    s = raw.strip()
    if not s:
        return ()

    if scheme == "llamacpp_build":
        return _normalize_llamacpp_build(s)

    # semver / git_tag: strip a single leading v/b, split, keep the leading
    # integer of each field until a non-numeric field is hit (drops
    # pre-release suffixes like ``-rc1`` cleanly because that field has no
    # leading digit).
    s = _strip_prefix(s)
    parts: list[int] = []
    for field_str in _SPLIT_RE.split(s):
        m = _LEADING_INT_RE.match(field_str)
        if not m:
            break
        parts.append(int(m.group(1)))
    return tuple(parts)


def _strip_prefix(s: str) -> str:
    """Strip a single leading ``v`` or ``b`` when followed by a digit."""
    if len(s) >= 2 and s[0] in ("v", "V", "b", "B") and s[1].isdigit():
        return s[1:]
    return s


def _normalize_llamacpp_build(s: str) -> tuple[int, ...]:
    """Normalize a llama.cpp version to ``(build,)`` or a release triple.

    The first dash-separated segment that starts with a digit (after a
    ``v``/``b`` prefix) carries the version; what follows it is a commit
    hash, even when that hash starts with a digit. ``0.0.8180``, ``8180``,
    ``b8180-d979f2b17`` and ``llama-b8180`` give ``(8180,)``; ``1.0.0``,
    ``0.5.0`` and ``tqp-v0.4.0`` keep their three fields.
    """
    for segment in s.split("-"):
        segment = _strip_prefix(segment)
        if not segment or not segment[0].isdigit():
            continue
        three = _THREE_FIELDS_RE.match(segment)
        if three:
            major, minor, patch = (int(g) for g in three.groups())
            if major == 0 and minor == 0:
                return (patch,)
            return (major, minor, patch)
        nums: list[int] = []
        for field_str in _SPLIT_RE.split(segment):
            m = _LEADING_INT_RE.match(field_str)
            if m:
                nums.append(int(m.group(1)))
        return (nums[-1],)
    return ()


def comparable(a: str | None, b: str | None, scheme: str = "semver") -> bool:
    """Whether *a* and *b* can be ordered against each other under *scheme*.

    Both must parse. Under ``llamacpp_build`` a release number (``1.0.0``)
    and a build counter (``b1-b019be0``) are different coordinates: neither
    equality nor order between them means anything.
    """
    ta = normalize(a, scheme)
    tb = normalize(b, scheme)
    if not ta or not tb:
        return False
    if scheme == "llamacpp_build":
        return (len(ta) == 3) == (len(tb) == 3)
    return True


def compare(a: str | None, b: str | None, scheme: str = "semver") -> int:
    """Return -1 if a<b, 0 if equal, 1 if a>b, under *scheme*.

    Shorter tuples are right-padded with zeros so ``1.2`` == ``1.2.0``.
    Unparseable inputs normalize to ``()`` and therefore compare as lowest.
    """
    ta = normalize(a, scheme)
    tb = normalize(b, scheme)
    width = max(len(ta), len(tb))
    pa = ta + (0,) * (width - len(ta))
    pb = tb + (0,) * (width - len(tb))
    if pa < pb:
        return -1
    if pa > pb:
        return 1
    return 0


def _live_version(report: EngineVersionReport, scheme: str) -> str | None:
    """The running coordinate that can be ordered against the installed one.

    The served string when it is comparable, else the version read from the
    process, else ``None``.
    """
    for candidate in (report.running, report.running_process):
        if comparable(candidate, report.installed, scheme):
            return candidate
    return None


def running_unverified(report: EngineVersionReport, scheme: str = "semver") -> bool:
    """Whether a live process cannot be proven to run the installed version."""
    if not report.installed or not report.running:
        return False
    return _live_version(report, scheme) is None


def derive_status(report: EngineVersionReport, scheme: str = "semver") -> VersionStatus:
    """Derive the verdict from a report's version coordinates.

    Precedence:
      1. nothing installed -> NOT_INSTALLED
      2. live process on a different version than installed -> RUNNING_STALE
         (a restart would reconcile them). The served string is used when it
         can be ordered against the installed one, else the version read
         from the process.
      3. available present and installed < available -> UPGRADE_AVAILABLE
      4. a live process that could not be checked in step 2 -> UNKNOWN,
         never UP_TO_DATE
      5. all parseable and installed >= available -> UP_TO_DATE
      6. otherwise -> UNKNOWN
    """
    installed = report.installed
    running = report.running
    available = report.available

    if not installed:
        # If it isn't installed but something is running, that's still a
        # meaningful "running but not tracked" state — surface as UNKNOWN
        # rather than NOT_INSTALLED so the row isn't misread as "absent".
        if running:
            return VersionStatus.UNKNOWN
        return VersionStatus.NOT_INSTALLED

    live = _live_version(report, scheme) if running else None
    if live and compare(live, installed, scheme) != 0:
        return VersionStatus.RUNNING_STALE
    unverified = bool(running) and live is None

    if available:
        if not comparable(installed, available, scheme):
            return VersionStatus.UNKNOWN
        if compare(installed, available, scheme) < 0:
            return VersionStatus.UPGRADE_AVAILABLE
        return VersionStatus.UNKNOWN if unverified else VersionStatus.UP_TO_DATE

    # Installed but no upstream signal: an engine without upstream is
    # up-to-date once running matches installed, anything else is unknown.
    if report.notes and "no_upstream" in report.notes and not unverified:
        return VersionStatus.UP_TO_DATE
    return VersionStatus.UNKNOWN
