"""Tests for deterministic upstream hazard probes, auto-expiration, CLI, and query-time advisories."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from rtx.cli import main
from rtx.config import RepoPaths
from rtx.diff import capture_snapshot, diff_snapshots, format_changelog_markdown, save_snapshot
from rtx.hazards import list_hazards, match_hazards, scan_and_save_hazards
from rtx.index import build_index
from rtx.models import PageMetadata, format_page_frontmatter
from rtx.query import get_status, query_api, query_component, query_source, query_spec, run_doctor


def _write_jar(path: Path, files: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for entry, content in files.items():
            zf.writestr(entry, content)


def _seed_hazard_workspace(root: Path) -> RepoPaths:
    """Create a minimal workspace with synthetic M3, UI, Foundation, and Skiko source jars."""
    (root / ".gitignore").write_text(".corpus/\n.venv/\n", encoding="utf-8")
    skill = root / "skills" / "expressive-ui" / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text("---\nname: expressive-ui\ndescription: Test skill\n---\n\n# Expressive UI\n", encoding="utf-8")

    # Minimal M3 mirror pages for component & spec queries
    comp_dir = root / ".corpus" / "m3-expressive" / "pages" / "components"
    comp_dir.mkdir(parents=True, exist_ok=True)
    for slug, title, body in (
        ("lists", "Lists", "## Overview\n\nLists are continuous vertical indexes of text and images.\n"),
        ("buttons", "Buttons", "## Overview\n\nButtons prompt most actions in a UI.\n## Usage\n\nUse emphasis hierarchy.\n"),
        ("tabs", "Tabs", "## Overview\n\nTabs organize content across views.\n"),
        ("loading-indicator", "Loading indicator", "## Overview\n\nLoading indicators show indeterminate progress.\n"),
    ):
        meta = PageMetadata(
            source_id="m3-expressive",
            url=f"https://m3.material.io/components/{slug}",
            title=title,
            section="components",
            fetched_at="2026-11-20T00:00:00Z",
            last_modified="2026-11-20",
            sha256=f"sha-{slug}",
        )
        (comp_dir / f"{slug}.md").write_text(format_page_frontmatter(meta) + f"# {title}\n\n{body}", encoding="utf-8")
    (root / ".corpus" / "m3-expressive" / "pages" / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    maven_pages = root / ".corpus" / "compose-maven-api" / "pages"
    maven_pages.mkdir(parents=True, exist_ok=True)
    (maven_pages / "INDEX.md").write_text("# Maven API Index\n", encoding="utf-8")
    (maven_pages / "versions.md").write_text(
        format_page_frontmatter(
            PageMetadata(
                source_id="compose-maven-api",
                url="https://dl.google.com/dl/android/maven2",
                title="Versions",
                section="api",
                fetched_at="2026-11-20T00:00:00Z",
                last_modified="2026-11-20",
                sha256="sha-versions",
            )
        )
        + "# Versions\n\nPinned test versions.\n",
        encoding="utf-8",
    )

    # API manifest with ListItem, SegmentedListItem, Button
    api_dir = root / "manifests" / "api"
    api_dir.mkdir(parents=True, exist_ok=True)
    (api_dir / "material3-expressive-surface.json").write_text(
        json.dumps(
            {
                "symbols": [
                    {
                        "name": "SegmentedListItem",
                        "package": "androidx.compose.material3",
                        "kind": "composable",
                        "signature": "fun SegmentedListItem(onClick: () -> Unit, shapes: ListItemShapes)",
                        "annotations": [],
                        "artifact": "org.jetbrains.compose.material3:material3",
                        "version": "1.13.0-rc01",
                        "targets": ["common", "android", "desktop"],
                        "parity_status": "identical",
                    },
                    {
                        "name": "Button",
                        "package": "androidx.compose.material3",
                        "kind": "composable",
                        "signature": "fun Button(onClick: () -> Unit)",
                        "annotations": [],
                        "artifact": "org.jetbrains.compose.material3:material3",
                        "version": "1.13.0-rc01",
                        "targets": ["common", "android", "desktop"],
                        "parity_status": "identical",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    sources_dir = root / ".corpus" / "compose-maven-api" / "sources"
    _write_jar(
        sources_dir / "cmp-material3-1.13.0-rc01-sources.jar",
        {
            "commonMain/androidx/compose/material3/ListItem.kt": "\n".join(
                [
                    "package androidx.compose.material3",
                    "private class ListItemMeasurePolicy : MultiContentMeasurePolicy {",
                    "    override fun MeasureScope.measure(measurables: List<List<Measurable>>, constraints: Constraints): MeasureResult {",
                    "        val isSupportingMultiline = supportingPlaceable != null && (supportingPlaceable[FirstBaseline] != supportingPlaceable[LastBaseline])",
                    "        return layout(0, 0) {}",
                    "    }",
                    "}",
                    "private class InteractiveListItemMeasurePolicy : MultiContentMeasurePolicy {",
                    "    override fun MeasureScope.measure(measurables: List<List<Measurable>>, constraints: Constraints): MeasureResult {",
                    "        val isSupportingMultiline = supportingPlaceable != null && (supportingPlaceable[FirstBaseline] != supportingPlaceable[LastBaseline])",
                    "        return layout(0, 0) {}",
                    "    }",
                    "}",
                ]
            ),
            "commonMain/androidx/compose/material3/Tab.kt": "\n".join(
                [
                    "package androidx.compose.material3",
                    "private fun TabBaselineLayout() {",
                    "    val firstBaseline = textPlaceable?.get(FirstBaseline)",
                    "    val lastBaseline = textPlaceable?.get(LastBaseline)",
                    "    placeTextAndIcon(firstBaseline = firstBaseline!!, lastBaseline = lastBaseline!!)",
                    "}",
                ]
            ),
            "commonMain/androidx/compose/material3/LoadingIndicator.kt": "\n".join(
                [
                    "package androidx.compose.material3",
                    "@Composable fun LoadingIndicator() {",
                    "    LaunchedEffect(Unit) {",
                    "        while (true) {",
                    "            morphProgress.animateTo(targetValue = 1f)",
                    "            delay(MorphIntervalMillis)",
                    "        }",
                    "    }",
                    "}",
                ]
            ),
            "commonMain/androidx/compose/material3/Scaffold.kt": (
                "package androidx.compose.material3\n@Composable fun Scaffold() { SubcomposeLayout {} }\n"
            ),
            "commonMain/androidx/compose/material3/TabRow.kt": (
                "package androidx.compose.material3\n@Composable fun PrimaryScrollableTabRow() { SubcomposeLayout {} }\n"
            ),
        },
    )

    _write_jar(
        sources_dir / "cmp-ui-1.13.0-rc01-sources.jar",
        {
            "commonMain/androidx/compose/ui/node/LayoutNodeAlignmentLines.kt": "\n".join(
                [
                    "package androidx.compose.ui.node",
                    "internal class LookaheadAlignmentLines(owner: AlignmentLinesOwner) : AlignmentLines(owner) {",
                    "    override val NodeCoordinator.alignmentLinesMap get() = lookaheadDelegate!!.measureResult.alignmentLines",
                    "}",
                ]
            ),
            "commonMain/androidx/compose/ui/node/InnerNodeCoordinator.kt": "\n".join(
                [
                    "package androidx.compose.ui.node",
                    "class InnerNodeCoordinator {",
                    "    override fun calculateAlignmentLine(alignmentLine: AlignmentLine): Int {",
                    "        return lookaheadDelegate?.calculateAlignmentLine(alignmentLine) ?: AlignmentLine.Unspecified",
                    "    }",
                    "}",
                ]
            ),
            "skikoMain/androidx/compose/ui/scene/CanvasLayersComposeScene.skiko.kt": "\n".join(
                [
                    "package androidx.compose.ui.scene",
                    "internal class CanvasLayersComposeSceneImpl {",
                    "    private inline fun forEachOwner(action: (RootNodeOwner) -> Unit) = _ownersCopyCache.withCopy { it.fastForEach(action) }",
                    "    override fun doMeasureAndLayout() {",
                    "        forEachOwner { if (!it.isDisposed) { it.measureAndLayout() } }",
                    "    }",
                    "    override fun doDraw(canvas: Canvas) {",
                    "        forEachOwner { it.draw(canvas) }",
                    "    }",
                    "    override fun processCancelPointerInput() {",
                    "        forEachOwner { it.onCancelPointerInput() }",
                    "    }",
                    "}",
                ]
            ),
            "skikoMain/androidx/compose/ui/node/RootNodeOwner.skiko.kt": "\n".join(
                [
                    "package androidx.compose.ui.node",
                    "internal class RootNodeOwner {",
                    "    fun draw(canvas: Canvas) {",
                    '        require(!isDisposed) { "RootNodeOwner is already disposed" }',
                    "    }",
                    "}",
                ]
            ),
            "skikoMain/androidx/compose/ui/scene/ComposeScene.skiko.kt": "\n".join(
                [
                    "package androidx.compose.ui.scene",
                    "sealed interface ComposeScene : AutoCloseable {",
                    "    fun sendPointerEvent(eventType: PointerEventType, pointers: List<ComposeScenePointer>): PointerEventResult",
                    "}",
                ]
            ),
        },
    )

    _write_jar(
        sources_dir / "cmp-skiko-awt-0.156.1-sources.jar",
        {
            "awtMain/org/jetbrains/skiko/SkiaLayer.awt.kt": (
                "package org.jetbrains.skiko\nopen class SkiaLayer {\n"
                "    internal val frameDriver: FrameDriver? by frameDriverManager::current\n}\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/FrameDriver.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class FrameDriver(private val producer: FrameProducer) {\n"
                "    private val renderer: AwtRenderer get() = producer.renderer\n}\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/FrameProducer.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class FrameProducer(internal val renderer: AwtRenderer)\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/Direct3DRenderer.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class Direct3DRenderer {\n"
                "    private var device: Long = 0L\n    private var context: DirectContext? = null\n}\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/MetalRenderer.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class MetalRenderer { private var _device: MetalDevice? = null }\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/LinuxOpenGLRenderer.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class LinuxOpenGLRenderer { private var context = 0L }\n"
            ),
        },
    )

    # Minimal source-index.json so `rtx source SkiaLayer` and `rtx source ListItem` return matches
    (root / ".corpus" / "compose-maven-api" / "source-index.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "symbols": [
                    {
                        "name": "SkiaLayer",
                        "owner": "",
                        "qualified_name": "SkiaLayer",
                        "fq_package": "org.jetbrains.skiko",
                        "kind": "class",
                        "visibility": "public",
                        "is_composable": False,
                        "annotations": [],
                        "jar_name": "cmp-skiko-awt-0.156.1-sources.jar",
                        "artifact_key": "cmp-skiko-awt",
                        "coordinate": "org.jetbrains.skiko:skiko-awt",
                        "version": "0.156.1",
                        "platform": "desktop",
                        "entry_path": "awtMain/org/jetbrains/skiko/SkiaLayer.awt.kt",
                        "kdoc_start_line": 0,
                        "start_line": 2,
                        "end_line": 4,
                        "has_defaults": False,
                        "kotlin_signature": "open class SkiaLayer",
                        "kdoc": "",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    return RepoPaths(root=root)


def test_all_five_probes_and_auto_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _seed_hazard_workspace(tmp_path)
    monkeypatch.setenv("RTX_ROOT", str(tmp_path))

    stats = build_index(paths)
    assert paths.hazards_file.is_file()
    assert stats.active_hazards == 5
    assert stats.resolved_hazards == 0

    data = list_hazards(paths, include_resolved=True)
    by_id = {h["id"]: h for h in data["hazards"]}
    assert set(by_id.keys()) == {
        "m3-listitem-lookahead-baseline-npe",
        "m3-tab-text-icon-baseline",
        "cmp-desktop-subcompose-popup-disposal",
        "skiko-desktop-interop-abi",
        "m3-loading-indicator-reduced-motion",
    }
    assert all(h["status"] == "active" for h in by_id.values())
    assert by_id["m3-listitem-lookahead-baseline-npe"]["severity"] == "high"
    assert by_id["cmp-desktop-subcompose-popup-disposal"]["severity"] == "high"
    assert by_id["m3-tab-text-icon-baseline"]["severity"] == "medium"
    assert by_id["m3-loading-indicator-reduced-motion"]["severity"] == "medium"
    assert by_id["skiko-desktop-interop-abi"]["severity"] == "info"
    first_seen_listitem = by_id["m3-listitem-lookahead-baseline-npe"]["first_seen_at"]

    # Capture baseline snapshot before upstream fixes
    before_snap = capture_snapshot(paths)
    save_snapshot(paths, before_snap)

    # Simulate upstream upgrade:
    # - Material3 1.14.0 fixes ListItem (isLookingAhead guard), Tab (AlignmentLine.Unspecified guard), and LoadingIndicator (MotionDurationScale check)
    # - CMP UI 1.14.0 fixes forEachOwner to check `!it.isDisposed`
    # - Skiko 0.160.0 BREAKS Direct3DRenderer.context (renamed/removed)!
    sources_dir = tmp_path / ".corpus" / "compose-maven-api" / "sources"
    for old_jar in sources_dir.glob("*.jar"):
        old_jar.unlink()

    _write_jar(
        sources_dir / "cmp-material3-1.14.0-sources.jar",
        {
            "commonMain/androidx/compose/material3/ListItem.kt": "\n".join(
                [
                    "package androidx.compose.material3",
                    "private class ListItemMeasurePolicy : MultiContentMeasurePolicy {",
                    "    override fun MeasureScope.measure(measurables: List<List<Measurable>>, constraints: Constraints): MeasureResult {",
                    "        val isSupportingMultiline = if (!isLookingAhead) supportingPlaceable != null && (supportingPlaceable[FirstBaseline] != supportingPlaceable[LastBaseline]) else false",
                    "        return layout(0, 0) {}",
                    "    }",
                    "}",
                ]
            ),
            "commonMain/androidx/compose/material3/Tab.kt": "\n".join(
                [
                    "package androidx.compose.material3",
                    "private fun TabBaselineLayout() {",
                    "    val firstBaseline = textPlaceable?.get(FirstBaseline) ?: AlignmentLine.Unspecified",
                    "    if (firstBaseline != AlignmentLine.Unspecified) placeTextAndIcon(firstBaseline)",
                    "}",
                ]
            ),
            "commonMain/androidx/compose/material3/LoadingIndicator.kt": "\n".join(
                [
                    "package androidx.compose.material3",
                    "@Composable fun LoadingIndicator() {",
                    "    LaunchedEffect(Unit) {",
                    "        val scale = coroutineContext[MotionDurationScale]?.scaleFactor ?: 1f",
                    "        if (scale == 0f) return@LaunchedEffect",
                    "        while (true) { morphProgress.animateTo(1f); delay(MorphIntervalMillis) }",
                    "    }",
                    "}",
                ]
            ),
        },
    )
    _write_jar(
        sources_dir / "cmp-ui-1.14.0-sources.jar",
        {
            "commonMain/androidx/compose/ui/node/LayoutNodeAlignmentLines.kt": (
                "package androidx.compose.ui.node\n"
                "internal class LookaheadAlignmentLines(owner: AlignmentLinesOwner) : AlignmentLines(owner) {\n"
                "    override val NodeCoordinator.alignmentLinesMap get() = lookaheadDelegate?.measureResult?.alignmentLines ?: emptyMap()\n}\n"
            ),
            "skikoMain/androidx/compose/ui/scene/CanvasLayersComposeScene.skiko.kt": (
                "package androidx.compose.ui.scene\n"
                "internal class CanvasLayersComposeSceneImpl {\n"
                "    private inline fun forEachOwner(action: (RootNodeOwner) -> Unit) = _ownersCopyCache.withCopy { it.fastForEach { o -> if (!o.isDisposed) action(o) } }\n"
                "    override fun doDraw(canvas: Canvas) { forEachOwner { it.draw(canvas) } }\n}\n"
            ),
            "skikoMain/androidx/compose/ui/node/RootNodeOwner.skiko.kt": (
                'package androidx.compose.ui.node\ninternal class RootNodeOwner { fun draw(c: Canvas) { require(!isDisposed) { "RootNodeOwner is already disposed" } } }\n'
            ),
            "skikoMain/androidx/compose/ui/scene/ComposeScene.skiko.kt": (
                "package androidx.compose.ui.scene\nsealed interface ComposeScene { fun sendPointerEvent(e: PointerEventType) }\n"
            ),
        },
    )
    _write_jar(
        sources_dir / "cmp-skiko-awt-0.160.0-sources.jar",
        {
            "awtMain/org/jetbrains/skiko/SkiaLayer.awt.kt": (
                "package org.jetbrains.skiko\nopen class SkiaLayer { internal val frameDriver: FrameDriver? = null }\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/FrameDriver.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class FrameDriver(private val producer: FrameProducer) {\n"
                "    private val renderer: AwtRenderer get() = producer.renderer\n}\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/FrameProducer.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class FrameProducer(internal val renderer: AwtRenderer)\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/Direct3DRenderer.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class Direct3DRenderer { private var device: Long = 0L }\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/MetalRenderer.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class MetalRenderer {}\n"
            ),
            "awtMain/org/jetbrains/skiko/renderer/LinuxOpenGLRenderer.kt": (
                "package org.jetbrains.skiko.renderer\ninternal class LinuxOpenGLRenderer {}\n"
            ),
        },
    )

    updated = scan_and_save_hazards(paths)
    by_id_after = {h["id"]: h for h in updated["hazards"]}

    # 4 bugs auto-transitioned to resolved, preserving first_seen_at & historical detected_versions
    for fixed_id in (
        "m3-listitem-lookahead-baseline-npe",
        "m3-tab-text-icon-baseline",
        "cmp-desktop-subcompose-popup-disposal",
        "m3-loading-indicator-reduced-motion",
    ):
        assert by_id_after[fixed_id]["status"] == "resolved"
        assert by_id_after[fixed_id]["resolved_in"]

    assert by_id_after["m3-listitem-lookahead-baseline-npe"]["first_seen_at"] == first_seen_listitem
    assert by_id_after["m3-listitem-lookahead-baseline-npe"]["detected_versions"]["cmp-material3"] == "1.13.0-rc01"
    assert by_id_after["m3-listitem-lookahead-baseline-npe"]["resolved_in"]["cmp-material3"] == "1.14.0"

    # Skiko ABI break automatically escalated to `high` + BREAKING
    skiko = by_id_after["skiko-desktop-interop-abi"]
    assert skiko["status"] == "active"
    assert skiko["severity"] == "high"
    assert "BREAKING" in skiko["title"]
    assert "Direct3DRenderer.context" in skiko["summary"]

    # Resolved hazards produce ZERO query-time advisories
    assert match_hazards(paths, query="ListItem", mode="component") == []
    assert match_hazards(paths, query="Tab", mode="component") == []
    assert match_hazards(paths, query="LoadingIndicator", mode="component") == []

    # Changelog detects both newly-resolved hazards and severity escalation!
    after_snap = capture_snapshot(paths)
    diff = diff_snapshots(before_snap, after_snap)
    assert diff["has_changes"] is True
    assert diff["summary"]["hazards_resolved"] == 4
    assert diff["summary"]["hazards_escalated"] == 1
    md = format_changelog_markdown(diff)
    assert "## Upstream Hazard Changes" in md
    assert "[RESOLVED] `m3-listitem-lookahead-baseline-npe`" in md
    assert "`skiko-desktop-interop-abi` (info -> high)" in md

    # CLI `rtx hazards` vs `rtx hazards --all`
    assert main(["hazards"]) == 0
    active_out = capsys.readouterr().out
    assert "skiko-desktop-interop-abi" in active_out
    assert "m3-listitem-lookahead-baseline-npe" not in active_out

    assert main(["hazards", "--all"]) == 0
    all_out = capsys.readouterr().out
    assert "[RESOLVED] m3-listitem-lookahead-baseline-npe" in all_out


def test_query_time_advisory_injection_and_zero_false_positives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _seed_hazard_workspace(tmp_path)
    monkeypatch.setenv("RTX_ROOT", str(tmp_path))
    build_index(paths)

    # 1. `rtx component ListItem` -> emits m3-listitem-lookahead-baseline-npe (text + JSON)
    comp_li = query_component(paths, "ListItem")
    assert [h["id"] for h in comp_li["hazards"]] == ["m3-listitem-lookahead-baseline-npe"]

    assert main(["component", "ListItem"]) == 0
    out_li = capsys.readouterr().out
    assert "[!UPSTREAM HAZARD] [HIGH] m3-listitem-lookahead-baseline-npe" in out_li
    assert "ListItemDefaults.segmentedShapes" in out_li

    # 2. `rtx component Button` -> ZERO false positives (text + JSON)
    comp_btn = query_component(paths, "Button")
    assert comp_btn["hazards"] == []
    assert main(["component", "Button"]) == 0
    assert "[!UPSTREAM HAZARD]" not in capsys.readouterr().out

    # 3. `rtx api SegmentedListItem` vs `rtx api Button`
    api_seg = query_api(paths, "SegmentedListItem")
    assert [h["id"] for h in api_seg["hazards"]] == ["m3-listitem-lookahead-baseline-npe"]
    assert main(["api", "SegmentedListItem", "--json"]) == 0
    api_seg_json = json.loads(capsys.readouterr().out)
    assert api_seg_json["hazards"][0]["id"] == "m3-listitem-lookahead-baseline-npe"

    assert query_api(paths, "Button")["hazards"] == []

    # 4. `rtx source SkiaLayer` -> emits skiko-desktop-interop-abi
    src_skia = query_source(paths, "SkiaLayer")
    assert [h["id"] for h in src_skia["hazards"]] == ["skiko-desktop-interop-abi"]
    assert main(["source", "SkiaLayer"]) == 0
    out_src = capsys.readouterr().out
    assert "[!UPSTREAM HAZARD] [INFO] skiko-desktop-interop-abi" in out_src
    assert "getFrameDriver$org_jetbrains_skiko_skiko" in out_src

    # 5. `rtx spec "loading progress"` vs `rtx spec "button emphasis"`
    spec_load = query_spec(paths, "loading progress")
    assert [h["id"] for h in spec_load["hazards"]] == ["m3-loading-indicator-reduced-motion"]
    assert query_spec(paths, "button emphasis")["hazards"] == []

    # 6. `rtx search` JSON & text injection
    assert main(["search", "Direct3DRenderer", "--json"]) == 0
    search_json = json.loads(capsys.readouterr().out)
    assert [h["id"] for h in search_json["hazards"]] == ["skiko-desktop-interop-abi"]

    assert main(["search", "Button", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["hazards"] == []

    # 7. `rtx status`, `rtx doctor`, and `rtx hazards --severity high --json`
    status = get_status(paths)
    assert status["hazards"]["active"] == 5
    assert status["hazards"]["high"] == 2

    doc = run_doctor(paths)
    assert doc["ok"] is True
    assert doc["hazards"]["active"] == 5

    assert main(["hazards", "--severity", "high", "--json"]) == 0
    high_json = json.loads(capsys.readouterr().out)
    assert high_json["count"] == 2
    assert all(h["severity"] == "high" for h in high_json["hazards"])


def test_optional_declarative_hazard_rules_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = _seed_hazard_workspace(tmp_path)
    monkeypatch.setenv("RTX_ROOT", str(tmp_path))

    # Add an optional custom declarative probe rule in manifests/hazards.json
    (tmp_path / "manifests" / "hazards.json").write_text(
        json.dumps(
            {
                "hazards": [
                    {
                        "id": "custom-scaffold-subcompose-check",
                        "severity": "low",
                        "title": "Custom declarative Scaffold check",
                        "summary": "Detected SubcomposeLayout in Scaffold.kt",
                        "affected_symbols": ["Scaffold"],
                        "tags": ["scaffold"],
                        "safe_workaround": "Keep popups hoisted.",
                        "source_probe": {
                            "artifacts": ["cmp-material3"],
                            "entry": "androidx/compose/material3/Scaffold.kt",
                            "pattern": "SubcomposeLayout",
                        },
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    payload = scan_and_save_hazards(paths)
    ids = {h["id"]: h for h in payload["hazards"]}
    assert "custom-scaffold-subcompose-check" in ids
    assert ids["custom-scaffold-subcompose-check"]["status"] == "active"
    assert ids["custom-scaffold-subcompose-check"]["source_evidence"]
