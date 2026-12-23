---
name: expressive-ui
description: "Query the local Road to Expressive corpus via bare `rtx` commands (`rtx spec`, `rtx component`, `rtx kt`, `rtx api`, `rtx source`, `rtx hazards`, `rtx token`, `rtx copy`, `rtx search`) for Material 3 Expressive official design specs & tokens, Android Core Platform guides (`android-platform`: Components/IPC, Background Work, Performance/ANR, Architecture/Lifecycle, Core Views), Kotlin 2.x language idioms & Library Authors' API Guidelines, `kotlinx.coroutines`/`Flow` structured concurrency, `kotlinx.serialization`, `kotlinx-io`/`okio` streaming, Ktor Multiplatform Client (`OkHttp`/`Darwin`), source-verified upstream Compose/M3/Skiko hazards, cached `*-sources.jar` Kotlin source & default parameters, Gradle Compose BOM / KMP build engineering, Skiko GPU interop (`Direct3DRenderer`, `FrameDriver`), cross-platform HIG, and UX writing / AP Style rules. Use whenever designing, explaining, reviewing, upgrading, or implementing Compose UI, Android Core Platform components, Kotlin SDKs/APIs, coroutines, serialization/IO, Ktor clients, Gradle KMP dependencies, desktop/iOS runtime interop, adaptive layouts, design tokens, or UI copy."
---

# Expressive UI & Kotlin Multiplatform Corpus Skill (`rtx`)

Use this skill as the **single authoritative Source-of-Truth (SoT) gate** before designing, explaining, reviewing, or writing **any** Material 3 Expressive / Compose Multiplatform UI **or** Kotlin 2.x language, SDK API, `kotlinx.coroutines`/`Flow`, `kotlinx.serialization`, `kotlinx-io`/`okio`, `kotlinx-datetime`, and Ktor Multiplatform Client code. Ground every decision in live local upstream mirrors (`.corpus/`), cached Maven `*-sources.jar` implementations, bytecode parity manifests, and verified design tokens—never guess or paraphrase from memory.

> **CLI Invocation**: `rtx` is installed globally on `PATH` (via `uv tool install --editable . --force`) and resolves the corpus automatically from any workspace directory. Run bare `rtx ...` commands directly!
> *(Fallback if `rtx` is not globally installed on `PATH`: `uv run --project <path-to-the-road-to-expressive> rtx ...`)*

---

## Gate A: Mandatory UI Design-First Gate (3-Step Pre-Design Reading Funnel)

**Before proposing a UI plan, choosing a widget, or custom-drawing ANY UI component**, you MUST walk this 3-step funnel using live upstream specs from `.corpus/`:

### Step 1 — Screen Skeleton & Canonical Layouts (`rtx spec`)

Before picking any component, read the official layout, breakpoint, scaffold, and canonical multi-pane structure:

```bash
rtx spec "canonical layouts"
rtx spec "desktop scaffold breakpoints"
```

This pulls noise-stripped upstream sections directly from `m3-expressive` (`foundations/layout/canonical-examples.md` [List-Detail, Supporting Pane, Feed], `scaffold.md`, `breakpoints.md`, `desktop.md`), `compose-android` (`across-form-factors.md`), and `apple-hig` (`layout.md`).

### Step 2 — Cross-Component Emphasis & Task Patterns (`rtx spec`)

Before committing to a component class, read the **cross-component comparison & pattern pages** so you pick the right visual weight, modality, and single canonical entry point:

```bash
# Action emphasis ladder (FAB vs Filled vs Tonal vs Outlined vs lightweight Text/IconButton):
rtx spec "button emphasis"

# Selection & filtering (Checkbox vs Switch vs Radio vs Chip vs ToggleButton vs Menu):
rtx spec "selection filtering"

# Modality & transient feedback (Snackbar vs Sheet vs Dialog — NEVER custom-draw fake Toasts!):
rtx spec "transient feedback snackbar dialog"

# Mutually exclusive navigation chrome & single canonical entry point:
rtx spec "navigation bar rail toolbar duplicate"

# Search entry points & docked vs full-screen focused search:
rtx spec "search bar docked fullscreen"

# Domain patterns (Media / Settings / Inputs & Drag-and-Drop / Loading):
rtx spec "video player fullscreen immersive"
rtx spec "settings page organization"
rtx spec "inputs gestures drag drop"
rtx spec "loading progress"
```

Key design guardrails verified from upstream specs:
- **Never custom-draw a fake Toast overlay** when standard `Snackbar` / `SnackbarHost` exists.
- **Check emphasis weight** before using heavy `ButtonGroup` / filled pills where lightweight text/icon/chip controls fit better.
- **Verify single canonical entry points**: never show `NavigationRail` and `ShortNavigationBar` simultaneously or paint duplicate visible buttons for the same action on one screen.

### Step 3 — Specific Component Variants & Official Do/Don'ts (`rtx component`)

Once you have candidate components, read their **lossless official M3 Expressive dossier** (`Overview & Variants`, `Usage`, `Official Do & Don't Rules`, `Adaptive Design & Placement`, `Behavior`), **Desktop & Mobile HIG counterparts**, **key tokens**, and **Kotlin signatures with default parameters** in one batch call:

```bash
rtx component SearchBar Carousel Tabs Snackbar NavigationRail
rtx component FloatingToolbar ButtonGroup SplitButtonLayout
```

---

## Gate B: Mandatory Kotlin & Ecosystem SoT Gate (`rtx kt` + `rtx api` + `rtx source` + `rtx hazards`)

**Whenever designing, explaining, reviewing, refactoring, or writing Kotlin 2.x language constructs, SDK/library APIs, `kotlinx.coroutines`/`Flow`, `kotlinx.serialization`, `kotlinx-io`/`okio`, `kotlinx-datetime`, or Ktor Multiplatform Client code**, you MUST query first-party documentation mirrors (`kotlin-docs`, `ktor-docs`), synthesized `07-kotlin-and-ecosystem/` handbooks, and cached `*-sources.jar` implementations (`kotlin-maven-api`) **before** writing code or giving architectural advice—never rely on secondhand memory!

### 1. Read Official Kotlin, Coroutines, Serialization, IO & Ktor Guides (`rtx kt`)

`rtx kt` extracts noise-free official reference sections **with complete runnable Kotlin code blocks intact** across `kotlin-docs` (377 pages, including official `kotlinx-coroutines-test`, `kotlinx-io`, `kotlinx-datetime`, and `kotlinx-serialization` manuals), `ktor-docs` (52 client & multiplatform pages), and `compose-multiplatform`:

```bash
# Kotlin 2.x language idioms, value classes, guard conditions, context parameters, time & UUIDs:
rtx kt "coding conventions" "scope functions" "when guard conditions"
rtx kt "inline value classes" "context parameters" "time measurement Instant" "uuids"

# Official Kotlin Library Authors' API Guidelines (explicitApi, compatibility, mental complexity):
rtx kt "api guidelines backward compatibility" "api guidelines simplicity explicit api"
rtx kt "api guidelines predictability" "api guidelines minimizing mental complexity"

# Structured concurrency, cancellation hygiene, Flow/StateFlow/Channel & deterministic runTest:
rtx kt "coroutines cancellation NonCancellable" "shared mutable state Mutex"
rtx kt "coroutines flow stateIn buffer conflate" "runTest backgroundScope StandardTestDispatcher"

# kotlinx.serialization, kotlinx-io & Ktor Multiplatform Client (OkHttp, Darwin, streaming):
rtx kt "json configuration coerceInputValues explicitNulls" "serialization polymorphism" --source kotlin-docs
rtx kt "kotlinx-io Buffer Source Sink" --source kotlin-docs
rtx kt "client engines okhttp darwin" "streaming responses ByteReadChannel" "io interoperability" --source ktor-docs
```

### 2. Cross-Check Synthesized Kotlin Ecosystem Engineering Handbooks (`rtx search --layer knowledge`)

Query Layer 3 `knowledge/07-kotlin-and-ecosystem/` handbooks for production multiplatform patterns and subtle failure modes:

```bash
rtx search "sealed interface Transition explicitApi data class binary compatibility" --layer knowledge
rtx search "CancellationException runCatching SingleFlight NonCancellable Mutex" --layer knowledge
rtx search "readByteArray EOFException atomic fsync OkHttp ConnectionPool Darwin URLCache" --layer knowledge
```

Key non-negotiable Kotlin & KMP guardrails verified in `07-kotlin-and-ecosystem/`:
- **Library API Evolution:** Enable `explicitApi()`; avoid `public data class` on published SDK boundaries (positional `componentN()` and `copy$default` break binary compatibility on field additions).
- **Cancellation Discipline:** Never subclass `CancellationException` for domain/protocol errors, never swallow `CancellationException` inside `runCatching`, and wrap only bounded suspending cleanup in `withContext(NonCancellable)`.
- **Concurrency Primitives:** `kotlinx.coroutines.sync.Mutex` is strictly **non-reentrant** (nested `withLock` deadlocks!); isolate Single-Flight shared `Deferred` lifecycles so one cancelled waiter never aborts surviving waiters.
- **Streaming I/O & Ktor:** `Source.readByteArray(byteCount)` throws `EOFException` on short tail reads (use `readAtMostTo` / `transferTo`); allocate `OkHttpClient` `ConnectionPool` and `Dispatcher` **outside** Ktor's `engine { config {} }` (`preconfigured = sharedOkHttp`); use `prepareGet(url).execute { ... }` instead of `client.get(url)` for large streams; never add `slf4j-simple` to `commonMain`/`jvmMain` of a library.

---

## CRITICAL: Swarm & Subagent Propagation Rule

> **Subagents and Swarm workers start with a blank context and will NOT load `expressive-ui` on their own when handed a concrete file list.**
>
> Whenever you (as a Coordinator or Parent Agent) spawn **ANY** worker or subagent that designs, audits, or implements UI, layouts, navigation, player controls, settings, design tokens, Skiko/Compose code, **or** Kotlin SDKs, coroutines/Flow, serialization, streaming I/O, or Ktor client code, you **MUST** include this exact instruction in its `brief`:
>
> ```text
> Load the expressive-ui skill first and run rtx spec / rtx component / rtx kt / rtx api / rtx source before writing UI or Kotlin code.
> ```

---

## Zero `javap` Needed: Inspect Exact Kotlin Defaults & Upstream Source (`rtx api` + `rtx source`)

Never manually glob `.gradle/caches` with `javap` or guess experimental annotations, default parameter values, or internal Compose/Skiko/Kotlin/Ktor behavior from memory!

### 1. Check Parity, Opt-Ins & Kotlin Default Parameters (`rtx api`)

```bash
# Check latest alpha/beta/rc/stable Maven versions and AndroidX vs CMP parity deltas
rtx api material3 --diff

# Batch-query Compose or Kotlin ecosystem symbols across targets (common, jvm, android, desktop, ios, native)
rtx api HorizontalMultiBrowseCarousel WideNavigationRail ButtonGroup --target common
rtx api kotlinx-coroutines-core ktor-client-core kotlinx-io-core --target common
rtx api ktor-client-darwin --target ios
```

Key checks before writing Kotlin/Compose code:
- Inspect the `kotlin:` declaration lines for exact **default parameter expressions** (e.g., `flingBehavior = CarouselDefaults.singleAdvanceFlingBehavior(state = state)`).
- Confirm whether the symbol requires `@OptIn(ExperimentalMaterial3ExpressiveApi::class)` or `@OptIn(ExperimentalMaterial3Api::class)` (or whether `kotlin.uuid.Uuid` / `kotlin.time.Instant` / M3E symbols have already graduated to Stable!).
- Compare `androidx:` vs `cmp:` and `--target ios` / `--target jvm` signatures to prevent desktop/iOS compilation failures.

### 2. Read Exact Upstream Kotlin KDoc & Implementation (`rtx source`)

`rtx source` opens the locally cached Maven `*-sources.jar` archives across **both** `compose-maven-api` (`material3`, `foundation`, `ui`, `adaptive`, `navigation3`, `skiko`) and `kotlin-maven-api` (`kt-stdlib`, `coroutines-core`, `coroutines-test`, `serialization-core`, `serialization-json`, `kotlinx-io`, `kotlinx-datetime`, `ktor-client-core`, `ktor-client-okhttp`, `ktor-client-darwin`, `okio`, `okhttp`) and prints exact line-numbered KDoc + Kotlin/Java implementation:

```bash
rtx source HorizontalMultiBrowseCarousel
rtx source TabRowDefaults.PrimaryIndicator
rtx source SkiaLayer --artifact skiko
rtx source Mutex --artifact coroutines-core
rtx source OkHttpEngine --artifact ktor-client-okhttp
rtx source DarwinClientEngineConfig --artifact ktor-client-darwin
rtx source Buffer.readAtMostTo --artifact kotlinx-io
```

Use `--artifact <filter>`, `--context-lines N`, `--limit N`, `--max-lines N`, or `--json` when needed.

### 3. Source-Verified Upstream Hazards & Automatic Advisories (`rtx hazards`)

During `rtx index` and `rtx sync`, deterministic probes scan the cached `*-sources.jar` files and record active/resolved upstream bugs and reflection ABI contracts in `.corpus/hazards.json` (auto-expiring to `resolved` when an upstream upgrade fixes the bug).

- **Automatic Query-Time Injection**: `rtx component`, `rtx api`, `rtx source`, `rtx spec`, `rtx kt`, and `rtx search` automatically append a `[!UPSTREAM HAZARD]` advisory block (and `"hazards": [...]` in `--json`) whenever a queried component, symbol, or topic matches an active hazard — zero false positives on unaffected symbols.
- **Explicit Audit**: Inspect all active or resolved hazards, source evidence, and safe workarounds at any time:

```bash
rtx hazards                 # Active upstream hazards only
rtx hazards --all           # Include resolved hazards verified as fixed in current jars
rtx hazards --severity high # Filter by severity (critical, high, medium, low, info)
rtx hazards --json          # Structured JSON output
```

---

## Tokens, Knowledge Handbooks, Runtime Interop & UX Copy

### Query M3 Expressive Design Tokens (`rtx token`)

```bash
rtx token MotionScheme largeIncreased displayLargeEmphasized
rtx token largeIncreased --category shape
rtx token Emphasized --category typography
rtx token surfaceContainer --category color
```

### Search Curated Engineering Handbooks & Mirrors (`rtx search`)

Prefer curated `knowledge/` handbooks for Gradle BOM & KMP build performance, Skiko `Direct3DRenderer` / `FrameDriver` native GPU interop, ProGuard / JDK AOT rules, multi-input engineering, and Kotlin/Coroutines/Serialization/IO/Ktor patterns:

```bash
rtx search "Direct3DRenderer FrameDriver" --layer knowledge
rtx search "compose-bom dual-target ProGuard AOT" --layer knowledge
rtx search "Gradle daemon ParallelGC configuration cache" --layer knowledge
rtx search "WindowSizeClass compact height landscape" --layer knowledge
rtx search "Navigation 3 NavDisplay backstack" --layer mirror --source compose-android
rtx search "Handler Looper Binder" --source android-platform
rtx search "WorkManager foreground service ANR" --source android-platform
```

### Query UX Writing & AP Style Rules (`rtx copy`)

```bash
rtx copy "sentence case title case"
rtx copy "error message recovery"
rtx copy "numerals dates tabular"
rtx copy "destructive button confirmation"
```

---

## Corpus Freshness & Verification

Check corpus status and tracked Maven versions across all 13 sources at any time:

```bash
rtx status
```

If `.corpus/index.db` or `source-index.json` needs rebuilding or verifying:

```bash
rtx index
rtx doctor
```

Add `--json` to any query subcommand when structured output is easier to parse.
