"""Generic post-launch verification for any application.

Principle: "the OS accepted the launch request" is NOT "the app is running".
We snapshot running processes before the launch, poll afterwards, and only
report ``verified=True`` when a process that plausibly belongs to the requested
app (name or executable path shares a token with the requested name) is running.
Anything else is reported honestly with the processes that DID appear, so the
caller (and the model) can say e.g. "only a launcher started".

No app-specific rules live here.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable

import psutil

logger = logging.getLogger("jarvis.launch_verifier")

_GENERIC_TOKENS = {
    "the", "app", "application", "game", "exe", "win64", "win32", "shipping",
    "client", "launcher", "program", "files", "windows", "microsoft",
}
# Background noise that appears after any launch; never counts as evidence.
_NOISE = {
    "conhost.exe", "werfault.exe", "backgroundtaskhost.exe", "runtimebroker.exe",
    "searchhost.exe", "smartscreen.exe", "dllhost.exe", "taskhostw.exe",
    "applicationframehost.exe", "consent.exe", "wermgr.exe", "sihost.exe",
}

Snapshot = dict[int, tuple[str, str]]  # pid -> (name, exe path), lower-cased


def tokens(text: str) -> set[str]:
    parts = re.split(r"[^a-z0-9]+", (text or "").casefold())
    return {p for p in parts if len(p) >= 3 and p not in _GENERIC_TOKENS}


def take_snapshot() -> Snapshot:
    snap: Snapshot = {}
    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            info = proc.info
            snap[int(info["pid"])] = ((info.get("name") or "").lower(), (info.get("exe") or "").lower())
        except (psutil.Error, OSError):
            continue
    return snap


def _matches(want: set[str], name: str, exe: str) -> bool:
    haystack = tokens(name) | tokens(exe.replace("\\", " "))
    if want & haystack:
        return True
    # Substring match covers run-together names like "valorant-win64-shipping".
    joined = f"{name} {exe}"
    return any(len(t) >= 4 and t in joined for t in want)


def verify_launch(
    app_names: list[str],
    before: Snapshot,
    *,
    timeout: float = 12.0,
    interval: float = 0.75,
    snapshot_fn: Callable[[], Snapshot] = take_snapshot,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Poll for evidence that the requested app is really running."""
    want: set[str] = set()
    for name in app_names:
        want |= tokens(name)

    already = sorted({n for pid, (n, e) in before.items() if _matches(want, n, e)}) if want else []
    deadline = clock_fn() + timeout
    new_seen: dict[int, tuple[str, str]] = {}
    while True:
        now = snapshot_fn()
        for pid, val in now.items():
            if pid not in before and val[0] not in _NOISE:
                new_seen[pid] = val
        matched = sorted({n for n, e in new_seen.values() if want and _matches(want, n, e)})
        if matched:
            return {
                "verified": True,
                "evidence": matched,
                "observed_new_processes": sorted({n for n, _ in new_seen.values()})[:10],
            }
        if clock_fn() >= deadline:
            break
        sleep_fn(interval)

    observed = sorted({n for n, _ in new_seen.values()})[:10]
    if already:
        return {"verified": True, "already_running": True, "evidence": already[:5], "observed_new_processes": observed}
    return {"verified": False, "evidence": [], "observed_new_processes": observed}


def apply_verification(result: dict[str, Any], app_names: list[str], before: Snapshot, **kwargs: Any) -> dict[str, Any]:
    """Downgrade an optimistic launch result unless evidence confirms it."""
    if not result.get("ok"):
        return result
    verdict = verify_launch(app_names, before, **kwargs)
    result = dict(result)
    result["observed_new_processes"] = verdict["observed_new_processes"]
    if verdict["verified"]:
        result["verified"] = True
        result["evidence"] = verdict["evidence"]
        if verdict.get("already_running"):
            result["already_running"] = True
        logger.info("launch verified app=%s evidence=%s", app_names[:1], verdict["evidence"])
        return result

    observed = verdict["observed_new_processes"]
    result["verified"] = False
    result["launched"] = False
    result["status"] = "unconfirmed"
    result["message"] = (
        f"The launch request was accepted, but no running process matching "
        f"'{app_names[0]}' appeared within the timeout. "
        + (f"Only these new processes started: {', '.join(observed)}. " if observed else "No new processes started. ")
        + "Do NOT tell the user the app is open; say it is unconfirmed and what actually started."
    )
    logger.warning("launch UNCONFIRMED app=%s observed=%s", app_names[:1], observed)
    return result
