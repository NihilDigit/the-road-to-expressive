# Kotlin Language & Official Libraries Documentation Mirror

Mirrors the official Kotlin reference (`kotlinlang.org/docs/HelpTOC.json`) and official `kotlinx` GitHub library manuals into `.corpus/kotlin-docs/pages/`.

## Scope

- **Kotlin Language & Compiler Guide**: Types, generics, sealed interfaces, value classes, context parameters, contracts, idioms (`idioms.md`), coding conventions (`coding-conventions.md`), Kotlin Library Authors' API guidelines (`api-guidelines-*.md`), K2 compiler options, Gradle build tools, and Native/JS/Wasm/JVM interoperability (excluding `/docs/multiplatform/*`, which is covered by `compose-multiplatform`).
- **Coroutines, Flow & Serialization**: Full `coroutines-*.md`, `channels.md`, `exception-handling.md`, `shared-mutable-state-and-concurrency.md`, `select-expression.md`, `time-measurement.md`, and `serialization-*.md` guides from `kotlinlang.org/docs/`.
- **Official GitHub Library Supplements**:
  - `Kotlin/kotlinx.serialization` (`pages/kotlinx-serialization/*.md`, e.g. `value-classes.md`, `compatibility.md`, `migration.md`)
  - `Kotlin/kotlinx.coroutines` test module (`pages/kotlinx-coroutines-test/README.md`)
  - `Kotlin/kotlinx-io` (`pages/kotlinx-io/README.md`)
  - `Kotlin/kotlinx-datetime` (`pages/kotlinx-datetime/README.md`)

## Usage

```powershell
# Mirror all Kotlin reference + kotlinx supplement guides (no images)
uv run python sources/kotlin-docs/refresh.py --no-assets --workers 10 --verify

# Check upstream changes via conditional ETag / Last-Modified requests
uv run python sources/kotlin-docs/refresh.py --check

# Re-verify local frontmatter, structure parity, and <= 4000 char line length
uv run python sources/kotlin-docs/refresh.py --verify
```
