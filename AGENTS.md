# AGENTS.md

Instructions for AI coding agents working inside or querying `the-road-to-expressive`.

## Environment & Tooling

- Use `uv` exclusively for all Python commands:
  - `uv sync`
  - `uv tool install --editable . --force` (installs bare `rtx` globally on `PATH`)
  - `rtx ...` (or `uv run rtx ...` inside this repo; `uv run --project <path-to-the-road-to-expressive> rtx ...` from external workspaces if not globally installed)
  - `uv run pytest`
  - `uv run python ...`
- Do not modify `.corpus/` manually; it is gitignored runtime output managed by `sources/*/refresh.py` and `rtx index`.
- Keep all Markdown lines in `knowledge/` and `.corpus/*/pages/` at `<= 4000` characters so grep and indexers stay fast.
- Do not add static derived design-opinion docs; upstream design guidance is served dynamically from `.corpus/` via `rtx spec` and `rtx component`.

## Querying Before Implementing UI (3-Step Design-First Funnel)

When using this repository as a reference for building Compose Multiplatform or Material 3 Expressive interfaces:

1. **Step 1 — Screen Skeleton & Canonical Layouts (`rtx spec`)**:
   ```bash
   rtx spec "canonical layouts"
   rtx spec "desktop scaffold breakpoints"
   ```
2. **Step 2 — Cross-Component Emphasis & Task Patterns (`rtx spec`)**:
   ```bash
   rtx spec "button emphasis"
   rtx spec "selection filtering"
   rtx spec "transient feedback snackbar dialog"
   rtx spec "navigation bar rail toolbar duplicate"
   rtx spec "search bar docked fullscreen"
   ```
3. **Step 3 — Lossless Official Component Dossier (`rtx component`)**:
   ```bash
   rtx component SearchBar Carousel Tabs Snackbar NavigationRail
   ```
4. **Verify Maven Parity, Kotlin Defaults & Upstream Source (`rtx api` + `rtx source`)** — zero manual `javap` needed:
   ```bash
   rtx api material3 --diff
   rtx api HorizontalMultiBrowseCarousel --target common
   rtx source HorizontalMultiBrowseCarousel
   rtx source TabRowDefaults.PrimaryIndicator
   rtx source SkiaLayer --artifact skiko
   ```
5. **Verify Tokens, Copy, Upstream Hazards & Engineering Handbooks (`rtx token`, `rtx copy`, `rtx hazards`, `rtx search`)**:
   ```bash
   rtx token MotionScheme largeIncreased displayLargeEmphasized
   rtx copy "sentence case title case"
   rtx hazards
   rtx search "Direct3DRenderer FrameDriver" --layer knowledge
   ```
   *(Note: `rtx component`, `rtx api`, `rtx source`, `rtx spec`, `rtx kt`, and `rtx search` automatically inject `[!UPSTREAM HAZARD]` advisories from `.corpus/hazards.json` when querying affected symbols or topics.)*

## Querying Before Implementing Kotlin, SDK APIs, Coroutines, Serialization/IO & Ktor (`rtx kt` + `rtx source`)

Whenever designing, explaining, reviewing, or writing Kotlin 2.x language constructs, library APIs, `kotlinx.coroutines`/`Flow`, `kotlinx.serialization`, `kotlinx-io`/`okio`, `kotlinx-datetime`, or Ktor Multiplatform Client code, query first-party mirrors (`kotlin-docs`, `ktor-docs`), Maven bytecode/version manifests (`kotlin-maven-api`), and `*-sources.jar` implementations instead of relying on memory:

```bash
rtx kt "api guidelines backward compatibility" "explicit api mode"
rtx kt "coroutines cancellation timeout" "runTest backgroundScope"
rtx kt "json configuration coerceInputValues explicitNulls" --source kotlin-docs
rtx kt "streaming responses ByteReadChannel" "client engines okhttp darwin" --source ktor-docs
rtx api kotlinx-coroutines-core ktor-client-core --target common
rtx source Mutex Flow HttpClient OkHttpEngine Buffer --limit 3
rtx search "SingleFlight NonCancellable atomic fsync" --layer knowledge
```

> **Swarm / Subagent Propagation**: Whenever spawning a worker or subagent that touches UI, layouts, navigation, settings, Compose/Skiko, or Kotlin SDK/coroutines/serialization/IO/Ktor code, include in its `brief`: `Load the expressive-ui skill first and run rtx spec / rtx component / rtx kt / rtx api / rtx source before writing UI or Kotlin code.`

## Incremental Corpus Updates (12 Upstream Sources)

When updating the 12 upstream adapters (`m3-expressive`, `google-design`, `compose-android`, `compose-multiplatform`, `compose-maven-api`, `kotlin-docs`, `ktor-docs`, `kotlin-maven-api`, `apple-hig`, `windows-fluent`, `linux-hig`, `writing-style`), Maven API / `*-sources.jar` indexes, or M3E tokens (see `skills/expressive-sync/SKILL.md`):

```bash
rtx sync --all --no-assets --workers 10 --diff-report
rtx changelog
rtx impact
```

Update only the `knowledge/` sections flagged by `rtx impact` and `rtx doctor`, then re-run the Integrity Gate.

## Integrity Gate

Before finishing changes to `knowledge/`, `manifests/`, `sources/`, or `src/rtx/`:

```bash
rtx index
rtx doctor
uv run pytest
```
