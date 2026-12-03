"""Deterministic upstream source/bytecode hazard scanner and query-time advisory engine for `rtx`."""

from __future__ import annotations

import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from rtx.config import RepoPaths
from rtx.models import utc_now_iso

_SEVERITY_ORDER: dict[str, int] = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
    "info": 4,
}

_JAR_NAME_RE = re.compile(r"^([a-z0-9][a-z0-9-]*?)-(\d+\.\d+[A-Za-z0-9._-]*)-sources\.jar$")
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")

# Component/spec page path fragments that map unambiguously to a hazard topic.
_HAZARD_SPEC_PAGE_MAP: dict[str, tuple[str, ...]] = {
    "m3-listitem-lookahead-baseline-npe": ("components/lists.md",),
    "m3-tab-text-icon-baseline": ("components/tabs.md",),
    "m3-loading-indicator-reduced-motion": ("components/loading-indicator.md",),
}

_UI_SPEC_HAZARD_IDS = frozenset(
    {
        "m3-listitem-lookahead-baseline-npe",
        "m3-tab-text-icon-baseline",
        "cmp-desktop-subcompose-popup-disposal",
        "skiko-desktop-interop-abi",
        "m3-loading-indicator-reduced-motion",
    }
)

# Multi-word phrase triggers for `rtx spec` / `rtx kt` / `rtx search` (require ALL words in a tuple to be present).
_HAZARD_PHRASE_TRIGGERS: dict[str, tuple[tuple[str, ...], ...]] = {
    "m3-listitem-lookahead-baseline-npe": (
        ("list", "item", "lookahead"),
        ("list", "item", "baseline"),
        ("segmented", "list", "item"),
    ),
    "m3-tab-text-icon-baseline": (
        ("tab", "baseline"),
        ("tab", "icon", "text"),
    ),
    "cmp-desktop-subcompose-popup-disposal": (
        ("desktop", "popup"),
        ("popup", "disposal"),
        ("popup", "scaffold"),
        ("subcompose", "popup"),
    ),
    "skiko-desktop-interop-abi": (
        ("skiko", "interop"),
        ("skiko", "proguard"),
        ("d3d11", "skiko"),
        ("d3d12", "skiko"),
        ("desktop", "gpu", "interop"),
    ),
    "m3-loading-indicator-reduced-motion": (
        ("loading", "indicator"),
        ("reduced", "motion", "loading"),
    ),
    "ktor-okhttp-timeout-pool-split": (
        ("okhttp", "timeout"),
        ("okhttp", "connectionpool"),
        ("okhttp", "dispatcher"),
        ("ktor", "okhttp", "pool"),
        ("ktor", "okhttp", "config"),
    ),
    "ktor-okhttp-cancelled-response-body-race": (
        ("okhttp", "cancel"),
        ("okhttp", "cancellation"),
        ("okhttp", "race"),
        ("okio", "segmentpool"),
        ("bufferedsource", "close"),
    ),
    "ktor-client-unscoped-statement-buffering": (
        ("httpstatement", "execute"),
        ("ktor", "streaming"),
        ("ktor", "bodyaschannel"),
        ("prepareget", "execute"),
        ("httpclient", "stream"),
    ),
    "kotlinx-io-readbytearray-short-eof": (
        ("kotlinx", "io", "eof"),
        ("source", "readbytearray"),
        ("buffer", "readbytearray"),
        ("rawsource", "eof"),
    ),
    "coroutines-timeout-cancellation-swallowing": (
        ("timeout", "cancellation"),
        ("withtimeout", "cancellation"),
        ("runcatching", "cancellation"),
        ("runcatching", "coroutine"),
        ("runcatching", "coroutines"),
    ),
    "kotlinx-datetime-stdlib-instant-split": (
        ("datetime", "instant"),
        ("stdlib", "instant"),
        ("kotlin", "time", "instant"),
        ("kotlinx", "datetime"),
    ),
}

# Broad artifact/ecosystem names that should not trigger unrelated symbol-level advisories in `rtx api`.
_BROAD_API_QUERIES = frozenset(
    {
        "material3",
        "foundation",
        "ui",
        "adaptive",
        "navigation3",
        "androidx",
        "jetbrains",
        "cmp",
        "compose",
        "common",
        "kotlin",
        "kotlinx",
        "stdlib",
        "coroutines",
        "serialization",
        "ktor",
        "io",
        "square",
        "okhttp",
        "okio",
    }
)


@dataclass(frozen=True, slots=True)
class JarSource:
    """Resolved cached `*-sources.jar` entry in `.corpus/*/sources/`."""

    artifact_key: str
    version: str
    jar_name: str
    path: Path
    coordinate: str = ""
    source_id: str = "compose-maven-api"


def _version_sort_key(version: str) -> tuple[tuple[int, int, str], ...]:
    parts: list[tuple[int, int, str]] = []
    for seg in re.split(r"[.-]", version):
        if seg.isdigit():
            parts.append((1, int(seg), ""))
        else:
            m = re.match(r"^([a-zA-Z]+)(\d+)$", seg)
            if m:
                rank = {"alpha": 1, "beta": 2, "rc": 3}.get(m.group(1).lower(), 0)
                parts.append((0, rank * 1000 + int(m.group(2)), m.group(1).lower()))
            else:
                parts.append((0, 0, seg.lower()))
    return tuple(parts)


def _discover_source_jars(paths: RepoPaths) -> dict[str, JarSource]:
    """Discover cached `*-sources.jar` archives across all `.corpus/*/sources/` directories."""
    if not paths.corpus_dir.is_dir():
        return {}

    jars: dict[str, JarSource] = {}

    def _put_jar(cand: JarSource, *, overwrite_only_if_newer: bool = False) -> None:
        existing = jars.get(cand.artifact_key)
        if existing is None:
            jars[cand.artifact_key] = cand
            return
        if not overwrite_only_if_newer:
            if _version_sort_key(cand.version) >= _version_sort_key(existing.version):
                jars[cand.artifact_key] = cand
        elif _version_sort_key(cand.version) > _version_sort_key(existing.version):
            jars[cand.artifact_key] = cand

    for maven_dir in sorted(paths.corpus_dir.iterdir()):
        if not maven_dir.is_dir() or maven_dir.name.startswith((".", "_")):
            continue
        sources_dir = maven_dir / "sources"
        if not sources_dir.is_dir():
            continue
        src_id = maven_dir.name

        # 1. Preferred metadata from `metadata/source-cache.json`
        cache_file = maven_dir / "metadata" / "source-cache.json"
        if cache_file.is_file():
            try:
                raw = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for key, item in raw.items():
                        if not isinstance(item, dict):
                            continue
                        jar_name = str(item.get("jar_name") or "")
                        if not jar_name:
                            continue
                        jar_path = sources_dir / jar_name
                        if not jar_path.is_file():
                            continue
                        art_key = str(item.get("artifact_key") or key)
                        ver = str(item.get("version") or "")
                        coord = str(item.get("coordinate") or "")
                        _put_jar(
                            JarSource(
                                artifact_key=art_key,
                                version=ver,
                                jar_name=jar_name,
                                path=jar_path,
                                coordinate=coord,
                                source_id=src_id,
                            )
                        )
            except Exception:
                pass

        # 2. Fallback metadata from `source-index.json`
        source_index = maven_dir / "source-index.json"
        if source_index.is_file():
            try:
                raw_idx = json.loads(source_index.read_text(encoding="utf-8"))
                idx_jars = raw_idx.get("jars") if isinstance(raw_idx, dict) else None
                if isinstance(idx_jars, dict):
                    for jname, item in idx_jars.items():
                        if not isinstance(item, dict):
                            continue
                        jar_path = sources_dir / str(item.get("jar_name") or jname)
                        if not jar_path.is_file():
                            continue
                        art_key = str(item.get("artifact_key") or "")
                        ver = str(item.get("version") or "")
                        if art_key:
                            _put_jar(
                                JarSource(
                                    artifact_key=art_key,
                                    version=ver,
                                    jar_name=jar_path.name,
                                    path=jar_path,
                                    coordinate=str(item.get("coordinate") or ""),
                                    source_id=src_id,
                                ),
                                overwrite_only_if_newer=True,
                            )
            except Exception:
                pass

        # 3. Direct directory scan so synthetic/unregistered jars work without extra metadata
        for jar_path in sorted(sources_dir.glob("*-sources.jar")):
            m = _JAR_NAME_RE.match(jar_path.name)
            if not m:
                continue
            art_key, ver = m.group(1), m.group(2)
            _put_jar(
                JarSource(
                    artifact_key=art_key,
                    version=ver,
                    jar_name=jar_path.name,
                    path=jar_path,
                    source_id=src_id,
                ),
                overwrite_only_if_newer=True,
            )

    return jars


def _normalize_art_stem(key: str) -> str:
    low = key.strip().lower()
    for prefix in ("kt-", "kotlin-", "kotlinx-", "square-", "ktor-"):
        if low.startswith(prefix) and prefix in ("kt-", "square-"):
            low = low[len(prefix) :]
    for suffix in ("-jvm", "-common", "-android", "-desktop"):
        if low.endswith(suffix) and len(low) > len(suffix):
            low = low[: -len(suffix)]
    return low


def _select_jars(jars: dict[str, JarSource], *candidates: str) -> list[JarSource]:
    """Select matching `JarSource` items by exact `artifact_key`, normalized stem, or Maven artifactId."""
    wanted_exact = {c.lower() for c in candidates}
    wanted_norm = {_normalize_art_stem(c) for c in candidates}
    out: list[JarSource] = []
    seen_paths: set[Path] = set()
    for key in candidates:
        if key in jars and jars[key].path not in seen_paths:
            seen_paths.add(jars[key].path)
            out.append(jars[key])
    for key, jar in sorted(jars.items()):
        if jar.path in seen_paths:
            continue
        k_low = key.lower()
        k_norm = _normalize_art_stem(key)
        coord_art = jar.coordinate.split(":", 1)[1].lower() if ":" in jar.coordinate else ""
        coord_norm = _normalize_art_stem(coord_art) if coord_art else ""
        if (
            k_low in wanted_exact
            or k_norm in wanted_norm
            or (coord_art and (coord_art in wanted_exact or coord_norm in wanted_norm))
        ):
            seen_paths.add(jar.path)
            out.append(jar)
    return out


def _find_entry_lines(jar: JarSource, entry_suffix: str) -> tuple[str, list[str]] | None:
    """Return `(entry_path, lines)` for the first entry matching `entry_suffix` inside a jar."""
    try:
        with zipfile.ZipFile(jar.path, "r") as zf:
            chosen: str | None = None
            suffix_norm = entry_suffix.lstrip("/")
            for name in zf.namelist():
                if name == suffix_norm or name.endswith("/" + suffix_norm) or name.endswith(suffix_norm):
                    chosen = name
                    if any(seg in name for seg in ("commonMain/", "jvmMain/", "skikoMain/", "awtMain/")):
                        break
            if chosen is None:
                return None
            text = zf.read(chosen).decode("utf-8", errors="replace")
            return chosen, text.splitlines()
    except (zipfile.BadZipFile, OSError, KeyError):
        return None


def _find_entries_by_suffixes(jar: JarSource, suffixes: Sequence[str]) -> list[tuple[str, list[str]]]:
    """Return all `(entry_path, lines)` inside `jar` matching any of `suffixes`."""
    results: list[tuple[str, list[str]]] = []
    norm_suffixes = tuple(s.lstrip("/") for s in suffixes)
    try:
        with zipfile.ZipFile(jar.path, "r") as zf:
            for name in zf.namelist():
                if any(name == s or name.endswith("/" + s) or name.endswith(s) for s in norm_suffixes):
                    text = zf.read(name).decode("utf-8", errors="replace")
                    results.append((name, text.splitlines()))
    except (zipfile.BadZipFile, OSError, KeyError):
        return []
    return results


def _extract_brace_block(lines: list[str], start_idx: int) -> tuple[int, int]:
    """Return 0-based `(start_idx, end_idx_inclusive)` of the `{ ... }` block starting at/after `start_idx`."""
    depth = 0
    saw_open = False
    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        # Strip simple line comments to reduce brace miscounts
        code = line.split("//", 1)[0]
        opens = code.count("{")
        closes = code.count("}")
        if opens > 0:
            saw_open = True
        depth += opens - closes
        if saw_open and depth <= 0:
            return start_idx, idx
    return start_idx, min(len(lines) - 1, start_idx + 80)


def _evidence(jar: JarSource, entry: str, line_no: int, snippet: str) -> dict[str, str]:
    return {
        "artifact": jar.artifact_key,
        "version": jar.version,
        "location": f"{jar.jar_name}!{entry}:{line_no}",
        "snippet": snippet.strip()[:180],
    }


# ---------------------------------------------------------------------------
# Probe A: m3-listitem-lookahead-baseline-npe
# ---------------------------------------------------------------------------


def _probe_listitem_lookahead_baseline_npe(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    m3_jars = [jars[k] for k in ("cmp-material3", "androidx-material3") if k in jars]
    ui_jars = [jars[k] for k in ("cmp-ui", "androidx-ui") if k in jars]

    if not m3_jars:
        return None

    m3_checked: dict[str, str] = {}
    m3_vulnerable_versions: dict[str, str] = {}
    ui_checked: dict[str, str] = {}
    ui_vulnerable_versions: dict[str, str] = {}
    evidence: list[dict[str, str]] = []

    baseline_re = re.compile(r"supportingPlaceable\s*\[\s*(?:FirstBaseline|LastBaseline)\s*\]")
    policy_re = re.compile(r"\bclass\s+(?:Interactive)?ListItemMeasurePolicy\b")

    for jar in m3_jars:
        found = _find_entry_lines(jar, "androidx/compose/material3/ListItem.kt")
        if found is None:
            continue
        entry, lines = found
        m3_checked[jar.artifact_key] = jar.version
        jar_vuln = False

        # Scan inside ListItemMeasurePolicy / InteractiveListItemMeasurePolicy blocks if present, else whole file
        ranges: list[tuple[int, int]] = []
        for idx, ln in enumerate(lines):
            if policy_re.search(ln):
                ranges.append(_extract_brace_block(lines, idx))
        if not ranges:
            ranges.append((0, len(lines) - 1))

        for r_start, r_end in ranges:
            for idx in range(r_start, r_end + 1):
                if baseline_re.search(lines[idx]):
                    # Check whether guarded by `isLookingAhead` in surrounding ~12 lines
                    ctx = "\n".join(lines[max(r_start, idx - 12) : idx + 2])
                    if "isLookingAhead" in ctx:
                        continue
                    jar_vuln = True
                    evidence.append(_evidence(jar, entry, idx + 1, lines[idx]))
                    break
        if jar_vuln:
            m3_vulnerable_versions[jar.artifact_key] = jar.version

    if not m3_checked:
        return None

    lookahead_class_re = re.compile(r"\bclass\s+LookaheadAlignmentLines\b")
    for jar in ui_jars:
        found_al = _find_entry_lines(jar, "androidx/compose/ui/node/LayoutNodeAlignmentLines.kt")
        if found_al is not None:
            entry, lines = found_al
            ui_checked[jar.artifact_key] = jar.version
            jar_ui_vuln = False
            for idx, ln in enumerate(lines):
                if lookahead_class_re.search(ln):
                    b_start, b_end = _extract_brace_block(lines, idx)
                    for j in range(b_start, b_end + 1):
                        if "lookaheadDelegate!!" in lines[j]:
                            jar_ui_vuln = True
                            evidence.append(_evidence(jar, entry, j + 1, lines[j]))
                            break
                    break
            if jar_ui_vuln:
                ui_vulnerable_versions[jar.artifact_key] = jar.version

        found_inner = _find_entry_lines(jar, "androidx/compose/ui/node/InnerNodeCoordinator.kt")
        if found_inner is not None and jar.artifact_key in ui_vulnerable_versions:
            entry_in, lines_in = found_inner
            for idx, ln in enumerate(lines_in):
                if "fun calculateAlignmentLine(" in ln:
                    b_start, b_end = _extract_brace_block(lines_in, idx)
                    for j in range(b_start, b_end + 1):
                        if "lookaheadDelegate?.calculateAlignmentLine" in lines_in[j] or "lookaheadDelegate!!" in lines_in[j]:
                            evidence.append(_evidence(jar, entry_in, j + 1, lines_in[j]))
                            break
                    break

    # Active if Material3 queries baselines unconditionally AND ui LookaheadAlignmentLines still uses `lookaheadDelegate!!` (or ui jar not present).
    ui_blocks_npe = bool(ui_checked) and not bool(ui_vulnerable_versions)
    is_active = bool(m3_vulnerable_versions) and not ui_blocks_npe

    all_checked = {**m3_checked, **ui_checked}
    detected_versions = {**m3_vulnerable_versions, **ui_vulnerable_versions} if is_active else {}
    resolved_in = {} if is_active else all_checked

    return {
        "id": "m3-listitem-lookahead-baseline-npe",
        "severity": "high",
        "status": "active" if is_active else "resolved",
        "detected_versions": detected_versions,
        "resolved_in": resolved_in,
        "affected_symbols": [
            "ListItem",
            "SegmentedListItem",
            "ListItemDefaults",
            "InteractiveListItemMeasurePolicy",
            "ListItemMeasurePolicy",
            "LookaheadAlignmentLines",
        ],
        "tags": [
            "listitem",
            "segmentedlistitem",
            "listitemdefaults",
            "lists",
            "lookahead",
            "baseline",
            "npe",
        ],
        "title": "ListItem / SegmentedListItem unconditional baseline query NPE under LookaheadScope",
        "summary": (
            "ListItemMeasurePolicy and InteractiveListItemMeasurePolicy unconditionally read "
            "supportingPlaceable[FirstBaseline] and supportingPlaceable[LastBaseline] before checking "
            "verticalAlignment or isLookingAhead; inside LookaheadScope / animateItem() / animateContentSize() "
            "trees, LookaheadAlignmentLines dereferences lookaheadDelegate!! and throws NullPointerException."
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "Avoid M3 ListItem / SegmentedListItem inside LookaheadScope, animateItem(), or animateContentSize() "
            "containers; compose custom rows with Surface + Row + ListItemDefaults.segmentedShapes(...) instead."
        ),
    }


# ---------------------------------------------------------------------------
# Probe B: m3-tab-text-icon-baseline
# ---------------------------------------------------------------------------


def _probe_tab_text_icon_baseline(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    m3_jars = [jars[k] for k in ("cmp-material3", "androidx-material3") if k in jars]
    if not m3_jars:
        return None

    checked: dict[str, str] = {}
    vulnerable_versions: dict[str, str] = {}
    evidence: list[dict[str, str]] = []

    for jar in m3_jars:
        found = _find_entry_lines(jar, "androidx/compose/material3/Tab.kt")
        if found is None:
            continue
        entry, lines = found
        checked[jar.artifact_key] = jar.version

        first_line: int | None = None
        bang_line: int | None = None
        has_unspecified_guard = False

        for idx, ln in enumerate(lines):
            if "FirstBaseline" in ln and "textPlaceable" in ln:
                first_line = idx + 1
            if "firstBaseline!!" in ln or "lastBaseline!!" in ln:
                bang_line = idx + 1
            if "AlignmentLine.Unspecified" in ln:
                has_unspecified_guard = True

        if first_line is not None and (bang_line is not None or not has_unspecified_guard):
            vulnerable_versions[jar.artifact_key] = jar.version
            evidence.append(_evidence(jar, entry, first_line, lines[first_line - 1]))
            if bang_line is not None:
                evidence.append(_evidence(jar, entry, bang_line, lines[bang_line - 1]))

    if not checked:
        return None

    is_active = bool(vulnerable_versions)
    return {
        "id": "m3-tab-text-icon-baseline",
        "severity": "medium",
        "status": "active" if is_active else "resolved",
        "detected_versions": vulnerable_versions if is_active else {},
        "resolved_in": {} if is_active else checked,
        "affected_symbols": [
            "Tab",
            "LeadingIconTab",
            "PrimaryTabRow",
            "PrimaryScrollableTabRow",
            "SecondaryTabRow",
            "SecondaryScrollableTabRow",
            "TabRow",
            "ScrollableTabRow",
        ],
        "tags": [
            "tab",
            "tabs",
            "tabrow",
            "primarytabrow",
            "secondarytabrow",
            "baseline",
        ],
        "title": "M3 Tab queries FirstBaseline/LastBaseline with `!!` when both text and icon are provided",
        "summary": (
            "TabBaselineLayout queries textPlaceable?.get(FirstBaseline) and textPlaceable?.get(LastBaseline) "
            "and passes firstBaseline!! / lastBaseline!! into placeTextAndIcon whenever both text != null and "
            "icon != null, risking misplacement (AlignmentLine.Unspecified == Int.MIN_VALUE) or NPE on custom non-Text layouts."
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "Keep icon = null when passing a custom Row/Box inside Tab(text = { ... }) (render the icon inside that Row), "
            "or ensure the text slot provides a baseline-bearing Text composable."
        ),
    }


# ---------------------------------------------------------------------------
# Probe C: cmp-desktop-subcompose-popup-disposal
# ---------------------------------------------------------------------------


def _probe_desktop_subcompose_popup_disposal(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    ui_jar = jars.get("cmp-ui")
    if ui_jar is None:
        return None

    canvas_scene = _find_entry_lines(ui_jar, "androidx/compose/ui/scene/CanvasLayersComposeScene.skiko.kt")
    root_owner = _find_entry_lines(ui_jar, "androidx/compose/ui/node/RootNodeOwner.skiko.kt")
    if canvas_scene is None or root_owner is None:
        return None

    cs_entry, cs_lines = canvas_scene
    ro_entry, ro_lines = root_owner

    evidence: list[dict[str, str]] = []
    disposed_guard_line: int | None = None
    for idx, ln in enumerate(ro_lines):
        if "RootNodeOwner is already disposed" in ln:
            disposed_guard_line = idx + 1
            evidence.append(_evidence(ui_jar, ro_entry, idx + 1, ln))
            if len(evidence) >= 2:
                break

    if disposed_guard_line is None:
        return {
            "id": "cmp-desktop-subcompose-popup-disposal",
            "severity": "high",
            "status": "resolved",
            "detected_versions": {},
            "resolved_in": {ui_jar.artifact_key: ui_jar.version},
            "affected_symbols": [
                "SubcomposeLayout",
                "BoxWithConstraints",
                "Scaffold",
                "PrimaryScrollableTabRow",
                "SecondaryScrollableTabRow",
                "ExposedDropdownMenuBox",
                "Popup",
                "DropdownMenu",
                "TooltipBox",
                "CanvasLayersComposeScene",
                "RootNodeOwner",
            ],
            "tags": [
                "subcomposelayout",
                "boxwithconstraints",
                "popup",
                "dropdownmenu",
                "tooltipbox",
                "exposeddropdownmenubox",
                "rootnodeowner",
                "disposal",
            ],
            "title": "Desktop SubcomposeLayout + Popup/DropdownMenu RootNodeOwner disposal race",
            "summary": "RootNodeOwner no longer throws 'RootNodeOwner is already disposed' during scene iteration.",
            "source_evidence": [],
            "safe_workaround": (
                "Never nest Desktop Popup / DropdownMenu / TooltipBox inside SubcomposeLayout or BoxWithConstraints; "
                "use Layout or Box + Modifier.onSizeChanged."
            ),
        }

    # Check if forEachOwner / forEachLayer helper itself filters `!isDisposed`
    foreach_owner_self_guarded = False
    foreach_layer_self_guarded = False
    for idx, ln in enumerate(cs_lines):
        if "fun forEachOwner(" in ln:
            b_start, b_end = _extract_brace_block(cs_lines, idx)
            if "isDisposed" in "\n".join(cs_lines[b_start : b_end + 1]):
                foreach_owner_self_guarded = True
        elif "fun forEachLayer(" in ln:
            b_start, b_end = _extract_brace_block(cs_lines, idx)
            if "isDisposed" in "\n".join(cs_lines[b_start : b_end + 1]):
                foreach_layer_self_guarded = True

    # Check critical snapshot-iterated methods in CanvasLayersComposeScene
    unguarded_methods: list[str] = []
    guarded_methods: list[str] = []

    def _check_scene_method(method_sig: str, label: str, helper_guarded: bool) -> None:
        for idx, ln in enumerate(cs_lines):
            if method_sig in ln:
                b_start, b_end = _extract_brace_block(cs_lines, idx)
                body = "\n".join(cs_lines[b_start : b_end + 1])
                uses_snapshot = ("forEachOwner" in body) or ("forEachLayer" in body)
                if not uses_snapshot:
                    return
                if helper_guarded or ("isDisposed" in body):
                    guarded_methods.append(label)
                else:
                    unguarded_methods.append(label)
                    # Record exact forEach line
                    for j in range(b_start, b_end + 1):
                        if "forEachOwner" in cs_lines[j] or "forEachLayer" in cs_lines[j]:
                            evidence.append(_evidence(ui_jar, cs_entry, j + 1, f"{label}: {cs_lines[j].strip()}"))
                            break
                return

    _check_scene_method("fun doMeasureAndLayout(", "doMeasureAndLayout", foreach_owner_self_guarded)
    _check_scene_method("fun doDraw(", "doDraw", foreach_owner_self_guarded)
    _check_scene_method("fun processCancelPointerInput(", "processCancelPointerInput", foreach_owner_self_guarded)

    # Also inspect `size` setter `forEachLayer { it.owner.size = value }`
    if not foreach_layer_self_guarded:
        for idx, ln in enumerate(cs_lines):
            if "forEachLayer { it.owner.size = value }" in ln:
                unguarded_methods.append("size.set")
                evidence.append(_evidence(ui_jar, cs_entry, idx + 1, ln))
                break

    # Enumerate SubcomposeLayout-backed containers confirmed in cached sources
    confirmed_subcompose: list[str] = ["SubcomposeLayout"]
    checked_versions: dict[str, str] = {ui_jar.artifact_key: ui_jar.version}

    m3_jar = jars.get("cmp-material3")
    if m3_jar is not None:
        checked_versions[m3_jar.artifact_key] = m3_jar.version
        for fname, syms in (
            ("androidx/compose/material3/Scaffold.kt", ["Scaffold"]),
            (
                "androidx/compose/material3/TabRow.kt",
                ["PrimaryScrollableTabRow", "SecondaryScrollableTabRow"],
            ),
            ("androidx/compose/material3/ExposedDropdownMenu.kt", ["ExposedDropdownMenuBox"]),
        ):
            res = _find_entry_lines(m3_jar, fname)
            if res is not None:
                entry_m3, lines_m3 = res
                joined = "\n".join(lines_m3)
                if "SubcomposeLayout" in joined:
                    confirmed_subcompose.extend(syms)
                    for idx, ln in enumerate(lines_m3):
                        if "SubcomposeLayout(" in ln or "SubcomposeLayout" in ln:
                            if len(evidence) < 6:
                                evidence.append(_evidence(m3_jar, entry_m3, idx + 1, ln))
                            break

    foundation_jar = jars.get("cmp-foundation")
    if foundation_jar is not None:
        checked_versions[foundation_jar.artifact_key] = foundation_jar.version
        for fname, syms in (
            ("androidx/compose/foundation/layout/BoxWithConstraints.kt", ["BoxWithConstraints"]),
            ("androidx/compose/foundation/lazy/layout/LazyLayout.kt", ["LazyLayout"]),
        ):
            res = _find_entry_lines(foundation_jar, fname)
            if res is not None and "SubcomposeLayout" in "\n".join(res[1]):
                confirmed_subcompose.extend(syms)

    is_active = bool(unguarded_methods)
    partial_note = ""
    if guarded_methods and unguarded_methods:
        partial_note = (
            f" Note: {', '.join(guarded_methods)} now checks `!it.isDisposed`, "
            f"but {', '.join(unguarded_methods)} still iterate copied owner/layer snapshots without `isDisposed` guards."
        )
    elif unguarded_methods:
        partial_note = (
            f" Unguarded snapshot-iterated paths: {', '.join(unguarded_methods)}."
        )

    return {
        "id": "cmp-desktop-subcompose-popup-disposal",
        "severity": "high",
        "status": "active" if is_active else "resolved",
        "detected_versions": checked_versions if is_active else {},
        "resolved_in": {} if is_active else checked_versions,
        "affected_symbols": [
            "SubcomposeLayout",
            "BoxWithConstraints",
            "Scaffold",
            "PrimaryScrollableTabRow",
            "SecondaryScrollableTabRow",
            "ExposedDropdownMenuBox",
            "Popup",
            "DropdownMenu",
            "TooltipBox",
            "CanvasLayersComposeScene",
            "RootNodeOwner",
        ],
        "tags": [
            "subcomposelayout",
            "boxwithconstraints",
            "popup",
            "dropdownmenu",
            "tooltipbox",
            "exposeddropdownmenubox",
            "rootnodeowner",
            "disposal",
        ],
        "title": "Desktop SubcomposeLayout + Popup/DropdownMenu RootNodeOwner disposal race",
        "summary": (
            "CanvasLayersComposeScene iterates copied layer/owner snapshots (`_ownersCopyCache` / `_layersCopyCache`), "
            "so disposing a Popup/DropdownMenu/TooltipBox layer mid-frame (commonly triggered inside SubcomposeLayout-backed "
            f"containers: {', '.join(dict.fromkeys([*confirmed_subcompose, 'BoxWithConstraints']))}) can invoke a disposed "
            f"RootNodeOwner and crash with IllegalArgumentException('RootNodeOwner is already disposed').{partial_note}"
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "Never nest Desktop Popup / DropdownMenu / TooltipBox inside SubcomposeLayout or BoxWithConstraints "
            "(hoist popups outside subcomposed layout scopes); replace BoxWithConstraints with Layout or Box + Modifier.onSizeChanged."
        ),
    }


# ---------------------------------------------------------------------------
# Probe D: skiko-desktop-interop-abi
# ---------------------------------------------------------------------------


def _probe_skiko_desktop_interop_abi(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    skiko_jar = jars.get("cmp-skiko-awt")
    ui_jar = jars.get("cmp-ui")
    if skiko_jar is None and ui_jar is None:
        return None

    verified_versions: dict[str, str] = {}
    verified_symbols: list[str] = []
    missing_symbols: list[str] = []
    evidence: list[dict[str, str]] = []

    def _check_pattern(
        jar: JarSource,
        entry_suffix: str,
        label: str,
        pattern: str,
    ) -> bool:
        found = _find_entry_lines(jar, entry_suffix)
        if found is None:
            missing_symbols.append(f"{label} (file missing: {entry_suffix})")
            return False
        entry, lines = found
        rx = re.compile(pattern)
        for idx, ln in enumerate(lines):
            if rx.search(ln):
                verified_symbols.append(label)
                evidence.append(_evidence(jar, entry, idx + 1, ln))
                return True
        missing_symbols.append(f"{label} (pattern not found in {entry})")
        return False

    if skiko_jar is not None:
        verified_versions[skiko_jar.artifact_key] = skiko_jar.version
        _check_pattern(
            skiko_jar,
            "org/jetbrains/skiko/SkiaLayer.awt.kt",
            "SkiaLayer.getFrameDriver$org_jetbrains_skiko_skiko",
            r"\binternal\s+val\s+frameDriver\s*:\s*FrameDriver\?",
        )
        _check_pattern(
            skiko_jar,
            "org/jetbrains/skiko/renderer/FrameDriver.kt",
            "FrameDriver.getRenderer",
            r"\bprivate\s+val\s+renderer\s*:\s*AwtRenderer\s+get\(\)\s*=\s*producer\.renderer",
        )
        _check_pattern(
            skiko_jar,
            "org/jetbrains/skiko/renderer/FrameProducer.kt",
            "FrameProducer.getRenderer$org_jetbrains_skiko_skiko",
            r"\binternal\s+val\s+renderer\s*:\s*AwtRenderer",
        )
        _check_pattern(
            skiko_jar,
            "org/jetbrains/skiko/renderer/Direct3DRenderer.kt",
            "Direct3DRenderer.device",
            r"\bprivate\s+var\s+device\s*:\s*Long\b",
        )
        _check_pattern(
            skiko_jar,
            "org/jetbrains/skiko/renderer/Direct3DRenderer.kt",
            "Direct3DRenderer.context",
            r"\bprivate\s+var\s+context\s*:\s*DirectContext\?",
        )
        _check_pattern(
            skiko_jar,
            "org/jetbrains/skiko/renderer/MetalRenderer.kt",
            "MetalRenderer",
            r"\binternal\s+class\s+MetalRenderer\b",
        )
        _check_pattern(
            skiko_jar,
            "org/jetbrains/skiko/renderer/LinuxOpenGLRenderer.kt",
            "LinuxOpenGLRenderer",
            r"\binternal\s+class\s+LinuxOpenGLRenderer\b",
        )

    if ui_jar is not None:
        verified_versions[ui_jar.artifact_key] = ui_jar.version
        _check_pattern(
            ui_jar,
            "androidx/compose/ui/scene/ComposeScene.skiko.kt",
            "ComposeScene.sendPointerEvent-*",
            r"\bfun\s+sendPointerEvent\s*\(",
        )

    is_breaking = bool(missing_symbols)
    if is_breaking:
        title = "BREAKING: Skiko & Compose Desktop internal reflection ABI changed"
        summary = (
            "One or more internal Skiko/Compose Desktop reflection targets disappeared or changed signature: "
            f"{'; '.join(missing_symbols)}. "
            f"Still verified: {', '.join(verified_symbols) or 'none'}."
        )
        severity = "high"
    else:
        title = "Skiko & Compose Desktop internal reflection ABI & ProGuard keep contract"
        summary = (
            "Verified internal reflection targets in cached sources: "
            f"{', '.join(verified_symbols)}. "
            "Skiko 0.152+ removed legacy `SkiaLayer.getRedrawer$skiko()`, `Direct3DRedrawer`, and `ContextHandler`; "
            "reflection callers must use the FrameDriver -> FrameProducer -> Direct3DRenderer chain and retain ProGuard keep rules."
        )
        severity = "info"

    return {
        "id": "skiko-desktop-interop-abi",
        "severity": severity,
        "status": "active",
        "detected_versions": verified_versions,
        "resolved_in": {},
        "affected_symbols": [
            "SkiaLayer",
            "FrameDriver",
            "FrameProducer",
            "Direct3DRenderer",
            "MetalRenderer",
            "LinuxOpenGLRenderer",
            "AwtRenderer",
            "ComposeScene",
            "sendPointerEvent",
        ],
        "tags": [
            "skiko",
            "skialayer",
            "framedriver",
            "frameproducer",
            "direct3drenderer",
            "metalrenderer",
            "linuxopenglrenderer",
            "composescene",
            "sendpointerevent",
        ],
        "title": title,
        "summary": summary,
        "source_evidence": evidence[:8],
        "safe_workaround": (
            "Resolve D3D12 interop via SkiaLayer.getFrameDriver$org_jetbrains_skiko_skiko() -> "
            "FrameDriver.producer (or getRenderer()) -> FrameProducer.getRenderer$org_jetbrains_skiko_skiko() -> "
            "Direct3DRenderer.{device,context}; keep SkiaLayer.getFrameDriver$org_jetbrains_skiko_skiko, "
            "FrameDriver.producer, FrameProducer.getRenderer$org_jetbrains_skiko_skiko, Direct3DRenderer.{device,context}, "
            "and ComposeScene.sendPointerEvent-* in desktop proguard-rules.pro."
        ),
    }


# ---------------------------------------------------------------------------
# Probe E: m3-loading-indicator-reduced-motion
# ---------------------------------------------------------------------------


def _probe_loading_indicator_reduced_motion(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    m3_jars = [jars[k] for k in ("cmp-material3", "androidx-material3") if k in jars]
    if not m3_jars:
        return None

    checked: dict[str, str] = {}
    vulnerable_versions: dict[str, str] = {}
    evidence: list[dict[str, str]] = []

    for jar in m3_jars:
        found = _find_entry_lines(jar, "androidx/compose/material3/LoadingIndicator.kt")
        if found is None:
            continue
        entry, lines = found
        checked[jar.artifact_key] = jar.version
        joined = "\n".join(lines)

        has_motion_scale_check = (
            "MotionDurationScale" in joined
            or "scaleFactor == 0f" in joined
            or "reducedMotion" in joined
        )
        loop_line: int | None = None
        delay_line: int | None = None
        for idx, ln in enumerate(lines):
            if "morphProgress.animateTo(" in ln and loop_line is None:
                loop_line = idx + 1
            if "delay(MorphIntervalMillis)" in ln and delay_line is None:
                delay_line = idx + 1

        if (loop_line is not None or delay_line is not None) and not has_motion_scale_check:
            vulnerable_versions[jar.artifact_key] = jar.version
            if loop_line is not None:
                evidence.append(_evidence(jar, entry, loop_line, lines[loop_line - 1]))
            if delay_line is not None:
                evidence.append(_evidence(jar, entry, delay_line, lines[delay_line - 1]))

    if not checked:
        return None

    is_active = bool(vulnerable_versions)
    return {
        "id": "m3-loading-indicator-reduced-motion",
        "severity": "medium",
        "status": "active" if is_active else "resolved",
        "detected_versions": vulnerable_versions if is_active else {},
        "resolved_in": {} if is_active else checked,
        "affected_symbols": [
            "LoadingIndicator",
            "ContainedLoadingIndicator",
            "LoadingIndicatorDefaults",
        ],
        "tags": [
            "loadingindicator",
            "containedloadingindicator",
            "loading-indicator",
            "reduced-motion",
            "reducedmotion",
            "motiondurationscale",
        ],
        "title": "Indeterminate LoadingIndicator ignores MotionDurationScale == 0f (reducedMotion)",
        "summary": (
            "Indeterminate LoadingIndicator / ContainedLoadingIndicator checks InfiniteAnimationPolicy for tests "
            "but never checks MotionDurationScale == 0f: its unscaled while(true) + delay(MorphIntervalMillis) loop "
            "keeps running and snaps morph frames abruptly while globalRotation freezes under reduced motion."
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "Gate indeterminate LoadingIndicator / ContainedLoadingIndicator on !reducedMotion and window/tab visibility; "
            "under reduced motion (MotionDurationScale == 0f), render a static progress/icon or determinate "
            "LoadingIndicator(progress = { ... }) fallback."
        ),
    }


# ---------------------------------------------------------------------------
# Probe F: ktor-okhttp-timeout-pool-split
# ---------------------------------------------------------------------------


def _probe_ktor_okhttp_timeout_pool_split(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    okhttp_jars = _select_jars(jars, "ktor-client-okhttp")
    if not okhttp_jars:
        return None

    checked: dict[str, str] = {}
    vulnerable_versions: dict[str, str] = {}
    evidence: list[dict[str, str]] = []

    cache_re = re.compile(r"\bclientCache\b|\bcreateLRUCache\b")
    create_fn_re = re.compile(r"\bfun\s+createOkHttpClient\s*\(")
    config_apply_re = re.compile(r"\bconfig\.config\b|\.apply\s*\(\s*config\.config\s*\)")

    for jar in okhttp_jars:
        found = _find_entry_lines(jar, "io/ktor/client/engine/okhttp/OkHttpEngine.kt")
        if found is None:
            continue
        entry, lines = found
        checked[jar.artifact_key] = jar.version

        cache_line: int | None = None
        reapply_line: int | None = None

        for idx, ln in enumerate(lines):
            if cache_line is None and cache_re.search(ln):
                cache_line = idx + 1
            if create_fn_re.search(ln):
                b_start, b_end = _extract_brace_block(lines, idx)
                for j in range(b_start, b_end + 1):
                    if config_apply_re.search(lines[j]):
                        reapply_line = j + 1
                        break

        if cache_line is not None and reapply_line is not None:
            vulnerable_versions[jar.artifact_key] = jar.version
            evidence.append(_evidence(jar, entry, cache_line, lines[cache_line - 1]))
            evidence.append(_evidence(jar, entry, reapply_line, lines[reapply_line - 1]))

    if not checked:
        return None

    is_active = bool(vulnerable_versions)
    return {
        "id": "ktor-okhttp-timeout-pool-split",
        "severity": "high",
        "status": "active" if is_active else "resolved",
        "detected_versions": vulnerable_versions if is_active else {},
        "resolved_in": {} if is_active else checked,
        "affected_symbols": [
            "OkHttpEngine",
            "OkHttpConfig",
            "HttpTimeoutConfig",
        ],
        "tags": [
            "okhttpengine",
            "okhttpconfig",
            "ktor-okhttp",
            "connectionpool",
            "clientcache",
        ],
        "title": "Ktor OkHttpEngine per-timeout clientCache re-executes config {} block and splits ConnectionPool/Dispatcher",
        "summary": (
            "OkHttpEngine caches OkHttpClient instances per HttpTimeoutConfig in clientCache and invokes "
            "createOkHttpClient(), which re-runs `config.config` on each new builder; instantiating `ConnectionPool()` "
            "or `Dispatcher()` inside `engine { config { ... } }` leaks isolated pools per timeout variant."
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "Build a single shared OkHttpClient (owning one ConnectionPool and Dispatcher) and assign "
            "`engine { preconfigured = sharedOkHttpClient }`, or hoist ConnectionPool / Dispatcher instances outside "
            "`engine { config { ... } }` so per-timeout client clones share the same pools."
        ),
    }


# ---------------------------------------------------------------------------
# Probe G: ktor-okhttp-cancelled-response-body-race
# ---------------------------------------------------------------------------


def _probe_ktor_okhttp_cancelled_response_body_race(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    okhttp_jars = _select_jars(jars, "ktor-client-okhttp")
    if not okhttp_jars:
        return None
    okio_jars = _select_jars(jars, "okio", "okio-jvm")

    checked: dict[str, str] = {}
    vulnerable_versions: dict[str, str] = {}
    evidence: list[dict[str, str]] = []

    for jar in okhttp_jars:
        entries = _find_entries_by_suffixes(
            jar,
            (
                "io/ktor/client/engine/okhttp/OkUtils.kt",
                "io/ktor/client/engine/okhttp/OkHttpCallback.kt",
                "io/ktor/client/engine/okhttp/OkHttpEngine.kt",
            ),
        )
        if not entries:
            continue
        checked[jar.artifact_key] = jar.version
        jar_vuln = False

        for entry, lines in entries:
            joined = "\n".join(lines)
            # Check callback cancellation race in OkUtils / OkHttpCallback
            for idx, ln in enumerate(lines):
                if "fun onResponse(" in ln:
                    b_start, b_end = _extract_brace_block(lines, idx)
                    body = "\n".join(lines[b_start : b_end + 1])
                    has_cas_handoff = any(
                        tok in body or tok in joined
                        for tok in ("AtomicReference", "AtomicInteger", "AtomicBoolean", "compareAndSet")
                    )
                    closes_on_cancel = "response.close()" in body and (
                        "onCancellation" in body or re.search(r"resume\s*\(\s*response\s*[,{]", body) is not None
                    )
                    if "resume(" in body and not (has_cas_handoff or closes_on_cancel):
                        jar_vuln = True
                        for j in range(b_start, b_end + 1):
                            if "resume(" in lines[j] or "isCanceled" in lines[j]:
                                evidence.append(_evidence(jar, entry, j + 1, lines[j]))
                                break
                        break

            # Also inspect BufferedSource streaming reader in OkHttpEngine.kt
            if entry.endswith("OkHttpEngine.kt"):
                for idx, ln in enumerate(lines):
                    if "toByteReadChannel" in ln or ("BufferedSource" in ln and "fun " in ln):
                        b_start, b_end = _extract_brace_block(lines, idx)
                        body = "\n".join(lines[b_start : b_end + 1])
                        has_close_guard = any(
                            tok in body
                            for tok in ("AtomicBoolean", "AtomicReference", "synchronized", "Mutex", "compareAndSet")
                        )
                        if ("use" in body or "close()" in body or "read(" in body) and not has_close_guard:
                            jar_vuln = True
                            evidence.append(_evidence(jar, entry, idx + 1, ln))
                            break

        if jar_vuln:
            vulnerable_versions[jar.artifact_key] = jar.version

    if not checked:
        return None

    for ojar in okio_jars:
        okio_entries = _find_entries_by_suffixes(
            ojar,
            (
                "okio/internal/RealBufferedSource.kt",
                "okio/RealBufferedSource.kt",
                "okio/SegmentPool.kt",
            ),
        )
        if not okio_entries:
            continue
        checked[ojar.artifact_key] = ojar.version
        okio_unsync_close = False
        for entry, lines in okio_entries:
            if entry.endswith("RealBufferedSource.kt"):
                for idx, ln in enumerate(lines):
                    if "fun close()" in ln or "commonClose()" in ln:
                        b_start, b_end = _extract_brace_block(lines, idx)
                        body = "\n".join(lines[b_start : b_end + 1])
                        if "buffer.clear()" in body and "synchronized" not in body and "Lock" not in body:
                            okio_unsync_close = True
                            evidence.append(_evidence(ojar, entry, idx + 1, ln))
                            break
            elif entry.endswith("SegmentPool.kt"):
                for idx, ln in enumerate(lines):
                    if "fun recycle(" in ln:
                        evidence.append(_evidence(ojar, entry, idx + 1, ln))
                        break
        if okio_unsync_close and vulnerable_versions:
            vulnerable_versions[ojar.artifact_key] = ojar.version

    is_active = bool(vulnerable_versions)
    return {
        "id": "ktor-okhttp-cancelled-response-body-race",
        "severity": "high",
        "status": "active" if is_active else "resolved",
        "detected_versions": vulnerable_versions if is_active else {},
        "resolved_in": {} if is_active else checked,
        "affected_symbols": [
            "OkHttpCallback",
            "RealBufferedSource",
            "SegmentPool",
            "BufferedSource",
        ],
        "tags": [
            "okhttpcallback",
            "realbufferedsource",
            "segmentpool",
            "bufferedsource",
            "responsebody-race",
        ],
        "title": "Ktor OkHttp callback cancellation window & non-thread-safe Okio RealBufferedSource.close() SegmentPool race",
        "summary": (
            "OkHttp asynchronous callbacks can deliver a Response concurrently with coroutine cancellation while "
            "Okio RealBufferedSource is not safe for concurrent read() + asynchronous close() across threads, "
            "risking leaked ResponseBody sockets or double-recycled Segment corruption in global SegmentPool."
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "Use a 3-state CAS handoff (IN_FLIGHT -> DELIVERED | CANCELLED) in Call.enqueue callbacks so late "
            "onResponse closes ResponseBody immediately when cancelled, and never call BufferedSource.close() "
            "asynchronously while another thread is reading—call Call.cancel() and let the reader thread close in finally."
        ),
    }


# ---------------------------------------------------------------------------
# Probe H: ktor-client-unscoped-statement-buffering
# ---------------------------------------------------------------------------


def _probe_ktor_client_unscoped_statement_buffering(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    core_jars = _select_jars(jars, "ktor-client-core")
    if not core_jars:
        return None

    checked: dict[str, str] = {}
    vulnerable_versions: dict[str, str] = {}
    evidence: list[dict[str, str]] = []

    unscoped_exec_re = re.compile(r"\bsuspend\s+fun\s+execute\s*\(\s*\)\s*:\s*HttpResponse\b")

    for jar in core_jars:
        found = _find_entry_lines(jar, "io/ktor/client/statement/HttpStatement.kt")
        if found is None:
            continue
        entry, lines = found
        checked[jar.artifact_key] = jar.version

        exec_line: int | None = None
        exec_deprecated = False
        save_line: int | None = None

        for idx, ln in enumerate(lines):
            if unscoped_exec_re.search(ln):
                exec_line = idx + 1
                header_ctx = "\n".join(lines[max(0, idx - 6) : idx + 1])
                if "@Deprecated" in header_ctx:
                    exec_deprecated = True
                if "fetchResponse" in ln or ".save(" in ln:
                    save_line = save_line or (idx + 1)
                else:
                    b_start, b_end = _extract_brace_block(lines, idx)
                    for j in range(b_start, b_end + 1):
                        if "fetchResponse" in lines[j] or ".save(" in lines[j]:
                            save_line = save_line or (j + 1)
                            break
            if ".save()" in ln and save_line is None:
                save_line = idx + 1

        if exec_line is not None and not exec_deprecated and save_line is not None:
            vulnerable_versions[jar.artifact_key] = jar.version
            evidence.append(_evidence(jar, entry, exec_line, lines[exec_line - 1]))
            if save_line != exec_line:
                evidence.append(_evidence(jar, entry, save_line, lines[save_line - 1]))

    if not checked:
        return None

    is_active = bool(vulnerable_versions)
    return {
        "id": "ktor-client-unscoped-statement-buffering",
        "severity": "high",
        "status": "active" if is_active else "resolved",
        "detected_versions": vulnerable_versions if is_active else {},
        "resolved_in": {} if is_active else checked,
        "affected_symbols": [
            "HttpStatement",
            "fetchResponse",
            "prepareGet",
            "preparePost",
            "prepareRequest",
            "bodyAsChannel",
        ],
        "tags": [
            "httpstatement",
            "prepareget",
            "bodyaschannel",
            "fetchresponse",
        ],
        "title": "Unscoped HttpStatement.execute() / client.get() buffers entire response payload in memory via save()",
        "summary": (
            "No-block `HttpStatement.execute(): HttpResponse` (and convenience `client.get(...)`) delegates to "
            "`fetchResponse()`, which calls `response.save()` to eagerly read the entire ByteReadChannel into RAM "
            "before returning, causing OutOfMemoryError on large media or file downloads."
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "Stream large responses exclusively via scoped `client.prepareGet(url).execute { response -> "
            "val channel = response.bodyAsChannel(); ... }` so bytes are consumed incrementally without heap buffering."
        ),
    }


# ---------------------------------------------------------------------------
# Probe I: kotlinx-io-readbytearray-short-eof
# ---------------------------------------------------------------------------


def _probe_kotlinx_io_readbytearray_short_eof(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    io_jars = _select_jars(jars, "kotlinx-io-core")
    if not io_jars:
        return None

    checked: dict[str, str] = {}
    vulnerable_versions: dict[str, str] = {}
    evidence: list[dict[str, str]] = []

    decl_re = re.compile(r"\bfun\s+(?:Source\.)?readByteArray\s*\(\s*byteCount\s*:\s*Int\s*\)")

    for jar in io_jars:
        entries = _find_entries_by_suffixes(
            jar,
            (
                "kotlinx/io/Sources.kt",
                "kotlinx/io/Source.kt",
                "kotlinx/io/RealSource.kt",
            ),
        )
        if not entries:
            continue
        checked[jar.artifact_key] = jar.version
        jar_vuln = False

        for entry, lines in entries:
            joined = "\n".join(lines)
            for idx, ln in enumerate(lines):
                if decl_re.search(ln):
                    header_ctx = "\n".join(lines[max(0, idx - 5) : idx + 1])
                    if "@Deprecated" in header_ctx:
                        continue
                    b_start, b_end = _extract_brace_block(lines, idx)
                    body = "\n".join(lines[b_start : min(len(lines), b_end + 15)])
                    throws_on_short = (
                        "require(" in body
                        or "EOFException" in body
                        or ("readByteArrayImpl" in body and ("require(" in joined or "EOFException" in joined))
                    )
                    if throws_on_short:
                        jar_vuln = True
                        evidence.append(_evidence(jar, entry, idx + 1, ln))
                        for j in range(b_start, min(len(lines), b_end + 12)):
                            if j != idx and ("require(" in lines[j] or "EOFException" in lines[j]):
                                evidence.append(_evidence(jar, entry, j + 1, lines[j]))
                                break
                        break
            if jar_vuln:
                break

        if jar_vuln:
            vulnerable_versions[jar.artifact_key] = jar.version

    if not checked:
        return None

    is_active = bool(vulnerable_versions)
    return {
        "id": "kotlinx-io-readbytearray-short-eof",
        "severity": "medium",
        "status": "active" if is_active else "resolved",
        "detected_versions": vulnerable_versions if is_active else {},
        "resolved_in": {} if is_active else checked,
        "affected_symbols": [
            "readByteArray",
            "RawSource",
            "RawSink",
        ],
        "tags": [
            "kotlinx-io",
            "readbytearray",
            "rawsource",
            "eofexception",
        ],
        "title": "kotlinx-io Source.readByteArray(byteCount) throws EOFException when fewer than byteCount bytes remain",
        "summary": (
            "Unlike InputStream.readNBytes(n), `Source.readByteArray(byteCount: Int)` requires exact `byteCount` bytes "
            "(via `require(byteCount.toLong())`) and throws `EOFException` at stream tail instead of returning a shorter array."
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "For chunked/tail reads where fewer than `byteCount` bytes may remain before EOF, use "
            "`source.readAtMostTo(buffer, byteCount)` in a loop until `-1` (or `source.request(byteCount)` before reading)."
        ),
    }


# ---------------------------------------------------------------------------
# Probe J: coroutines-timeout-cancellation-swallowing
# ---------------------------------------------------------------------------


def _probe_coroutines_timeout_cancellation_swallowing(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    coro_jars = _select_jars(jars, "kotlinx-coroutines-core", "coroutines-core")
    if not coro_jars:
        return None

    checked: dict[str, str] = {}
    vulnerable_versions: dict[str, str] = {}
    evidence: list[dict[str, str]] = []

    tce_re = re.compile(r"\bclass\s+TimeoutCancellationException\b")
    super_cancel_re = re.compile(r":\s*[^{]*\bCancellationException\b")

    for jar in coro_jars:
        found = _find_entry_lines(jar, "kotlinx/coroutines/Timeout.kt")
        if found is None:
            continue
        entry, lines = found
        checked[jar.artifact_key] = jar.version

        for idx, ln in enumerate(lines):
            if tce_re.search(ln):
                decl_window = " ".join(s.strip() for s in lines[idx : min(len(lines), idx + 8)])
                if super_cancel_re.search(decl_window):
                    vulnerable_versions[jar.artifact_key] = jar.version
                    evidence.append(_evidence(jar, entry, idx + 1, ln))
                    for j, wln in enumerate(lines):
                        if "fun <T> withTimeout(" in wln:
                            evidence.append(_evidence(jar, entry, j + 1, wln))
                            break
                break

    if not checked:
        return None

    is_active = bool(vulnerable_versions)
    return {
        "id": "coroutines-timeout-cancellation-swallowing",
        "severity": "high",
        "status": "active" if is_active else "resolved",
        "detected_versions": vulnerable_versions if is_active else {},
        "resolved_in": {} if is_active else checked,
        "affected_symbols": [
            "TimeoutCancellationException",
            "withTimeout",
            "withTimeoutOrNull",
        ],
        "tags": [
            "timeoutcancellationexception",
            "withtimeout",
            "withtimeoutornull",
            "runcatching-cancellation",
        ],
        "title": "TimeoutCancellationException subclasses CancellationException (swallowed by runCatching / conflated with parent cancel)",
        "summary": (
            "In kotlinx.coroutines `Timeout.kt`, `TimeoutCancellationException` extends `CancellationException`: "
            "wrapping `suspend` / `withTimeout` calls in `runCatching` silently swallows cancellation and breaks structured "
            "concurrency, while generic `catch (e: CancellationException)` handlers must distinguish local timeouts from parent job cancellation."
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "Use `withTimeoutOrNull(duration) { ... }` when timeout is a normal control-flow result; never wrap `suspend` calls "
            "in bare `runCatching` without rethrowing cancellation (`currentCoroutineContext().ensureActive()` or `if (e is CancellationException) throw e`), "
            "and catch `TimeoutCancellationException` before `CancellationException` when handling local timeouts."
        ),
    }


# ---------------------------------------------------------------------------
# Probe K: kotlinx-datetime-stdlib-instant-split
# ---------------------------------------------------------------------------


def _probe_kotlinx_datetime_stdlib_instant_split(jars: dict[str, JarSource]) -> dict[str, Any] | None:
    stdlib_jars = _select_jars(jars, "kotlin-stdlib", "kotlin-stdlib-common")
    datetime_jars = _select_jars(jars, "kotlinx-datetime")
    if not stdlib_jars and not datetime_jars:
        return None

    checked: dict[str, str] = {}
    vulnerable_versions: dict[str, str] = {}
    evidence: list[dict[str, str]] = []

    stdlib_has_instant = False
    for sjar in stdlib_jars:
        found = _find_entry_lines(sjar, "kotlin/time/Instant.kt")
        if found is None:
            continue
        entry, lines = found
        checked[sjar.artifact_key] = sjar.version
        for idx, ln in enumerate(lines):
            if re.search(r"\bclass\s+Instant\b", ln):
                stdlib_has_instant = True
                ann_window = "\n".join(lines[max(0, idx - 8) : idx + 1])
                # Direct @ExperimentalTime (not graduated @WasExperimental(ExperimentalTime::class))
                has_direct_exp = bool(
                    re.search(r"@ExperimentalTime\b", ann_window)
                )
                if has_direct_exp:
                    vulnerable_versions[sjar.artifact_key] = sjar.version
                    evidence.append(_evidence(sjar, entry, idx + 1, ln))
                break

    for djar in datetime_jars:
        dt_entries = _find_entries_by_suffixes(
            djar,
            (
                "kotlinx/datetime/Instant.kt",
                "kotlinx/datetime/DeprecatedInstant.kt",
                "kotlinx/datetime/InstantJvm.kt",
            ),
        )
        if not dt_entries:
            continue
        checked[djar.artifact_key] = djar.version
        djar_vuln = False
        for entry, lines in dt_entries:
            for idx, ln in enumerate(lines):
                if re.search(r"\bclass\s+Instant\b", ln):
                    # Separate `kotlinx.datetime.Instant` class incompatible with `kotlin.time.Instant`
                    djar_vuln = True
                    evidence.append(_evidence(djar, entry, idx + 1, ln))
                    break
                if re.search(r"\btypealias\s+Instant\s*=\s*kotlin\.time\.Instant\b", ln):
                    ann_window = "\n".join(lines[max(0, idx - 10) : idx + 1])
                    if "@Deprecated" in ann_window or "DeprecatedInstant" in entry:
                        djar_vuln = True
                        evidence.append(_evidence(djar, entry, idx + 1, ln))
                        break
            if djar_vuln:
                break
        if djar_vuln:
            vulnerable_versions[djar.artifact_key] = djar.version
            if stdlib_has_instant:
                for sjar in stdlib_jars:
                    if sjar.artifact_key in checked:
                        vulnerable_versions.setdefault(sjar.artifact_key, sjar.version)

    if not checked:
        return None

    is_active = bool(vulnerable_versions)
    return {
        "id": "kotlinx-datetime-stdlib-instant-split",
        "severity": "medium",
        "status": "active" if is_active else "resolved",
        "detected_versions": vulnerable_versions if is_active else {},
        "resolved_in": {} if is_active else checked,
        "affected_symbols": [
            "Instant",
            "kotlinx.datetime.Instant",
            "kotlin.time.Instant",
            "InstantIso8601Serializer",
        ],
        "tags": [
            "kotlinx-datetime",
            "instantiso8601serializer",
            "kotlin-time-instant",
        ],
        "title": "kotlin.time.Instant vs kotlinx.datetime.Instant type/ABI split & serializer mismatch",
        "summary": (
            "`kotlin.time.Instant` (Kotlin stdlib) and `kotlinx.datetime.Instant` undergo a cross-version migration "
            "(separate class in kotlinx-datetime 0.6.x vs deprecated typealias/bridge in 0.7.x and experimental opt-in "
            "before graduation), causing ABI incompatibilities across transitive dependencies and serializer format drift."
        ),
        "source_evidence": evidence[:6],
        "safe_workaround": (
            "Standardize on `kotlin.time.Instant` across modules, align `kotlinx-datetime` >= 0.7.x with Kotlin >= 2.1.20+, "
            "and specify explicit serializers (e.g. ISO-8601 `InstantSerializer` vs `InstantComponentSerializer`) on `@Serializable` fields."
        ),
    }


# ---------------------------------------------------------------------------
# Optional Declarative Rules Support (`manifests/hazards.json`)
# ---------------------------------------------------------------------------


def _evaluate_declarative_rules(paths: RepoPaths, jars: dict[str, JarSource]) -> list[dict[str, Any]]:
    """Evaluate optional custom rules from `manifests/hazards.json` (if present)."""
    rules_path = paths.hazard_rules_file
    if not rules_path.is_file():
        return []
    try:
        raw = json.loads(rules_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    raw_rules = raw.get("hazards") if isinstance(raw, dict) else raw
    if not isinstance(raw_rules, list):
        return []

    out: list[dict[str, Any]] = []
    for item in raw_rules:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        probe_cfg = item.get("source_probe")
        if isinstance(probe_cfg, dict):
            art_keys = probe_cfg.get("artifacts") or []
            entry_suffix = str(probe_cfg.get("entry") or "")
            pattern = str(probe_cfg.get("pattern") or "")
            absent_pattern = str(probe_cfg.get("absent_pattern") or "")
            target_jars = [jars[k] for k in art_keys if k in jars]
            if not target_jars or not entry_suffix or not pattern:
                continue
            checked: dict[str, str] = {}
            matched_versions: dict[str, str] = {}
            ev: list[dict[str, str]] = []
            rx = re.compile(pattern)
            abs_rx = re.compile(absent_pattern) if absent_pattern else None
            for jar in target_jars:
                res = _find_entry_lines(jar, entry_suffix)
                if res is None:
                    continue
                entry, lines = res
                checked[jar.artifact_key] = jar.version
                if abs_rx is not None and abs_rx.search("\n".join(lines)):
                    continue
                for idx, ln in enumerate(lines):
                    if rx.search(ln):
                        matched_versions[jar.artifact_key] = jar.version
                        ev.append(_evidence(jar, entry, idx + 1, ln))
                        break
            if not checked:
                continue
            is_active = bool(matched_versions)
            out.append(
                {
                    "id": str(item["id"]),
                    "severity": str(item.get("severity") or "medium").lower(),
                    "status": "active" if is_active else "resolved",
                    "detected_versions": matched_versions if is_active else {},
                    "resolved_in": {} if is_active else checked,
                    "affected_symbols": [str(s) for s in (item.get("affected_symbols") or [])],
                    "tags": [str(t).lower() for t in (item.get("tags") or [])],
                    "title": str(item.get("title") or item["id"]),
                    "summary": str(item.get("summary") or ""),
                    "source_evidence": ev[:6],
                    "safe_workaround": str(item.get("safe_workaround") or ""),
                }
            )
        else:
            out.append(
                {
                    "id": str(item["id"]),
                    "severity": str(item.get("severity") or "medium").lower(),
                    "status": str(item.get("status") or "active").lower(),
                    "detected_versions": dict(item.get("detected_versions") or {}),
                    "resolved_in": dict(item.get("resolved_in") or {}),
                    "affected_symbols": [str(s) for s in (item.get("affected_symbols") or [])],
                    "tags": [str(t).lower() for t in (item.get("tags") or [])],
                    "title": str(item.get("title") or item["id"]),
                    "summary": str(item.get("summary") or ""),
                    "source_evidence": list(item.get("source_evidence") or []),
                    "safe_workaround": str(item.get("safe_workaround") or ""),
                }
            )
    return out


# ---------------------------------------------------------------------------
# Scanner, Persistence, and Lifecycle Merging
# ---------------------------------------------------------------------------


def _load_raw_hazards_file(paths: RepoPaths) -> dict[str, Any] | None:
    if not paths.hazards_file.is_file():
        return None
    try:
        data = json.loads(paths.hazards_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def scan_hazards(paths: RepoPaths, *, previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Run all deterministic upstream source probes and return the structured hazards payload."""
    now = utc_now_iso()
    jars = _discover_source_jars(paths)
    prev_map: dict[str, dict[str, Any]] = {}
    if isinstance(previous, dict):
        for h in previous.get("hazards") or []:
            if isinstance(h, dict) and h.get("id"):
                prev_map[str(h["id"])] = h

    core_probes = (
        _probe_listitem_lookahead_baseline_npe,
        _probe_tab_text_icon_baseline,
        _probe_desktop_subcompose_popup_disposal,
        _probe_skiko_desktop_interop_abi,
        _probe_loading_indicator_reduced_motion,
        _probe_ktor_okhttp_timeout_pool_split,
        _probe_ktor_okhttp_cancelled_response_body_race,
        _probe_ktor_client_unscoped_statement_buffering,
        _probe_kotlinx_io_readbytearray_short_eof,
        _probe_coroutines_timeout_cancellation_swallowing,
        _probe_kotlinx_datetime_stdlib_instant_split,
    )

    by_id: dict[str, dict[str, Any]] = {}
    for probe_fn in core_probes:
        res = probe_fn(jars)
        if res is not None:
            by_id[res["id"]] = res

    # Merge optional declarative rules (live core probes take precedence on colliding IDs)
    for custom in _evaluate_declarative_rules(paths, jars):
        cid = custom["id"]
        if cid not in by_id:
            by_id[cid] = custom
        else:
            # Allow optional additive tags/affected_symbols without overriding probe status/evidence
            existing = by_id[cid]
            for sym in custom.get("affected_symbols") or []:
                if sym not in existing["affected_symbols"]:
                    existing["affected_symbols"].append(sym)
            for tag in custom.get("tags") or []:
                if tag not in existing["tags"]:
                    existing["tags"].append(tag)

    hazards: list[dict[str, Any]] = []
    for hid, item in by_id.items():
        prev = prev_map.get(hid)
        first_seen = str(prev.get("first_seen_at") or now) if prev else now
        detected_versions = dict(item.get("detected_versions") or {})
        resolved_in = dict(item.get("resolved_in") or {})

        # Preserve previously detected versions when transitioning active -> resolved
        if item["status"] == "resolved" and prev and not detected_versions:
            detected_versions = dict(prev.get("detected_versions") or {})

        hazards.append(
            {
                "id": hid,
                "severity": str(item.get("severity") or "medium").lower(),
                "status": str(item.get("status") or "active").lower(),
                "detected_versions": detected_versions,
                "resolved_in": resolved_in,
                "affected_symbols": list(item.get("affected_symbols") or []),
                "tags": list(item.get("tags") or []),
                "title": str(item.get("title") or hid),
                "summary": str(item.get("summary") or ""),
                "source_evidence": list(item.get("source_evidence") or []),
                "safe_workaround": str(item.get("safe_workaround") or ""),
                "first_seen_at": first_seen,
                "last_verified_at": now,
            }
        )

    hazards.sort(
        key=lambda h: (
            0 if h["status"] == "active" else 1,
            _SEVERITY_ORDER.get(h["severity"], 99),
            h["id"],
        )
    )

    active = [h for h in hazards if h["status"] == "active"]
    resolved = [h for h in hazards if h["status"] == "resolved"]
    by_sev: dict[str, int] = {}
    for h in active:
        sev = h["severity"]
        by_sev[sev] = by_sev.get(sev, 0) + 1

    return {
        "schema_version": 1,
        "generated_at": now,
        "scanned_sources": {k: v.version for k, v in sorted(jars.items())},
        "summary": {
            "total": len(hazards),
            "active": len(active),
            "resolved": len(resolved),
            "by_severity": by_sev,
        },
        "hazards": hazards,
    }


def scan_and_save_hazards(paths: RepoPaths) -> dict[str, Any]:
    """Run all probes, persist `.corpus/hazards.json` atomically, and return the payload."""
    previous = _load_raw_hazards_file(paths)
    payload = scan_hazards(paths, previous=previous)
    paths.corpus_dir.mkdir(parents=True, exist_ok=True)
    out = paths.hazards_file
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(out)
    return payload


def load_hazards(paths: RepoPaths, *, auto_scan: bool = True) -> dict[str, Any]:
    """Load `.corpus/hazards.json`, optionally running a one-time scan if source jars exist."""
    existing = _load_raw_hazards_file(paths)
    if existing is not None:
        return existing
    if auto_scan:
        has_jars = paths.corpus_dir.is_dir() and any(
            sdir.is_dir()
            and not sdir.name.startswith((".", "_"))
            and (sdir / "sources").is_dir()
            and any((sdir / "sources").glob("*-sources.jar"))
            for sdir in paths.corpus_dir.iterdir()
        )
        if has_jars or paths.hazard_rules_file.is_file():
            return scan_and_save_hazards(paths)
    return {
        "schema_version": 1,
        "generated_at": "",
        "scanned_sources": {},
        "summary": {"total": 0, "active": 0, "resolved": 0, "by_severity": {}},
        "hazards": [],
    }


def get_hazard_summary(paths: RepoPaths) -> dict[str, Any]:
    """Compact hazard count summary for `rtx status` and `rtx doctor`."""
    data = load_hazards(paths, auto_scan=False)
    summary = data.get("summary") or {}
    by_sev = summary.get("by_severity") or {}
    return {
        "exists": paths.hazards_file.is_file(),
        "total": int(summary.get("total", 0)),
        "active": int(summary.get("active", 0)),
        "resolved": int(summary.get("resolved", 0)),
        "high": int(by_sev.get("high", 0)) + int(by_sev.get("critical", 0)),
        "medium": int(by_sev.get("medium", 0)),
        "info": int(by_sev.get("info", 0)) + int(by_sev.get("low", 0)),
        "by_severity": dict(by_sev),
        "generated_at": str(data.get("generated_at") or ""),
    }


def list_hazards(
    paths: RepoPaths,
    *,
    include_resolved: bool = False,
    severity: str | None = None,
) -> dict[str, Any]:
    """Return active (or all) hazards filtered by optional severity, scanning on demand if missing."""
    data = load_hazards(paths, auto_scan=True)
    hazards = list(data.get("hazards") or [])
    if not include_resolved:
        hazards = [h for h in hazards if h.get("status") == "active"]
    if severity:
        sev_low = severity.strip().lower()
        hazards = [h for h in hazards if str(h.get("severity") or "").lower() == sev_low]
    return {
        "generated_at": data.get("generated_at", ""),
        "scanned_sources": data.get("scanned_sources", {}),
        "summary": data.get("summary", {"total": 0, "active": 0, "resolved": 0, "by_severity": {}}),
        "include_resolved": include_resolved,
        "severity_filter": severity,
        "count": len(hazards),
        "hazards": hazards,
    }


# ---------------------------------------------------------------------------
# High-Signal Query-Time Advisory Matching & Formatting
# ---------------------------------------------------------------------------


def _compact_advisory(h: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": h["id"],
        "severity": h["severity"],
        "status": h["status"],
        "title": h["title"],
        "summary": h["summary"],
        "affected_symbols": h.get("affected_symbols", []),
        "detected_versions": h.get("detected_versions", {}),
        "source_evidence": h.get("source_evidence", [])[:3],
        "safe_workaround": h.get("safe_workaround", ""),
    }


def _symbol_parts(sym: str) -> set[str]:
    """Normalize a symbol or dotted expression like `TabRowDefaults.PrimaryIndicator` into matchable tokens."""
    out: set[str] = set()
    clean = sym.strip()
    if not clean:
        return out
    low = clean.lower()
    out.add(low)
    if "." in low:
        parts = [p for p in low.split(".") if p]
        out.update(parts)
    # Handle JVM inline-mangled names like `sendPointerEvent-UGFwazM`
    if "-" in low:
        out.add(low.split("-", 1)[0])
    return out


def match_hazards(
    paths: RepoPaths,
    *,
    query: str = "",
    symbols: Sequence[str] = (),
    slugs: Sequence[str] = (),
    section_paths: Sequence[str] = (),
    mode: str = "symbol",
) -> list[dict[str, Any]]:
    """Match active hazards against queried symbols, component slugs, or spec/search topics with zero false positives."""
    data = load_hazards(paths, auto_scan=True)
    active_hazards = [h for h in (data.get("hazards") or []) if h.get("status") == "active"]
    if not active_hazards:
        return []

    q_stripped = query.strip()
    q_low = q_stripped.lower()
    q_tokens = {t.lower() for t in _TOKEN_RE.findall(q_stripped)}
    q_symbol_parts = _symbol_parts(q_stripped)
    for tok in q_tokens:
        q_symbol_parts.add(tok)

    result_symbol_parts: set[str] = set()
    for sym in symbols:
        result_symbol_parts.update(_symbol_parts(sym))

    slug_set = {s.strip().lower() for s in slugs if s and s.strip()}
    norm_paths = [p.replace("\\", "/").lower() for p in section_paths if p]

    # For broad `rtx api material3` style queries, don't fire on arbitrary symbols returned in a 30-item dump
    is_broad_api = mode == "api" and q_low in _BROAD_API_QUERIES

    _non_ui_hazard_ids = frozenset(
        {
            "ktor-okhttp-timeout-pool-split",
            "ktor-okhttp-cancelled-response-body-race",
            "ktor-client-unscoped-statement-buffering",
            "kotlinx-io-readbytearray-short-eof",
            "coroutines-timeout-cancellation-swallowing",
            "kotlinx-datetime-stdlib-instant-split",
        }
    )

    matched: list[dict[str, Any]] = []
    for h in active_hazards:
        hid = str(h.get("id") or "")
        if mode in ("spec", "component") and hid in _non_ui_hazard_ids:
            continue
        h_syms = {str(s).lower() for s in (h.get("affected_symbols") or [])}
        h_tags = {str(t).lower() for t in (h.get("tags") or [])}

        hit = False

        # 1. Direct query match against affected_symbols
        if q_symbol_parts & h_syms:
            hit = True

        # 2. Mode-specific high-precision matching
        if not hit and mode == "component":
            # Match resolved M3 component slug or component query tag (e.g. `Lists` -> `lists`, `Tabs` -> `tabs`)
            if slug_set & h_tags:
                hit = True
            elif q_low in h_tags:
                hit = True
            elif result_symbol_parts & h_syms:
                # Only match from returned compose_apis when the component isn't a generic unrelated word;
                # e.g. `rtx component Tab` matches Tab hazard via slug/query, not ScrollableTabRow popup hazard
                if hid != "cmp-desktop-subcompose-popup-disposal":
                    hit = True

        elif not hit and mode == "api":
            if not is_broad_api and (result_symbol_parts & h_syms):
                hit = True
            elif q_low in h_tags and len(q_low) >= 4:
                hit = True

        elif not hit and mode == "source":
            if result_symbol_parts & h_syms:
                hit = True
            elif q_low in h_tags and len(q_low) >= 4:
                hit = True

        elif not hit and mode in ("spec", "kt", "search"):
            # Exact high-precision tag match (e.g. `skiko`, `listitem`, `kotlinx-io`, `ktor-okhttp`)
            if q_tokens & h_tags or q_low in h_tags:
                hit = True
            # Multi-word phrase match (e.g. `loading` + `indicator`, `okhttp` + `timeout`, `runcatching` + `cancellation`)
            if not hit:
                for phrase_words in _HAZARD_PHRASE_TRIGGERS.get(hid, ()):
                    if all(w in q_tokens for w in phrase_words):
                        hit = True
                        break
            # Exact canonical M3 component page hit in `rtx spec`
            if not hit and mode == "spec" and norm_paths:
                page_frags = _HAZARD_SPEC_PAGE_MAP.get(hid, ())
                if page_frags and any(frag in p for p in norm_paths for frag in page_frags):
                    hit = True

        if hit:
            matched.append(_compact_advisory(h))

    matched.sort(key=lambda h: (_SEVERITY_ORDER.get(h["severity"], 99), h["id"]))
    return matched


def format_hazard_advisories_text(hazards: Sequence[dict[str, Any]]) -> str:
    """Format matched query-time hazards into concise `[!UPSTREAM HAZARD]` blocks."""
    if not hazards:
        return ""
    blocks: list[str] = []
    for h in hazards:
        sev = str(h.get("severity") or "info").upper()
        hid = str(h.get("id") or "")
        title = str(h.get("title") or "")
        syms = ", ".join(h.get("affected_symbols") or [])
        vers_dict = h.get("detected_versions") or {}
        vers = ", ".join(f"{k} {v}" for k, v in vers_dict.items())
        ev_list = h.get("source_evidence") or []
        ev_str = ev_list[0]["location"] if ev_list else ""
        workaround = str(h.get("safe_workaround") or "")

        lines = [f"[!UPSTREAM HAZARD] [{sev}] {hid} — {title}"]
        if syms or vers:
            ver_part = f" ({vers})" if vers else ""
            lines.append(f"  Affected:   {syms}{ver_part}")
        if ev_str:
            lines.append(f"  Evidence:   {ev_str}")
        if workaround:
            lines.append(f"  Workaround: {workaround}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
