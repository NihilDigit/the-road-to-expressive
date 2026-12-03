# Kotlin 2.x & Multiplatform Ecosystem Bytecode + Source Inspector

Live Maven Central version tracker, Gradle `.module` variant resolver (`common`, `jvm`, `ios`), OpenJDK `javap` bytecode surface extractor, and pure-Python `*-sources.jar` declaration & default-parameter indexer (`rtx.kotlin_parser`) across the 12 core Kotlin Multiplatform libraries.

## Tracked Coordinates

| Artifact Key | Maven Coordinate | Platforms Indexed (`*-sources.jar`) | Surface Extraction |
| --- | --- | --- | --- |
| `kt-stdlib` | `org.jetbrains.kotlin:kotlin-stdlib` | `common`, `jvm` | `javap` + Kotlin sources |
| `coroutines-core` | `org.jetbrains.kotlinx:kotlinx-coroutines-core` | `common`, `jvm`, `ios` | `javap` + Kotlin sources |
| `coroutines-test` | `org.jetbrains.kotlinx:kotlinx-coroutines-test` | `common`, `jvm` | `javap` + Kotlin sources |
| `serialization-core` | `org.jetbrains.kotlinx:kotlinx-serialization-core` | `common`, `jvm` | `javap` + Kotlin sources |
| `serialization-json` | `org.jetbrains.kotlinx:kotlinx-serialization-json` | `common`, `jvm` | `javap` + Kotlin sources |
| `kotlinx-io` | `org.jetbrains.kotlinx:kotlinx-io-core` | `common`, `jvm`, `ios` | `javap` + Kotlin sources |
| `kotlinx-datetime` | `org.jetbrains.kotlinx:kotlinx-datetime` | `common`, `jvm` (`-compat` filtered) | `javap` + Kotlin sources |
| `ktor-client-core` | `io.ktor:ktor-client-core` | `common`, `jvm`, `ios` | `javap` + Kotlin sources |
| `ktor-client-okhttp` | `io.ktor:ktor-client-okhttp` | `common`, `jvm` | `javap` + Kotlin sources |
| `ktor-client-darwin` | `io.ktor:ktor-client-darwin` | `common`, `ios` | Pure-Kotlin source surface (`rtx.kotlin_parser`) |
| `okio` | `com.squareup.okio:okio` | `common`, `jvm` | `javap` + Kotlin sources |
| `okhttp` | `com.squareup.okhttp3:okhttp` | `common`, `jvm` (5.x KMP `.module`) | `javap` + Kotlin sources |

## What It Produces

- `manifests/api/kotlin-versions.json` — Live latest `stable`, `rc`, `beta`, `alpha`, and `dev` versions across Maven Central (`https://repo1.maven.org/maven2`) plus resolved Gradle `.module` variant URLs (`jvmApiElements`, `metadataSourcesElements`, `jvmSourcesElements`, `iosArm64SourcesElements`).
- `manifests/api/kotlin-ecosystem-surface.json` — Curated high-value public API surface (`<= 4 MB`), `@Experimental*` / `@OptIn` annotations, Kotlin default-parameter signatures (`kotlin_defaults_signature` / `kotlin_defaults_signatures`), and iOS `ktor-client-darwin` source-extracted declarations consumed by `rtx index` and `rtx api`.
- `.corpus/kotlin-maven-api/jars/` — Cached JVM `.jar` binaries resolved from Gradle `.module` metadata.
- `.corpus/kotlin-maven-api/sources/` — Cached `common`, `jvm`, and `ios` (`iosArm64`) `*-sources.jar` archives.
- `.corpus/kotlin-maven-api/source-index.json` — Full pure-Python Kotlin/Java declaration index (`source_id: "kotlin-maven-api"`) mapping all `public` and `internal` declarations to exact `jar_name`, `platform`, `entry_path`, `kdoc_start_line`/`start_line`/`end_line`, Kotlin signature, and KDoc for `rtx source`.
- `.corpus/kotlin-maven-api/pages/` — Markdown reference pages (`INDEX.md`, `versions.md`, `ecosystem-api-reference.md`) with `PageMetadata` frontmatter and lines `<= 4000` chars.
- `manifests/sources/kotlin-maven-api.json` — Committed source manifest summary.

## Usage

```powershell
# Check upstream Maven Central versions & resolved .module variants
uv run python sources/kotlin-maven-api/refresh.py --check

# Full sync + bytecode inspection + multi-platform *-sources.jar indexing
uv run python sources/kotlin-maven-api/refresh.py --no-assets --workers 6

# Verify generated JSON manifests (<= 4 MB surface), *-sources.jar spot-checks & Markdown line lengths
uv run python sources/kotlin-maven-api/refresh.py --verify
```
