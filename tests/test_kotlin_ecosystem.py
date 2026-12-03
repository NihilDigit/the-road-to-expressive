"""Offline unit tests for Kotlin ecosystem multi-source indexing, `rtx kt`, `--target` mapping,
6 deterministic Kotlin/Ktor/Coroutines/IO/Datetime hazard probes, graduated opt-ins, and `doctor`.
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from rtx.cli import main
from rtx.config import EXPECTED_SOURCES, RepoPaths, discover_sources
from rtx.diff import analyze_impact, capture_snapshot, diff_snapshots, save_snapshot
from rtx.hazards import list_hazards, match_hazards, scan_and_save_hazards
from rtx.index import build_index
from rtx.models import KotlinSourceSymbol, PageMetadata, format_page_frontmatter
from rtx.query import (
    query_api,
    query_component,
    query_kt,
    query_kt_batch,
    query_source,
    query_spec,
    run_doctor,
)


def _write_jar(path: Path, files: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for entry, content in files.items():
            zf.writestr(entry, content)


def _seed_minimal_base(root: Path) -> RepoPaths:
    (root / ".gitignore").write_text(".corpus/\n.venv/\n", encoding="utf-8")
    ui_skill = root / "skills" / "expressive-ui" / "SKILL.md"
    ui_skill.parent.mkdir(parents=True, exist_ok=True)
    ui_skill.write_text(
        "---\nname: expressive-ui\ndescription: >\n  Multi-line expressive UI and Kotlin skill description.\n---\n\n# Expressive UI\n",
        encoding="utf-8",
    )
    sync_skill = root / "skills" / "expressive-sync" / "SKILL.md"
    sync_skill.parent.mkdir(parents=True, exist_ok=True)
    sync_skill.write_text(
        "---\nname: expressive-sync\ndescription: Incremental corpus sync skill\n---\n\n# Expressive Sync\n",
        encoding="utf-8",
    )
    return RepoPaths(root=root)


def test_expected_sources_and_repo_paths_jar_resolution(tmp_path: Path) -> None:
    paths = _seed_minimal_base(tmp_path)

    for src in ("kotlin-docs", "ktor-docs", "kotlin-maven-api"):
        assert src in EXPECTED_SOURCES

    discovered_ids = {a.source_id for a in discover_sources(paths)}
    assert {"kotlin-docs", "ktor-docs", "kotlin-maven-api"}.issubset(discovered_ids)

    default_sym = KotlinSourceSymbol(name="Flow")
    assert default_sym.source_id == "compose-maven-api"
    kt_sym = KotlinSourceSymbol(name="HttpClient", source_id="kotlin-maven-api")
    assert kt_sym.source_id == "kotlin-maven-api"

    # Seed two Maven source directories and verify deterministic discovery + jar resolution
    compose_src = paths.corpus_dir / "compose-maven-api"
    kotlin_src = paths.corpus_dir / "kotlin-maven-api"
    _write_jar(compose_src / "sources" / "cmp-ui-1.13.0-sources.jar", {"Main.kt": "package a\n"})
    _write_jar(kotlin_src / "sources" / "ktor-client-core-3.4.0-sources.jar", {"Http.kt": "package b\n"})
    (compose_src / "source-index.json").write_text('{"symbols": []}', encoding="utf-8")
    (kotlin_src / "source-index.json").write_text('{"symbols": []}', encoding="utf-8")

    idx_files = paths.maven_source_index_files()
    assert [src_id for src_id, _ in idx_files] == ["compose-maven-api", "kotlin-maven-api"]

    # Direct source_id hit
    resolved_ktor = paths.resolve_source_jar("ktor-client-core-3.4.0-sources.jar", "kotlin-maven-api")
    assert resolved_ktor == kotlin_src / "sources" / "ktor-client-core-3.4.0-sources.jar"

    # Cross-source fallback when source_id is empty or mismatched
    fallback_ktor = paths.resolve_source_jar("ktor-client-core-3.4.0-sources.jar", "compose-maven-api")
    assert fallback_ktor == kotlin_src / "sources" / "ktor-client-core-3.4.0-sources.jar"
    assert paths.resolve_source_jar("ktor-client-core-3.4.0-sources.jar") == resolved_ktor
    assert paths.resolve_source_jar("does-not-exist-1.0.0-sources.jar") is None


def test_multi_source_index_ecosystems_and_source_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _seed_minimal_base(tmp_path)
    monkeypatch.setenv("RTX_ROOT", str(tmp_path))

    # 1. Seed compose-maven-api jar & source-index
    cmp_jar = "cmp-material3-1.13.0-rc01-sources.jar"
    _write_jar(
        paths.corpus_dir / "compose-maven-api" / "sources" / cmp_jar,
        {
            "commonMain/androidx/compose/material3/Button.kt": (
                "package androidx.compose.material3\n\n"
                "/** Material 3 filled button. */\n"
                "@Composable\n"
                "fun Button(onClick: () -> Unit, enabled: Boolean = true) {\n"
                "    // impl\n"
                "}\n"
            )
        },
    )
    (paths.corpus_dir / "compose-maven-api" / "source-index.json").write_text(
        json.dumps(
            {
                "jars": {cmp_jar: {"jar_name": cmp_jar, "artifact_key": "cmp-material3", "version": "1.13.0-rc01"}},
                "symbols": [
                    {
                        "name": "Button",
                        "qualified_name": "Button",
                        "fq_package": "androidx.compose.material3",
                        "kind": "composable",
                        "visibility": "public",
                        "is_composable": True,
                        "annotations": ["Composable"],
                        "jar_name": cmp_jar,
                        "artifact_key": "cmp-material3",
                        "coordinate": "org.jetbrains.compose.material3:material3",
                        "version": "1.13.0-rc01",
                        "platform": "common",
                        "entry_path": "commonMain/androidx/compose/material3/Button.kt",
                        "kdoc_start_line": 3,
                        "start_line": 4,
                        "end_line": 7,
                        "has_defaults": True,
                        "kotlin_signature": "@Composable\nfun Button(onClick: () -> Unit, enabled: Boolean = true)",
                        "kdoc": "Material 3 filled button.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 2. Seed kotlin-maven-api jar & source-index with both `jvm` and `common` declarations to test ordering
    coro_jar = "kotlinx-coroutines-core-1.10.2-sources.jar"
    _write_jar(
        paths.corpus_dir / "kotlin-maven-api" / "sources" / coro_jar,
        {
            "jvmMain/kotlinx/coroutines/flow/StateFlowJvm.kt": (
                "package kotlinx.coroutines.flow\n"
                "public actual fun <T> MutableStateFlow(value: T): MutableStateFlow<T> = StateFlowImpl(value)\n"
            ),
            "commonMain/kotlinx/coroutines/flow/StateFlow.kt": (
                "package kotlinx.coroutines.flow\n\n"
                "/**\n * Creates a [MutableStateFlow] with the given initial [value].\n */\n"
                "public expect fun <T> MutableStateFlow(value: T): MutableStateFlow<T>\n"
            ),
        },
    )
    (paths.corpus_dir / "kotlin-maven-api" / "source-index.json").write_text(
        json.dumps(
            {
                "source_id": "kotlin-maven-api",
                "jars": {
                    coro_jar: {
                        "jar_name": coro_jar,
                        "artifact_key": "kotlinx-coroutines-core",
                        "version": "1.10.2",
                    }
                },
                "symbols": [
                    {
                        "name": "MutableStateFlow",
                        "qualified_name": "MutableStateFlow",
                        "fq_package": "kotlinx.coroutines.flow",
                        "kind": "fun",
                        "visibility": "public",
                        "is_composable": False,
                        "annotations": [],
                        "jar_name": coro_jar,
                        "artifact_key": "kotlinx-coroutines-core",
                        "coordinate": "org.jetbrains.kotlinx:kotlinx-coroutines-core",
                        "version": "1.10.2",
                        "platform": "jvm",
                        "entry_path": "jvmMain/kotlinx/coroutines/flow/StateFlowJvm.kt",
                        "kdoc_start_line": 0,
                        "start_line": 2,
                        "end_line": 2,
                        "has_defaults": False,
                        "kotlin_signature": "public actual fun <T> MutableStateFlow(value: T): MutableStateFlow<T>",
                        "kdoc": "",
                    },
                    {
                        "name": "MutableStateFlow",
                        "qualified_name": "MutableStateFlow",
                        "fq_package": "kotlinx.coroutines.flow",
                        "kind": "fun",
                        "visibility": "public",
                        "is_composable": False,
                        "annotations": [],
                        "jar_name": coro_jar,
                        "artifact_key": "kotlinx-coroutines-core",
                        "coordinate": "org.jetbrains.kotlinx:kotlinx-coroutines-core",
                        "version": "1.10.2",
                        "platform": "common",
                        "entry_path": "commonMain/kotlinx/coroutines/flow/StateFlow.kt",
                        "kdoc_start_line": 3,
                        "start_line": 6,
                        "end_line": 6,
                        "has_defaults": False,
                        "kotlin_signature": "public expect fun <T> MutableStateFlow(value: T): MutableStateFlow<T>",
                        "kdoc": "Creates a [MutableStateFlow] with the given initial [value].",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    # 3. Seed Maven version catalog testing ecosystem inference (`kotlin`, `kotlinx`, `ktor`, `square`, `jetbrains`, `androidx`)
    api_dir = paths.api_manifests_dir
    api_dir.mkdir(parents=True, exist_ok=True)
    (api_dir / "kotlin-versions.json").write_text(
        json.dumps(
            {
                "artifacts": {
                    "org.jetbrains.kotlin:kotlin-stdlib": {"stable": "2.3.0", "latest": "2.3.0"},
                    "org.jetbrains.kotlinx:kotlinx-coroutines-core": {"stable": "1.10.2", "latest": "1.10.2"},
                    "io.ktor:ktor-client-core": {"stable": "3.4.0", "latest": "3.4.0"},
                    "com.squareup.okio:okio": {"stable": "3.10.2", "latest": "3.10.2"},
                    "org.jetbrains.skiko:skiko-awt": {"stable": "0.156.1", "latest": "0.156.1"},
                    "androidx.collection:collection": {"stable": "1.5.0", "latest": "1.5.0"},
                },
                "ktor": {
                    "io.ktor:ktor-client-okhttp": {"stable": "3.4.0", "latest": "3.4.0"},
                },
            }
        ),
        encoding="utf-8",
    )

    stats = build_index(paths)
    assert stats.kotlin_sources == 3
    assert stats.api_versions == 7

    # Verify ecosystem inference
    assert query_api(paths, "kotlin-stdlib")["versions"][0]["ecosystem"] == "kotlin"
    assert query_api(paths, "kotlinx-coroutines-core")["versions"][0]["ecosystem"] == "kotlinx"
    assert query_api(paths, "ktor-client-core")["versions"][0]["ecosystem"] == "ktor"
    assert query_api(paths, "ktor-client-okhttp")["versions"][0]["ecosystem"] == "ktor"
    assert query_api(paths, "okio")["versions"][0]["ecosystem"] == "square"
    assert query_api(paths, "skiko-awt")["versions"][0]["ecosystem"] == "jetbrains"
    assert query_api(paths, "collection")["versions"][0]["ecosystem"] == "androidx"

    # Verify `query_source` prioritizes `platform == 'common'` and returns real `.corpus/kotlin-maven-api/sources/...`
    res_msf = query_source(paths, "MutableStateFlow")
    assert res_msf["matches"]
    top = res_msf["matches"][0]
    assert top["platform"] == "common"
    assert top["source_id"] == "kotlin-maven-api"
    assert top["source_path"] == f".corpus/kotlin-maven-api/sources/{coro_jar}"
    assert "Creates a [MutableStateFlow]" in top["source_code"]

    # Verify CLI `_print_source_result` displays real `.corpus/kotlin-maven-api/sources/` path (not hardcoded compose-maven-api)
    assert main(["source", "MutableStateFlow"]) == 0
    src_out = capsys.readouterr().out
    assert f"Source:   .corpus/kotlin-maven-api/sources/{coro_jar}!commonMain/kotlinx/coroutines/flow/StateFlow.kt" in src_out
    assert ".corpus/compose-maven-api/sources/kotlinx-coroutines" not in src_out

    # Verify compose-maven-api still resolves cleanly alongside kotlin-maven-api
    res_btn = query_source(paths, "Button")
    assert res_btn["matches"][0]["source_path"] == f".corpus/compose-maven-api/sources/{cmp_jar}"


def test_api_target_mapping_and_kotlin_sources_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _seed_minimal_base(tmp_path)
    monkeypatch.setenv("RTX_ROOT", str(tmp_path))

    # Manifest symbols covering common, jvm, android, desktop, ios/apple/native
    paths.api_manifests_dir.mkdir(parents=True, exist_ok=True)
    (paths.api_manifests_dir / "targets-surface.json").write_text(
        json.dumps(
            {
                "symbols": [
                    {
                        "name": "CommonFlowOp",
                        "package": "kotlinx.coroutines.flow",
                        "kind": "fun",
                        "signature": "fun <T> Flow<T>.CommonFlowOp(): Flow<T>",
                        "targets": ["common"],
                        "artifact": "org.jetbrains.kotlinx:kotlinx-coroutines-core",
                        "version": "1.10.2",
                    },
                    {
                        "name": "JvmDispatcherBridge",
                        "package": "kotlinx.coroutines",
                        "kind": "fun",
                        "signature": "fun Executor.JvmDispatcherBridge(): CoroutineDispatcher",
                        "targets": ["jvm"],
                        "artifact": "org.jetbrains.kotlinx:kotlinx-coroutines-core",
                        "version": "1.10.2",
                    },
                    {
                        "name": "DarwinClientEngineConfig",
                        "package": "io.ktor.client.engine.darwin",
                        "kind": "class",
                        "signature": "class DarwinClientEngineConfig : HttpClientEngineConfig",
                        "targets": ["apple"],
                        "artifact": "io.ktor:ktor-client-darwin",
                        "version": "3.4.0",
                    },
                    {
                        "name": "AndroidOnlyToastHelper",
                        "package": "androidx.compose.ui",
                        "kind": "fun",
                        "signature": "fun AndroidOnlyToastHelper()",
                        "targets": ["android"],
                        "artifact": "androidx.compose.ui:ui",
                        "version": "1.13.0",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    # Symbol ONLY in `kotlin_sources` (not in `api_symbols`) with empty indexed sig/kdoc to also test JAR fallback extraction!
    ktor_jar = "ktor-client-core-3.4.0-sources.jar"
    _write_jar(
        paths.corpus_dir / "kotlin-maven-api" / "sources" / ktor_jar,
        {
            "commonMain/io/ktor/client/plugins/HttpRequestRetry.kt": (
                "package io.ktor.client.plugins\n\n"
                "/**\n"
                " * Configures exponential retry backoff with jitter for transient HTTP failures.\n"
                " */\n"
                "public fun HttpRequestRetryConfig.exponentialDelay(\n"
                "    base: Double = 2.0,\n"
                "    maxDelayMs: Long = 60_000L,\n"
                "    randomizationMs: Long = 1_000L,\n"
                ") {\n"
                "    // body\n"
                "}\n"
            )
        },
    )
    (paths.corpus_dir / "kotlin-maven-api" / "source-index.json").write_text(
        json.dumps(
            {
                "source_id": "kotlin-maven-api",
                "jars": {ktor_jar: {"jar_name": ktor_jar, "artifact_key": "ktor-client-core", "version": "3.4.0"}},
                "symbols": [
                    {
                        "name": "exponentialDelay",
                        "owner": "HttpRequestRetryConfig",
                        "qualified_name": "HttpRequestRetryConfig.exponentialDelay",
                        "fq_package": "io.ktor.client.plugins",
                        "kind": "fun",
                        "visibility": "public",
                        "is_composable": False,
                        "annotations": [],
                        "jar_name": ktor_jar,
                        "artifact_key": "ktor-client-core",
                        "coordinate": "io.ktor:ktor-client-core",
                        "version": "3.4.0",
                        "platform": "commonMain",
                        "entry_path": "commonMain/io/ktor/client/plugins/HttpRequestRetry.kt",
                        "kdoc_start_line": 3,
                        "start_line": 6,
                        "end_line": 12,
                        "has_defaults": True,
                        "kotlin_signature": "",
                        "kdoc": "",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    build_index(paths)

    # `android` and `desktop` both match `jvm` and `common`
    assert query_api(paths, "JvmDispatcherBridge", target="android")["symbols"]
    assert query_api(paths, "JvmDispatcherBridge", target="desktop")["symbols"]
    assert query_api(paths, "JvmDispatcherBridge", target="jvm")["symbols"]
    assert query_api(paths, "JvmDispatcherBridge", target="ios")["symbols"] == []
    assert query_api(paths, "JvmDispatcherBridge", target="native")["symbols"] == []

    # `desktop` excludes `android`-only symbols
    assert query_api(paths, "AndroidOnlyToastHelper", target="android")["symbols"]
    assert query_api(paths, "AndroidOnlyToastHelper", target="desktop")["symbols"] == []

    # `ios` and `native` match `apple`, `ios`, `native`, and `common`
    assert query_api(paths, "DarwinClientEngineConfig", target="ios")["symbols"]
    assert query_api(paths, "DarwinClientEngineConfig", target="native")["symbols"]
    assert query_api(paths, "CommonFlowOp", target="native")["symbols"]
    assert query_api(paths, "DarwinClientEngineConfig", target="desktop")["symbols"] == []

    # Fallback to `kotlin_sources` returns full signature, default args, KDoc summary, and `.corpus/kotlin-maven-api/sources/`
    retry_api = query_api(paths, "exponentialDelay", target="desktop")
    assert retry_api["symbols"]
    sym = retry_api["symbols"][0]
    assert "maxDelayMs: Long = 60_000L" in sym["signature"]
    assert "Configures exponential retry backoff" in sym["doc"]
    assert sym["source_path"] == f".corpus/kotlin-maven-api/sources/{ktor_jar}"

    assert main(["api", "exponentialDelay", "--target", "native"]) == 0
    cli_out = capsys.readouterr().out
    assert "maxDelayMs: Long = 60_000L" in cli_out
    assert "doc:      Configures exponential retry backoff" in cli_out
    assert f".corpus/kotlin-maven-api/sources/{ktor_jar}" in cli_out


def test_rtx_kt_code_fences_topic_hints_and_spec_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _seed_minimal_base(tmp_path)
    monkeypatch.setenv("RTX_ROOT", str(tmp_path))

    # 1. Seed `m3-expressive` UI spec page
    m3_dir = paths.source_pages_dir("m3-expressive") / "components"
    m3_dir.mkdir(parents=True, exist_ok=True)
    (paths.source_pages_dir("m3-expressive") / "INDEX.md").write_text("# M3 Index\n", encoding="utf-8")
    m3_meta = PageMetadata(source_id="m3-expressive", url="https://m3.material.io/components/dialogs", title="Dialogs")
    (m3_dir / "dialogs.md").write_text(
        format_page_frontmatter(m3_meta)
        + "# Dialogs\n\n## Usage\n\nDialogs interrupt users with urgent decisions that require acknowledgment.\n",
        encoding="utf-8",
    )

    # 2. Seed `kotlin-docs` page with ```kotlin code blocks
    kt_dir = paths.source_pages_dir("kotlin-docs")
    kt_dir.mkdir(parents=True, exist_ok=True)
    (kt_dir / "INDEX.md").write_text("# Kotlin Docs\n", encoding="utf-8")
    kt_meta = PageMetadata(
        source_id="kotlin-docs",
        url="https://kotlinlang.org/docs/cancellation-and-timeouts.html",
        title="Cancellation and timeouts",
        section="coroutines",
    )
    (kt_dir / "cancellation-and-timeouts.md").write_text(
        format_page_frontmatter(kt_meta)
        + "# Cancellation and timeouts\n\n"
        + "## Making computation code cancellable\n\n"
        + "Coroutine cancellation is cooperative. Check `ensureActive()` inside tight loops.\n\n"
        + "```kotlin\n"
        + "val job = scope.launch(Dispatchers.Default) {\n"
        + "    for (item in items) {\n"
        + "        ensureActive()\n"
        + "        process(item)\n"
        + "    }\n"
        + "}\n"
        + "```\n",
        encoding="utf-8",
    )

    # 3. Seed `ktor-docs` page with streaming `prepareGet` ```kotlin code block
    ktor_dir = paths.source_pages_dir("ktor-docs")
    ktor_dir.mkdir(parents=True, exist_ok=True)
    (ktor_dir / "INDEX.md").write_text("# Ktor Docs\n", encoding="utf-8")
    ktor_meta = PageMetadata(
        source_id="ktor-docs",
        url="https://ktor.io/docs/client-responses.html",
        title="Receiving responses",
        section="client",
    )
    (ktor_dir / "client-responses.md").write_text(
        format_page_frontmatter(ktor_meta)
        + "# Receiving responses\n\n"
        + "## Streaming data\n\n"
        + "Use scoped `prepareGet(...).execute { ... }` with `bodyAsChannel()` to stream large files.\n\n"
        + "```kotlin\n"
        + "client.prepareGet(\"https://example.com/archive.tar.zst\").execute { httpResponse ->\n"
        + "    val channel: ByteReadChannel = httpResponse.bodyAsChannel()\n"
        + "    while (!channel.isClosedForRead) {\n"
        + "        val packet = channel.readRemaining(DEFAULT_BUFFER_SIZE.toLong())\n"
        + "    }\n"
        + "}\n"
        + "```\n",
        encoding="utf-8",
    )

    # 4. Seed `knowledge/07-kotlin/idioms-and-testing.md`
    k_kt_dir = paths.knowledge_dir / "07-kotlin"
    k_kt_dir.mkdir(parents=True, exist_ok=True)
    (k_kt_dir / "idioms-and-testing.md").write_text(
        "# Kotlin Idioms & Coroutine Testing\n\n"
        "## Virtual Time with runTest and TestScope\n\n"
        "Use `runTest` so `delay` advances virtual time deterministically.\n\n"
        "```kotlin\n"
        "@Test\n"
        "fun loadsState() = runTest {\n"
        "    val repo = FakeRepo()\n"
        "    advanceUntilIdle()\n"
        "}\n"
        "```\n",
        encoding="utf-8",
    )

    build_index(paths)

    # `rtx spec` stays strictly isolated from `kotlin-docs` and `ktor-docs`
    spec_coro = query_spec(paths, "coroutine cancellation ensureActive")
    assert all(s["source_id"] not in ("kotlin-docs", "ktor-docs") for s in spec_coro["sections"])
    spec_dialog = query_spec(paths, "dialogs urgent decisions")
    assert spec_dialog["sections"]
    assert spec_dialog["sections"][0]["source_id"] == "m3-expressive"

    # `rtx kt` retrieves `kotlin-docs`, `ktor-docs`, and `knowledge/07-kotlin` with intact ```kotlin blocks
    kt_cancel = query_kt(paths, "coroutines cancellation ensureActive")
    assert kt_cancel["sections"]
    assert kt_cancel["sections"][0]["source_id"] == "kotlin-docs"
    assert "```kotlin" in kt_cancel["sections"][0]["content"]
    assert "ensureActive()" in kt_cancel["sections"][0]["content"]

    kt_stream = query_kt(paths, "ktor HttpStatement prepareGet streaming")
    assert kt_stream["sections"]
    assert any(s["source_id"] == "ktor-docs" and "prepareGet(" in s["content"] for s in kt_stream["sections"])

    kt_test = query_kt(paths, "runTest TestScope")
    assert kt_test["sections"]
    assert "advanceUntilIdle()" in kt_test["sections"][0]["content"]

    # Truncation inside a code block closes the markdown fence cleanly
    kt_trunc = query_kt(paths, "ktor prepareGet streaming", max_chars=180)
    trunc_content = kt_trunc["sections"][0]["content"]
    assert trunc_content.count("```") % 2 == 0

    # Batch `rtx kt` CLI (text & JSON)
    batch = query_kt_batch(paths, ["coroutines cancellation", "runTest TestScope"], limit=2)
    assert len(batch["results"]) == 2
    assert main(["kt", "coroutines cancellation", "ktor prepareGet streaming"]) == 0
    kt_cli_out = capsys.readouterr().out
    assert "########## Kotlin Query [1/2]: coroutines cancellation ##########" in kt_cli_out
    assert "```kotlin" in kt_cli_out
    assert "prepareGet(" in kt_cli_out


def test_six_kotlin_ecosystem_hazard_probes_lifecycle_and_zero_false_positives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths = _seed_minimal_base(tmp_path)
    monkeypatch.setenv("RTX_ROOT", str(tmp_path))

    # Minimal UI & Kotlin docs for query-time tests
    m3_comp = paths.source_pages_dir("m3-expressive") / "components"
    m3_comp.mkdir(parents=True, exist_ok=True)
    (paths.source_pages_dir("m3-expressive") / "INDEX.md").write_text("# Index\n", encoding="utf-8")
    (m3_comp / "buttons.md").write_text(
        format_page_frontmatter(PageMetadata(source_id="m3-expressive", title="Buttons", url="https://m3.material.io/b"))
        + "# Buttons\n\n## Usage\n\nButtons provide instant feedback when pressed.\n",
        encoding="utf-8",
    )

    kt_pages = paths.source_pages_dir("kotlin-docs")
    kt_pages.mkdir(parents=True, exist_ok=True)
    (kt_pages / "INDEX.md").write_text("# Kotlin\n", encoding="utf-8")
    (kt_pages / "coding-conventions.md").write_text(
        format_page_frontmatter(PageMetadata(source_id="kotlin-docs", title="Coding conventions", url="https://kotlinlang.org"))
        + "# Coding conventions\n\n## Naming rules\n\nUse camelCase for function and property names.\n",
        encoding="utf-8",
    )
    (kt_pages / "cancellation.md").write_text(
        format_page_frontmatter(PageMetadata(source_id="kotlin-docs", title="Cancellation", url="https://kotlinlang.org/c"))
        + "# Cancellation\n\n## Timeout\n\nUse `withTimeoutOrNull` for bounded operations.\n",
        encoding="utf-8",
    )

    paths.api_manifests_dir.mkdir(parents=True, exist_ok=True)
    (paths.api_manifests_dir / "surface.json").write_text(
        json.dumps(
            {
                "symbols": [
                    {
                        "name": "Button",
                        "package": "androidx.compose.material3",
                        "kind": "composable",
                        "signature": "fun Button(onClick: () -> Unit)",
                        "targets": ["common"],
                    },
                    {
                        "name": "withTimeout",
                        "package": "kotlinx.coroutines",
                        "kind": "fun",
                        "signature": "suspend fun <T> withTimeout(timeMillis: Long, block: suspend CoroutineScope.() -> T): T",
                        "targets": ["common"],
                    },
                    {
                        "name": "HttpStatement",
                        "package": "io.ktor.client.statement",
                        "kind": "class",
                        "signature": "class HttpStatement",
                        "targets": ["common"],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    kt_sources_dir = paths.corpus_dir / "kotlin-maven-api" / "sources"

    # Seed vulnerable synthetic JARs for all 6 Kotlin ecosystem probes
    _write_jar(
        kt_sources_dir / "ktor-client-okhttp-3.4.0-sources.jar",
        {
            "jvmMain/io/ktor/client/engine/okhttp/OkHttpEngine.kt": "\n".join(
                [
                    "package io.ktor.client.engine.okhttp",
                    "class OkHttpEngine(override val config: OkHttpConfig) {",
                    "    private val clientCache = createLRUCache(::createOkHttpClient, {}, config.clientCacheSize)",
                    "    private fun createOkHttpClient(timeout: HttpTimeoutConfig?): OkHttpClient {",
                    "        val builder = sharedClient.newBuilder()",
                    "        builder.apply(config.config)",
                    "        return builder.build()",
                    "    }",
                    "    private fun BufferedSource.toByteReadChannel(): ByteReadChannel = writer {",
                    "        use { source -> while (source.isOpen) { } }",
                    "    }.channel",
                    "}",
                ]
            ),
            "jvmMain/io/ktor/client/engine/okhttp/OkUtils.kt": "\n".join(
                [
                    "package io.ktor.client.engine.okhttp",
                    "internal class OkHttpCallback(private val continuation: CancellableContinuation<Response>) : Callback {",
                    "    override fun onResponse(call: Call, response: Response) {",
                    "        if (!call.isCanceled) {",
                    "            continuation.resume(response)",
                    "        }",
                    "    }",
                    "}",
                ]
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "okio-jvm-3.10.2-sources.jar",
        {
            "jvmMain/okio/internal/RealBufferedSource.kt": "\n".join(
                [
                    "package okio.internal",
                    "internal class RealBufferedSource(val source: Source) : BufferedSource {",
                    "    override fun close() {",
                    "        if (closed) return",
                    "        closed = true",
                    "        buffer.clear()",
                    "        source.close()",
                    "    }",
                    "}",
                ]
            ),
            "jvmMain/okio/SegmentPool.kt": (
                "package okio\ninternal object SegmentPool { fun recycle(segment: Segment) {} }\n"
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "ktor-client-core-3.4.0-sources.jar",
        {
            "commonMain/io/ktor/client/statement/HttpStatement.kt": "\n".join(
                [
                    "package io.ktor.client.statement",
                    "public class HttpStatement {",
                    "    public suspend fun <T> execute(block: suspend (response: HttpResponse) -> T): T = unwrap(block)",
                    "    public suspend fun execute(): HttpResponse = fetchResponse()",
                    "    internal suspend fun fetchResponse(): HttpResponse {",
                    "        val savedResponse = response.save()",
                    "        return savedResponse",
                    "    }",
                    "}",
                ]
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "kotlinx-io-core-0.7.0-sources.jar",
        {
            "commonMain/kotlinx/io/Sources.kt": "\n".join(
                [
                    "package kotlinx.io",
                    "public fun Source.readByteArray(byteCount: Int): ByteArray {",
                    "    require(byteCount.toLong())",
                    "    return buffer.readByteArray(byteCount)",
                    "}",
                ]
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "kotlinx-coroutines-core-1.10.2-sources.jar",
        {
            "commonMain/kotlinx/coroutines/Timeout.kt": "\n".join(
                [
                    "package kotlinx.coroutines",
                    "public class TimeoutCancellationException internal constructor(",
                    "    message: String,",
                    "    @JvmField internal val coroutine: Job?,",
                    ") : CancellationException(message) {",
                    "}",
                    "public suspend fun <T> withTimeout(timeMillis: Long, block: suspend CoroutineScope.() -> T): T = TODO()",
                ]
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "kotlin-stdlib-2.2.0-sources.jar",
        {
            "commonMain/kotlin/time/Instant.kt": "\n".join(
                [
                    "package kotlin.time",
                    "@SinceKotlin(\"2.1\")",
                    "@ExperimentalTime",
                    "public class Instant internal constructor(public val epochSeconds: Long)",
                ]
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "kotlinx-datetime-0.7.1-sources.jar",
        {
            "commonMain/kotlinx/datetime/Instant.kt": "\n".join(
                [
                    "package kotlinx.datetime",
                    "@Deprecated(\"Use kotlin.time.Instant instead\")",
                    "public typealias Instant = kotlin.time.Instant",
                ]
            ),
        },
    )

    stats = build_index(paths)
    expected_six = {
        "ktor-okhttp-timeout-pool-split",
        "ktor-okhttp-cancelled-response-body-race",
        "ktor-client-unscoped-statement-buffering",
        "kotlinx-io-readbytearray-short-eof",
        "coroutines-timeout-cancellation-swallowing",
        "kotlinx-datetime-stdlib-instant-split",
    }
    assert stats.active_hazards == 6
    assert stats.resolved_hazards == 0

    report = list_hazards(paths, include_resolved=True)
    by_id = {h["id"]: h for h in report["hazards"]}
    assert set(by_id.keys()) == expected_six
    for hid in expected_six:
        assert by_id[hid]["status"] == "active"
        assert by_id[hid]["source_evidence"], f"Expected source evidence for {hid}"
        assert by_id[hid]["safe_workaround"]

    first_seen_pool = by_id["ktor-okhttp-timeout-pool-split"]["first_seen_at"]

    # High-signal query-time matching across `rtx kt`, `rtx api`, and `rtx search`
    kt_timeout = query_kt(paths, "coroutines withTimeout cancellation")
    assert "coroutines-timeout-cancellation-swallowing" in [h["id"] for h in kt_timeout["hazards"]]

    assert [h["id"] for h in query_api(paths, "HttpStatement")["hazards"]] == ["ktor-client-unscoped-statement-buffering"]
    assert "ktor-okhttp-timeout-pool-split" in [h["id"] for h in match_hazards(paths, query="OkHttpEngine", mode="api")]
    assert "ktor-okhttp-cancelled-response-body-race" in [
        h["id"] for h in match_hazards(paths, query="RealBufferedSource", mode="api")
    ]
    assert [h["id"] for h in match_hazards(paths, query="readByteArray", mode="api")] == [
        "kotlinx-io-readbytearray-short-eof"
    ]
    assert [h["id"] for h in match_hazards(paths, query="kotlinx.datetime.Instant", mode="kt")] == [
        "kotlinx-datetime-stdlib-instant-split"
    ]

    # Zero false positives on UI `rtx spec` (even containing word "instant"!), UI `rtx component`, safe `rtx kt`, and broad `rtx api`
    assert query_spec(paths, "buttons instant feedback")["hazards"] == []
    assert query_component(paths, "Button")["hazards"] == []
    assert query_kt(paths, "coding conventions camelCase")["hazards"] == []
    assert match_hazards(paths, query="kotlin", symbols=["withTimeout", "Instant"], mode="api") == []
    assert match_hazards(paths, query="ktor", symbols=["HttpStatement", "OkHttpEngine"], mode="api") == []

    # Simulate upstream fixes across all 6 libraries -> auto-transition to `resolved`
    before_snap = capture_snapshot(paths)
    save_snapshot(paths, before_snap)

    for old_jar in kt_sources_dir.glob("*.jar"):
        old_jar.unlink()

    _write_jar(
        kt_sources_dir / "ktor-client-okhttp-3.5.0-sources.jar",
        {
            "jvmMain/io/ktor/client/engine/okhttp/OkHttpEngine.kt": "\n".join(
                [
                    "package io.ktor.client.engine.okhttp",
                    "class OkHttpEngine(override val config: OkHttpConfig) {",
                    "    private val rootClient = OkHttpClient.Builder().apply(config.config).build()",
                    "    private val clientCache = createLRUCache(::createOkHttpClient, {}, config.clientCacheSize)",
                    "    private fun createOkHttpClient(timeout: HttpTimeoutConfig?): OkHttpClient {",
                    "        return rootClient.newBuilder().setupTimeouts(timeout).build()",
                    "    }",
                    "    private fun BufferedSource.toByteReadChannel(): ByteReadChannel = writer {",
                    "        val closedAtomically = AtomicBoolean(false)",
                    "        if (closedAtomically.compareAndSet(false, true)) close()",
                    "    }.channel",
                    "}",
                ]
            ),
            "jvmMain/io/ktor/client/engine/okhttp/OkUtils.kt": "\n".join(
                [
                    "package io.ktor.client.engine.okhttp",
                    "internal class OkHttpCallback(private val continuation: CancellableContinuation<Response>) : Callback {",
                    "    private val state = AtomicReference(State.IN_FLIGHT)",
                    "    override fun onResponse(call: Call, response: Response) {",
                    "        if (!state.compareAndSet(State.IN_FLIGHT, State.DELIVERED)) {",
                    "            response.close()",
                    "            return",
                    "        }",
                    "        continuation.resume(response) { _, _, _ -> response.close() }",
                    "    }",
                    "}",
                ]
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "okio-jvm-3.11.0-sources.jar",
        {
            "jvmMain/okio/internal/RealBufferedSource.kt": (
                "package okio.internal\ninternal class RealBufferedSource { fun close() { synchronized(this) { buffer.clear() } } }\n"
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "ktor-client-core-3.5.0-sources.jar",
        {
            "commonMain/io/ktor/client/statement/HttpStatement.kt": "\n".join(
                [
                    "package io.ktor.client.statement",
                    "public class HttpStatement {",
                    "    public suspend fun <T> execute(block: suspend (response: HttpResponse) -> T): T = unwrap(block)",
                    "    @Deprecated(\"Use scoped execute { response -> ... } to avoid buffering\")",
                    "    public suspend fun execute(): HttpResponse = fetchStreamingResponse()",
                    "}",
                ]
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "kotlinx-io-core-0.8.0-sources.jar",
        {
            "commonMain/kotlinx/io/Sources.kt": "\n".join(
                [
                    "package kotlinx.io",
                    "public fun Source.readByteArray(byteCount: Int): ByteArray {",
                    "    request(byteCount.toLong())",
                    "    return buffer.readByteArray(minOf(byteCount.toLong(), buffer.size).toInt())",
                    "}",
                ]
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "kotlinx-coroutines-core-2.0.0-sources.jar",
        {
            "commonMain/kotlinx/coroutines/Timeout.kt": (
                "package kotlinx.coroutines\npublic class TimeoutCancellationException(message: String) : Exception(message)\n"
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "kotlin-stdlib-2.3.0-sources.jar",
        {
            "commonMain/kotlin/time/Instant.kt": "\n".join(
                [
                    "package kotlin.time",
                    "@SinceKotlin(\"2.3\")",
                    "@WasExperimental(ExperimentalTime::class)",
                    "public class Instant internal constructor(public val epochSeconds: Long)",
                ]
            ),
        },
    )
    _write_jar(
        kt_sources_dir / "kotlinx-datetime-0.8.0-sources.jar",
        {
            "commonMain/kotlinx/datetime/Instant.kt": (
                "package kotlinx.datetime\npublic typealias Instant = kotlin.time.Instant\n"
            ),
        },
    )

    updated = scan_and_save_hazards(paths)
    assert updated["summary"]["active"] == 0
    assert updated["summary"]["resolved"] == 6

    after_by_id = {h["id"]: h for h in updated["hazards"]}
    for hid in expected_six:
        assert after_by_id[hid]["status"] == "resolved"
        assert after_by_id[hid]["resolved_in"]

    assert after_by_id["ktor-okhttp-timeout-pool-split"]["first_seen_at"] == first_seen_pool
    assert after_by_id["ktor-okhttp-timeout-pool-split"]["detected_versions"]["ktor-client-okhttp"] == "3.4.0"
    assert after_by_id["ktor-okhttp-timeout-pool-split"]["resolved_in"]["ktor-client-okhttp"] == "3.5.0"

    # Zero advisories once resolved
    assert query_api(paths, "HttpStatement")["hazards"] == []
    assert query_kt(paths, "coroutines withTimeout cancellation")["hazards"] == []

    after_snap = capture_snapshot(paths)
    diff = diff_snapshots(before_snap, after_snap)
    assert diff["summary"]["hazards_resolved"] == 6
    capsys.readouterr()


def test_graduated_experimental_kotlin_annotations_impact_and_doctor_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _seed_minimal_base(tmp_path)
    monkeypatch.setenv("RTX_ROOT", str(tmp_path))

    # 1. Seed API symbols that have GRADUATED (annotations = []) across all 5 Kotlin Experimental* annotations
    paths.api_manifests_dir.mkdir(parents=True, exist_ok=True)
    (paths.api_manifests_dir / "kotlin-graduated-surface.json").write_text(
        json.dumps(
            {
                "symbols": [
                    {"name": "flatMapLatest", "package": "kotlinx.coroutines.flow", "kind": "fun", "signature": "fun flatMapLatest()", "annotations": []},
                    {"name": "JsonNamingStrategy", "package": "kotlinx.serialization.json", "kind": "interface", "signature": "interface JsonNamingStrategy", "annotations": []},
                    {"name": "Instant", "package": "kotlin.time", "kind": "class", "signature": "class Instant", "annotations": []},
                    {"name": "Uuid", "package": "kotlin.uuid", "kind": "class", "signature": "class Uuid", "annotations": []},
                    {"name": "AtomicInt", "package": "kotlin.concurrent.atomics", "kind": "class", "signature": "class AtomicInt", "annotations": []},
                ]
            }
        ),
        encoding="utf-8",
    )

    kdir = paths.knowledge_dir / "07-kotlin"
    kdir.mkdir(parents=True, exist_ok=True)
    (kdir / "experimental-drift.md").write_text(
        "# Kotlin Experimental Graduation Check\n\n"
        "## Stale Opt-Ins\n\n"
        "- Use `@OptIn(ExperimentalCoroutinesApi::class)` before calling `flatMapLatest`.\n"
        "- Annotate with `@OptIn(ExperimentalSerializationApi::class)` for `JsonNamingStrategy`.\n"
        "- Add `@OptIn(ExperimentalTime::class)` when referencing `Instant`.\n"
        "- Mark `@ExperimentalUuidApi` when generating `Uuid`.\n"
        "- Opt into `@OptIn(ExperimentalAtomicApi::class)` to use `AtomicInt`.\n",
        encoding="utf-8",
    )

    # Seed valid `kotlin-maven-api` source-index + existing jar -> doctor should pass
    valid_jar = "kotlin-stdlib-2.3.0-sources.jar"
    _write_jar(paths.corpus_dir / "kotlin-maven-api" / "sources" / valid_jar, {"K.kt": "package k\n"})
    (paths.corpus_dir / "kotlin-maven-api" / "source-index.json").write_text(
        json.dumps({"jars": {valid_jar: {"jar_name": valid_jar, "artifact_key": "kotlin-stdlib", "version": "2.3.0"}}, "symbols": []}),
        encoding="utf-8",
    )

    build_index(paths)

    audit = analyze_impact(paths)
    drift_details = [adv["detail"] for adv in audit.live_advisories if adv["type"] == "graduated_opt_in_drift"]
    assert len(drift_details) == 5
    for expected_ann in (
        "ExperimentalCoroutinesApi",
        "ExperimentalSerializationApi",
        "ExperimentalTime",
        "ExperimentalUuidApi",
        "ExperimentalAtomicApi",
    ):
        assert any(expected_ann in d for d in drift_details), f"Missing drift advisory for {expected_ann}"

    doc_ok = run_doctor(paths)
    assert doc_ok["ok"] is True

    # 2. Break a secondary SKILL.md frontmatter AND reference a missing jar in source-index.json -> doctor must fail
    bad_skill = paths.skills_dir / "broken-skill" / "SKILL.md"
    bad_skill.parent.mkdir(parents=True, exist_ok=True)
    bad_skill.write_text("---\nname: broken-skill\n---\n\nMissing description!\n", encoding="utf-8")

    (paths.corpus_dir / "kotlin-maven-api" / "source-index.json").write_text(
        json.dumps(
            {
                "jars": {
                    valid_jar: {"jar_name": valid_jar, "artifact_key": "kotlin-stdlib", "version": "2.3.0"},
                    "missing-ktor-3.4.0-sources.jar": {"jar_name": "missing-ktor-3.4.0-sources.jar"},
                },
                "symbols": [],
            }
        ),
        encoding="utf-8",
    )

    doc_bad = run_doctor(paths)
    assert doc_bad["ok"] is False
    assert any("skills/broken-skill/SKILL.md" in e for e in doc_bad["errors"])
    assert any("missing-ktor-3.4.0-sources.jar" in e for e in doc_bad["errors"])
