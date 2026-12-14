"""Dynamic OS Application & Process Resolver with Phonetic & Learned-Alias Disambiguation.

Discovers applications and games dynamically from Windows Start Menu / Desktop shortcuts,
Steam manifests, packaged UWP apps, running process executable paths/install directories,
and visible top-level Win32 window titles — avoiding brittle hardcoded per-app alias tables.
"""
from __future__ import annotations

import ctypes
import difflib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil

import context_store

_GENERIC_PATH_SEGMENTS = {
    "c:", "d:", "e:", "f:", "program files", "program files (x86)", "windows",
    "system32", "syswow64", "users", "appdata", "local", "roaming", "programs",
    "common", "steamapps", "steam", "bin", "bin64", "binaries", "win64", "win32",
    "x64", "x86", "ux", "application", "applications", "release", "retail",
    "shipping", "game", "games", "launcher", "client",
}

# Alphabet-level Arabic -> Latin phonetic mapping (language-level, not per-app)
_AR_TO_LATIN_MAP = str.maketrans({
    "أ": "a", "إ": "i", "آ": "a", "ا": "a", "ب": "b", "پ": "p", "ت": "t",
    "ث": "th", "ج": "j", "چ": "ch", "ح": "h", "خ": "kh", "د": "d", "ذ": "d",
    "ر": "r", "ز": "z", "س": "s", "ش": "sh", "ص": "s", "ض": "d", "ط": "t",
    "ظ": "z", "ع": "a", "غ": "g", "ف": "f", "ڤ": "v", "ق": "k", "ك": "k",
    "گ": "g", "ل": "l", "م": "m", "ن": "n", "ه": "h", "ة": "a", "و": "o",
    "ؤ": "o", "ي": "i", "ى": "a", "ئ": "i",
})

_DIRECT_THRESHOLD = 0.88
_DISAMBIGUATION_THRESHOLD = 0.66


def clean_app_query(raw: str) -> str:
    cleaned = str(raw or "").strip()
    cleaned = re.sub(r"^(?:تطبيق|برنامج|لعبة|مشغل|نافذة)\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+(?:app|application|program)$", "", cleaned, flags=re.IGNORECASE)
    return " ".join(cleaned.split())


def _latinize(text: str) -> str:
    s = str(text or "").casefold().translate(_AR_TO_LATIN_MAP)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    return " ".join(s.split())


def _consonant_skeleton(latin_text: str) -> str:
    collapsed = re.sub(r"\s+", "", latin_text)
    if not collapsed:
        return ""
    # Keep leading vowel if word starts with vowel (e.g. edge -> edg, obs -> obs), strip internal vowels
    first = collapsed[0]
    rest = re.sub(r"[aeiouy]", "", collapsed[1:])
    skeleton = first + rest
    # Collapse repeated adjacent consonants (riottt -> rt)
    return re.sub(r"(.)\1+", r"\1", skeleton)


def score_query_against_label(query: str, label: str) -> float:
    """Return [0.0, 1.0] similarity using exact, token, install-folder, and phonetic cues."""
    q_clean = clean_app_query(query).casefold()
    l_clean = str(label or "").strip().casefold()
    if not q_clean or not l_clean:
        return 0.0
    if q_clean == l_clean or f"{q_clean}.exe" == l_clean:
        return 1.0

    q_lat = _latinize(q_clean)
    l_lat = _latinize(re.sub(r"\.exe$", "", l_clean))
    if not q_lat or not l_lat:
        return 0.0
    if q_lat == l_lat:
        return 0.98

    q_tokens = q_lat.split()
    l_tokens = l_lat.split()
    # Exact token or prefix containment (e.g. "obs" in "obs studio", "riot games" vs "riot client")
    if q_tokens == l_tokens[:len(q_tokens)] and len(q_lat) >= 3:
        return 0.94
    if len(q_tokens) == 1 and q_tokens[0] in l_tokens and len(q_tokens[0]) >= 3:
        return 0.92
    if q_tokens and l_tokens and q_tokens[0] == l_tokens[0] and len(q_tokens[0]) >= 4:
        return 0.90

    # Consonant skeleton match for Arabic transliterations (e.g. "راست" -> "rst" == "rust"; "تيليجرام" j/g loanword -> "tlgrm")
    has_arabic = any("\u0600" <= ch <= "\u06ff" for ch in q_clean)
    q_skel = _consonant_skeleton(q_lat)
    l_skel = _consonant_skeleton(l_lat)
    if has_arabic and (
        (len(q_skel) >= 3 and q_skel == l_skel)
        or (len(q_skel) >= 4 and q_skel.replace("j", "g") == l_skel.replace("j", "g"))
    ):
        return 0.92

    # Character & phonetic fuzzy ratio (e.g. "dust" vs "rust" -> 0.75; "rio game" vs "riot games" -> 0.86 -> disambiguate first!)
    # Cap fuzzy non-exact primary-token matches below _DIRECT_THRESHOLD so misheard names always confirm once and learn.
    char_ratio = min(0.86, difflib.SequenceMatcher(None, q_lat, l_lat).ratio())
    first_tok_ratio = (
        min(0.86, difflib.SequenceMatcher(None, q_tokens[0], l_tokens[0]).ratio() * 0.95)
        if q_tokens and l_tokens and len(q_tokens[0]) >= 3
        else 0.0
    )
    skel_ratio = (
        min(0.86, difflib.SequenceMatcher(None, q_skel, l_skel).ratio() * 0.85)
        if len(q_skel) >= 3 and len(l_skel) >= 3
        else 0.0
    )
    return max(char_ratio, first_tok_ratio, skel_ratio)


def get_visible_window_titles_by_pid() -> dict[int, list[str]]:
    """Collect visible top-level Windows titles mapped to owning PID in <5ms."""
    if os.name != "nt":
        return {}
    by_pid: dict[int, list[str]] = {}
    try:
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _callback(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                length = user32.GetWindowTextLengthW(hwnd)
                if length <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                title = buf.value.strip()
                if not title or title.lower() in {"program manager", "windows input experience"}:
                    return True
                pid = ctypes.c_ulong(0)
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                if pid.value:
                    by_pid.setdefault(int(pid.value), []).append(title)
            except Exception:
                pass
            return True

        user32.EnumWindows(WNDENUMPROC(_callback), 0)
    except Exception:
        return {}
    return by_pid


# Only OS binaries whose filename omits the product name altogether
_OS_BINARY_STEM_HINTS: dict[str, tuple[str, ...]] = {
    "msedge": ("edge", "microsoft edge"),
    "code": ("vscode", "visual studio code"),
    "calc": ("calculator",),
    "calculatorapp": ("calc", "calculator"),
}


def extract_exe_labels(proc_name: str, exe_path: str | None, window_titles: list[str] | None = None) -> tuple[str, set[str]]:
    """Derive human display name and searchable labels from exe name, CamelCase tokens, install path, and window title."""
    stem = re.sub(r"\.exe$", "", str(proc_name or "").strip(), flags=re.IGNORECASE)
    stem_clean = re.sub(r"[-_](?:Win64|Win32|x64|Shipping|Launcher|Client|Services|Ux|Beta|App)+$", "", stem, flags=re.IGNORECASE).strip()
    labels: set[str] = {stem, stem_clean} if stem_clean else {stem}
    for hint in _OS_BINARY_STEM_HINTS.get(stem.casefold(), ()):
        labels.add(hint)

    # Automatic CamelCase & hyphen/underscore word splitting (e.g. RiotClientServices -> Riot, Riot Client; RustClient -> Rust)
    camel_words = [
        w for w in re.findall(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+", stem)
        if w.casefold() not in {"win", "shipping", "launcher", "client", "services", "ux", "app", "beta", "helper", "crash", "handler"}
    ]
    if camel_words:
        labels.add(camel_words[0])
        if len(camel_words) >= 2:
            labels.add(" ".join(camel_words[:2]))

    display_candidates: list[str] = []

    if exe_path:
        try:
            p = Path(exe_path)
            meaningful_dirs = [
                part.strip()
                for part in p.parts[:-1]
                if part.strip()
                and part.strip().casefold().rstrip("\\/") not in _GENERIC_PATH_SEGMENTS
                and not re.fullmatch(r"v?\d+(?:\.\d+)+", part.strip(), flags=re.IGNORECASE)
            ]
            # Last 2 meaningful install folders carry vendor & product name (e.g. "Riot Games", "Riot Client" or "Rust")
            for folder in meaningful_dirs[-2:]:
                labels.add(folder)
                display_candidates.append(folder)
        except Exception:
            pass

    for title in window_titles or []:
        labels.add(title)
        # Window titles like "Document - Microsoft Edge" or "Rust" -> include trailing/leading app brand segment
        for part in re.split(r"\s+[-—|]\s+", title):
            if 2 <= len(part.strip()) <= 40:
                labels.add(part.strip())

    display = (
        (window_titles[0] if window_titles and len(window_titles[0]) <= 32 else "")
        or (display_candidates[-1] if display_candidates else "")
        or stem_clean
        or stem
    )
    return display, {lbl for lbl in labels if lbl and len(lbl.strip()) >= 2}


@dataclass
class RunningAppGroup:
    display_name: str
    labels: set[str] = field(default_factory=set)
    procs: list[tuple[int, str]] = field(default_factory=list)


def resolve_running_processes_to_close(
    raw_query: str,
    protected_processes: set[str],
) -> dict[str, Any]:
    """Dynamically match running user processes via learned alias, OS paths, window titles, or fuzzy match."""
    cleaned_raw = clean_app_query(raw_query)
    learned = context_store.resolve_learned_alias("app", raw_query)
    if not (learned or cleaned_raw):
        return {"ok": False, "error": "Please provide an application name to close."}

    win_titles = get_visible_window_titles_by_pid()
    groups: dict[str, RunningAppGroup] = {}

    for proc in psutil.process_iter(["pid", "name", "exe"]):
        try:
            pname = str(proc.info.get("name") or "").strip()
            if not pname or pname.lower() in protected_processes:
                continue
            pid = int(proc.info["pid"])
            exe = proc.info.get("exe") or ""
            titles = win_titles.get(pid, [])
            display, labels = extract_exe_labels(pname, exe, titles)
            key = display.casefold()
            grp = groups.get(key)
            if grp is None:
                grp = RunningAppGroup(display_name=display)
                groups[key] = grp
            grp.labels.update(labels)
            grp.labels.add(pname)
            grp.procs.append((pid, pname))
        except (psutil.NoSuchProcess, psutil.AccessDenied, KeyError, ValueError):
            continue
        except Exception:
            continue

    used_learned = False
    effective_query = cleaned_raw
    if learned and learned.strip().casefold() != cleaned_raw.casefold():
        raw_direct = [
            grp for grp in groups.values()
            if max((score_query_against_label(cleaned_raw, lbl) for lbl in grp.labels), default=0.0) >= _DIRECT_THRESHOLD
        ]
        learned_direct = [
            grp for grp in groups.values()
            if max((score_query_against_label(learned, lbl) for lbl in grp.labels), default=0.0) >= _DIRECT_THRESHOLD
            and grp not in raw_direct
        ]
        if raw_direct and learned_direct:
            cands = [raw_direct[0].display_name, learned_direct[0].display_name]
            return {
                "ok": False,
                "needs_disambiguation": True,
                "collision": True,
                "heard": raw_query,
                "suggested_app": cands[0],
                "candidates": cands,
                "error": (
                    f"Both '{cands[0]}' and '{cands[1]}' are currently running (and '{raw_query}' was previously mapped to '{learned}'). "
                    f"Ask the user briefly which of the two ('{cands[0]}' or '{cands[1]}') they want to close."
                ),
            }
        if raw_direct and not learned_direct:
            effective_query = cleaned_raw
            used_learned = False
        else:
            effective_query = learned
            used_learned = True
    elif learned:
        effective_query = learned
        used_learned = True

    scored: list[tuple[float, RunningAppGroup]] = []
    for grp in groups.values():
        best = max((score_query_against_label(effective_query, lbl) for lbl in grp.labels), default=0.0)
        if best >= _DISAMBIGUATION_THRESHOLD:
            scored.append((best, grp))

    scored.sort(key=lambda item: item[0], reverse=True)
    if not scored:
        return {
            "ok": False,
            "error": f"No running application found matching '{raw_query}'.",
        }

    top_score, top_group = scored[0]
    if top_score >= _DIRECT_THRESHOLD:
        # Collect all groups that directly match the same vendor/app family (e.g. RiotClientServices + RiotClientUx)
        matched_procs: list[tuple[int, str]] = []
        seen_pids: set[int] = set()
        for sc, grp in scored:
            if sc >= _DIRECT_THRESHOLD:
                for pid, pname in grp.procs:
                    if pid not in seen_pids:
                        seen_pids.add(pid)
                        matched_procs.append((pid, pname))
        return {
            "ok": True,
            "canonical_app": top_group.display_name,
            "used_learned_alias": used_learned,
            "processes": matched_procs,
        }

    # Fuzzy / phonetic near-miss (e.g. "dust" when "Rust" is running at 0.75!) -> ask user first & teach!
    candidates = [grp.display_name for _, grp in scored[:3]]
    suggested = top_group.display_name
    return {
        "ok": False,
        "needs_disambiguation": True,
        "heard": raw_query,
        "suggested_app": suggested,
        "similarity": round(top_score, 2),
        "candidates": candidates,
        "error": (
            f"No exact running app named '{raw_query}' was found, but '{suggested}' is currently running on this PC "
            f"(similarity {round(top_score, 2)}). Ask the user briefly if they meant '{suggested}' BEFORE closing it. "
            f"If they confirm, call learn_correction(domain='app', heard_or_alias='{raw_query}', canonical='{suggested}') "
            f"and then call close_application('{suggested}')."
        ),
    }


def resolve_installed_app_to_launch(
    raw_query: str,
    *,
    shortcuts: dict[str, Path],
    steam_games: dict[str, str],
    packaged_apps: dict[str, str],
    core_apps: dict[str, Any],
) -> dict[str, Any]:
    """Dynamically resolve an app or game to launch across Shortcuts, Steam, Packaged, and Core apps."""
    cleaned_raw = clean_app_query(raw_query)
    learned = context_store.resolve_learned_alias("app", raw_query)
    if not (learned or cleaned_raw):
        return {"ok": False, "error": "Provide an application or game name to launch."}

    catalog: list[tuple[str, str, Any]] = []
    for name in core_apps:
        catalog.append((name.title(), "core", name))
    for name, app_id in packaged_apps.items():
        catalog.append((name.title(), "packaged", app_id))
    for game_name, steam_id in steam_games.items():
        catalog.append((game_name.title(), "steam", steam_id))
    for shortcut_key, shortcut_path in shortcuts.items():
        catalog.append((shortcut_path.stem, "shortcut", shortcut_path))

    used_learned = False
    effective_query = cleaned_raw
    if learned and learned.strip().casefold() != cleaned_raw.casefold():
        raw_direct = [
            name for name, _, _ in catalog
            if score_query_against_label(cleaned_raw, name) >= _DIRECT_THRESHOLD
        ]
        learned_direct = [
            name for name, _, _ in catalog
            if score_query_against_label(learned, name) >= _DIRECT_THRESHOLD
            and name.casefold() not in {r.casefold() for r in raw_direct}
        ]
        if raw_direct and learned_direct:
            cands = [raw_direct[0], learned_direct[0]]
            return {
                "ok": False,
                "needs_disambiguation": True,
                "collision": True,
                "heard": raw_query,
                "suggested_app": cands[0],
                "candidates": cands,
                "error": (
                    f"Both '{cands[0]}' and '{cands[1]}' are installed on this PC (and '{raw_query}' was previously mapped to '{learned}'). "
                    f"Ask the user briefly whether they want to open '{cands[0]}' or '{cands[1]}'."
                ),
            }
        if raw_direct and not learned_direct:
            effective_query = cleaned_raw
            used_learned = False
        else:
            effective_query = learned
            used_learned = True
    elif learned:
        effective_query = learned
        used_learned = True

    scored: list[tuple[float, str, str, Any]] = []
    for display_name, source_kind, payload in catalog:
        sc = score_query_against_label(effective_query, display_name)
        if sc >= _DISAMBIGUATION_THRESHOLD:
            scored.append((sc, display_name, source_kind, payload))

    # Prefer core > steam > packaged > shortcut on ties
    priority = {"core": 0, "steam": 1, "packaged": 2, "shortcut": 3}
    scored.sort(key=lambda item: (-round(item[0], 3), priority.get(item[2], 9)))

    if not scored:
        return {
            "ok": False,
            "error": f"No installed application or game matching '{raw_query}' was found on this PC.",
        }

    top_score, top_name, top_kind, top_payload = scored[0]
    if top_score >= _DIRECT_THRESHOLD:
        return {
            "ok": True,
            "canonical_app": top_name,
            "kind": top_kind,
            "payload": top_payload,
            "used_learned_alias": used_learned,
        }

    candidates = list(dict.fromkeys(name for _, name, _, _ in scored[:3]))
    return {
        "ok": False,
        "needs_disambiguation": True,
        "heard": raw_query,
        "suggested_app": top_name,
        "similarity": round(top_score, 2),
        "candidates": candidates,
        "error": (
            f"No exact installed app named '{raw_query}' was found on this PC. Closest installed match is '{top_name}' "
            f"(similarity {round(top_score, 2)}). Ask the user briefly if they meant '{top_name}'. "
            f"If they confirm, call learn_correction(domain='app', heard_or_alias='{raw_query}', canonical='{top_name}') "
            f"and then call launch_application('{top_name}')."
        ),
    }


def installed_apps_context_summary(
    shortcuts: dict[str, Path],
    steam_games: dict[str, str],
    core_apps: set[str],
    limit: int = 35,
) -> str:
    """Compact 1-line catalog of apps/games on THIS PC to ground speech transcription."""
    names: list[str] = []
    seen: set[str] = set()
    for raw in [*(g.title() for g in sorted(steam_games)), *(a.title() for a in sorted(core_apps)), *(p.stem for p in shortcuts.values())]:
        clean = raw.strip()
        low = clean.casefold()
        if not clean or low in seen or any(skip in low for skip in ("uninstall", "readme", "help", "manual", "website", "documentation")):
            continue
        seen.add(low)
        names.append(clean)
        if len(names) >= limit:
            break
    return ", ".join(names)
