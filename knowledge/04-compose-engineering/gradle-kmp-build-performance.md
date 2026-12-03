# Gradle 9 & KMP / Compose Multiplatform Build Performance Engineering

> **Scope:** Cross-platform build performance diagnostics, Gradle 9 Daemon & memory budgeting, Configuration Cache & Build Cache hygiene, dual-JDK toolchain isolation, KSP/UI module boundaries, and zero-daemon-lock desktop launching for Kotlin Multiplatform + Compose Multiplatform projects (Android + Desktop JVM + iOS).

---

## 1. Daemon Lifecycle, JVM Memory Budgeting, and ParallelGC

### 1.1 Unify `org.gradle.jvmargs` and `kotlin.daemon.jvmargs` Across Projects
Gradle only reuses an existing Daemon when **Java home, Gradle version, and every JVM flag match verbatim**. Divergent `gradle.properties` across repositories (e.g., `-Xmx2g` in one repo, `-Xmx4g` in another, `-Xmx6g` globally) causes constant `incompatible Daemons could not be reused` cold starts.

Recommended baseline for 32 GB developer workstations (Windows / macOS / Linux):

```properties
# Throughput-oriented ParallelGC outperforms low-latency G1GC for compiler batch workloads
# while keeping resident memory compact. Staggered -Xms allows OS RAM reclamation when idle.
org.gradle.jvmargs=-Xmx4g -Xms512m -XX:MaxMetaspaceSize=1g -XX:+UseParallelGC -Dfile.encoding=UTF-8
kotlin.daemon.jvmargs=-Xmx3g -Xms256m -XX:MaxMetaspaceSize=1g -XX:+UseParallelGC

org.gradle.parallel=true
org.gradle.caching=true
org.gradle.configuration-cache=true
org.gradle.tooling.parallel=true
kotlin.incremental=true
ksp.ic.in-memory.enable=true
```

**Why `-Xmx4g` + `-Xmx3g` instead of `-Xmx6g` + `-Xmx6g`:**
A single Gradle + Kotlin Daemon pair at 6 GB + 6 GB reserves up to 12 GB. When an IDE sync or a second target/worktree spawns another pair, a 32 GB Windows host hits heavy pagefile swap thrashing, turning a 30 s incremental compile into a 6–12 minute stall.

### 1.2 Never Mix Dual-JDK Targets in One Gradle Invocation
Many CMP apps compile **Android** under the host JDK 21 (AGP / Robolectric) while compiling **Desktop** under a **JDK 25 Toolchain** (required for stable FFM `java.lang.foreign` and JDK 25 AOT caches).
- Invoking `./gradlew :shared:compileKotlinDesktop :shared:compileAndroidMain` in a **single command** forces Gradle to spin up **two separate Kotlin Daemons simultaneously** (one on JDK 25, one on JDK 21) inside the same build, doubling peak RAM and triggering GC contention.
- **Rule:** Keep Desktop and Android compilations in separate commands, and run only the active preview target during UI iteration.

### 1.3 Agent / Job-Object Cold-Start Hazard on Windows
Subprocess runners that attach a Windows Job Object with `KILL_ON_JOB_CLOSE` terminate both the Gradle Daemon and Kotlin Daemon the millisecond `./gradlew` exits, forcing 100% cold JIT starts on every command (and risking `DaemonCrashedException` when another build shares the Kotlin Daemon).
- Keeping one **idle external Daemon** alive in a normal user terminal (with identical `JAVA_HOME` and `gradle.properties`) allows automated CLI runs to reuse a warm JVM.
- Exclude `.gradle`, `.konan`, repository roots, and worktree directories from Windows Defender real-time scanning to avoid 30%–50% I/O overhead on incremental `.class` / `.klib` writes.

---

## 2. Decoupling Desktop UI Preview from Gradle Daemon Locks

Running `./gradlew :desktopApp:run` executes a blocking `JavaExec` task that marks the Gradle Daemon **`busy` for the entire lifetime of the application window**. Any concurrent compile or test invocation is forced to spawn a second cold Daemon.

### Recommended Pattern: `prepareDevLaunch` (`@argfile`) + Direct JVM Launch
1. Register a lightweight, Configuration-Cache-safe task (`WriteDevLaunchArgsTask`) that writes:
   - `build/dev-launch/java-exec.txt`: resolved JDK 25 `java` executable path from `javaToolchains.launcherFor { ... }`.
   - `build/dev-launch/<app>.args`: standard Java `@argfile` containing JVM flags (`--enable-native-access=ALL-UNNAMED`, `-XX:+ExplicitGCInvokesConcurrent`, `-Dcompose.application.resources.dir=...`), `-cp <runtimeClasspath>`, and `mainClass`.
2. Launch via a thin shell script (`scripts/run-desktop.ps1`):
   - Runs `./gradlew :desktopApp:prepareDevLaunch` (or skips Gradle completely with `-NoBuild` for 1–2 s cold restarts).
   - Executes `& $javaExec "@$argsFile"` directly in the user's real desktop session.
   - **Result:** Zero Gradle Daemons stay locked while the app window is open.

For pure Compose UI iteration without process restarts, **Compose Hot Reload** (bundled in CMP 1.10+, running on JBR 25 with DCEVM) provides state-preserving class redefinition via `hotRun*` tasks when the project does not require Azul-only packaging behavior during UI tweaks.

---

## 3. Configuration Cache & Gradle 9 Isolated Projects Hygiene

Empirical pitfalls that silently break `org.gradle.configuration-cache=true` or slash its hit rate:

| Anti-Pattern | Failure Mode | Fix |
| --- | --- | --- |
| `rootProject.allprojects { tasks.matching { ... }.configureEach { doFirst { ... } } }` | Violates project isolation and captures script `this` | Scope task configuration to the owning subproject and capture only local `val`s inside `doFirst`/`doLast` |
| `tasks.withType<Test> { systemProperty("k", otherTask.get().destinationDir) }` | Eager task realization + CC violation | Use `tasks.withType<Test>().configureEach` + `jvmArgumentProviders.add(CommandLineArgumentProvider { ... })` |
| Top-level `System.getenv(...)` or `file(...).readText()` in `build.gradle.kts` | Undeclared CC input or invalidation | Use `providers.environmentVariable(...)` and `providers.fileContents(...)` |
| Varying `--tests com.example.FooTest` on every run | CC key includes full CLI args; each unique test filter misses cache and pays serialization cost | Expected Gradle behavior; keep configuration phase cheap by eliminating eager work and unused targets |
| Top-level `val` / `fun` referenced inside `doFirst` / `doLast` | Serializes entire script class | Copy required `File` / `String` / `Boolean` into local `val`s before `doFirst` / `doLast` |

---

## 4. KMP & Compose Multiplatform Task-Graph Trimming

### 4.1 Skip Unbuildable iOS Targets on Non-macOS Hosts
Registering `iosArm64()` / `iosSimulatorArm64()` and Native `cinterops` unconditionally on Windows/Linux hosts forces KGP to build Native source sets, configurations, and cross-compilation checks on every configuration pass.

Gate iOS targets with a host-aware property (defaulting to `true` on macOS so CI `ios-ipa` workflows stay unchanged):

```kotlin
val enableIosTargets = providers.gradleProperty("app.enableIos")
    .map { it.toBoolean() }
    .orElse(System.getProperty("os.name").startsWith("Mac", ignoreCase = true))
    .get()
```

Also set in `gradle.properties`:
```properties
kotlin.native.ignoreDisabledTargets=true
kotlin.native.enableKlibsCrossCompilation=false
```

### 4.2 Disable Redundant Compose Compatibility Checks
When AndroidX and CMP artifact versions are intentionally pinned in `gradle/libs.versions.toml`, `checkDesktopMainComposeLibrariesCompatibility` runs uncached on nearly every build. Disable it per Compose module:

```kotlin
compose {
    dependencyCompatibility {
        enabled = false
    }
}
```

### 4.3 Gate Android ABI Splits to Release Builds
Leaving `splits { abi { isEnable = true } }` unconditionally enabled generates 4 APK variant graphs (`arm64-v8a`, `armeabi-v7a`, `x86_64`, universal) even for local debug compiles:

```kotlin
val isReleaseTaskRequested = gradle.startParameter.taskNames.any {
    it.contains("Release", ignoreCase = true)
}
val enableAbiSplits = providers.gradleProperty("app.enableAbiSplits")
    .map { it.toBoolean() }
    .orElse(isReleaseTaskRequested)
```

### 4.4 Remove Unused KSP Plugins & Decouple UI from KSP Modules
- **Zero-processor KSP tax:** Applying `com.google.devtools.ksp` to a module with no `ksp(...)` dependencies still schedules `kspDebugKotlin` / `kspKotlinDesktop` before Kotlin compilation. Remove the plugin wherever unused.
- **UI + Room KSP monolith penalty:** Placing all Compose UI inside the same `:shared` module that runs Room KSP causes every single-line UI edit to re-trigger KSP scanning across the entire module before Kotlin compilation. Splitting UI into a KSP-free `:ui` module typically cuts single-target desktop UI iteration times by **3x–4x**.
