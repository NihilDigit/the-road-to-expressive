# Kotlin Language Idioms, Library API Guidelines, and 2.x Type Modeling

> **Scope:** Official Kotlin coding conventions and idioms, scope-function and extension boundaries, Kotlin Library Authors' API Guidelines (`explicitApi()`, mental complexity, predictability, config/builder modeling, binary/source backward compatibility), and Kotlin 2.x multiplatform type modeling (`sealed interface` pure state transitions, `@JvmInline value class` & full value classes, `when` guard conditions, context parameters, `kotlin.contracts`, `kotlin.time.Instant`/`Clock`/`Duration`, and `kotlin.uuid.Uuid`).  
> **Sources:** Verified against [Coding Conventions](../../.corpus/kotlin-docs/pages/coding-conventions.md), [Idioms](../../.corpus/kotlin-docs/pages/idioms.md), [Scope Functions](../../.corpus/kotlin-docs/pages/scope-functions.md), [Extensions](../../.corpus/kotlin-docs/pages/extensions.md), [Library API Guidelines](../../.corpus/kotlin-docs/pages/api-guidelines-introduction.md) ([Simplicity](../../.corpus/kotlin-docs/pages/api-guidelines-simplicity.md), [Readability](../../.corpus/kotlin-docs/pages/api-guidelines-readability.md), [Predictability](../../.corpus/kotlin-docs/pages/api-guidelines-predictability.md), [Minimizing Mental Complexity](../../.corpus/kotlin-docs/pages/api-guidelines-minimizing-mental-complexity.md), [Backward Compatibility](../../.corpus/kotlin-docs/pages/api-guidelines-backward-compatibility.md), [Multiplatform](../../.corpus/kotlin-docs/pages/api-guidelines-build-for-multiplatform.md)), [Sealed Classes](../../.corpus/kotlin-docs/pages/sealed-classes.md), [Inline Value Classes](../../.corpus/kotlin-docs/pages/inline-classes.md), [Conditions and Loops](../../.corpus/kotlin-docs/pages/control-flow.md), [Context Parameters](../../.corpus/kotlin-docs/pages/context-parameters.md), [Time Measurement](../../.corpus/kotlin-docs/pages/time-measurement.md), [UUIDs](../../.corpus/kotlin-docs/pages/uuids.md), [What's New in Kotlin 2.5.0](../../.corpus/kotlin-docs/pages/whatsnew25.md), and [kotlin-versions.json](../../manifests/api/kotlin-versions.json).

---

## 1. Coding Conventions & Idiomatic Foundations

Follow the official [Coding Conventions](../../.corpus/kotlin-docs/pages/coding-conventions.md) and [Idioms](../../.corpus/kotlin-docs/pages/idioms.md) without Java-ceremony carryover:

### 1.1 Naming, Immutability, and Backing Properties
- **Immutability First:** Default to `val` references and read-only collection interfaces (`List<T>`, `Set<T>`, `Map<K, V>`) across every public API boundary. Reserve `var` and `Mutable*` collections strictly for private loop accumulators or encapsulated builders.
- **Factory Functions:** Functions that construct and return an instance of a type may share the PascalCase name of the abstract return type (e.g., `fun CoroutineScope(context: CoroutineContext): CoroutineScope`, `fun CachePolicy(...): CachePolicy`), hiding concrete implementation classes behind `internal` visibility.
- **Backing Properties:** When a class mutates collection or state internally while exposing a read-only view, name the private mutable field `_items` and the public read-only property `items`:
  ```kotlin
  private val _entries = mutableListOf<DriveEntry>()
  val entries: List<DriveEntry> get() = _entries
  ```
- **Unused Return Value Checker (Kotlin 2.5+ Stable):** Kotlin 2.5 enables the [unused return value checker](../../.corpus/kotlin-docs/pages/unused-return-value-checker.md) in `check` mode. Mark pure query/builder functions whose return value must never be silently discarded (such as `copy(...)`, `plus(...)`, or immutable ` Transition` results), and annotate intentionally ignorable mutators with `@IgnorableReturnValue`.

### 1.2 Property vs. Function Decision Matrix

Per [Coding Conventions — Functions vs. properties](../../.corpus/kotlin-docs/pages/coding-conventions.md), prefer a read-only `val` property over a zero-arg function **only** when all five invariants hold:

| Criterion | Use `val` Property | Use `fun` Function |
| --- | --- | --- |
| **Algorithmic Complexity** | $O(1)$ field read or cached lookup | $O(N)$ scan, sort, serialization, or I/O |
| **Exception Contract** | Never throws under normal state | May throw (`IOException`, `IllegalStateException`, parse errors) |
| **Side Effects** | Strictly observation-only; zero state mutation | Mutates state, advances cursors, or triggers network/disk work |
| **Determinism** | Returns the same result across consecutive reads if state is unchanged | Returns a fresh instance, random token, or live clock tick (`now()`) |
| **Conversion Semantics** | Cheap structural view (`asSequence()`, `size`, `isEmpty`) | Allocates/copies into a new representation (`toList()`, `toByteArray()`, `encodeToString()`) |

### 1.3 Scope Functions (`let` / `run` / `with` / `apply` / `also`) Matrix

Misusing nested [Scope Functions](../../.corpus/kotlin-docs/pages/scope-functions.md) shadows `this` / `it` and breeds subtle nullability bugs (such as `obj?.let { transform(it) } ?: fallback()` accidentally running `fallback()` when `transform(it)` legitimately returns `null`!).

| Function | Object Ref | Return Value | Extension? | Canonical Engineering Use Case | Anti-Pattern / Hazard |
| --- | --- | --- | --- | --- | --- |
| **`let`** | `it` | Lambda result | Yes | Transform a non-null call-chain result (`url?.let(::parseUri)`) or narrow scope of a single local variable | Chaining `a?.let { ... } ?: b()` when the `let` block itself can return `null` (use explicit `if (a != null)` instead!) |
| **`apply`** | `this` | Context object | Yes | Configure a newly constructed mutable builder (`OkHttpClient.Builder().apply { ... }`) | Computing a derived return value or nesting two `apply` blocks (outer `this` is shadowed) |
| **`also`** | `it` | Context object | Yes | Attach orthogonal side effects without touching `this` (`createTempFile().also { logger.debug(...) }`) | Mutating object properties heavily via `it.foo = ...` where `apply` or named constructor args belong |
| **`run`** | `this` | Lambda result | Yes | Scoped computation that both configures receiver access and returns a computed result; or non-extension `run { ... }` expression block | Using `?.run { ... } ?: ...` for `if / else` branching on nullable variables |
| **`with`** | `this` | Lambda result | No (`with(x)`) | Group multiple calls on an already non-null receiver (`with(canvas) { drawRect(...); drawLine(...) }`) | Passing nullable receivers (`with(nullableObj) { this?.foo }`) |

### 1.4 Extension Function Boundaries

Extensions ([`extensions.md`](../../.corpus/kotlin-docs/pages/extensions.md)) dispatch **statically** based on the declared receiver type—never virtually.

- **Good Extension Candidates:** Orthogonal convenience overloads layered atop a minimal core interface (`fun Source.readJson(...)`, `fun Flow<T>.throttleLatest(...)`), conversions between decoupled boundary modules (`fun UserDto.toDomain(): User`), or receiver-specific DSL builders.
- **Keep as Member Declarations:** Core polymorphic contracts that implementations must override, invariants requiring access to `private` state, or core operations discoverable at primary autocomplete level.
- **Never Pollute Global Types:** Never define public top-level extensions on `Any`, `String`, or `Long` with vague verbs (`String.parse()`, `Long.toSize()`). Scope domain formatting/parsing to explicit value types (`ByteCount(bytes).format()`) or narrow package-internal helpers.

---

## 2. Kotlin Library Authors' API Guidelines

When designing SDKs (`pikpak-kotlin`), shared multiplatform `commonMain` modules, or reusable UI kits, enforce the official [Kotlin Library Authors' API Guidelines](../../.corpus/kotlin-docs/pages/api-guidelines-introduction.md).

### 2.1 Explicit API Mode & Binary Compatibility Validation

Implicit visibility (`public` by default) and inferred return types cause accidental ABI leaks and silent binary breaks when an internal expression changes type ([`api-guidelines-simplicity.md`](../../.corpus/kotlin-docs/pages/api-guidelines-simplicity.md), [`api-guidelines-backward-compatibility.md`](../../.corpus/kotlin-docs/pages/api-guidelines-backward-compatibility.md)).

```kotlin
// build.gradle.kts (SDK / shared library modules)
kotlin {
    explicitApi() // Enforces explicit `public`/`internal` + explicit return types on all public symbols

    @OptIn(org.jetbrains.kotlin.gradle.dsl.abi.ExperimentalAbiValidation::class)
    abiValidation {
        enabled.set(true) // Built-in Kotlin 2.2+ JVM & KLib ABI dump/check (`checkLegacyAbi` / `updateLegacyAbi`)
    }
}
```

### 2.2 Minimizing Mental Complexity & Predictability

Per [Minimizing Mental Complexity](../../.corpus/kotlin-docs/pages/api-guidelines-minimizing-mental-complexity.md) and [Predictability](../../.corpus/kotlin-docs/pages/api-guidelines-predictability.md):

1. **Validate Preconditions Eagerly at Entry:** Use `require(...)` (throws `IllegalArgumentException`), `check(...)` (throws `IllegalStateException`), and `requireNotNull(...)` at the top of public functions before launching coroutines or performing partial mutations.
2. **Eliminate Boolean Parameter Traps:** Calls like `downloadFile(id, true, false)` force readers to jump to declarations and explode combinatorially. Replace boolean flags with two-case `enum class` types (`OverwritePolicy.Replace` / `OverwritePolicy.FailIfExists`, `CacheMode.ReadWrite` / `CacheMode.Bypass`) or distinct named entry points (`openReadOnly()` vs. `openReadWrite()`).
3. **Zero Hidden Side Effects:** Getters must never trigger network I/O, mutate caches, or spawn background threads. Constructors of SDK clients (`PikPakClient`, repository stores) should remain lightweight and synchronous—never perform blocking disk/socket handshakes inside `init {}`.
4. **Configuration DSL vs. Immutable Snapshot:** Expose a mutable `@DslMarker`-annotated `Builder` class strictly inside the construction lambda (`fun PikPakClient(block: PikPakClientConfig.Builder.() -> Unit = {})`), and immediately freeze it into an **immutable** internal `Config` snapshot on build so settings cannot race mid-flight:

```kotlin
@DslMarker
public annotation class SdkConfigDsl

@SdkConfigDsl
public class ClientConfigBuilder internal constructor() {
    public var requestTimeout: Duration = 30.seconds
    public var maxRetries: Int = 3

    internal fun build(): ClientConfig {
        require(requestTimeout.isPositive()) { "requestTimeout must be > 0, got $requestTimeout" }
        require(maxRetries >= 0) { "maxRetries must be >= 0, got $maxRetries" }
        return ClientConfig(requestTimeout = requestTimeout, maxRetries = maxRetries)
    }
}

internal class ClientConfig(
    val requestTimeout: Duration,
    val maxRetries: Int,
)

public fun SdkClient(configure: ClientConfigBuilder.() -> Unit = {}): SdkClient =
    RealSdkClient(ClientConfigBuilder().apply(configure).build())
```

### 2.3 Backward Compatibility Hazards (`data class`, Default Args, Sealed vs. Open)

Three Kotlin conveniences **silently break binary or source compatibility** when exposed in public library APIs ([`api-guidelines-backward-compatibility.md`](../../.corpus/kotlin-docs/pages/api-guidelines-backward-compatibility.md)):

| Construct | Why It Breaks Public Library Evolution | Safe Public SDK Pattern |
| --- | --- | --- |
| **`public data class`** | Generates positional `component1()..componentN()` and a fixed-arity `copy(...)` descriptor. Adding, reordering, or removing *any* property breaks binary compatibility (`NoSuchMethodError` on `copy$default`) and silently swaps positional destructuring! | Declare a regular `public class` with `private constructor` (or `internal constructor`), explicit `equals`/`hashCode`/`toString`, and a builder or `copy(block: Builder.() -> Unit)` DSL (or Kotlin 2.5 name-based destructuring where appropriate). Keep `data class` for `internal` DTOs and app-private UI models. |
| **Adding Default Parameters to Existing `public fun`** | Changes the JVM bytecode signature (`foo(A)` -> `foo(A, B)` + `foo$default(A, B, int, Object)`). Pre-compiled callers linked against `foo(A)` crash with `NoSuchMethodError` at runtime! | Keep the original overload delegating to the new function, or annotate legacy bytecode bridges with `@Deprecated(..., level = DeprecationLevel.HIDDEN)`, or use `@IntroducedAt` / config objects for extensible options. |
| **`enum class` vs. `sealed interface` vs. Open `interface`** | Adding a new variant to a `public enum class` or `public sealed interface` breaks **source** compatibility for consumer `when` expressions written without an `else` branch. Conversely, an unsealed `public interface` allows external third-party implementations, making adding new abstract methods a breaking change! | • **Closed algebra controlled by library, rich per-case payloads:** `sealed interface` (document if new subtypes may appear in minor versions, or provide an `Unknown` fallback for wire protocols).<br>• **Fixed finite scalar set:** `enum class`.<br>• **Library-implemented handle that will gain methods over time:** `public interface` with `internal` implementations (or `@SubclassOptInRequired` so callers cannot implement it without explicit opt-in!). |

```kotlin
// Prevent external subclassing while retaining clean interface testing/ergonomics:
@RequiresOptIn(message = "External implementations of UploadSession may break when new methods are added.")
public annotation class InternalSdkInheritanceApi

@SubclassOptInRequired(InternalSdkInheritanceApi::class)
public interface UploadSession : AutoCloseable {
    public val sessionId: String
    public suspend fun awaitCompletion(): UploadReceipt
}
```

---

## 3. Kotlin 2.x Modern Type & State Modeling

### 3.1 Pure `sealed interface` State Machines Over Scattered `@Volatile` Flags

Representing multi-step lifecycle or connection state with independent mutable fields (`var isLoading: Boolean`, `var error: Throwable?`, `var token: String?`, `var isRefreshing: Boolean`) permits $2^N$ illegal combinations (e.g., `isLoading == true && error != null` or lost wakeups between two `@Volatile` writes).

Model every concurrent or UI state machine as an **algebraic `sealed interface`** paired with a **pure, allocation-light transition function** `reduce(state, event) -> Transition<S, E>`:

```kotlin
// ❌ DON'T: Scattered flags allow impossible combinations and non-atomic multi-field races
class BrokenAuthCoordinator {
    @Volatile var accessToken: String? = null
    @Volatile var isRefreshing: Boolean = false
    @Volatile var lastFailure: AuthError? = null
}

// ✅ DO: Single-source-of-truth sealed algebra + pure deterministic reducer
public sealed interface AuthState {
    public data object SignedOut : AuthState
    public data class Active(val session: SessionToken, val expiresAt: Instant) : AuthState
    public data class Refreshing(val previous: SessionToken, val attempt: Int) : AuthState
    public data class Failed(val error: AuthError, val recoverableToken: SessionToken?) : AuthState
}

public sealed interface AuthSideEffect {
    public data class LaunchRefreshRpc(val refreshToken: String, val attempt: Int) : AuthSideEffect
    public data class PersistSession(val session: SessionToken) : AuthSideEffect
}

public data class Transition<out S, out E>(
    val nextState: S,
    val effects: List<E> = emptyList(),
)

internal fun reduceAuth(state: AuthState, event: AuthEvent, now: Instant): Transition<AuthState, AuthSideEffect> =
    when (event) {
        is AuthEvent.TokenExpired -> when (state) {
            is AuthState.Active -> Transition(
                nextState = AuthState.Refreshing(state.session, attempt = 1),
                effects = listOf(AuthSideEffect.LaunchRefreshRpc(state.session.refresh, attempt = 1)),
            )
            // Idempotent when already refreshing, signed out, or failed:
            is AuthState.Refreshing, AuthState.SignedOut, is AuthState.Failed -> Transition(state)
        }
        is AuthEvent.RefreshSucceeded -> Transition(
            nextState = AuthState.Active(event.newSession, event.expiresAt),
            effects = listOf(AuthSideEffect.PersistSession(event.newSession)),
        )
        is AuthEvent.RefreshFailed -> Transition(
            nextState = AuthState.Failed(event.error, (state as? AuthState.Refreshing)?.previous),
        )
    }
```

Why this pattern scales across SDKs and Compose UI:
1. **Zero Locks Inside Domain Logic:** `reduceAuth` is a pure function testable in microseconds with zero coroutines or mocks.
2. **CAS-Friendly Execution:** Wrap `state` in an `AtomicReference` or `MutableStateFlow`, compute `reduce` inside a retry loop (or single actor), commit the state transition atomically, and execute emitted `effects` *outside* the critical section (see [Coroutines, Flows, and Concurrency](coroutines-flows-and-concurrency.md)).

### 3.2 `@JvmInline value class` & Boxing Boundaries

Single-field [Inline Value Classes](../../.corpus/kotlin-docs/pages/inline-classes.md) eliminate primitive/string parameter mix-ups (`fileId: String` vs. `parentId: String` vs. `sha1Hex: String`) with zero heap allocation on the hot path:

```kotlin
@Serializable
@JvmInline
public value class FileId(public val raw: String) {
    init {
        require(raw.isNotBlank()) { "FileId must not be blank" }
    }
}

@JvmInline
public value class ByteOffset(public val bytes: Long) : Comparable<ByteOffset> {
    init {
        require(bytes >= 0L) { "ByteOffset must be non-negative: $bytes" }
    }
    override fun compareTo(other: ByteOffset): Int = bytes.compareTo(other.bytes)
}
```

**Understand Exact Boxing Rules (JVM & Multiplatform):**
A `@JvmInline value class` compiles down to its underlying `String` or `Long` **except** when crossed into a polymorphic boundary, where the compiler boxes it into a heap wrapper:
1. **Nullable types:** `FileId?` or `ByteOffset?` (for primitive carriers like `Long`, `ByteOffset?` boxes! For hot loops needing a "missing offset" sentinel without heap allocation, define `companion object { val Unspecified = ByteOffset(-1L) }` with a bit-packed sentinel, just like Compose's `Dp.Unspecified` and `Color.Unspecified`).
2. **Generic type arguments:** `List<ByteOffset>`, `Map<FileId, Entry>`, `Flow<ByteOffset>`, or `<T> id(x: T)` box every element. Use specialized primitive arrays (`LongArray`) or packed `Long` tables when storing millions of offsets/hashes in memory (e.g., duplicate-finder indexes).
3. **Implemented interfaces:** Passing `ByteOffset` as `Comparable<ByteOffset>` or `Any` boxes at the call site.
4. **Java Interop Mangling:** Functions accepting inline classes mangle their JVM method names (`openFile-<hash>(String)`) to prevent signature clashes and prohibit accidental unvalidated Java calls; add `@JvmName("openFileRaw")` only when deliberate Java interoperability is required.
5. **Kotlin 2.5 Experimental Full Value Classes:** Multi-field `value class Complex(val real: Double, val imaginary: Double)` and `value object` (`-Xfull-value-classes`, [`whatsnew25.md`](../../.corpus/kotlin-docs/pages/whatsnew25.md)) model identity-free multi-property values preparing for Project Valhalla, using name-based destructuring `(val real, val imaginary) = c` instead of positional `componentN()`. Keep `-Xfull-value-classes` out of published stable SDKs until graduated.

### 3.3 `when` Guard Conditions & JVM `invokedynamic` Tradeoffs

Kotlin 2.1+ stabilized [`when` guard conditions](../../.corpus/kotlin-docs/pages/control-flow.md) (`is Subtype if condition -> ...`), flattening nested `if`/`else` trees inside state reducers and error mappers:

```kotlin
fun classifyHttpFailure(failure: TransportFailure): RetryDecision = when (failure) {
    is TransportFailure.HttpStatus if (failure.code == 429 || failure.code in 500..599) ->
        RetryDecision.Backoff(retryAfter = failure.retryAfter)
    is TransportFailure.HttpStatus if failure.code == 401 ->
        RetryDecision.RefreshCredentials
    is TransportFailure.HttpStatus ->
        RetryDecision.TerminalFailure
    is TransportFailure.NetworkIo if failure.isIdempotentRequest ->
        RetryDecision.Backoff(retryAfter = null)
    is TransportFailure.NetworkIo ->
        RetryDecision.VerifyServerState
}
```

- **Parenthesize compound guards:** Always wrap `&&` / `||` expressions in parentheses (`is Subtype if (a && b) -> ...`) per [Coding Conventions](../../.corpus/kotlin-docs/pages/coding-conventions.md).
- **Exhaustiveness Preservation:** The compiler tracks guarded vs. unguarded branches—if `is TransportFailure.HttpStatus` only appears with `if ...` guards, the `when` expression is **not** considered exhaustive until an unguarded `is TransportFailure.HttpStatus` (or `else`) branch covers the remaining cases!
- **Bytecode Note (`JVM 21+`):** Unguarded `is`/null `when` expressions compile to compact `invokedynamic SwitchBootstraps.typeSwitch()`, whereas adding `if` guards falls back to sequential `instanceof` + branch chains ([`control-flow.md`](../../.corpus/kotlin-docs/pages/control-flow.md)). Prefer `if` guards whenever they eliminate error-prone fallthrough duplication.

### 3.4 Context Parameters (`context(tx: Transaction)`)

[Context Parameters](../../.corpus/kotlin-docs/pages/context-parameters.md) replace the deprecated prototype context receivers with explicit named declarations (`context(users: UserService)` or anonymous `context(_: UserService)` + `contextOf<UserService>()`):

- **Where Context Parameters Shine:** Scoped ambient capabilities in internal/app layers—database transactions (`context(tx: SqlTransaction)`), structured telemetry spans (`context(span: TraceSpan)`), or layout/drawing receiver scopes without polluting extension receiver namespaces.
- **Public SDK Guardrail:** Context parameters remain under active evolution (`-Xcontext-parameters` / `-Xexplicit-context-arguments`). **Do not** expose context parameters on published multiplatform Maven library surfaces yet; prefer explicit parameters or scoped receiver interfaces (`suspend fun <R> withTransaction(block: suspend TransactionScope.() -> R): R`) for 100% binary and Swift/Java caller compatibility.

### 3.5 Compiler Contracts (`kotlin.contracts`)

Use `kotlin.contracts.contract` inside `inline` helper functions so smart casts and definite-initialization analysis propagate across custom DSLs, resource blocks, and precondition wrappers:

```kotlin
import kotlin.contracts.ExperimentalContracts
import kotlin.contracts.InvocationKind
import kotlin.contracts.contract

@OptIn(ExperimentalContracts::class)
public inline fun <R> SdkLock.withLock(action: () -> R): R {
    contract {
        callsInPlace(action, InvocationKind.EXACTLY_ONCE)
    }
    lock()
    try {
        return action()
    } finally {
        unlock()
    }
}

@OptIn(ExperimentalContracts::class)
public fun HttpResponseMeta?.isRedirectWithLocation(): Boolean {
    contract {
        returns(true) implies (this@isRedirectWithLocation != null)
    }
    return this != null && status in 300..399 && !locationHeader.isNullOrBlank()
}
```

- `callsInPlace(action, InvocationKind.EXACTLY_ONCE)` lets callers initialize `val result: T` inside `withLock { result = compute() }` without compiler `VAL_REASSIGNMENT` or `UNINITIALIZED_VARIABLE` errors.
- **Contract Truthfulness Is Mandatory:** The compiler trusts `contract {}` declarations blindly without verifying the implementation body; an inaccurate `EXACTLY_ONCE` or `implies` contract causes `NullPointerException` or uninitialized memory reads at runtime!

### 3.6 Standard Library Time (`kotlin.time`) & Identifiers (`kotlin.uuid.Uuid`)

Modern Kotlin 2.1–2.5 moves foundational time and UUID types directly into `kotlin-stdlib` (`commonMain`), eliminating `java.util.UUID` / `System.currentTimeMillis()` platform splits ([`time-measurement.md`](../../.corpus/kotlin-docs/pages/time-measurement.md), [`uuids.md`](../../.corpus/kotlin-docs/pages/uuids.md), [`kotlinx-datetime/README.md`](../../.corpus/kotlin-docs/pages/kotlinx-datetime/README.md)):

| Concern | Canonical `commonMain` Type | Rule & Pitfall Prevention |
| --- | --- | --- |
| **Elapsed / Timeout / Backoff Durations** | `kotlin.time.Duration` (`500.milliseconds`, `30.seconds`) | Never pass raw `Long` (`timeoutMs: Long` vs `timeoutSec: Long`). Use `Duration` across all public APIs (`delay(backoff)`, `withTimeout(15.seconds)`). |
| **Monotonic Elapsed Measurement** | `kotlin.time.TimeSource` (`TimeSource.Monotonic.markNow()`) | **Never** subtract two wall-clock `Clock.System.now()` / `System.currentTimeMillis()` timestamps to measure elapsed time or token TTL countdowns—NTP adjustments and user clock changes jump backward or forward arbitrarily! Inject `TimeSource` (defaulting to `TimeSource.Monotonic`) for deterministic rate-limiter and benchmark tests. |
| **Wall-Clock Timestamps** | `kotlin.time.Instant` + injected `kotlin.time.Clock` | `Instant` and `Clock` now live in `kotlin.time` (and interoperate seamlessly with `kotlinx-datetime` 0.7+/0.8+ `LocalDateTime` / `TimeZone` calendar conversions). Always inject `clock: Clock = Clock.System` into token stores, sync journals, and LWW tombstones instead of calling `Clock.System.now()` statically. |
| **Client & Request Identifiers** | `kotlin.uuid.Uuid` (`Uuid.random()`, `Uuid.parse()`, `Uuid.parseHexDash()`) | `Uuid` (`random()`, `parse()`, `parseHex()`, `parseHexDash()`) is **Stable** in `kotlin.uuid`—prefer typed `Uuid` over unvalidated `String` for idempotency keys, work-journal IDs, and client trace IDs (time-ordered `generateV7()` is also available for B-tree / SQLite locality; see [`uuids.md`](../../.corpus/kotlin-docs/pages/uuids.md)). |
