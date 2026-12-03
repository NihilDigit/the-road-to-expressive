# Structured Concurrency, Coroutines, Flows, and Deterministic Testing

> **Scope:** Coroutine scope ownership and lifetime engineering, `coroutineScope` vs. `supervisorScope`, cancellation and exception hygiene (never throwing `CancellationException` subclasses as domain errors, `runCatching` hazards, `TimeoutCancellationException`, `withContext(NonCancellable)` cleanup), concurrency state primitives (immutable CAS vs. non-reentrant `Mutex` vs. cancellation-safe Single-Flight vs. elastic worker pools), `Flow` / `StateFlow` / `SharedFlow` / `Channel` architecture, and deterministic `kotlinx-coroutines-test` suites.  
> **Sources:** Verified against [Coroutines Basics](../../.corpus/kotlin-docs/pages/coroutines-basics.md), [Cancellation and Timeouts](../../.corpus/kotlin-docs/pages/coroutines-cancellation.md), [Composing Suspending Functions](../../.corpus/kotlin-docs/pages/composing-suspending-functions.md), [Coroutine Context and Dispatchers](../../.corpus/kotlin-docs/pages/coroutine-context-and-dispatchers.md), [Coroutine Exceptions Handling](../../.corpus/kotlin-docs/pages/exception-handling.md), [Shared Mutable State and Concurrency](../../.corpus/kotlin-docs/pages/shared-mutable-state-and-concurrency.md), [Asynchronous Flow](../../.corpus/kotlin-docs/pages/coroutines-flow.md), [Channels](../../.corpus/kotlin-docs/pages/channels.md), [kotlinx-coroutines-test](../../.corpus/kotlin-docs/pages/kotlinx-coroutines-test/README.md), and [kotlin-versions.json](../../manifests/api/kotlin-versions.json).

---

## 1. Structured Concurrency & Scope Ownership Iron Rules

Every coroutine in a production SDK or cross-platform client must belong to an explicit, bounded lifecycle tree ([`coroutines-basics.md`](../../.corpus/kotlin-docs/pages/coroutines-basics.md), [`coroutine-context-and-dispatchers.md`](../../.corpus/kotlin-docs/pages/coroutine-context-and-dispatchers.md)).

### 1.1 Who Creates a Scope Owns Closing It

1. **Ban Unowned `GlobalScope` and Detached `CoroutineScope(SupervisorJob())`:**
   - Constructing an unclosed `private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)` inside a repository, downloader, or helper class leaks background coroutines across account sign-out, window teardown, and unit tests.
2. **Inject `CoroutineScope` or `CoroutineDispatcher` Explicitly:**
   - **Stateless / Request-Scoped Operations:** Expose `suspend fun`—inherit the caller's `CoroutineContext` and switch dispatchers internally via `withContext(ioDispatcher)` so caller cancellation propagates automatically.
   - **Stateful Long-Lived Services (Sync Engines, Transfer Pools, WebSocket Multiplexers):** Accept an external `parentScope: CoroutineScope` (or implement `AutoCloseable` owning a child job `SupervisorJob(parentScope.coroutineContext.job)`) so cancelling the parent scope or calling `close()` deterministically terminates all background loops:

```kotlin
public class PinnedTabSyncEngine(
    parentScope: CoroutineScope,
    private val ioDispatcher: CoroutineDispatcher = Dispatchers.Default,
) : AutoCloseable {
    // Linked as a child of parentScope's Job: parent cancellation cancels engine,
    // while engine.close() cancels only this engine without killing parentScope!
    private val job: CompletableJob = SupervisorJob(parentScope.coroutineContext[Job])
    private val scope: CoroutineScope = CoroutineScope(parentScope.coroutineContext + job + ioDispatcher)

    override fun close() {
        job.cancel()
    }
}
```

### 1.2 `coroutineScope` vs. `supervisorScope`

| Builder | Child Failure Behavior | Use When... | Classic Trap |
| --- | --- | --- | --- |
| **`coroutineScope { ... }`** | All-or-nothing: any child throwing a non-cancellation exception immediately cancels all sibling children and rethrows to the caller | Parallel decomposition of a single atomic operation (`val a = async { fetchMeta() }; val b = async { fetchChunks() }; combine(a.await(), b.await())`) | Wrapping independent batch items where one item's `404` shouldn't abort the remaining 99 items |
| **`supervisorScope { ... }`** | Independent children: a child failure does **not** cancel siblings or the scope itself | Fan-out over independent tasks (prefetching 5 thumbnails, probing mirror endpoints, running independent sync workers) | Calling `async { ... }.await()` without `try`/`catch` inside `supervisorScope` (`await()` rethrows into the `supervisorScope` body itself, which *does* fail the scope!), or passing `SupervisorJob()` as a context argument to `withContext(SupervisorJob())` (broken: the outer `withContext` job is still a regular non-supervisor child of `SupervisorJob()`!) |

---

## 2. Cancellation & Exception Boundaries (Zero Silent Breakage)

Kotlin coroutines rely on `CancellationException` as the **machinery of structured cancellation** ([`coroutines-cancellation.md`](../../.corpus/kotlin-docs/pages/coroutines-cancellation.md), [`exception-handling.md`](../../.corpus/kotlin-docs/pages/exception-handling.md)). Misusing or swallowing `CancellationException` corrupts parent coroutine trees in ways that are notoriously hard to diagnose.

### 2.1 Rule 1: NEVER Throw `CancellationException` Subclasses as Domain Signals to Active Callers

When a suspending function throws *any* `CancellationException` (other than `TimeoutCancellationException` caught inside its own `withTimeout`), Kotlin's coroutine machinery interprets it as **"this coroutine cancelled itself"**:
- Parent `launch` builders **silently ignore** `CancellationException` without invoking `CoroutineExceptionHandler` or reporting failure!
- Callers waiting on operations see their workflow vanish mid-function without entering generic `catch (e: IOException)` error handlers, or confuse peer/server abort states with local coroutine cancellation.

```kotlin
// ❌ CRITICAL BUG: Subclassing CancellationException for business/protocol aborts!
class PeerAbortedTransferException(msg: String) : CancellationException(msg) // NEVER DO THIS!

// ✅ DO: Subclass Exception / IOException or return a typed sealed outcome
public class TransferAbortedByPeerException(message: String) : IOException(message)
```

- **Reserve `CancellationException` strictly for cooperating with `currentCoroutineContext().ensureActive()`** when the *caller's own `Job`* has been cancelled.

### 2.2 Rule 2: NEVER Swallow `CancellationException` in `runCatching` or `catch (Throwable)`

`kotlin.runCatching { ... }` catches **`Throwable`**—including `CancellationException`! Inside a `suspend` function or retry loop, wrapping suspending calls in `runCatching` intercepts cancellation, converts it into `Result.failure(CancellationException)`, and keeps the dead coroutine executing zombie iterations ([`coroutines-cancellation.md`](../../.corpus/kotlin-docs/pages/coroutines-cancellation.md)):

```kotlin
// ❌ BUG: Swallows CancellationException — retry loop ignores scope cancellation and keeps hammering server!
suspend fun pollUntilReadyBroken(): Status {
    while (true) {
        val res = runCatching { api.fetchStatus() } // Catches CancellationException!
        res.getOrNull()?.takeIf { it.isDone }?.let { return it }
        delay(1.seconds) // Only notices cancellation here, AFTER running fallback/error logging!
    }
}

// ✅ DO: Rethrow CancellationException immediately (and let VirtualMachineError / Error propagate)
public inline fun <R> runSuspendCatching(block: () -> R): Result<R> = try {
    Result.success(block())
} catch (c: CancellationException) {
    throw c
} catch (e: Exception) {
    Result.failure(e)
}
```

### 2.3 Distinguishing `TimeoutCancellationException` from Parent Cancellation

`withTimeout(duration)` throws `TimeoutCancellationException`, which is a **subclass of `CancellationException`** scoped to the timeout block ([`coroutines-cancellation.md`](../../.corpus/kotlin-docs/pages/coroutines-cancellation.md)):
- Prefer **`withTimeoutOrNull(10.seconds) { ... }`** whenever a timeout is an expected control-flow outcome rather than an exceptional crash—it avoids exception stack-trace overhead and cleanly returns `null` without risking accidental cancellation propagation.
- If you catch `TimeoutCancellationException` manually, first check `currentCoroutineContext().ensureActive()` so a simultaneous **parent scope cancellation** is never misclassified as a retryable request timeout!

```kotlin
suspend fun probeMirror(url: String): ProbeResult {
    return try {
        withTimeout(3.seconds) { httpClient.head(url).toProbeResult() }
    } catch (timeout: TimeoutCancellationException) {
        currentCoroutineContext().ensureActive() // Rethrows if the parent scope itself was cancelled!
        ProbeResult.TimedOut(url)
    }
}
```

### 2.4 Resource Release & Suspending `finally` (`withContext(NonCancellable)`)

Once a coroutine enters the `Cancelling` state, **any suspending call inside a `finally` block immediately throws `CancellationException` without executing** ([`coroutines-cancellation.md`](../../.corpus/kotlin-docs/pages/coroutines-cancellation.md))!

- **Synchronous `close()` / `release()`** (`OutputStream.close()`, `Semaphore.release()`, `AtomicLong.addAndGet(-bytes)`) do **not** suspend and run safely inside plain `finally { ... }` without `NonCancellable`.
- **Suspending cleanup** (committing a `PikoWorkJournal` cancellation checkpoint, sending a WebSocket `CLOSE` frame, releasing a `Mutex`-guarded lease, deleting a staging file via suspending filesystem API) **must** wrap *only* the brief cleanup step in `withContext(NonCancellable)`:

```kotlin
val reservedBytes = memoryBudget.acquire(chunkSize)
try {
    transferChunk(chunkSize)
} finally {
    // 1. Non-suspending release FIRST so it cannot be skipped even if NonCancellable throws:
    memoryBudget.release(reservedBytes)

    // 2. Bounded suspending cleanup under NonCancellable:
    withContext(NonCancellable) {
        journal.recordAttemptStopped(transferId)
    }
}
```

> **Guardrail:** Never place unbounded network retries or `await()` calls inside `withContext(NonCancellable)`—it makes `job.cancelAndJoin()` hang forever!

### 2.5 CPU-Bound Tight Loops Must Cooperate (`ensureActive()`)

Suspending stdlib/kotlinx functions check cancellation automatically, but pure CPU loops (hashing chunks, traversing large folder graphs, scanning duplicate trees) do **not** suspend. Call `currentCoroutineContext().ensureActive()` once per batch/directory or every $N$ iterations so cancelling a tab or search frees CPU cores immediately.

---

## 3. Concurrency State Primitives & Coordination Patterns

Choose the lightest concurrency primitive that preserves linearizability ([`shared-mutable-state-and-concurrency.md`](../../.corpus/kotlin-docs/pages/shared-mutable-state-and-concurrency.md)):

| Pattern | Best Used For | Key Advantage | Fatal Trap to Avoid |
| --- | --- | --- | --- |
| **Immutable State + Lock-Free CAS (`MutableStateFlow.update {}` / `AtomicReference`)** | Pure in-memory state transitions, counters, pending optimistic write queues, listener registries | Zero suspension, zero deadlock risk, composable with `StateFlow` UI observation | Performing side effects (launching coroutines, logging, I/O) *inside* the `update { ... }` lambda—CAS retries execute the lambda **multiple times** under contention! |
| **Single `Mutex` (`kotlinx.coroutines.sync.Mutex`)** | Serializing multi-step **suspending** critical sections (e.g., check disk cache -> read/write header -> update index) | Suspends parked waiters without blocking OS threads | **`Mutex` IS STRICTLY NON-REENTRANT!** Calling a helper `suspend fun` that acquires the *same* `Mutex` from inside `mutex.withLock { ... }` **deadlocks forever** (even within the same coroutine!). Never hold a `Mutex` across unbounded external callbacks. |
| **Cancellation-Safe Single-Flight (In-Flight Coalescing)** | Deduplicating concurrent identical requests (token refresh, directory listing, transcode media probe, thumbnail fetch) | $N$ concurrent callers share 1 upstream RPC; each caller still cancels its own `await()` independently | Running the shared RPC inside Caller A's `coroutineScope`: when Caller A navigates away and cancels, **Callers B, C, and D crash with `CancellationException`!** |
| **Bounded `Semaphore` / Elastic Worker Pool** | Rate-limiting concurrent chunk downloads/uploads or parallel database imports | Bounds peak memory/socket descriptors; scales down to **zero idle coroutines** when queue empties | Spawning 8 permanent `while (true) { channel.receive() }` coroutines at app startup that sit parked forever across idle accounts |

### 3.1 Side-Effect-Free CAS Pattern (`update` + Post-Commit Effects)

Because `MutableStateFlow.update` loops on compare-and-set failure, capture emitted side effects in a local variable and execute them **after** `update` succeeds:

```kotlin
fun dispatch(event: AuthEvent) {
    var effectsToRun: List<AuthSideEffect> = emptyList()
    _state.update { current ->
        val transition = reduceAuth(current, event, clock.now())
        effectsToRun = transition.effects // Overwritten on CAS retry; last winning iteration wins
        transition.nextState
    }
    effectsToRun.forEach(::executeSideEffect)
}
```

### 3.2 Cancellation-Safe Single-Flight Pattern (Waiter-Counted Shared `Deferred`)

Never let an impatient UI tab's cancellation abort a shared token refresh or metadata fetch needed by another active tab or background transfer. Launch the shared work in an **owner scope**, track active waiter count, and cancel the underlying `Deferred` **only when the last waiter cancels** (or let idempotent token refreshes finish):

```kotlin
public class SingleFlight<K, V>(private val ownerScope: CoroutineScope) {
    private class Call<V>(val deferred: Deferred<V>, var waiters: Int = 0)

    private val lock = Any() // Short non-suspending critical section (`synchronized(lock)` on JVM / platform lock)
    private val calls = HashMap<K, Call<V>>()

    public suspend fun execute(key: K, block: suspend () -> V): V {
        val call = synchronized(lock) {
            val existing = calls[key]
            if (existing != null && existing.deferred.isActive) {
                existing.waiters += 1
                existing
            } else {
                val created = Call(
                    deferred = ownerScope.async(start = CoroutineStart.LAZY) {
                        try {
                            block()
                        } finally {
                            synchronized(lock) { calls.remove(key) }
                        }
                    },
                    waiters = 1,
                )
                calls[key] = created
                created
            }
        }
        call.deferred.start()
        return try {
            call.deferred.await()
        } catch (c: CancellationException) {
            // Only cancel the shared upstream work if THIS waiter was cancelled AND zero active waiters remain:
            var cancelUpstream = false
            synchronized(lock) {
                call.waiters -= 1
                if (call.waiters <= 0 && calls[key] === call) {
                    calls.remove(key)
                    cancelUpstream = true
                }
            }
            if (cancelUpstream) call.deferred.cancel(c)
            throw c
        }
    }
}
```

### 3.3 On-Demand Elastic Worker Pools Over Permanent Idle Coroutines

Instead of launching $K$ permanent `while (true)` worker coroutines per repository at initialization, combine a `Channel` (or `ConcurrentLinkedQueue` / `ArrayDeque` under lock) with a `Semaphore(maxConcurrency)` or active-worker counter that spawns workers **only while work is queued** and lets workers exit cleanly as soon as the queue drains (`0` idle coroutines at rest). For finite batch fan-out inside a suspending operation, use `Flow.flatMapMerge(concurrency = N)` or `Semaphore.withPermit`:

```kotlin
suspend fun <T, R> Iterable<T>.mapBounded(
    concurrency: Int,
    transform: suspend (T) -> R,
): List<R> = coroutineScope {
    require(concurrency >= 1) { "concurrency must be >= 1" }
    val gate = Semaphore(concurrency)
    map { item ->
        async {
            gate.withPermit { transform(item) }
        }
    }.awaitAll()
}
```

---

## 4. `Flow`, `StateFlow`, `SharedFlow`, and `Channel` Architecture

Select reactive stream types by **ownership, replay, equality conflation, and fan-out semantics** ([`coroutines-flow.md`](../../.corpus/kotlin-docs/pages/coroutines-flow.md), [`channels.md`](../../.corpus/kotlin-docs/pages/channels.md)):

| Primitive | Hot/Cold | Replay & Conflation | Delivery Guarantee | Canonical Use Case |
| --- | --- | --- | --- | --- |
| **Cold `Flow<T>`** | Cold | Re-executes producer per collector | Sequential per collector | Database queries, paging streams, `callbackFlow` OS listeners, chunked file readers |
| **`StateFlow<T>`** | Hot | `replay = 1`, **always conflated**, deduplicates via structural `equals()` | Every collector immediately sees latest value; intermediate rapid values skipped if slow | UI state (`UiState`), connection state, preferences, repository snapshots |
| **`SharedFlow<T>`** | Hot | Configurable `replay` + `extraBufferCapacity` + `BufferOverflow` | Broadcasts to **0..N** current subscribers (dropped when 0 subscribers if `replay = 0`) | Multi-listener domain broadcasts (cache invalidation signals, snackbar notices) |
| **`Channel<T>`** | Hot | Queue (`RENDEZVOUS`, `BUFFERED` = 64, `CONFLATED`, `UNLIMITED`) | **Single-consumer (work queue) fan-out:** each item delivered to *exactly one* receiver | Actor mailboxes, producer-consumer transfer queues, one-shot handoffs |

### 4.1 Critical `Flow` & `StateFlow` Engineering Rules

1. **`flowOn` Applies Strictly Upstream:** `flow { emit(readDisk()) }.flowOn(Dispatchers.IO).map { parseUi(it) }` runs `flow {}` on `IO` and `map {}` on the collector's context. **Never** wrap `emit(...)` inside `withContext(...)` directly inside a `flow { ... }` builder (`IllegalStateException: Flow invariant is violated`)—use `flowOn` or `channelFlow` instead!
2. **`stateIn` Sharing Strategy:**
   - In screen/tab ViewModels, prefer `SharingStarted.WhileSubscribed(stopTimeoutMillis = 5_000)` so configuration changes, layout breakpoint swaps, or brief navigation transitions keep upstream subscriptions warm for 5s without leaking indefinitely when hidden.
   - Never apply `SharingStarted.Eagerly` to expensive network/disk flows on cold app startup unless truly required globally.
3. **`StateFlow` Structural Equality Trap:** `MutableStateFlow` compares `old == new` before emitting. Mutating an array or `MutableList` **in place** and assigning the same instance (`_state.value = sameList`) emits **nothing**! Always store immutable `List`/`Map`/data snapshots and create new instances on change.
4. **Backpressure (`buffer` vs. `conflate` vs. `collectLatest`):**
   - `buffer(capacity)` decouples producer and collector into concurrent coroutines without dropping items.
   - `conflate()` keeps the producer running at full speed and gives a slow collector only the **most recent** value each time it finishes processing (ideal for progress bars: `bytesDownloaded` updates at 10 kHz while UI renders at 60–120 Hz!).
   - `collectLatest { ... }` **cancels** the in-flight collector block whenever a new upstream value arrives (ideal for live search queries or preview loads; **dangerous** for non-idempotent writes!).
5. **`callbackFlow` Lifecycle Discipline:** Every `callbackFlow` **must** end with `awaitClose { unregisterListener(listener) }`! Omitting `awaitClose` throws `IllegalStateException` at runtime to prevent silent OS listener leaks. Inside the callback (which often runs on a binder, Win32, or CoreFoundation thread), use non-blocking `trySend(event)` paired with `.buffer(Channel.CONFLATED)` or `.buffer(Channel.BUFFERED)` rather than `runBlocking { send(event) }` (which risks deadlocking the OS UI/callback thread!).

---

## 5. Deterministic Concurrency Testing (`kotlinx-coroutines-test`)

Flaky `Thread.sleep(200)` tests waste CI time and mask race conditions. Use [`kotlinx-coroutines-test`](../../.corpus/kotlin-docs/pages/kotlinx-coroutines-test/README.md) (`1.11.0`) for millisecond-fast, deterministic concurrency verification:

### 5.1 `StandardTestDispatcher` vs. `UnconfinedTestDispatcher`

| Dispatcher | Execution Model | Best For | Pitfall |
| --- | --- | --- | --- |
| **`StandardTestDispatcher`** *(default in `runTest`)* | Queues newly `launch`/`async`-ed coroutines on the `TestCoroutineScheduler` until the current coroutine suspends or you explicitly advance (`runCurrent()`, `advanceTimeBy(...)`, `advanceUntilIdle()`) | Verifying **exact intermediate states** (`Idle -> Loading -> Success`), race ordering, cancellation mid-flight, retry backoff schedules, and debounce windows | Forgetting to call `runCurrent()` before asserting side effects of a newly `launch`-ed child |
| **`UnconfinedTestDispatcher`** | Eagerly enters newly launched coroutines synchronously up to their first real suspension point | Concise `StateFlow` collection helpers in tests (`backgroundScope.launch(UnconfinedTestDispatcher(testScheduler)) { state.collect(values::add) }`) so the initial emission is captured immediately without boilerplate `runCurrent()` | Masks subtle initialization/ordering bugs if used as the main production dispatcher substitute under test |

### 5.2 `backgroundScope` for Infinite Collectors & Daemons

`runTest` waits for all child coroutines of `TestScope` to complete before finishing—so launching a `StateFlow.collect` or sync loop directly in `this` (`TestScope`) hangs for 60s and fails with `UncompletedCoroutinesError`!

Launch infinite collectors, `stateIn` subscribers, and `Engine(backgroundScope)` instances in **`backgroundScope`**, which `runTest` automatically cancels and cleans up as soon as the test body returns ([`kotlinx-coroutines-test/README.md`](../../.corpus/kotlin-docs/pages/kotlinx-coroutines-test/README.md)):

```kotlin
@Test
fun `exponential backoff retries on 503 and cancels cleanly`() = runTest {
    val fakeClock = TestClock(initial = Instant.parse("2026-12-01T00:00:00Z"))
    val states = mutableListOf<SyncStatus>()

    // 1. Collect hot StateFlow in backgroundScope so infinite collection never hangs runTest:
    backgroundScope.launch(UnconfinedTestDispatcher(testScheduler)) {
        engine.status.collect(states::add)
    }

    // 2. Trigger action under StandardTestDispatcher to inspect exact intermediate states:
    val job = launch { engine.syncOnce() }
    runCurrent() // Enters syncOnce(), hits first 503, schedules 2s delay
    assertEquals(SyncStatus.Retrying(attempt = 1), states.last())

    // 3. Advance virtual time (AND synchronized TestClock!) just before and past backoff boundary:
    fakeClock.advanceBy(1_999.milliseconds)
    advanceTimeBy(1_999.milliseconds)
    runCurrent()
    assertEquals(1, api.callCount) // Still waiting!

    fakeClock.advanceBy(1.milliseconds)
    advanceTimeBy(1.milliseconds)
    runCurrent()
    assertEquals(2, api.callCount) // Fired at exact 2,000ms mark!
    job.join()
}
```

### 5.3 Bridging Virtual Time (`TestCoroutineScheduler`) with `Clock` / `TimeSource`

`TestCoroutineScheduler` advances **`delay()` and `withTimeout()`** automatically, **not** `Clock.System.now()`!
- **For Monotonic Elapsed Time (`TimeSource`):** Inject `testScheduler.timeSource` (`TestCoroutineScheduler.timeSource` implements `kotlin.time.TimeSource`), which automatically ticks in lockstep with `advanceTimeBy(...)` and skipped `delay(...)` calls!
- **For Wall-Clock Timestamps (`kotlin.time.Clock`):** Derive a lightweight `Clock` from `testScheduler.currentTime` (`Instant.fromEpochMilliseconds(baseEpochMs + testScheduler.currentTime)`) so token expiration, LWW tombstones, and `delay()` backoffs share one single virtual timeline with zero drift:

```kotlin
fun TestScope.virtualClock(epochStart: Instant = Instant.fromEpochSeconds(1_765_000_000L)): Clock =
    object : Clock {
        override fun now(): Instant = epochStart + testScheduler.currentTime.milliseconds
    }
```

### 5.4 Multiplatform `return runTest` Rule
Always write `@Test fun myTest() = runTest { ... }` (expression body returning `TestResult`) rather than calling `runTest { ... }` inside a `Unit`-returning block—on Kotlin/JS and Kotlin/Wasm targets, discarding `TestResult` silently drops asynchronous test promises!
