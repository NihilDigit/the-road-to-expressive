---
name: expressive-sync
description: "Incrementally sync all 13 upstream documentation mirrors (`m3-expressive`, `google-design`, `compose-android`, `android-platform`, `compose-multiplatform`, `compose-maven-api`, `kotlin-docs`, `ktor-docs`, `kotlin-maven-api`, `apple-hig`, `windows-fluent`, `linux-hig`, `writing-style`), Maven bytecode + Kotlin `*-sources.jar` manifests, and M3 Expressive token tables via `rtx sync`, inspect targeted diffs (`rtx changelog`), map affected citations (`rtx impact`), and update only the impacted `knowledge/` guides without drift. Use whenever updating the corpus or checking for upstream Material 3, Compose, Android Core Platform, Skiko, Kotlin 2.x, Coroutines, Serialization, `kotlinx-io`, Ktor, or HIG changes."
---

# Expressive Corpus Incremental Sync & Maintenance (`rtx sync`)

Use this workflow whenever updating the 13 upstream mirrors, Compose & Kotlin ecosystem Maven API / `*-sources.jar` manifests, or M3 Expressive tokens, and keeping `knowledge/` aligned with zero drift.

## Coverage Across All 13 Upstream Sources

`rtx sync` orchestrates every `sources/<id>/refresh.py` adapter:
- **Design Systems, Compose & Platform HIGs (9 sources):** `m3-expressive`, `google-design`, `compose-android`, `compose-multiplatform`, `compose-maven-api`, `apple-hig`, `windows-fluent`, `linux-hig`, `writing-style`.
- **Android Core Platform (1 source):**
  - `android-platform` — `developer.android.com` non-Compose core guides covering App Components & IPC (`/guide/components/`), Background Work (`/develop/background-work/`), Performance & Vitals (`/topic/performance/`), App Architecture & Lifecycle (`/topic/architecture/`, `/topic/libraries/architecture/lifecycle`), and Core Views layout/input (`/develop/ui/views/layout/`, `/develop/ui/views/touch-and-input/`).
- **Kotlin 2.x, Core Libraries & Ktor Multiplatform Ecosystem (3 sources):**
  - `kotlin-docs` — `kotlinlang.org` reference (`HelpTOC.json`), Library Authors' API Guidelines (`api-guidelines-*.md`), coroutines/Flow, serialization, time/UUIDs, plus official GitHub manuals (`kotlinx-coroutines-test`, `kotlinx-io`, `kotlinx-datetime`, `kotlinx-serialization`).
  - `ktor-docs` — `ktor.io` Ktor Multiplatform Client & `kotlinx-io` interop reference (client-filtered by default so Ktor Server plugin pages never pollute client queries).
  - `kotlin-maven-api` — Maven Central version tracker (`manifests/api/kotlin-versions.json`), Gradle `.module` multi-target resolver (`common`, `jvm`, `ios`), `javap` bytecode surface (`manifests/api/kotlin-ecosystem-surface.json`), and pure-Python `*-sources.jar` symbol indexer (`.corpus/kotlin-maven-api/source-index.json`) across `kotlin-stdlib`, `kotlinx-coroutines-core`/`test`, `kotlinx-serialization-core`/`json`, `kotlinx-io-core`, `kotlinx-datetime`, `ktor-client-core`/`okhttp`/`darwin`, `okio`, and `okhttp`.

## Turnkey 4-Step Update Workflow

Run commands directly via global `rtx` on `PATH` (or `uv run rtx` from the repository root).

### Step 1: Run Incremental Upstream Sync

```bash
rtx sync --all --no-assets --workers 10 --diff-report
```

What this does automatically:
- Uses conditional HTTP (`ETag`, `Last-Modified`, `304 Not Modified`) across all 13 `sources/*/refresh.py` adapters.
- Refreshes Maven alpha/beta/rc/stable versions, `javap` bytecode signatures (`manifests/api/compose-versions.json`, `material3-expressive-surface.json`, `kotlin-versions.json`, `kotlin-ecosystem-surface.json`), cached `*-sources.jar` archives (`.corpus/compose-maven-api/sources/` and `.corpus/kotlin-maven-api/sources/`), and `source-index.json` declarations (Kotlin signatures with default parameter values + KDoc line spans).
- Rebuilds `.corpus/index.db` SQLite FTS5 tables (`docs_fts`, `api_fts`, `tokens_fts`, `kotlin_sources_fts`) and re-runs deterministic upstream source probes to update `.corpus/hazards.json` (automatically transitioning fixed bugs from `active` to `resolved` and flagging Skiko/Compose Desktop reflection ABI breaks).
- Diffs the new state (including newly-added, newly-resolved, and severity-changed hazards) against `.corpus/snapshot.json.gz` and writes `.corpus/sync-diff.json`.

To sync targeted subsets (e.g., only Kotlin/Ktor or only Compose Maven artifacts):

```bash
rtx sync kotlin-docs ktor-docs kotlin-maven-api --no-assets --workers 10 --diff-report
rtx sync compose-maven-api --diff-report
```

### Step 2: Inspect Targeted Changelogs & Impacted Knowledge Citations

Never re-read the whole corpus. Inspect only what changed and which `knowledge/` sections cite it:

```bash
rtx changelog
rtx hazards --all
rtx impact
```

Pass `--json` to any command when you need machine-readable diffs (`pages.modified[].changed_sections`, `api.graduated_opt_ins`, `api.signature_changes`, `tokens.changed`, `impacted_sections`, `live_advisories`).

### Step 3: Update Only Impacted `knowledge/` & `manifests/`

For each entry listed in `rtx impact`:
1. Inspect the exact `changed_sections`, `graduated_opt_ins`, `signature_changes`, or `tokens.changed` entry in `rtx changelog` (or inspect live guide sections via `rtx spec` / `rtx kt` / `rtx source`).
2. Open the cited `knowledge/*.md` file (including `06-version-tracking/` and `07-kotlin-and-ecosystem/`) at the reported line/heading and update only the affected rules, version pins, `@OptIn(...)` annotations, signatures, or token values.
3. Keep every Markdown line `<= 4000` characters and verify every relative `.corpus/` and `manifests/` link exists on disk.
4. Do not add static derived design-opinion dumps; raw upstream design & language docs are served live from `.corpus/` via `rtx spec`, `rtx component`, and `rtx kt`.

### Step 4: Verify Zero Drift

```bash
rtx index
rtx doctor
uv run pytest
```

Confirm:
- `rtx doctor` exits `0` with `FTS5 index health: OK`, valid skill YAML frontmatter, zero broken relative links, and zero lines `> 4000` chars.
- `uv run pytest` passes all checks.
- `git status` shows `.corpus/` remains gitignored while updated `manifests/`, `knowledge/`, and `skills/` files are clean for commit.
