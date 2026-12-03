# Serialization, Zero-Copy Streaming I/O, and Ktor Multiplatform Client

> **Scope:** Production `kotlinx.serialization` schema evolution (`Json` configuration, asymmetry pitfalls, forward-compatible enums, polymorphic discriminators, DTO-to-domain boundaries), `kotlinx-io` and `okio` segment-pooled streaming (`Buffer` / `Source` / `Sink`, `EOFException` short-read prevention, OOM-free chunk pipelines, crash-safe atomic file persistence), and Ktor Multiplatform `HttpClient` engineering (`OkHttp` `ConnectionPool`/`Dispatcher` sharing, iOS `Darwin` `NSURLCache` & `NSError` mapping, `prepareGet().execute {}` streaming, `ResponseBody` ownership handoff, and KMP library dependency/SLF4J hygiene).  
> **Sources:** Verified against [Serialization Overview](../../.corpus/kotlin-docs/pages/serialization.md), [Customize the Json Instance](../../.corpus/kotlin-docs/pages/serialization-json-configuration.md), [Polymorphism](../../.corpus/kotlin-docs/pages/serialization-polymorphism.md), [Custom Serializers](../../.corpus/kotlin-docs/pages/serialization-create-and-use-serializers.md), [JSON IO Sources](../../.corpus/kotlin-docs/pages/serialization-json-io-sources.md), [Value Classes Serialization](../../.corpus/kotlin-docs/pages/kotlinx-serialization/value-classes.md), [Serialization Compatibility](../../.corpus/kotlin-docs/pages/kotlinx-serialization/compatibility.md), [kotlinx-io Guide](../../.corpus/kotlin-docs/pages/kotlinx-io/README.md), [Ktor Client Configuration](../../.corpus/ktor-docs/pages/client-create-and-configure.md), [Ktor Client Engines](../../.corpus/ktor-docs/pages/client-engines.md), [Receiving Responses](../../.corpus/ktor-docs/pages/client-responses.md), [Timeouts](../../.corpus/ktor-docs/pages/client-timeout.md), [Retrying Requests](../../.corpus/ktor-docs/pages/client-request-retry.md), [Content Negotiation](../../.corpus/ktor-docs/pages/client-serialization.md), [Ktor Dependencies](../../.corpus/ktor-docs/pages/client-dependencies.md), [Ktor I/O Interoperability](../../.corpus/ktor-docs/pages/io-interoperability.md), [Client Testing](../../.corpus/ktor-docs/pages/client-testing.md), and [kotlin-versions.json](../../manifests/api/kotlin-versions.json).

---

## 1. `kotlinx.serialization` Production Engineering

### 1.1 Share Immutable `Json` Instances & Know Configuration Tradeoffs

`Json { ... }` instances cache `SerialDescriptor` lookup tables internally and are 100% thread-safe ([`serialization-json-configuration.md`](../../.corpus/kotlin-docs/pages/serialization-json-configuration.md)). Instantiate **one shared `Json` instance** per wire protocol—never call `Json { ... }` inside per-request functions!

| `JsonBuilder` Flag | Default | Recommended Network DTO Setting | Subtle Pitfall / Asymmetry Hazard |
| --- | --- | --- | --- |
| **`ignoreUnknownKeys`** | `false` | **`true`** (mandatory for evolving REST/RPC APIs) | Leaving `false` crashes old clients with `SerializationException` the moment the backend adds any new JSON field. |
| **`explicitNulls`** | `true` | **`false`** on outbound request bodies where `null` means "omit field" | **Round-trip asymmetry:** If `val tier: String? = "free"` is set to `null` and encoded with `explicitNulls = false`, the key is omitted—and decodes back as `"free"` instead of `null`! Only set `= null` defaults on nullable DTO fields when `explicitNulls = false`. |
| **`encodeDefaults`** | `false` | **`false`** globally; override per field with `@EncodeDefault(EncodeDefault.Mode.ALWAYS)` when a server requires `"type": "file"` even when matching the Kotlin default | Setting `encodeDefaults = true` globally bloats every request payload and sends optional filter fields the server didn't expect. |
| **`coerceInputValues`** | `false` | **`true`** when backends occasionally send `"field": null` for non-null properties or unknown enum strings | **Only takes effect if the target Kotlin property declares a default value!** Without `= DefaultValue`, `null` or an unknown enum still throws `SerializationException`! |
| **`isLenient`** | `false` | **`false`** (enable **only** for broken legacy endpoints returning unquoted strings/keys) | Masks genuine JSON syntax corruption and relaxes RFC 8259 validation. |

### 1.2 Forward-Compatible Enum & Union Deserialization

Bare `@Serializable enum class FileKind { FILE, FOLDER }` is a **time bomb** on network responses: if the server adds `"SHORTCUT"` next month, deserializing the response crashes the entire directory listing!

Choose one of two forward-compatible patterns depending on whether unknown wire strings must survive round-trip re-serialization:

```kotlin
// Pattern A: Read-only classification (coerces unknown wire values to UNKNOWN)
// Requires `coerceInputValues = true` AND a default property value `= WireKind.UNKNOWN` on every DTO field!
@Serializable
internal enum class WireKind {
    @SerialName("drive#file") FILE,
    @SerialName("drive#folder") FOLDER,
    UNKNOWN,
}

@Serializable
internal data class FileItemDto(
    val id: String,
    val kind: WireKind = WireKind.UNKNOWN, // Mandatory default for coerceInputValues!
)

// Pattern B: Lossless round-trip preservation via custom KSerializer + sealed interface
@Serializable(with = AuditActionSerializer::class)
public sealed interface AuditAction {
    public val wireName: String
    public data object Upload : AuditAction { override val wireName: String = "upload" }
    public data object Trash : AuditAction { override val wireName: String = "trash" }
    public data class Unknown(override val wireName: String) : AuditAction
}

internal object AuditActionSerializer : KSerializer<AuditAction> {
    override val descriptor: SerialDescriptor =
        PrimitiveSerialDescriptor("dev.piko.AuditAction", PrimitiveKind.STRING)

    override fun serialize(encoder: Encoder, value: AuditAction) =
        encoder.encodeString(value.wireName)

    override fun deserialize(decoder: Decoder): AuditAction = when (val raw = decoder.decodeString()) {
        "upload" -> AuditAction.Upload
        "trash" -> AuditAction.Trash
        else -> AuditAction.Unknown(raw)
    }
}
```

### 1.3 Polymorphic Serialization Without Runtime Surprises

Per [Polymorphism](../../.corpus/kotlin-docs/pages/serialization-polymorphism.md):
1. **Closed Hierarchies (`@Serializable sealed interface`):** Always annotate every subtype with an explicit, refactoring-proof `@SerialName("...")`! Never let `kotlinx.serialization` default to the Kotlin fully qualified class name (`dev.piko.internal.dto.FooDto`)—renaming or moving an internal class silently breaks persisted local journals and wire payloads!
2. **Discriminator Collisions:** Default `classDiscriminator = "type"` fails if a subtype itself declares `val type: String`. Configure a non-colliding `classDiscriminator = "#type"` (or `@JsonClassDiscriminator` per hierarchy) and register a `defaultDeserializer` when decoding open polymorphic server events.
3. **Stream Large JSON Directly (`kotlinx-serialization-json-io` / `okio`):** For multi-megabyte JSON snapshots (such as `.piko/pinned-tabs-*.json` or full index exports), use `Json.decodeFromSource` / `Json.encodeToSink` ([`serialization-json-io-sources.md`](../../.corpus/kotlin-docs/pages/serialization-json-io-sources.md)) rather than allocating a giant intermediate `String` alongside the parsed AST.

### 1.4 Strict Wire-DTO vs. Domain-Model Boundary

**Never expose `@Serializable` wire DTOs directly to UI or business callers:**
- Wire protocols routinely encode 64-bit byte counts as strings (`"size": "10737418240"`), booleans as `0`/`1`, timestamps as nullable ISO strings, and mutually exclusive states as flat bags of nullable fields.
- Keep `*Dto` classes `internal` inside the network/storage package and map them once at the boundary into validated domain types (`FileId`, `ByteOffset`, `kotlin.time.Instant`, `sealed interface`):

```kotlin
// ❌ DON'T: Leaking weak, stringly-typed protocol quirks across the entire app
@Serializable
public data class RawTaskDto(
    val id: String? = null,
    val file_size: String? = null,
    val phase: String? = null, // "PHASE_TYPE_RUNNING", "PHASE_TYPE_ERROR", ...
    val created_time: String? = null,
)

// ✅ DO: Keep RawTaskDto `internal`; expose validated, strongly-typed domain model
public class OfflineTask internal constructor(
    public val id: TaskId,
    public val sizeBytes: Long,
    public val createdAt: Instant,
    public val phase: TaskPhase,
)
```

---

## 2. `kotlinx-io` & `okio` Zero-Copy Streaming and Atomic Persistence

Both [`kotlinx-io`](../../.corpus/kotlin-docs/pages/kotlinx-io/README.md) (`0.9.3`, underlying Ktor 3.x I/O) and `okio` (`3.18.x`, underlying OkHttp 5.x & Coil 3) share the same architectural foundation: **pooled fixed-size byte `Segment`s linked inside a `Buffer` queue** so data moves from socket -> parser -> disk with near-zero `ByteArray` copying.

### 2.1 Choosing & Bridging `kotlinx-io` vs. `okio` vs. Ktor Channels

| Boundary | Canonical Types | Zero-Copy / Adapter Bridge |
| --- | --- | --- |
| **Ktor 3.x HTTP Streaming (`commonMain`)** | `io.ktor.utils.io.ByteReadChannel` / `ByteWriteChannel` <-> `kotlinx.io.Source` / `RawSource` / `RawSink` | `channel.readRemaining(max)` -> `Source`; `channel.readTo(rawSink)`; `channel.asSource()` ([`io-interoperability.md`](../../.corpus/ktor-docs/pages/io-interoperability.md)). *(Warning: `ByteWriteChannel.asSink()` uses `runBlocking` on flush—prefer suspending `channel.writePacket` / `rawSink.asByteWriteChannel()`!)* |
| **`kotlinx-io` <-> `okio` Interop** | `kotlinx.io.RawSource`/`RawSink`/`ByteString` <-> `okio.Source`/`Sink`/`ByteString` | Use official `org.jetbrains.kotlinx:kotlinx-io-okio` adapter (`toOkioSource()`, `toKotlinxIoRawSource()`) instead of copying through `ByteArray`! |
| **Immutable Binary Blobs (Hashes, Keys, Magic Headers)** | `kotlinx.io.bytestring.ByteString` / `okio.ByteString` | **Never** store `val sha1: ByteArray` inside a `class`/`data class` (`ByteArray` is mutable and uses reference identity for `equals()`/`hashCode()`!). Always use immutable `ByteString`. |

### 2.2 The `readByteArray(byteCount)` Short-Stream `EOFException` Trap

One of the most frequent streaming bugs in `kotlinx-io` and `okio`:
- **`source.readByteArray(byteCount)`** (like `source.require(byteCount)`) demands **exact** `byteCount` bytes and **throws `EOFException`** whenever the remaining stream has fewer than `byteCount` bytes (for example, the final tail chunk of a file or an HTTP stream without `Content-Length`)!
- **`source.readByteArray()`** (no-arg) buffers the **entire remaining stream** into a single contiguous heap `ByteArray`—instant `OutOfMemoryError` on multi-hundred-MB downloads!

```kotlin
// ❌ BUG 1: Throws EOFException on the last < 64 KiB tail of the file!
val chunk = source.readByteArray(64 * 1024)

// ❌ BUG 2: Loads a 2 GB video into a single heap ByteArray -> OOM!
val allBytes = source.readByteArray()

// ✅ DO (Buffer-to-Sink zero-copy loop): Moves segment references without heap ByteArray copies!
fun copyBounded(source: kotlinx.io.RawSource, sink: kotlinx.io.RawSink, maxBytes: Long): Long {
    val buffer = kotlinx.io.Buffer()
    var total = 0L
    while (total < maxBytes) {
        val toRead = minOf(64L * 1024L, maxBytes - total)
        val read = source.readAtMostTo(buffer, toRead)
        if (read == -1L) break // Clean EOF!
        sink.write(buffer, read)
        total += read
    }
    sink.flush()
    return total
}

// ✅ DO (When feeding an API that requires a reusable scratch ByteArray, e.g., MessageDigest / Cipher):
fun sha256Hex(source: kotlinx.io.Source): String {
    val scratch = ByteArray(64 * 1024) // Allocated ONCE outside the loop!
    while (!source.exhausted()) {
        val n = source.readAtMostTo(scratch, startIndex = 0, endIndex = scratch.size)
        if (n <= 0) break
        digest.update(scratch, 0, n)
    }
    return digest.digest().toHexString()
}
```

### 2.3 Crash-Safe Atomic File Persistence (4-Part Contract)

Writing state files, token vaults, or cache manifests directly via `File(path).writeText(json)` or `SystemFileSystem.sink(target)` has two fatal failure modes:
1. **Truncated 0-Byte Corruption:** Process kill, battery pull, or disk-full mid-write truncates the existing valid file before the new payload finishes.
2. **Shared `.tmp` Race:** Two coroutines writing to a hardcoded `settings.json.tmp` simultaneously interleave bytes or fail with `NoSuchFileException` / Win32 `ERROR_SHARING_VIOLATION` when one renames out from under the other.

**Always enforce all four invariants for critical state persistence:**

1. **Per-Target Serialization (`Mutex`):** Guard concurrent in-process writers for the same destination path with a `Mutex`.
2. **Unique Sibling Temp Path in the SAME Directory:** Create `${targetName}.${Uuid.random()}.tmp` inside `target.parent`—**never** in system `/tmp` (`os.tmpdir`), which may reside on a different mount/partition (`tmpfs` vs. `ext4` / `C:` vs. `E:`), causing `ATOMIC_MOVE` to fail with `AtomicMoveNotSupportedException` (`EXDEV`)!
3. **Flush + OS `fsync` Before Rename:** Flush user-space buffers **and** force OS page-cache durability (`FileChannel.force(true)` / `FileDescriptor.sync()` on JVM/Android; `fsync` / `fcntl(F_FULLFSYNC)` on Darwin) *before* closing the temporary file, so an OS crash right after rename never exposes a 0-byte inode.
4. **Atomic Move + Orphan Cleanup:** Atomically replace `target` (`Files.move(tmp, target, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)`, falling back to `REPLACE_EXISTING` only if the underlying filesystem genuinely lacks `ATOMIC_MOVE`), and delete `tmp` in `finally` if still present:

```kotlin
// JVM / Android reference implementation (`jvmSharedMain`)
internal suspend fun writeFileAtomically(
    target: java.nio.file.Path,
    fileMutex: Mutex,
    ioDispatcher: CoroutineDispatcher = Dispatchers.IO,
    writer: (kotlinx.io.Sink) -> Unit,
) = fileMutex.withLock {
    withContext(ioDispatcher) {
        val dir = requireNotNull(target.parent) { "Target path must have a parent directory: $target" }
        java.nio.file.Files.createDirectories(dir)
        val tmp = dir.resolve(".${target.fileName}.${Uuid.random()}.tmp")
        try {
            java.nio.channels.FileChannel.open(
                tmp,
                java.nio.file.StandardOpenOption.CREATE_NEW,
                java.nio.file.StandardOpenOption.WRITE,
            ).use { channel ->
                java.nio.channels.Channels.newOutputStream(channel).asSink().buffered().let { sink ->
                    writer(sink)
                    sink.flush()
                }
                channel.force(true) // Durable fsync BEFORE closing & renaming!
            }
            try {
                java.nio.file.Files.move(
                    tmp,
                    target,
                    java.nio.file.StandardCopyOption.ATOMIC_MOVE,
                    java.nio.file.StandardCopyOption.REPLACE_EXISTING,
                )
            } catch (_: java.nio.file.AtomicMoveNotSupportedException) {
                java.nio.file.Files.move(tmp, target, java.nio.file.StandardCopyOption.REPLACE_EXISTING)
            }
        } finally {
            java.nio.file.Files.deleteIfExists(tmp)
        }
    }
}
```

---

## 3. Ktor Multiplatform Client Architecture (`3.6.x`)

### 3.1 `HttpClient` & Shared Engine Resource Lifetime

Creating `HttpClient(...)` is heavy ([`client-create-and-configure.md`](../../.corpus/ktor-docs/pages/client-create-and-configure.md), [`client-engines.md`](../../.corpus/ktor-docs/pages/client-engines.md)):
- **One Shared Transport Pool Per Process:** Construct a single underlying engine/pool and derive logical clients (e.g., authenticated API client vs. unauthenticated CDN transfer client) sharing that transport pool.
- **Close Only When Owning Scope Ends:** Only call `httpClient.close()` when tearing down the owning SDK client or test harness; if passing an externally owned `preconfigured` `OkHttpClient`, remember that closing one Ktor wrapper must not unexpectedly shut down sibling clients sharing the same `Dispatcher`!

### 3.2 CRITICAL `OkHttp` Engine Trap: `ConnectionPool` & `Dispatcher` Multiplication

In `ktor-client-okhttp` (`3.6.x` + `okhttp 5.5.x`), inspect how `OkHttpEngine` manages `OkHttpClient` instances ([`client-engines.md`](../../.corpus/ktor-docs/pages/client-engines.md), [`client-timeout.md`](../../.corpus/ktor-docs/pages/client-timeout.md)):
1. When you configure `engine { config { ... } }` *without* supplying a shared `preconfigured` `OkHttpClient` (or shared `ConnectionPool` + `Dispatcher` instantiated **outside** `config {}`), each `OkHttpClient.Builder()` allocates a **brand-new** `Dispatcher` (`ExecutorService` thread pool) and `ConnectionPool`!
2. Even within a single `HttpClient(OkHttp)`, Ktor maintains an internal LRU cache of derived `OkHttpClient` instances keyed by per-request `HttpTimeoutConfig`. If `config { connectionPool(ConnectionPool()) }` creates `ConnectionPool()` *inside* the `config {}` lambda, **every distinct per-request `timeout {}` override invokes `config {}` again and spawns a separate leaked `ConnectionPool`!**

```kotlin
// ❌ SEVERE RESOURCE LEAK: Allocating ConnectionPool / Dispatcher INSIDE `config {}`!
val brokenClient = HttpClient(OkHttp) {
    engine {
        config {
            // Re-executed whenever Ktor builds a timeout-specialized client!
            connectionPool(ConnectionPool(16, 5, TimeUnit.MINUTES))
            dispatcher(Dispatcher())
        }
    }
}

// ✅ DO: Allocate one shared base OkHttpClient (owning ONE ConnectionPool + ONE Dispatcher) OUTSIDE Ktor,
// and pass it via `preconfigured` (so `.newBuilder()` derivatives always share the exact same pools!):
val sharedOkHttp: OkHttpClient = OkHttpClient.Builder()
    .connectionPool(ConnectionPool(maxIdleConnections = 32, keepAliveDuration = 5, TimeUnit.MINUTES))
    .dispatcher(Dispatcher().apply {
        maxRequests = 128
        maxRequestsPerHost = 32
    })
    .followRedirects(true)
    .build()

fun createJvmHttpClient(baseOkHttp: OkHttpClient = sharedOkHttp): HttpClient = HttpClient(OkHttp) {
    install(HttpTimeout) {
        connectTimeoutMillis = 15_000
        socketTimeoutMillis = 30_000
    }
    engine {
        preconfigured = baseOkHttp
        config {
            // Lightweight builder flags ONLY — never instantiate pools or executors here!
            retryOnConnectionFailure(true)
        }
    }
}
```

### 3.3 iOS / macOS `Darwin` Engine (`NSURLSession`) Production Hardening

On Apple Native targets (`iosArm64`, `iosSimulatorArm64`, `macosArm64`), `ktor-client-darwin` wraps Foundation's `NSURLSession` ([`client-engines.md`](../../.corpus/ktor-docs/pages/client-engines.md)):

1. **Disable Unbounded Disk `NSURLCache` on Media / Range / Cloud Clients:**
   By default, `NSURLSessionConfiguration.defaultSessionConfiguration` attaches `NSURLCache.sharedURLCache`, which silently caches HTTP responses to the app sandbox disk and wastes memory/flash I/O on byte-range media streams or signed URLs:
   ```kotlin
   // iosMain
   fun createDarwinHttpClient(): HttpClient = HttpClient(Darwin) {
       engine {
           configureSession {
               URLCache = null // Prevent silent disk/RAM bloat on range & signed-URL traffic
               HTTPMaximumConnectionsPerHost = 16
               waitsForConnectivity = false // Fail fast into Ktor retry policy instead of hanging UI
           }
           configureRequest {
               setAllowsCellularAccess(true)
           }
       }
   }
   ```
2. **Normalize `DarwinHttpRequestException` (`NSError`) at the Transport Boundary:**
   Unlike JVM engines (which throw `java.io.IOException` subclasses), `ktor-client-darwin` wraps `NSError` in `DarwinHttpRequestException` (extending `IllegalStateException` / `IOException` depending on Ktor version, carrying `origin: NSError` with `domain == NSURLErrorDomain`). Map transient `NSURLErrorDomain` codes (`NSURLErrorTimedOut = -1001`, `NSURLErrorCannotConnectToHost = -1004`, `NSURLErrorNetworkConnectionLost = -1005`, `NSURLErrorNotConnectedToInternet = -1009`) into a unified `commonMain` `TransportException.TransientNetwork` so `HttpRequestRetry` and repository retry policies behave identically on iOS and Android/Desktop!

### 3.4 Streaming `prepareGet().execute {}` vs. Full-Body Buffering

Per [Receiving Responses — Streaming data](../../.corpus/ktor-docs/pages/client-responses.md):
- **`client.get(url)` / `client.request(url)` eagerly downloads and caches the entire HTTP response body into RAM** before returning `HttpResponse`! Using `client.get(videoUrl)` on a 500 MB stream causes immediate heap exhaustion.
- **Always use `client.prepareGet(url).execute { response -> ... }` (or `prepareRequest`)** for any payload exceeding a few hundred kilobytes, binary range reads, archive header probes, or NDJSON/SSE streams:

```kotlin
// ❌ OOM HAZARD: `client.get` buffers the entire response body in memory BEFORE returning!
val response = client.get(signedDownloadUrl)
val channel = response.bodyAsChannel() // Too late — already buffered in RAM!

// ✅ DO: Scoped streaming `prepareGet(...).execute { ... }` — streams directly from socket!
suspend fun streamRangeToSink(
    client: HttpClient,
    url: String,
    range: LongRange,
    sink: kotlinx.io.RawSink,
) {
    client.prepareGet(url) {
        header(HttpHeaders.Range, "bytes=${range.first}-${range.last}")
        // Disable total request timeout for long media downloads; keep socket idle timeout active!
        timeout {
            requestTimeoutMillis = HttpTimeoutConfig.INFINITE_TIMEOUT_MS
            socketTimeoutMillis = 30_000
        }
    }.execute { response ->
        if (response.status != HttpStatusCode.PartialContent && response.status != HttpStatusCode.OK) {
            throw HttpStatusException(response.status.value, response.bodyAsText().take(512))
        }
        val channel: ByteReadChannel = response.bodyAsChannel()
        // Consume INSIDE `execute { ... }` — socket closes as soon as this lambda exits!
        while (!channel.exhausted()) {
            val packet = channel.readRemaining(256L * 1024L)
            packet.transferTo(sink)
        }
        sink.flush()
    }
}
```

> **Lifetime Rule:** Never return `HttpResponse` or `ByteReadChannel` out of `prepareGet(...).execute { ... }`—exiting `execute` cancels the response channel and releases the underlying socket immediately!

### 3.5 OkHttp `Interceptor` <-> Ktor `writer` `ResponseBody` Ownership Handoff

Under `ktor-client-okhttp`, Ktor bridges OkHttp's `ResponseBody` (`okio.BufferedSource`) into a Ktor `ByteReadChannel` via an asynchronous coroutine `writer` that reads `responseBody.source()` *after* `Interceptor.intercept(chain)` returns `Response`!

Violating `ResponseBody` ownership inside an OkHttp `Interceptor` causes baffling intermittent crashes:

1. **Never Consume or `.close()` `response.body` Inside an Interceptor Without Replacing It:**
   - Calling `response.body.string()` or `response.body.bytes()` inside a logging/signature `Interceptor` drains and closes the single-use `okio.BufferedSource`. When Ktor's `writer` subsequently reads the body, it crashes with `IllegalStateException: closed` or delivers `0` bytes!
   - To inspect small error/metadata bodies safely without breaking streaming, either use `response.peekBody(maxBytes = 4096)` (which clones up to `maxBytes` from the underlying buffer without consuming the stream!) or wrap `response.body.source()` in a streaming `okio.ForwardingSource`.
2. **Preserve Clean Cancellation Propagation on Wrapped `ResponseBody`:**
   - When Ktor's caller cancels `prepareGet().execute { ... }` mid-download (e.g., user seeks video player to a new offset), Ktor cancels the `ByteReadChannel` and closes OkHttp's `ResponseBody` / `Call`.
   - Any custom `ForwardingSource` wrapped around `response.body.source()` (for throughput metering, bandwidth throttling, or on-the-fly decryption) **must** keep `close()` idempotent (`AtomicBoolean`) and always invoke `super.close()` in `finally` so the underlying HTTP/2 `RST_STREAM` or HTTP/1.1 connection release happens immediately without leaking half-open sockets!

### 3.6 KMP SDK Dependency Hygiene & SLF4J Classpath Rules

When publishing or structuring multiplatform network/SDK modules (`pikpak-kotlin`, `:shared` libraries) ([`client-dependencies.md`](../../.corpus/ktor-docs/pages/client-dependencies.md), [`api-guidelines-build-for-multiplatform.md`](../../.corpus/kotlin-docs/pages/api-guidelines-build-for-multiplatform.md)):

| Dependency Type | Gradle Scope in SDK `commonMain` / `jvmMain` | Why |
| --- | --- | --- |
| **Types in `public` Signatures (`Flow`, `Instant`, `RawSource`)** | `api(...)` | Consumers reference these types directly at compile time without redeclaring transitive jars. |
| **Internal Engines & Codecs (`ktor-client-core`, `ktor-client-okhttp`, `ktor-client-darwin`, `kotlinx-serialization-json`)** | `implementation(...)` (or inject `HttpClientEngine` via constructor) | Keeps Ktor/serialization internals out of consumer compile classpaths and avoids binary coupling when upgrading internal transport versions. |
| **Optional Platform Hooks / Annotations (`slf4j-api`, Android `Context` stubs)** | `compileOnly(...)` (where optional) or minimal interface `SdkLogger` | Zero forced runtime bloat for consumers who don't use that integration. |
| **Concrete Logging Backends (`org.slf4j:slf4j-simple`, `logback-classic`, `ktor-client-logging` console defaults)** | **`jvmTest` / `commonTest` ONLY — BANNED in `commonMain` & `jvmMain`!** | Shipping `slf4j-simple` in `jvmMain` hijacks SLF4J provider discovery across every downstream Desktop/Server/Android app (`SLF4J(W): Class path contains multiple SLF4J providers`), breaking structured logging and dumping unformatted stderr noise in production! |

- **Deterministic Transport Unit Tests:** Add `io.ktor:ktor-client-mock` to `commonTest` ([`client-testing.md`](../../.corpus/ktor-docs/pages/client-testing.md)) and inject `MockEngine` into your SDK client tests to verify retry headers, `401` token refresh single-flight coalescing, range-header formatting, and malformed JSON resilience across JVM and Native with zero live sockets.
