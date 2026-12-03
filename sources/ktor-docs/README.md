# Ktor Client & Multiplatform Documentation Mirror

Mirrors the official Ktor documentation (`ktor.io/docs/HelpTOC.json`) into `.corpus/ktor-docs/pages/`.

## Scope

- **Ktor Client**: Multiplatform setup, engines (`CIO`, `OkHttp`, `Darwin`, `WinHttp`, `Curl`, `Js`, `Android`, `Java`), requests/responses, streaming & `ByteReadChannel`, timeouts, retries, content negotiation & serialization, authentication, cookies, caching, logging, WebSockets, SSE, WebRTC, and `MockEngine` testing.
- **Multiplatform & I/O**: Kotlin Multiplatform full-stack & Kotlin RPC integrations, `kotlinx-io` interoperability (`io-interoperability.md`), release changelogs, migration guides, and FAQ.
- **Server Exclusion by Default**: Ktor Server branches are excluded by default so homonymous server plugin pages do not collide with client search queries; pass `--include-server` to mirror server guides as well.

## Usage

```powershell
# Mirror Ktor Client & Multiplatform guides (no images)
uv run python sources/ktor-docs/refresh.py --no-assets --workers 10 --verify

# Include Ktor Server branches as well
uv run python sources/ktor-docs/refresh.py --include-server --no-assets --workers 10

# Check upstream changes via conditional ETag / Last-Modified requests
uv run python sources/ktor-docs/refresh.py --check

# Re-verify local frontmatter, structure parity, and <= 4000 char line length
uv run python sources/ktor-docs/refresh.py --verify
```
