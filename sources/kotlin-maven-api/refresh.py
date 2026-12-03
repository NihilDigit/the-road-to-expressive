#!/usr/bin/env python3
"""Live Maven Central version discovery, JDK `javap` bytecode surface extraction,
and multi-platform (`common` / `jvm` / `ios`) `*-sources.jar` Kotlin/Java declaration
indexing across the core Kotlin 2.x multiplatform ecosystem.

Tracked coordinates (12):
  - org.jetbrains.kotlin:kotlin-stdlib            (kt-stdlib)
  - org.jetbrains.kotlinx:kotlinx-coroutines-core (coroutines-core)
  - org.jetbrains.kotlinx:kotlinx-coroutines-test (coroutines-test)
  - org.jetbrains.kotlinx:kotlinx-serialization-core (serialization-core)
  - org.jetbrains.kotlinx:kotlinx-serialization-json (serialization-json)
  - org.jetbrains.kotlinx:kotlinx-io-core         (kotlinx-io)
  - org.jetbrains.kotlinx:kotlinx-datetime        (kotlinx-datetime)
  - io.ktor:ktor-client-core                      (ktor-client-core)
  - io.ktor:ktor-client-okhttp                    (ktor-client-okhttp)
  - io.ktor:ktor-client-darwin                    (ktor-client-darwin, source-extracted iOS surface)
  - com.squareup.okio:okio                        (okio)
  - com.squareup.okhttp3:okhttp                   (okhttp)

Outputs:
  - manifests/api/kotlin-versions.json
  - manifests/api/kotlin-ecosystem-surface.json   (<= 4 MB curated high-value surface)
  - manifests/sources/kotlin-maven-api.json
  - .corpus/kotlin-maven-api/jars/*.jar
  - .corpus/kotlin-maven-api/sources/*-sources.jar
  - .corpus/kotlin-maven-api/source-index.json    (100% full symbol & KDoc index)
  - .corpus/kotlin-maven-api/pages/{INDEX.md,versions.md,ecosystem-api-reference.md}
  - .corpus/kotlin-maven-api/manifest.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import gzip
import hashlib
import http.client
import io
import json
import re
import ssl
import subprocess
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from rtx.kotlin_parser import (  # noqa: E402
    PARSER_VERSION,
    compact_signature,
    find_javap_binary,
    index_source_jar,
)

JAVAP_BIN = find_javap_binary()
DEFAULT_OUT = REPO_ROOT / ".corpus" / "kotlin-maven-api"
SOURCE_ID = "kotlin-maven-api"
MAVEN_CENTRAL = "https://repo1.maven.org/maven2"
USER_AGENT = "TheRoadToExpressive-KotlinMavenInspector/1.0 (+local research corpus)"
MAX_LINE_LENGTH = 4000
MAX_WORKERS = 10
MAX_SURFACE_JSON_BYTES = 4 * 1024 * 1024
TARGET_SURFACE_JSON_BYTES = 3_800_000


@dataclass(frozen=True, slots=True)
class ArtifactSpec:
    key: str
    group_id: str
    artifact_id: str
    ecosystem: str
    role: str
    has_jvm_jar: bool
    source_platforms: tuple[str, ...]

    @property
    def coordinate(self) -> str:
        return f"{self.group_id}:{self.artifact_id}"


KOTLIN_ARTIFACTS: tuple[ArtifactSpec, ...] = (
    ArtifactSpec(
        key="kt-stdlib",
        group_id="org.jetbrains.kotlin",
        artifact_id="kotlin-stdlib",
        ecosystem="kotlin",
        role="stdlib",
        has_jvm_jar=True,
        source_platforms=("common", "jvm"),
    ),
    ArtifactSpec(
        key="coroutines-core",
        group_id="org.jetbrains.kotlinx",
        artifact_id="kotlinx-coroutines-core",
        ecosystem="kotlinx",
        role="coroutines",
        has_jvm_jar=True,
        source_platforms=("common", "jvm", "ios"),
    ),
    ArtifactSpec(
        key="coroutines-test",
        group_id="org.jetbrains.kotlinx",
        artifact_id="kotlinx-coroutines-test",
        ecosystem="kotlinx",
        role="coroutines-test",
        has_jvm_jar=True,
        source_platforms=("common", "jvm"),
    ),
    ArtifactSpec(
        key="serialization-core",
        group_id="org.jetbrains.kotlinx",
        artifact_id="kotlinx-serialization-core",
        ecosystem="kotlinx",
        role="serialization",
        has_jvm_jar=True,
        source_platforms=("common", "jvm"),
    ),
    ArtifactSpec(
        key="serialization-json",
        group_id="org.jetbrains.kotlinx",
        artifact_id="kotlinx-serialization-json",
        ecosystem="kotlinx",
        role="serialization",
        has_jvm_jar=True,
        source_platforms=("common", "jvm"),
    ),
    ArtifactSpec(
        key="kotlinx-io",
        group_id="org.jetbrains.kotlinx",
        artifact_id="kotlinx-io-core",
        ecosystem="kotlinx",
        role="io",
        has_jvm_jar=True,
        source_platforms=("common", "jvm", "ios"),
    ),
    ArtifactSpec(
        key="kotlinx-datetime",
        group_id="org.jetbrains.kotlinx",
        artifact_id="kotlinx-datetime",
        ecosystem="kotlinx",
        role="datetime",
        has_jvm_jar=True,
        source_platforms=("common", "jvm"),
    ),
    ArtifactSpec(
        key="ktor-client-core",
        group_id="io.ktor",
        artifact_id="ktor-client-core",
        ecosystem="ktor",
        role="http-client",
        has_jvm_jar=True,
        source_platforms=("common", "jvm", "ios"),
    ),
    ArtifactSpec(
        key="ktor-client-okhttp",
        group_id="io.ktor",
        artifact_id="ktor-client-okhttp",
        ecosystem="ktor",
        role="http-engine-jvm",
        has_jvm_jar=True,
        source_platforms=("common", "jvm"),
    ),
    ArtifactSpec(
        key="ktor-client-darwin",
        group_id="io.ktor",
        artifact_id="ktor-client-darwin",
        ecosystem="ktor",
        role="http-engine-ios",
        has_jvm_jar=False,
        source_platforms=("common", "ios"),
    ),
    ArtifactSpec(
        key="okio",
        group_id="com.squareup.okio",
        artifact_id="okio",
        ecosystem="square",
        role="io",
        has_jvm_jar=True,
        source_platforms=("common", "jvm"),
    ),
    ArtifactSpec(
        key="okhttp",
        group_id="com.squareup.okhttp3",
        artifact_id="okhttp",
        ecosystem="square",
        role="http",
        has_jvm_jar=True,
        source_platforms=("common", "jvm"),
    ),
)

ARTIFACTS_BY_KEY: dict[str, ArtifactSpec] = {spec.key: spec for spec in KOTLIN_ARTIFACTS}

# High-value Kotlin 2.x & KMP ecosystem watchlist: (symbol, category, preferred_artifact_key)
KOTLIN_WATCHLIST: tuple[tuple[str, str, str], ...] = (
    # Kotlin Stdlib (Time, UUID, Base64, Atomics, Collections/Sequences)
    ("Duration", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("DurationUnit", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("TimeSource", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("Uuid", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("Base64", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("HexFormat", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("AtomicInt", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("AtomicLong", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("AtomicBoolean", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("AtomicReference", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("Result", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("Sequence", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("DeepRecursiveFunction", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("buildList", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("buildMap", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    ("buildSet", "Kotlin Stdlib & Modern Primitives", "kt-stdlib"),
    # Coroutines & Structured Concurrency
    ("CoroutineScope", "Coroutines & Flows", "coroutines-core"),
    ("CoroutineDispatcher", "Coroutines & Flows", "coroutines-core"),
    ("Dispatchers", "Coroutines & Flows", "coroutines-core"),
    ("Job", "Coroutines & Flows", "coroutines-core"),
    ("Deferred", "Coroutines & Flows", "coroutines-core"),
    ("SupervisorJob", "Coroutines & Flows", "coroutines-core"),
    ("CoroutineExceptionHandler", "Coroutines & Flows", "coroutines-core"),
    ("NonCancellable", "Coroutines & Flows", "coroutines-core"),
    ("launch", "Coroutines & Flows", "coroutines-core"),
    ("async", "Coroutines & Flows", "coroutines-core"),
    ("withContext", "Coroutines & Flows", "coroutines-core"),
    ("withTimeout", "Coroutines & Flows", "coroutines-core"),
    ("withTimeoutOrNull", "Coroutines & Flows", "coroutines-core"),
    ("coroutineScope", "Coroutines & Flows", "coroutines-core"),
    ("supervisorScope", "Coroutines & Flows", "coroutines-core"),
    ("suspendCancellableCoroutine", "Coroutines & Flows", "coroutines-core"),
    ("delay", "Coroutines & Flows", "coroutines-core"),
    ("Flow", "Coroutines & Flows", "coroutines-core"),
    ("StateFlow", "Coroutines & Flows", "coroutines-core"),
    ("MutableStateFlow", "Coroutines & Flows", "coroutines-core"),
    ("SharedFlow", "Coroutines & Flows", "coroutines-core"),
    ("MutableSharedFlow", "Coroutines & Flows", "coroutines-core"),
    ("SharingStarted", "Coroutines & Flows", "coroutines-core"),
    ("BufferOverflow", "Coroutines & Flows", "coroutines-core"),
    ("Channel", "Coroutines & Flows", "coroutines-core"),
    ("SendChannel", "Coroutines & Flows", "coroutines-core"),
    ("ReceiveChannel", "Coroutines & Flows", "coroutines-core"),
    ("ProducerScope", "Coroutines & Flows", "coroutines-core"),
    ("Mutex", "Coroutines & Flows", "coroutines-core"),
    ("Semaphore", "Coroutines & Flows", "coroutines-core"),
    ("flow", "Coroutines & Flows", "coroutines-core"),
    ("callbackFlow", "Coroutines & Flows", "coroutines-core"),
    ("channelFlow", "Coroutines & Flows", "coroutines-core"),
    ("stateIn", "Coroutines & Flows", "coroutines-core"),
    ("shareIn", "Coroutines & Flows", "coroutines-core"),
    ("combine", "Coroutines & Flows", "coroutines-core"),
    ("flatMapLatest", "Coroutines & Flows", "coroutines-core"),
    ("conflate", "Coroutines & Flows", "coroutines-core"),
    ("buffer", "Coroutines & Flows", "coroutines-core"),
    ("flowOn", "Coroutines & Flows", "coroutines-core"),
    # Coroutines Test
    ("runTest", "Coroutines Testing", "coroutines-test"),
    ("TestScope", "Coroutines Testing", "coroutines-test"),
    ("TestDispatcher", "Coroutines Testing", "coroutines-test"),
    ("StandardTestDispatcher", "Coroutines Testing", "coroutines-test"),
    ("UnconfinedTestDispatcher", "Coroutines Testing", "coroutines-test"),
    ("TestCoroutineScheduler", "Coroutines Testing", "coroutines-test"),
    # Serialization
    ("KSerializer", "Kotlinx Serialization", "serialization-core"),
    ("SerialDescriptor", "Kotlinx Serialization", "serialization-core"),
    ("SerializersModule", "Kotlinx Serialization", "serialization-core"),
    ("Serializable", "Kotlinx Serialization", "serialization-core"),
    ("SerialName", "Kotlinx Serialization", "serialization-core"),
    ("Transient", "Kotlinx Serialization", "serialization-core"),
    ("Contextual", "Kotlinx Serialization", "serialization-core"),
    ("Json", "Kotlinx Serialization", "serialization-json"),
    ("JsonBuilder", "Kotlinx Serialization", "serialization-json"),
    ("JsonElement", "Kotlinx Serialization", "serialization-json"),
    ("JsonObject", "Kotlinx Serialization", "serialization-json"),
    ("JsonArray", "Kotlinx Serialization", "serialization-json"),
    ("JsonPrimitive", "Kotlinx Serialization", "serialization-json"),
    ("JsonNamingStrategy", "Kotlinx Serialization", "serialization-json"),
    # kotlinx-io & kotlinx-datetime
    ("Buffer", "Multiplatform IO & DateTime", "kotlinx-io"),
    ("Source", "Multiplatform IO & DateTime", "kotlinx-io"),
    ("Sink", "Multiplatform IO & DateTime", "kotlinx-io"),
    ("RawSource", "Multiplatform IO & DateTime", "kotlinx-io"),
    ("RawSink", "Multiplatform IO & DateTime", "kotlinx-io"),
    ("ByteString", "Multiplatform IO & DateTime", "kotlinx-io"),
    ("SystemFileSystem", "Multiplatform IO & DateTime", "kotlinx-io"),
    ("Instant", "Multiplatform IO & DateTime", "kotlinx-datetime"),
    ("LocalDate", "Multiplatform IO & DateTime", "kotlinx-datetime"),
    ("LocalDateTime", "Multiplatform IO & DateTime", "kotlinx-datetime"),
    ("LocalTime", "Multiplatform IO & DateTime", "kotlinx-datetime"),
    ("TimeZone", "Multiplatform IO & DateTime", "kotlinx-datetime"),
    ("FixedOffsetTimeZone", "Multiplatform IO & DateTime", "kotlinx-datetime"),
    ("DateTimePeriod", "Multiplatform IO & DateTime", "kotlinx-datetime"),
    ("DateTimeUnit", "Multiplatform IO & DateTime", "kotlinx-datetime"),
    ("YearMonth", "Multiplatform IO & DateTime", "kotlinx-datetime"),
    # Ktor Client (Core, OkHttp, Darwin)
    ("HttpClient", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("HttpClientConfig", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("HttpClientEngine", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("HttpClientEngineConfig", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("HttpRequestBuilder", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("HttpResponse", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("HttpStatement", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("HttpTimeoutConfig", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("HttpRequestRetry", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("DefaultRequest", "Ktor Multiplatform HTTP Client", "ktor-client-core"),
    ("OkHttp", "Ktor Multiplatform HTTP Client", "ktor-client-okhttp"),
    ("OkHttpConfig", "Ktor Multiplatform HTTP Client", "ktor-client-okhttp"),
    ("Darwin", "Ktor Multiplatform HTTP Client", "ktor-client-darwin"),
    ("DarwinClientEngineConfig", "Ktor Multiplatform HTTP Client", "ktor-client-darwin"),
    ("ChallengeHandler", "Ktor Multiplatform HTTP Client", "ktor-client-darwin"),
    # Square Okio & OkHttp 5.x
    ("FileSystem", "Okio & OkHttp", "okio"),
    ("Path", "Okio & OkHttp", "okio"),
    ("BufferedSource", "Okio & OkHttp", "okio"),
    ("BufferedSink", "Okio & OkHttp", "okio"),
    ("ForwardingSource", "Okio & OkHttp", "okio"),
    ("ForwardingSink", "Okio & OkHttp", "okio"),
    ("OkHttpClient", "Okio & OkHttp", "okhttp"),
    ("Request", "Okio & OkHttp", "okhttp"),
    ("Response", "Okio & OkHttp", "okhttp"),
    ("ResponseBody", "Okio & OkHttp", "okhttp"),
    ("RequestBody", "Okio & OkHttp", "okhttp"),
    ("Interceptor", "Okio & OkHttp", "okhttp"),
    ("Call", "Okio & OkHttp", "okhttp"),
    ("HttpUrl", "Okio & OkHttp", "okhttp"),
    ("Headers", "Okio & OkHttp", "okhttp"),
    ("MediaType", "Okio & OkHttp", "okhttp"),
    ("WebSocket", "Okio & OkHttp", "okhttp"),
)

STDLIB_CURATED_PACKAGES: frozenset[str] = frozenset({
    "kotlin",
    "kotlin.time",
    "kotlin.uuid",
    "kotlin.io.encoding",
    "kotlin.concurrent.atomics",
    "kotlin.coroutines",
    "kotlin.coroutines.intrinsics",
    "kotlin.contracts",
    "kotlin.collections",
    "kotlin.sequences",
    "kotlin.text",
    "kotlin.ranges",
    "kotlin.comparisons",
    "kotlin.io",
    "kotlin.io.path",
})

OPT_IN_MARKERS: tuple[str, ...] = (
    "Experimental",
    "Delicate",
    "InternalCoroutinesApi",
    "InternalSerializationApi",
    "InternalAPI",
    "InternalIoApi",
    "Obsolete",
    "FlowPreview",
)


# ---------------------------------------------------------------------------
# Helpers & Resilient HTTP
# ---------------------------------------------------------------------------

def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)


def write_text(path: Path, text: str) -> None:
    write_bytes(path, text.encode("utf-8"))


def write_json(path: Path, obj: Any) -> None:
    write_text(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def wrap_long_lines(text: str, limit: int = MAX_LINE_LENGTH) -> str:
    """Ensure every line stays <= limit characters for grep friendliness and `rtx doctor`."""
    out: list[str] = []
    for line in text.splitlines():
        if len(line) <= limit:
            out.append(line)
        else:
            rem = line
            while len(rem) > limit:
                cut = rem.rfind(" ", 0, limit)
                if cut < limit // 2:
                    cut = rem.rfind(",", 0, limit)
                if cut < limit // 2:
                    cut = limit
                else:
                    cut += 1
                out.append(rem[:cut].rstrip())
                rem = rem[cut:].lstrip()
            if rem:
                out.append(rem)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def render_frontmatter(
    *,
    source_id: str,
    url: str,
    title: str,
    section: str,
    fetched_at: str,
    last_modified: str | None,
    body: str,
) -> str:
    digest = sha256_bytes(body.encode("utf-8"))
    safe_title = title.replace('"', '\\"')
    lines = [
        "---",
        f"source_id: {source_id}",
        f"url: {url}",
        f'title: "{safe_title}"',
        f"section: {section}",
        f"fetched_at: {fetched_at}",
        f"last_modified: {last_modified or ''}",
        f"sha256: {digest}",
        "---",
        "",
    ]
    return wrap_long_lines("\n".join(lines) + body)


class FetchError(RuntimeError):
    def __init__(self, url: str, message: str, status: int | None = None):
        super().__init__(f"{url}: {message}")
        self.url = url
        self.message = message
        self.status = status


def fetch_url(
    url: str,
    *,
    accept: str = "*/*",
    etag: str | None = None,
    last_modified: str | None = None,
    attempts: int = 5,
    timeout: float = 45.0,
) -> tuple[int, bytes, dict[str, str]]:
    """Fetch URL with conditional headers and retry on transient TLS/HTTP/EOF errors."""
    last_err: Exception | None = None
    for attempt in range(1, attempts + 1):
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": accept,
            "Accept-Encoding": "gzip",
        }
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        try:
            with urlopen(Request(url, headers=headers), timeout=timeout) as resp:
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                data = resp.read()
                if "gzip" in hdrs.get("content-encoding", "").lower():
                    data = gzip.decompress(data)
                return resp.status, data, hdrs
        except HTTPError as err:
            if err.code == 304:
                hdrs = {k.lower(): v for k, v in err.headers.items()}
                return 304, b"", hdrs
            if err.code not in {408, 425, 429, 500, 502, 503, 504}:
                raise FetchError(url, f"HTTP {err.code}", status=err.code) from err
            last_err = err
        except (URLError, ssl.SSLError, TimeoutError, http.client.HTTPException, OSError) as err:
            last_err = err
        time.sleep(min(12.0, 0.9 * (1.9 ** (attempt - 1))))
    raise FetchError(url, str(last_err or "unknown error"))


# ---------------------------------------------------------------------------
# Version Parsing & Maven Central `.module` Resolution
# ---------------------------------------------------------------------------

STAGE_ORDER = {
    "dev": 0,
    "snapshot": 0,
    "eap": 0,
    "preview": 0,
    "alpha": 1,
    "a": 1,
    "m": 1,
    "beta": 2,
    "b": 2,
    "rc": 3,
    "cr": 3,
}


def is_compat_shim_version(ver: str) -> bool:
    """Filter out compatibility shim versions such as `0.8.0-0.6.x-compat`."""
    return "compat" in ver.lower()


def parse_version(ver: str) -> tuple[tuple[int, ...], int, int, str]:
    """Sort key: `((major, minor, patch, ...), stage_rank, stage_num, raw)`."""
    base, _, pre = ver.partition("-")
    nums: list[int] = []
    for part in base.split("."):
        m = re.match(r"(\d+)", part)
        nums.append(int(m.group(1)) if m else 0)
    while len(nums) < 3:
        nums.append(0)
    if not pre:
        return (tuple(nums), 4, 0, ver)
    pre_low = pre.lower()
    m = re.match(r"([a-z]+)[._-]?(\d+)?", pre_low)
    if m:
        tag = m.group(1)
        num = int(m.group(2)) if m.group(2) else 0
        rank = STAGE_ORDER.get(tag, 0)
        return (tuple(nums), rank, num, ver)
    return (tuple(nums), 0, 0, ver)


def classify_channel(ver: str) -> str:
    if "-" not in ver:
        return "stable"
    pre = ver.split("-", 1)[1].lower()
    if pre.startswith(("rc", "cr")):
        return "rc"
    if pre.startswith("beta") or re.match(r"^b\d", pre):
        return "beta"
    if pre.startswith("alpha") or re.match(r"^(?:a|m)\d", pre):
        return "alpha"
    return "dev"


def summarize_versions(raw_versions: list[str]) -> dict[str, Any]:
    filtered = [v for v in raw_versions if v and not is_compat_shim_version(v)]
    compat_excluded = len(raw_versions) - len(filtered)
    ordered = sorted(set(filtered), key=parse_version)
    by_channel: dict[str, str | None] = {
        "stable": None,
        "rc": None,
        "beta": None,
        "alpha": None,
        "dev": None,
    }
    for v in ordered:
        by_channel[classify_channel(v)] = v
    inspect_version = by_channel["stable"] or (ordered[-1] if ordered else "")
    return {
        "total_versions": len(ordered),
        "excluded_compat_versions": compat_excluded,
        "stable": by_channel["stable"] or "",
        "rc": by_channel["rc"] or "",
        "beta": by_channel["beta"] or "",
        "alpha": by_channel["alpha"] or "",
        "dev": by_channel["dev"] or "",
        "latest": ordered[-1] if ordered else "",
        "latest_any": ordered[-1] if ordered else None,
        "latest_stable": by_channel["stable"],
        "latest_rc": by_channel["rc"],
        "latest_beta": by_channel["beta"],
        "latest_alpha": by_channel["alpha"],
        "latest_dev": by_channel["dev"],
        "inspected_version": inspect_version,
        "recent_versions": ordered[-10:],
    }


def maven_path(group_id: str, artifact_id: str) -> str:
    return f"{group_id.replace('.', '/')}/{artifact_id}"


def fetch_maven_versions(repo_base: str, group_id: str, artifact_id: str) -> list[str]:
    url = f"{repo_base}/{maven_path(group_id, artifact_id)}/maven-metadata.xml"
    _, data, _ = fetch_url(url, accept="application/xml,text/xml")
    root = ET.fromstring(data)
    return [el.text.strip() for el in root.findall(".//versioning/versions/version") if el.text]


def _pick_file_url(
    files: list[dict[str, Any]],
    parent_url: str,
    *,
    suffix: str,
    exclude_substr: str = "-samples-",
) -> str | None:
    for fobj in files:
        fname = fobj.get("url") or fobj.get("name") or ""
        if fname.endswith(suffix) and (not exclude_substr or exclude_substr not in fname):
            return urllib.parse.urljoin(parent_url, fname)
    return None


def resolve_kmp_artifact_urls(
    repo_base: str,
    spec: ArtifactSpec,
    version: str,
) -> dict[str, Any]:
    """Resolve JVM binary `.jar` and `common` / `jvm` / `ios` `*-sources.jar` URLs
    from Gradle `.module` metadata (following `available-at` KMP target redirects).
    """
    base_dir = f"{repo_base}/{maven_path(spec.group_id, spec.artifact_id)}/{version}"
    mod_url = f"{base_dir}/{spec.artifact_id}-{version}.module"
    sub_mod_cache: dict[str, dict[str, Any]] = {}

    def _get_json(url: str) -> dict[str, Any]:
        if url not in sub_mod_cache:
            _, raw, _ = fetch_url(url, accept="application/json")
            sub_mod_cache[url] = json.loads(raw.decode("utf-8"))
        return sub_mod_cache[url]

    jvm_jar_url: str | None = None
    sources_urls: dict[str, str] = {}

    try:
        mod = _get_json(mod_url)
        variants = mod.get("variants", [])
        by_name = {v.get("name", ""): v for v in variants}

        def _resolve_from_variants(
            want_names: tuple[str, ...],
            *,
            suffix: str,
            allow_any_source_fallback: bool = False,
        ) -> str | None:
            for wname in want_names:
                v = by_name.get(wname)
                if not v:
                    continue
                avail = (v.get("available-at") or {}).get("url")
                if avail:
                    sub_url = urllib.parse.urljoin(mod_url, avail)
                    smod = _get_json(sub_url)
                    for sv in smod.get("variants", []):
                        if sv.get("name") in want_names and sv.get("files"):
                            picked = _pick_file_url(sv["files"], sub_url, suffix=suffix)
                            if picked:
                                return picked
                    if allow_any_source_fallback:
                        for sv in smod.get("variants", []):
                            if "source" in sv.get("name", "").lower() and sv.get("files"):
                                picked = _pick_file_url(sv["files"], sub_url, suffix=suffix)
                                if picked:
                                    return picked
                elif v.get("files"):
                    picked = _pick_file_url(v["files"], mod_url, suffix=suffix)
                    if picked:
                        return picked
            return None

        if spec.has_jvm_jar:
            jvm_jar_url = _resolve_from_variants(
                ("jvmApiElements-published", "jvmApiElements", "apiElements"),
                suffix=".jar",
            )

        for plat in spec.source_platforms:
            if plat == "common":
                picked = _resolve_from_variants(
                    ("metadataSourcesElements", "commonSourcesElements"),
                    suffix="-sources.jar",
                )
                if picked:
                    sources_urls["common"] = picked
            elif plat == "jvm":
                picked = _resolve_from_variants(
                    ("jvmSourcesElements-published", "jvmSourcesElements", "sourcesElements"),
                    suffix="-sources.jar",
                    allow_any_source_fallback=True,
                )
                if picked:
                    sources_urls["jvm"] = picked
            elif plat == "ios":
                picked = _resolve_from_variants(
                    ("iosArm64SourcesElements-published", "iosArm64SourcesElements"),
                    suffix="-sources.jar",
                    allow_any_source_fallback=True,
                )
                if not picked:
                    # Follow iosArm64ApiElements-published redirect module if sources variant wasn't listed separately
                    ios_api = by_name.get("iosArm64ApiElements-published") or {}
                    avail = (ios_api.get("available-at") or {}).get("url")
                    if avail:
                        sub_url = urllib.parse.urljoin(mod_url, avail)
                        smod = _get_json(sub_url)
                        for sv in smod.get("variants", []):
                            if "source" in sv.get("name", "").lower() and sv.get("files"):
                                picked = _pick_file_url(sv["files"], sub_url, suffix="-sources.jar")
                                if picked:
                                    break
                if picked:
                    sources_urls["ios"] = picked
    except Exception:
        pass

    # Deterministic Maven layout fallbacks if `.module` omitted an entry
    if spec.has_jvm_jar and not jvm_jar_url:
        if spec.key == "kt-stdlib":
            jvm_jar_url = f"{base_dir}/{spec.artifact_id}-{version}.jar"
        else:
            jvm_jar_url = (
                f"{repo_base}/{maven_path(spec.group_id, f'{spec.artifact_id}-jvm')}/"
                f"{version}/{spec.artifact_id}-jvm-{version}.jar"
            )

    for plat in spec.source_platforms:
        if plat in sources_urls:
            continue
        if plat == "common":
            if spec.key == "kt-stdlib":
                sources_urls["common"] = f"{base_dir}/{spec.artifact_id}-{version}-common-sources.jar"
            else:
                sources_urls["common"] = f"{base_dir}/{spec.artifact_id}-{version}-sources.jar"
        elif plat == "jvm":
            if spec.key == "kt-stdlib":
                sources_urls["jvm"] = f"{base_dir}/{spec.artifact_id}-{version}-sources.jar"
            else:
                sources_urls["jvm"] = (
                    f"{repo_base}/{maven_path(spec.group_id, f'{spec.artifact_id}-jvm')}/"
                    f"{version}/{spec.artifact_id}-jvm-{version}-sources.jar"
                )
        elif plat == "ios":
            sources_urls["ios"] = (
                f"{repo_base}/{maven_path(spec.group_id, f'{spec.artifact_id}-iosarm64')}/"
                f"{version}/{spec.artifact_id}-iosarm64-{version}-sources.jar"
            )

    return {
        "module_url": mod_url,
        "version": version,
        "jvm_jar": jvm_jar_url,
        "sources": sources_urls,
    }


def ensure_binary_jar_on_disk(
    jars_dir: Path,
    cache_meta: dict[str, Any],
    spec: ArtifactSpec,
    version: str,
    url: str,
    *,
    refresh: bool = False,
) -> tuple[Path, str]:
    jar_name = f"{spec.key}-{version}.jar"
    jar_path = jars_dir / jar_name
    prev = cache_meta.get(spec.key) or {}

    if (
        not refresh
        and jar_path.exists()
        and prev.get("version") == version
        and prev.get("url") == url
        and prev.get("jar_name") == jar_name
        and prev.get("sha256")
    ):
        return jar_path, "cached"

    validators = prev if (prev.get("url") == url and not refresh) else {}
    status_code, data, hdrs = fetch_url(
        url,
        etag=validators.get("etag"),
        last_modified=validators.get("last_modified"),
        timeout=90.0,
    )
    if status_code == 304 and jar_path.exists():
        return jar_path, "unchanged"

    old_jar_name = prev.get("jar_name")
    if old_jar_name and old_jar_name != jar_name:
        old_path = jars_dir / old_jar_name
        try:
            if old_path.exists():
                old_path.unlink()
        except OSError:
            pass

    write_bytes(jar_path, data)
    cache_meta[spec.key] = {
        "artifact_key": spec.key,
        "coordinate": spec.coordinate,
        "version": version,
        "jar_name": jar_name,
        "url": url,
        "etag": hdrs.get("etag"),
        "last_modified": hdrs.get("last-modified"),
        "sha256": sha256_bytes(data),
        "bytes": len(data),
    }
    return jar_path, "downloaded"


def ensure_source_jar_on_disk(
    sources_dir: Path,
    cache_meta: dict[str, Any],
    spec: ArtifactSpec,
    platform: str,
    version: str,
    url: str,
    *,
    refresh: bool = False,
) -> tuple[Path, dict[str, Any], str]:
    cache_key = f"{spec.key}__{platform}"
    jar_name = f"{spec.key}-{platform}-{version}-sources.jar"
    jar_path = sources_dir / jar_name
    prev = cache_meta.get(cache_key) or {}

    if (
        not refresh
        and jar_path.exists()
        and prev.get("version") == version
        and prev.get("url") == url
        and prev.get("jar_name") == jar_name
        and prev.get("sha256")
    ):
        return jar_path, prev, "cached"

    validators = prev if (prev.get("url") == url and not refresh) else {}
    status_code, data, hdrs = fetch_url(
        url,
        etag=validators.get("etag"),
        last_modified=validators.get("last_modified"),
        timeout=90.0,
    )
    if status_code == 304 and jar_path.exists():
        meta = dict(prev)
        meta["version"] = version
        meta["jar_name"] = jar_name
        return jar_path, meta, "unchanged"

    old_jar_name = prev.get("jar_name")
    if old_jar_name and old_jar_name != jar_name:
        old_path = sources_dir / old_jar_name
        try:
            if old_path.exists():
                old_path.unlink()
        except OSError:
            pass

    write_bytes(jar_path, data)
    meta = {
        "cache_key": cache_key,
        "artifact_key": f"{spec.key}-{platform}",
        "base_artifact_key": spec.key,
        "coordinate": spec.coordinate,
        "version": version,
        "platform": platform,
        "ecosystem": spec.ecosystem,
        "jar_name": jar_name,
        "url": url,
        "etag": hdrs.get("etag"),
        "last_modified": hdrs.get("last-modified"),
        "sha256": sha256_bytes(data),
        "bytes": len(data),
    }
    return jar_path, meta, "downloaded"


# ---------------------------------------------------------------------------
# `javap` Bytecode Inspector + Pure-Kotlin Source Surface Builder (Darwin)
# ---------------------------------------------------------------------------

KT_INLINE_SUFFIX_RE = re.compile(r"-[A-Za-z0-9_-]{7}$")


def _is_opt_in_annotation(ann_name: str) -> bool:
    simple = ann_name.rsplit(".", 1)[-1]
    return any(marker in simple for marker in OPT_IN_MARKERS)


def simplify_type(raw_type: str) -> str:
    t = raw_type.strip()
    t = t.replace("java.lang.String", "String")
    t = t.replace("java.lang.Boolean", "Boolean")
    t = t.replace("java.lang.Integer", "Int")
    t = t.replace("java.lang.Float", "Float")
    t = t.replace("java.lang.Double", "Double")
    t = t.replace("java.lang.Long", "Long")
    t = t.replace("java.lang.Object", "Any")
    t = t.replace("kotlin.Unit", "Unit")
    t = t.replace("kotlin.Boolean", "Boolean")
    t = t.replace("kotlin.Int", "Int")
    t = t.replace("kotlin.Float", "Float")
    t = t.replace("kotlin.Double", "Double")
    t = t.replace("kotlin.Long", "Long")
    t = t.replace("kotlin.String", "String")
    t = re.sub(r"\b(?:java\.util|kotlin\.collections|kotlin\.jvm\.functions)\.", "", t)
    t = re.sub(r"\?\s+super\s+", "", t)
    t = re.sub(r"\?\s+extends\s+", "", t)
    return t


def split_top_level_args(arg_str: str) -> list[str]:
    args: list[str] = []
    depth = 0
    cur: list[str] = []
    for ch in arg_str:
        if ch in "<([":
            depth += 1
        elif ch in ">)]":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            item = "".join(cur).strip()
            if item:
                args.append(item)
            cur = []
            continue
        cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        args.append(tail)
    return args


def should_inspect_class(entry_name: str, *, artifact_key: str) -> bool:
    if not entry_name.endswith(".class"):
        return False
    if entry_name.startswith("META-INF/") or entry_name in {"module-info.class", "package-info.class"}:
        return False
    if "/internal/" in entry_name or "/impl/" in entry_name or "/debug/" in entry_name:
        return False
    base = entry_name[:-6]
    simple = base.rsplit("/", 1)[-1]
    # Skip Kotlin package-private multifile facade implementation parts (e.g. StringsKt__StringsKt)
    if "Kt__" in simple:
        return False
    if artifact_key == "kt-stdlib":
        pkg = base.rsplit("/", 1)[0].replace("/", ".") if "/" in base else ""
        if pkg not in STDLIB_CURATED_PACKAGES:
            return False
    if "$" in base:
        parts = base.split("$")[1:]
        for p in parts:
            if (
                not p
                or p[0].isdigit()
                or p in {"WhenMappings", "DefaultImpls", "Serializer"}
                or p.startswith("$$serializer")
                or "inlined" in p
                or "lambda" in p
            ):
                return False
    return True


def parse_javap_output(output: str) -> dict[str, dict[str, Any]]:
    """Parse `javap -p -v` output into structured public class + method records."""
    classes: dict[str, dict[str, Any]] = {}
    blocks = re.split(r"(?=^Classfile )", output, flags=re.M)

    for block in blocks:
        if not block.startswith("Classfile "):
            continue
        lines = block.splitlines()
        class_fqcn = ""
        class_kind = "class"
        is_public_class = False
        class_annotations: list[str] = []
        class_deprecated = False
        methods: list[dict[str, Any]] = []
        fields: list[dict[str, Any]] = []

        i = 0
        n = len(lines)
        while i < n:
            line = lines[i]
            m_cls = re.match(
                r"^(public\s+)?(?:final\s+|abstract\s+|sealed\s+)?(class|interface|enum)\s+([^\s<{]+)",
                line,
            )
            if m_cls and not line.startswith(" "):
                is_public_class = bool(m_cls.group(1))
                class_kind = m_cls.group(2)
                class_fqcn = m_cls.group(3)
            if line.strip() == "{":
                i += 1
                break
            i += 1

        if not class_fqcn or not is_public_class:
            continue

        in_class_body = True
        while i < n:
            line = lines[i]
            if in_class_body and line.strip() == "}":
                in_class_body = False
                i += 1
                continue

            if not in_class_body:
                s = line.strip()
                if s == "Deprecated: true":
                    class_deprecated = True
                elif (
                    re.match(r"^[a-zA-Z0-9_.]+(?:\(|$)", s)
                    and "." in s
                    and not s.startswith(
                        ("Compiled", "SourceFile", "InnerClasses", "Nest", "Bootstrap", "Runtime", "kotlin.Metadata")
                    )
                ):
                    ann = s.split("(", 1)[0].strip()
                    if ann not in class_annotations:
                        class_annotations.append(ann)
                i += 1
                continue

            m_field = re.match(r"^  (public\s+.+?\s+([A-Za-z0-9_$]+));\s*$", line)
            if m_field and "(" not in line:
                fdecl = m_field.group(1)
                fname = m_field.group(2)
                i += 1
                f_anns: list[str] = []
                f_dep = False
                while i < n and lines[i].startswith("    "):
                    sub = lines[i].strip()
                    if sub == "Deprecated: true":
                        f_dep = True
                    elif "." in sub and re.match(r"^[a-zA-Z0-9_.]+(?:\(|$)", sub):
                        ann = sub.split("(", 1)[0].strip()
                        if ann not in f_anns:
                            f_anns.append(ann)
                    i += 1
                if fname not in {"INSTANCE", "Companion"} and not fname.startswith("$"):
                    fields.append({"name": fname, "decl": fdecl, "annotations": f_anns, "deprecated": f_dep})
                continue

            m_meth = re.match(r"^  (public\s+[^\(]+?\s+([^\s(]+)\((.*)\)(?:\s+throws\s+[^;]+)?);\s*$", line)
            if m_meth:
                full_decl = m_meth.group(1)
                jvm_name = m_meth.group(2)
                raw_params = split_top_level_args(m_meth.group(3))
                is_static = " static " in f" {full_decl} "
                prefix = full_decl[: full_decl.rfind(jvm_name)].strip()
                ptoks = prefix.split()
                ret_type = ptoks[-1] if ptoks else "void"

                i += 1
                m_anns: list[str] = []
                m_dep = False
                local_vars: dict[int, str] = {}
                method_params: list[str] = []
                in_lvt = False
                in_mp = False

                while i < n and lines[i].startswith("    "):
                    sub = lines[i].strip()
                    if sub == "Deprecated: true":
                        m_dep = True
                    elif sub == "LocalVariableTable:":
                        in_lvt = True
                        in_mp = False
                    elif sub == "MethodParameters:":
                        in_mp = True
                        in_lvt = False
                    elif in_lvt:
                        if sub.startswith(
                            ("Start ", "LineNumberTable", "StackMapTable", "Runtime", "Signature:", "Exceptions:", "MethodParameters:")
                        ):
                            if not sub.startswith("Start "):
                                in_lvt = False
                        else:
                            parts = sub.split()
                            if len(parts) >= 5 and parts[2].isdigit():
                                slot = int(parts[2])
                                vname = parts[3]
                                if slot not in local_vars:
                                    local_vars[slot] = vname
                    elif in_mp:
                        if sub.startswith(("Name", "Runtime", "Signature:", "Exceptions:", "Code:", "Deprecated:")):
                            if not sub.startswith("Name"):
                                in_mp = False
                        else:
                            parts = sub.split()
                            if parts and not parts[0].startswith("<"):
                                method_params.append(parts[0])
                    elif lines[i].startswith("        ") and "." in sub and re.match(r"^[a-zA-Z0-9_.]+(?:\(|$)", sub):
                        ann = sub.split("(", 1)[0].strip()
                        if ann not in m_anns:
                            m_anns.append(ann)
                    i += 1

                if (
                    jvm_name.startswith(("access$", "get$", "set$", "component1", "component2", "component3", "component4"))
                    or "$default" in jvm_name
                    or "$lambda$" in jvm_name
                    or jvm_name.endswith("$annotations")
                    or jvm_name in {"copy$default", "equals", "hashCode", "toString", "serializer"}
                ):
                    continue

                kotlin_name = KT_INLINE_SUFFIX_RE.sub("", jvm_name)
                display_types = list(raw_params)
                is_suspend = False
                if display_types and display_types[-1].startswith("kotlin.coroutines.Continuation"):
                    is_suspend = True
                    cont = display_types.pop()
                    m_cont = re.search(r"Continuation<(?:\?\s+super\s+)?(.+)>$", cont)
                    if m_cont and ret_type in {"java.lang.Object", "Object"}:
                        ret_type = m_cont.group(1).strip()

                start_slot = 0 if is_static else 1
                lvt_names: list[str] = []
                slot_cursor = start_slot
                for idx_p, ptype in enumerate(display_types):
                    vname = local_vars.get(slot_cursor, "")
                    if not vname and idx_p < len(method_params):
                        vname = method_params[idx_p]
                    if vname and not vname.startswith("$"):
                        lvt_names.append(vname)
                    else:
                        lvt_names.append(f"p{len(lvt_names)}")
                    slot_cursor += 2 if ptype in {"long", "double"} else 1

                params_out = [
                    {"name": lvt_names[idx_p], "type": simplify_type(ptype)}
                    for idx_p, ptype in enumerate(display_types)
                ]

                methods.append({
                    "name": kotlin_name,
                    "jvm_name": jvm_name,
                    "is_static": is_static,
                    "is_suspend": is_suspend,
                    "return_type": simplify_type(ret_type),
                    "params": params_out,
                    "annotations": m_anns,
                    "deprecated": m_dep,
                })
                continue

            i += 1

        for m in methods:
            all_anns = sorted(set(class_annotations) | set(m["annotations"]))
            m["opt_ins"] = sorted({a.rsplit(".", 1)[-1] for a in all_anns if _is_opt_in_annotation(a)})
            m["deprecated"] = m["deprecated"] or class_deprecated

        pkg = class_fqcn.rsplit(".", 1)[0] if "." in class_fqcn else ""
        simple = class_fqcn.rsplit(".", 1)[-1]
        classes[class_fqcn] = {
            "fqcn": class_fqcn,
            "package": pkg,
            "simple_name": simple,
            "kind": class_kind,
            "annotations": class_annotations,
            "opt_ins": sorted({a.rsplit(".", 1)[-1] for a in class_annotations if _is_opt_in_annotation(a)}),
            "deprecated": class_deprecated,
            "methods": methods,
            "fields": fields,
        }
    return classes


def inspect_jar_with_javap(jar_path: Path, *, artifact_key: str, workers: int = 6) -> dict[str, dict[str, Any]]:
    with zipfile.ZipFile(jar_path) as zf:
        class_names = sorted(
            n[:-6].replace("/", ".")
            for n in zf.namelist()
            if should_inspect_class(n, artifact_key=artifact_key)
        )
    if not class_names:
        return {}

    batches = [class_names[i : i + 40] for i in range(0, len(class_names), 40)]
    merged: dict[str, dict[str, Any]] = {}

    def run_batch(batch: list[str]) -> dict[str, dict[str, Any]]:
        out = subprocess.check_output(
            [JAVAP_BIN, "-cp", str(jar_path), "-p", "-v", *batch],
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return parse_javap_output(out)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(workers, 8))) as pool:
        for res in pool.map(run_batch, batches):
            merged.update(res)
    return merged


def format_method_signature(m: dict[str, Any]) -> str:
    prefix = "suspend " if m.get("is_suspend") else ""
    params = ", ".join(f"{p['name']}: {p['type']}" for p in m["params"])
    ret = f": {m['return_type']}" if m["return_type"] not in {"void", "Unit"} else ""
    return f"{prefix}fun {m['name']}({params}){ret}"


def collect_symbol_index(classes: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Group bytecode classes and top-level `*Kt` facade functions by logical symbol name."""
    symbols: dict[str, dict[str, Any]] = {}

    for fqcn, cinfo in classes.items():
        sname = cinfo["simple_name"]
        if "$" in sname:
            # Attach Companion methods directly to enclosing class symbol
            outer, _, inner = sname.partition("$")
            if inner == "Companion" and outer in classes:
                target = symbols.get(outer)
                if target is not None:
                    for m in cinfo["methods"]:
                        if m["name"] in {"<init>", "getINSTANCE"}:
                            continue
                        target["overloads"].append({
                            "owner": fqcn,
                            "signature": format_method_signature(m),
                            "opt_ins": m["opt_ins"],
                            "deprecated": m["deprecated"],
                        })
                        target["opt_ins"].update(m["opt_ins"])
            continue

        if not sname.endswith("Kt"):
            entry = symbols.setdefault(sname, {
                "symbol": sname,
                "kind": cinfo["kind"],
                "packages": set(),
                "fqcn": fqcn,
                "opt_ins": set(cinfo["opt_ins"]),
                "deprecated": cinfo["deprecated"],
                "overloads": [],
            })
            entry["packages"].add(cinfo["package"])
            entry["opt_ins"].update(cinfo["opt_ins"])
            for m in cinfo["methods"]:
                if m["name"] in {"<init>", "getINSTANCE"}:
                    continue
                entry["overloads"].append({
                    "owner": fqcn,
                    "signature": format_method_signature(m),
                    "opt_ins": m["opt_ins"],
                    "deprecated": m["deprecated"],
                })
        else:
            for m in cinfo["methods"]:
                if m["name"] == "<init>":
                    continue
                mname = m["name"]
                entry = symbols.setdefault(mname, {
                    "symbol": mname,
                    "kind": "function",
                    "packages": set(),
                    "fqcn": f"{cinfo['package']}.{mname}" if cinfo["package"] else mname,
                    "opt_ins": set(),
                    "deprecated": False,
                    "overloads": [],
                })
                entry["packages"].add(cinfo["package"])
                entry["opt_ins"].update(m["opt_ins"])
                entry["deprecated"] = entry["deprecated"] or m["deprecated"]
                entry["overloads"].append({
                    "owner": fqcn,
                    "signature": format_method_signature(m),
                    "opt_ins": m["opt_ins"],
                    "deprecated": m["deprecated"],
                })

    for s in symbols.values():
        # Deduplicate identical overload strings
        seen_sigs: set[str] = set()
        unique_overloads = []
        for ov in s["overloads"]:
            if ov["signature"] not in seen_sigs:
                seen_sigs.add(ov["signature"])
                unique_overloads.append(ov)
        s["overloads"] = unique_overloads
        s["packages"] = sorted(p for p in s["packages"] if p)
        s["opt_ins"] = sorted(s["opt_ins"])
    return symbols


def collect_symbol_index_from_sources(source_symbols: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Extract public API surface directly from Kotlin `*-sources.jar` declarations
    for native/iOS-only artifacts without a JVM `.jar` (such as `io.ktor:ktor-client-darwin`).
    """
    symbols: dict[str, dict[str, Any]] = {}
    public_decls = [
        d for d in source_symbols
        if d.get("visibility") == "public"
        and "DeprecationLevel.HIDDEN" not in (d.get("kotlin_signature") or "")
        and ".internal" not in (d.get("fq_package") or "")
    ]

    # Pass 1: top-level types, functions, properties, and typealiases
    for d in public_decls:
        owner = d.get("owner") or ""
        if owner:
            continue
        name = d["name"]
        pkg = d.get("fq_package") or ""
        raw_kind = d.get("kind") or "fun"
        kind = "function" if raw_kind == "fun" else raw_kind
        anns = d.get("annotations") or []
        opt_ins = [a for a in anns if _is_opt_in_annotation(a)]
        deprecated = "Deprecated" in anns
        csig = compact_signature(d.get("kotlin_signature") or "", max_chars=500)

        entry = symbols.setdefault(name, {
            "symbol": name,
            "kind": kind,
            "packages": set(),
            "fqcn": f"{pkg}.{name}" if pkg else name,
            "opt_ins": set(),
            "deprecated": deprecated,
            "overloads": [],
        })
        if pkg:
            entry["packages"].add(pkg)
        entry["opt_ins"].update(opt_ins)
        entry["deprecated"] = entry["deprecated"] and deprecated
        if csig:
            entry["overloads"].append({
                "owner": pkg,
                "signature": csig,
                "opt_ins": opt_ins,
                "deprecated": deprecated,
            })

    # Pass 2: public members on public types
    for d in public_decls:
        owner = d.get("owner") or ""
        if not owner:
            continue
        root_owner = owner.split(".", 1)[0]
        target = symbols.get(root_owner)
        if target is None:
            continue
        anns = d.get("annotations") or []
        opt_ins = [a for a in anns if _is_opt_in_annotation(a)]
        csig = compact_signature(d.get("kotlin_signature") or "", max_chars=500)
        target["opt_ins"].update(opt_ins)
        if csig:
            target["overloads"].append({
                "owner": owner,
                "signature": csig,
                "opt_ins": opt_ins,
                "deprecated": "Deprecated" in anns,
            })

    for s in symbols.values():
        seen_sigs: set[str] = set()
        deduped = []
        for ov in s["overloads"]:
            if ov["signature"] not in seen_sigs:
                seen_sigs.add(ov["signature"])
                deduped.append(ov)
        s["overloads"] = deduped
        s["packages"] = sorted(s["packages"])
        s["opt_ins"] = sorted(s["opt_ins"])
    return symbols


# ---------------------------------------------------------------------------
# Surface Curation & Source Default-Parameter Enrichment (<= 4 MB Budget)
# ---------------------------------------------------------------------------

def curate_artifact_symbols(
    spec: ArtifactSpec,
    syms: dict[str, dict[str, Any]],
    source_by_art_name: dict[tuple[str, str], list[dict[str, Any]]],
    watchlist_names: set[str],
) -> dict[str, dict[str, Any]]:
    """Keep all public API symbols for focused libraries while curating `kt-stdlib`
    and very large packages to high-value symbols so `kotlin-ecosystem-surface.json`
    stays comfortably <= 4 MB (full declarations remain 100% indexed in `source-index.json`).
    """
    if spec.key != "kt-stdlib":
        # Filter out synthetic getter/setter noise when the corresponding property/class exists
        filtered: dict[str, dict[str, Any]] = {}
        for name, info in syms.items():
            if name.startswith(("$$", "_")) or "$Deprecated" in name:
                continue
            filtered[name] = info
        return filtered

    # For `kt-stdlib`, prioritize Watchlist items, types (classes/interfaces/enums),
    # `@Experimental*` APIs, and functions with default parameters in curated packages.
    scored: list[tuple[tuple[int, int, int, int, str], str, dict[str, Any]]] = []
    for name, info in syms.items():
        if name.startswith(("$$", "_")) or (name.startswith(("get", "set")) and len(name) > 3 and name[3].isupper()):
            if name not in watchlist_names:
                continue
        pkgs = info.get("packages") or []
        if pkgs and not any(p in STDLIB_CURATED_PACKAGES for p in pkgs) and name not in watchlist_names:
            continue
        is_watch = 0 if name in watchlist_names else 1
        src_cands = source_by_art_name.get((spec.key, name)) or []
        has_def = 0 if any(r.get("has_defaults") for r in src_cands) else 1
        has_opt = 0 if info.get("opt_ins") else 1
        is_type = 0 if info.get("kind") in {"class", "interface", "enum"} else 1
        scored.append(((is_watch, has_opt, is_type, has_def, name), name, info))

    scored.sort(key=lambda item: item[0])
    return {name: info for _, name, info in scored[:450]}


def enrich_ecosystem_with_source_defaults(
    watchlist_out: list[dict[str, Any]],
    flat_symbols: list[dict[str, Any]],
    source_symbols: list[dict[str, Any]],
) -> None:
    by_art_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for rec in source_symbols:
        if rec.get("owner") and rec.get("kind") not in {"class", "interface", "object", "enum"}:
            continue
        art = rec.get("artifact_key") or ""
        nm = rec.get("name") or ""
        if not nm:
            continue
        by_art_name.setdefault((art, nm), []).append(rec)
        by_name.setdefault(nm, []).append(rec)

    def _rank_decl(rec: dict[str, Any], preferred_pkg: str = "") -> tuple[int, int, int, int, int]:
        vis_rank = 0 if rec.get("visibility") == "public" else 1
        dep_rank = 1 if "Deprecated" in (rec.get("annotations") or []) else 0
        pkg_match = 0 if (preferred_pkg and rec.get("fq_package") == preferred_pkg) else 1
        def_rank = 0 if rec.get("has_defaults") else 1
        plat_rank = {"common": 0, "jvm": 1, "ios": 2}.get(rec.get("platform") or "", 3)
        return (vis_rank, dep_rank, pkg_match, def_rank, plat_rank)

    def _pick_sigs(
        cands: list[dict[str, Any]],
        preferred_pkg: str = "",
        *,
        max_items: int = 3,
        max_chars: int = 650,
        require_defaults: bool = False,
    ) -> list[str]:
        if not cands:
            return []
        ordered = sorted(cands, key=lambda r: _rank_decl(r, preferred_pkg))
        seen: set[str] = set()
        out: list[str] = []
        for r in ordered:
            if r.get("visibility") != "public":
                continue
            sig_raw = r.get("kotlin_signature") or ""
            if "DeprecationLevel.HIDDEN" in sig_raw:
                continue
            if require_defaults and not r.get("has_defaults"):
                continue
            csig = compact_signature(sig_raw, max_chars=max_chars)
            if csig and csig not in seen:
                seen.add(csig)
                out.append(csig)
                if len(out) >= max_items:
                    break
        return out

    for w in watchlist_out:
        art_key = w.get("artifact_key") or ""
        cands = by_art_name.get((art_key, w["symbol"])) or by_name.get(w["symbol"]) or []
        w["kotlin_defaults_signatures"] = _pick_sigs(
            cands,
            max_items=3,
            max_chars=800,
            require_defaults=False,
        )

    for sym in flat_symbols:
        art_key = sym.get("artifact_key") or ""
        pkg = sym.get("package") or ""
        cands = by_art_name.get((art_key, sym["name"])) or []
        is_darwin = art_key == "ktor-client-darwin"
        sigs = _pick_sigs(
            cands,
            pkg,
            max_items=2,
            max_chars=560,
            require_defaults=not is_darwin,
        )
        sym["kotlin_defaults_signature"] = "\n".join(sigs)


# ---------------------------------------------------------------------------
# Markdown Reference Pages (for `.corpus/kotlin-maven-api/pages/`)
# ---------------------------------------------------------------------------

def build_versions_markdown(versions_doc: dict[str, Any]) -> str:
    lines = [
        "# Live Kotlin 2.x & Multiplatform Ecosystem Maven Versions",
        "",
        f"Snapshot timestamp: `{versions_doc['fetched_at']}` (`{MAVEN_CENTRAL}`)",
        "",
        "| Artifact Key | Coordinate | Ecosystem | Inspected | Stable | Latest RC | Latest Beta | Latest Alpha | Latest Any |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for key, rec in versions_doc["artifacts_by_key"].items():
        coord = f"`{rec['coordinate']}`"
        lines.append(
            f"| `{key}` | {coord} | `{rec['ecosystem']}` | `{rec.get('inspected_version') or '-'}` | "
            f"`{rec.get('latest_stable') or '-'}` | `{rec.get('latest_rc') or '-'}` | "
            f"`{rec.get('latest_beta') or '-'}` | `{rec.get('latest_alpha') or '-'}` | "
            f"`{rec.get('latest_any') or '-'}` |"
        )
    lines.append("")

    variants = versions_doc.get("module_variants") or {}
    if variants:
        lines.append("## Resolved Gradle `.module` Variants & Multiplatform Source Archives")
        lines.append("")
        lines.append("| Artifact Key | Version | JVM Bytecode JAR | Source Platforms (`*-sources.jar`) |")
        lines.append("| --- | --- | --- | --- |")
        for key, vinfo in variants.items():
            jar_label = f"`{Path(vinfo['jvm_jar']).name}`" if vinfo.get("jvm_jar") else "*(iOS/Native Kotlin sources only)*"
            src_map = vinfo.get("sources") or {}
            plats = ", ".join(f"`{p}` (`{Path(u).name}`)" for p, u in sorted(src_map.items())) or "-"
            lines.append(f"| `{key}` | `{vinfo['version']}` | {jar_label} | {plats} |")
        lines.append("")
    return "\n".join(lines)


def build_ecosystem_reference_markdown(surface_doc: dict[str, Any]) -> str:
    lines = [
        "# Kotlin Multiplatform Ecosystem API & Source Reference",
        "",
        f"Generated on `{surface_doc['generated_at']}` via `{surface_doc['tool']}`.",
        "",
        "## Inspected Modules Summary",
        "",
        "| Artifact Key | Coordinate | Version | Extraction Mode | Targets | Curated Surface Symbols | Full Source Declarations |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for key, mdata in surface_doc.get("modules", {}).items():
        tgs = ", ".join(f"`{t}`" for t in mdata.get("targets", []))
        lines.append(
            f"| `{key}` | `{mdata['coordinate']}` | `{mdata['version']}` | `{mdata['extraction_mode']}` | "
            f"{tgs} | {mdata['curated_symbol_count']} | {mdata['source_symbol_count']} |"
        )
    lines.append("")

    lines.append("## Core Ecosystem Watchlist Signatures & Default Parameters")
    lines.append("")
    for item in surface_doc.get("watchlist", []):
        opt_str = ", ".join(f"`@{o}`" for o in item.get("opt_ins", [])) or "Stable (no opt-in)"
        lines.append(f"### `{item['symbol']}` (`{item['artifact_key']}` `{item['version']}`)")
        lines.append("")
        lines.append(f"- **Category**: {item['category']}")
        lines.append(f"- **Coordinate**: `{item['coordinate']}` (`{item.get('package') or '-'}`)")
        lines.append(f"- **Targets**: {', '.join(f'`{t}`' for t in item.get('targets', []))}")
        lines.append(f"- **Opt-In Annotations**: {opt_str}")
        kt_sigs = item.get("kotlin_defaults_signatures") or []
        bc_sigs = item.get("signatures") or []
        chosen = kt_sigs or bc_sigs[:8]
        if chosen:
            lines.append("")
            lines.append("```kotlin")
            lines.extend(chosen[:8])
            lines.append("```")
        lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main Pipeline & Verification
# ---------------------------------------------------------------------------

def run(args: argparse.Namespace) -> int:
    out: Path = args.out.resolve()
    jars_dir = out / "jars"
    sources_dir = out / "sources"
    pages_dir = out / "pages"
    meta_dir = out / "metadata"

    api_dir = REPO_ROOT / "manifests" / "api"
    sources_manifest_dir = REPO_ROOT / "manifests" / "sources"
    api_dir.mkdir(parents=True, exist_ok=True)
    sources_manifest_dir.mkdir(parents=True, exist_ok=True)

    if args.verify:
        return verify_outputs(out, api_dir, sources_manifest_dir)

    fetched_at = utc_now()
    workers = max(1, min(MAX_WORKERS, args.workers))
    errors: list[dict[str, str]] = []

    print("Querying Maven Central metadata & Gradle .module variants for 12 Kotlin ecosystem coordinates...", flush=True)
    artifacts_info: dict[str, dict[str, Any]] = {}
    module_variants: dict[str, dict[str, Any]] = {}

    def _discover_one(spec: ArtifactSpec) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None, str | None]:
        try:
            vers = fetch_maven_versions(MAVEN_CENTRAL, spec.group_id, spec.artifact_id)
            summary = summarize_versions(vers)
            inspect_ver = summary["inspected_version"]
            summary.update({
                "key": spec.key,
                "coordinate": spec.coordinate,
                "group_id": spec.group_id,
                "artifact_id": spec.artifact_id,
                "ecosystem": spec.ecosystem,
                "repo": "maven-central",
                "role": spec.role,
                "targets": list(spec.source_platforms),
            })
            resolved = resolve_kmp_artifact_urls(MAVEN_CENTRAL, spec, inspect_ver) if inspect_ver else None
            return spec.key, summary, resolved, None
        except Exception as err:
            return spec.key, None, None, f"{type(err).__name__}: {err}"

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for key, summary, resolved, err in pool.map(_discover_one, KOTLIN_ARTIFACTS):
            if summary is not None:
                artifacts_info[key] = summary
            if resolved is not None:
                module_variants[key] = resolved
            if err:
                errors.append({"artifact": key, "error": err})

    versions_doc = {
        "schema_version": 1,
        "source_id": SOURCE_ID,
        "fetched_at": fetched_at,
        "repositories": {
            "maven_central": MAVEN_CENTRAL,
        },
        "artifacts": {
            info["coordinate"]: info
            for info in artifacts_info.values()
        },
        "artifacts_by_key": artifacts_info,
        "module_variants": module_variants,
    }

    if args.check:
        prev_versions = read_json(api_dir / "kotlin-versions.json", {})
        prev_arts = prev_versions.get("artifacts_by_key") or {}
        changed = []
        for k, v in artifacts_info.items():
            old_ver = (prev_arts.get(k) or {}).get("inspected_version")
            old_any = (prev_arts.get(k) or {}).get("latest_any")
            if old_ver != v.get("inspected_version") or old_any != v.get("latest_any"):
                changed.append({
                    "artifact": k,
                    "coordinate": v["coordinate"],
                    "previous_stable": old_ver,
                    "current_stable": v.get("inspected_version"),
                    "previous_any": old_any,
                    "current_any": v.get("latest_any"),
                })
        print(
            json.dumps(
                {
                    "checked_at": fetched_at,
                    "coordinate_count": len(artifacts_info),
                    "changed_versions": changed,
                    "resolved_variants_sample": {
                        k: {
                            "version": mv["version"],
                            "has_jvm_jar": bool(mv.get("jvm_jar")),
                            "source_platforms": sorted((mv.get("sources") or {}).keys()),
                        }
                        for k, mv in module_variants.items()
                    },
                    "errors": errors,
                },
                indent=2,
            )
        )
        return 0 if not errors else 1

    write_json(api_dir / "kotlin-versions.json", versions_doc)
    print(f"Wrote {api_dir / 'kotlin-versions.json'} ({len(artifacts_info)} coordinates)", flush=True)

    for d in (jars_dir, sources_dir, pages_dir, meta_dir):
        d.mkdir(parents=True, exist_ok=True)

    if args.versions_only:
        surface_path = api_dir / "kotlin-ecosystem-surface.json"
        stub_surface = {
            "schema_version": 1,
            "source_id": SOURCE_ID,
            "generated_at": fetched_at,
            "tool": "javap (OpenJDK) + rtx.kotlin_parser (*-sources.jar)",
            "watchlist": [],
            "symbols": [],
            "modules": {},
        }
        if not surface_path.exists():
            write_json(surface_path, stub_surface)
        else:
            stub_surface = read_json(surface_path, stub_surface)

        ver_md = render_frontmatter(
            source_id=SOURCE_ID,
            url=MAVEN_CENTRAL,
            title="Live Kotlin 2.x & Multiplatform Ecosystem Maven Versions",
            section="versions",
            fetched_at=fetched_at,
            last_modified=fetched_at,
            body=build_versions_markdown(versions_doc),
        )
        write_text(pages_dir / "versions.md", ver_md)
        if not (pages_dir / "INDEX.md").exists():
            write_text(
                pages_dir / "INDEX.md",
                wrap_long_lines(
                    f"# Kotlin Maven API & Multiplatform Source Index\n\n"
                    f"Updated: `{fetched_at}`\n\n"
                    f"- [Live Kotlin 2.x & Multiplatform Ecosystem Maven Versions](versions.md) (`versions`)\n"
                ),
            )
        ver_summary = {
            k.replace("-", "_"): (artifacts_info.get(k) or {}).get("inspected_version") or ""
            for k in (spec.key for spec in KOTLIN_ARTIFACTS)
        }
        upstream_ver = (
            f"kotlin={ver_summary.get('kt_stdlib', '')} / "
            f"coroutines={ver_summary.get('coroutines_core', '')} / "
            f"serialization={ver_summary.get('serialization_json', '')} / "
            f"ktor={ver_summary.get('ktor_client_core', '')} / "
            f"okhttp={ver_summary.get('okhttp', '')}"
        )
        manifest_stub = {
            "source_id": SOURCE_ID,
            "name": "Kotlin 2.x & Multiplatform Ecosystem Bytecode + Source Surface",
            "base_url": MAVEN_CENTRAL,
            "fetched_at": fetched_at,
            "page_count": 2,
            "asset_count": 0,
            "failed_count": len(errors),
            "status": "ready" if not errors else "partial",
            "upstream_version": upstream_ver,
            "versions": ver_summary,
            "sections": {"versions": 1},
            "notes": "Live Maven Central version & Gradle .module variant metadata initialized; run full refresh.py to populate JARs and *-sources.jar index.",
            "coordinate_count": len(artifacts_info),
            "watchlist_count": 0,
            "symbol_count": 0,
            "source_jar_count": 0,
            "source_symbol_count": 0,
            "modules_inspected": [spec.key for spec in KOTLIN_ARTIFACTS],
            "failures": errors,
        }
        src_manifest_path = sources_manifest_dir / f"{SOURCE_ID}.json"
        if not src_manifest_path.exists():
            write_json(src_manifest_path, manifest_stub)
        write_json(out / "manifest.json", manifest_stub)
        return 0 if not errors else 1

    # 2. Download JVM bytecode JARs (11 coordinates; `ktor-client-darwin` is iOS-only)
    jar_cache_path = meta_dir / "jar-cache.json"
    jar_cache: dict[str, Any] = read_json(jar_cache_path, {})
    jar_paths: dict[str, Path] = {}

    def _download_one_jar(spec: ArtifactSpec) -> tuple[str, Path | None, str, str | None]:
        vinfo = module_variants.get(spec.key) or {}
        jar_url = vinfo.get("jvm_jar")
        ver = vinfo.get("version") or ""
        if not spec.has_jvm_jar or not jar_url or not ver:
            return spec.key, None, "skipped", None
        try:
            jp, st = ensure_binary_jar_on_disk(
                jars_dir, jar_cache, spec, ver, jar_url, refresh=args.refresh
            )
            return spec.key, jp, st, None
        except Exception as err:
            return spec.key, None, "error", f"{type(err).__name__}: {err}"

    jvm_specs = [s for s in KOTLIN_ARTIFACTS if s.has_jvm_jar]
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for key, jp, st, err in pool.map(_download_one_jar, jvm_specs):
            if jp is not None:
                jar_paths[key] = jp
                ver = (module_variants.get(key) or {}).get("version", "")
                print(f"  jar {key} ({ver}): {st}", flush=True)
            elif err:
                errors.append({"jar": key, "error": err})
                print(f"  ERR jar {key}: {err}", file=sys.stderr)
    write_json(jar_cache_path, jar_cache)

    # 3. Download `*-sources.jar` across `common` / `jvm` / `ios` & build `source-index.json`
    print("Syncing official Maven *-sources.jar archives...", flush=True)
    t_src0 = time.time()
    source_cache_path = meta_dir / "source-cache.json"
    source_cache: dict[str, Any] = read_json(source_cache_path, {})
    source_index_path = out / "source-index.json"

    src_tasks: list[tuple[ArtifactSpec, str, str, str]] = []
    for spec in KOTLIN_ARTIFACTS:
        vinfo = module_variants.get(spec.key) or {}
        ver = vinfo.get("version") or ""
        src_map = vinfo.get("sources") or {}
        for plat in spec.source_platforms:
            surl = src_map.get(plat)
            if ver and surl:
                src_tasks.append((spec, plat, ver, surl))

    def _fetch_one_source(
        task: tuple[ArtifactSpec, str, str, str],
    ) -> tuple[str, Path | None, dict[str, Any] | None, str, str | None]:
        spec, plat, ver, surl = task
        ckey = f"{spec.key}__{plat}"
        try:
            sp, meta, st = ensure_source_jar_on_disk(
                sources_dir, source_cache, spec, plat, ver, surl, refresh=args.refresh
            )
            return ckey, sp, meta, st, None
        except Exception as err:
            return ckey, None, None, "error", f"{type(err).__name__}: {err}"

    downloaded_source_jars: list[tuple[Path, dict[str, Any]]] = []
    src_status_counts: dict[str, int] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for ckey, sp, meta, st, err in pool.map(_fetch_one_source, src_tasks):
            src_status_counts[st] = src_status_counts.get(st, 0) + 1
            if sp is not None and meta is not None:
                source_cache[ckey] = meta
                downloaded_source_jars.append((sp, meta))
                if st != "cached":
                    print(
                        f"  sources {meta['artifact_key']}[{meta['platform']}] ({meta['version']}): "
                        f"{st} ({meta['bytes']:,} bytes)",
                        flush=True,
                    )
            elif err:
                errors.append({"source_jar": ckey, "error": err})
                print(f"  ERR sources {ckey}: {err}", file=sys.stderr)

    write_json(source_cache_path, source_cache)
    print(
        f"  sources.jar sync finished in {time.time() - t_src0:.2f}s "
        f"({len(downloaded_source_jars)}/{len(src_tasks)} ready: {src_status_counts})",
        flush=True,
    )

    prev_source_index = read_json(source_index_path, {}) if source_index_path.exists() and not args.refresh else {}
    prev_jars_map = prev_source_index.get("jars") or {}
    index_up_to_date = (
        prev_source_index.get("source_id") == SOURCE_ID
        and prev_source_index.get("parser_version") == PARSER_VERSION
        and len(prev_jars_map) == len(downloaded_source_jars)
        and all(
            (prev_jars_map.get(sp.name) or {}).get("sha256") == meta.get("sha256")
            for sp, meta in downloaded_source_jars
        )
    )

    if index_up_to_date and isinstance(prev_source_index.get("symbols"), list):
        source_index_doc = prev_source_index
        source_symbols: list[dict[str, Any]] = prev_source_index["symbols"]
        print(
            f"  source-index.json cached ({source_index_doc.get('jar_count', 0)} jars, "
            f"{len(source_symbols)} symbols)",
            flush=True,
        )
    else:
        t_parse0 = time.time()
        print("Indexing Kotlin/Java declarations from *-sources.jar archives...", flush=True)
        jars_summary: dict[str, dict[str, Any]] = {}
        source_symbols = []

        def _parse_one_jar(item: tuple[Path, dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            sp, meta = item
            return index_source_jar(
                sp,
                artifact_key=meta.get("base_artifact_key") or meta["artifact_key"],
                coordinate=meta["coordinate"],
                version=meta["version"],
                platform=meta["platform"],
                ecosystem=meta["ecosystem"],
                url=meta["url"],
                sha256=meta["sha256"],
                num_bytes=meta["bytes"],
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for jmeta, syms in pool.map(_parse_one_jar, downloaded_source_jars):
                jars_summary[jmeta["jar_name"]] = jmeta
                source_symbols.extend(syms)

        source_index_doc = {
            "schema_version": 1,
            "source_id": SOURCE_ID,
            "parser_version": PARSER_VERSION,
            "generated_at": fetched_at,
            "sources_dir": ".corpus/kotlin-maven-api/sources",
            "jar_count": len(jars_summary),
            "symbol_count": len(source_symbols),
            "jars": jars_summary,
            "symbols": source_symbols,
        }
        write_text(
            source_index_path,
            json.dumps(source_index_doc, ensure_ascii=False, separators=(",", ":")) + "\n",
        )
        print(
            f"  Wrote {source_index_path} ({len(jars_summary)} jars, {len(source_symbols)} symbols "
            f"in {time.time() - t_parse0:.1f}s)",
            flush=True,
        )

    # 4. Run `javap` on JVM JARs + source-based API extraction for `ktor-client-darwin`
    print("Running javap bytecode inspection & Darwin Kotlin source extraction...", flush=True)
    raw_inspected: dict[str, dict[str, Any]] = {}
    for spec in KOTLIN_ARTIFACTS:
        if spec.has_jvm_jar and spec.key in jar_paths:
            t0 = time.time()
            classes = inspect_jar_with_javap(jar_paths[spec.key], artifact_key=spec.key, workers=workers)
            syms = collect_symbol_index(classes)
            raw_inspected[spec.key] = syms
            print(
                f"  javap {spec.key}: {len(classes)} classes, {len(syms)} symbols in {time.time() - t0:.1f}s",
                flush=True,
            )
        elif not spec.has_jvm_jar:
            art_srcs = [s for s in source_symbols if s.get("artifact_key") == spec.key]
            syms = collect_symbol_index_from_sources(art_srcs)
            raw_inspected[spec.key] = syms
            print(
                f"  kotlin-source {spec.key}: {len(syms)} public symbols from {len(art_srcs)} source declarations",
                flush=True,
            )

    source_by_art_name: dict[tuple[str, str], list[dict[str, Any]]] = {}
    source_count_by_art: dict[str, int] = {}
    for rec in source_symbols:
        ak = rec.get("artifact_key") or ""
        source_count_by_art[ak] = source_count_by_art.get(ak, 0) + 1
        if not rec.get("owner") or rec.get("kind") in {"class", "interface", "object", "enum"}:
            source_by_art_name.setdefault((ak, rec.get("name") or ""), []).append(rec)

    watchlist_names = {w[0] for w in KOTLIN_WATCHLIST}
    curated_by_art: dict[str, dict[str, Any]] = {}
    modules_out: dict[str, Any] = {}
    flat_symbols: list[dict[str, Any]] = []

    for spec in KOTLIN_ARTIFACTS:
        raw_syms = raw_inspected.get(spec.key) or {}
        curated = curate_artifact_symbols(spec, raw_syms, source_by_art_name, watchlist_names)
        curated_by_art[spec.key] = curated
        ver = (artifacts_info.get(spec.key) or {}).get("inspected_version") or ""
        targets = list(spec.source_platforms)
        mode = "javap+sources" if spec.has_jvm_jar else "kotlin-sources"

        modules_out[spec.key] = {
            "artifact_key": spec.key,
            "coordinate": spec.coordinate,
            "version": ver,
            "ecosystem": spec.ecosystem,
            "extraction_mode": mode,
            "targets": targets,
            "bytecode_symbol_count": len(raw_syms) if spec.has_jvm_jar else 0,
            "curated_symbol_count": len(curated),
            "source_symbol_count": source_count_by_art.get(spec.key, 0),
        }

        for sym_name, sdata in sorted(curated.items()):
            pkgs = sdata.get("packages") or []
            opt_ins = sdata.get("opt_ins") or []
            anns = [f"@{o}" for o in opt_ins]
            sigs = [ov["signature"] for ov in sdata.get("overloads", [])[:6]]
            sig_text = "\n".join(sigs) if sigs else f"{sdata.get('kind', 'class')} {sym_name}"
            doc_parts = [f"Artifact `{spec.key}` (`{spec.coordinate}:{ver}`)"]
            if opt_ins:
                doc_parts.append(f"Opt-ins: {opt_ins}")
            flat_symbols.append({
                "name": sym_name,
                "artifact_key": spec.key,
                "package": pkgs[0] if pkgs else "",
                "kind": sdata.get("kind") or "symbol",
                "signature": sig_text,
                "annotations": anns,
                "artifact": spec.coordinate,
                "version": ver,
                "targets": targets,
                "parity_status": "multiplatform" if "common" in targets and len(targets) > 1 else targets[0],
                "doc": " | ".join(doc_parts),
            })

    # Build Watchlist records
    watchlist_out: list[dict[str, Any]] = []
    for sym_name, category, pref_key in KOTLIN_WATCHLIST:
        spec = ARTIFACTS_BY_KEY[pref_key]
        sdata = (raw_inspected.get(pref_key) or {}).get(sym_name)
        ver = (artifacts_info.get(pref_key) or {}).get("inspected_version") or ""
        if sdata is None:
            # Fallback to source declaration if inline-only / typealias / expect-only in Kotlin stdlib or KMP
            src_hits = [
                r for r in (source_by_art_name.get((pref_key, sym_name)) or [])
                if r.get("visibility") == "public"
            ]
            if not src_hits:
                continue
            first = src_hits[0]
            opt_ins = sorted({
                a for r in src_hits for a in (r.get("annotations") or []) if _is_opt_in_annotation(a)
            })
            sigs = [compact_signature(r.get("kotlin_signature") or "", max_chars=500) for r in src_hits[:6]]
            watchlist_out.append({
                "symbol": sym_name,
                "category": category,
                "artifact_key": pref_key,
                "coordinate": spec.coordinate,
                "version": ver,
                "package": first.get("fq_package") or "",
                "kind": first.get("kind") or "fun",
                "targets": list(spec.source_platforms),
                "opt_ins": opt_ins,
                "overload_count": len(src_hits),
                "signatures": [s for s in sigs if s],
            })
        else:
            pkgs = sdata.get("packages") or []
            watchlist_out.append({
                "symbol": sym_name,
                "category": category,
                "artifact_key": pref_key,
                "coordinate": spec.coordinate,
                "version": ver,
                "package": pkgs[0] if pkgs else "",
                "kind": sdata.get("kind") or "class",
                "targets": list(spec.source_platforms),
                "opt_ins": sdata.get("opt_ins") or [],
                "overload_count": len(sdata.get("overloads") or []),
                "signatures": [ov["signature"] for ov in (sdata.get("overloads") or [])[:8]],
            })

    enrich_ecosystem_with_source_defaults(watchlist_out, flat_symbols, source_symbols)

    surface_doc: dict[str, Any] = {
        "schema_version": 1,
        "source_id": SOURCE_ID,
        "generated_at": fetched_at,
        "tool": "javap (OpenJDK) + rtx.kotlin_parser (*-sources.jar)",
        "watchlist": watchlist_out,
        "symbols": flat_symbols,
        "modules": modules_out,
    }

    # Progressive size guard to guarantee `kotlin-ecosystem-surface.json` <= 4 MB
    surface_text = json.dumps(surface_doc, ensure_ascii=False, indent=2) + "\n"
    if len(surface_text.encode("utf-8")) > TARGET_SURFACE_JSON_BYTES:
        for sym in flat_symbols:
            if sym.get("kotlin_defaults_signature"):
                sym["kotlin_defaults_signature"] = compact_signature(sym["kotlin_defaults_signature"], max_chars=240)
            if sym.get("signature") and sym["signature"].count("\n") >= 3:
                sym["signature"] = "\n".join(sym["signature"].splitlines()[:3])
        surface_text = json.dumps(surface_doc, ensure_ascii=False, indent=2) + "\n"

    if len(surface_text.encode("utf-8")) > TARGET_SURFACE_JSON_BYTES:
        # Trim lower-priority non-watchlist symbols from largest modules (`okhttp`, `okio`, `ktor-client-core`)
        protected = watchlist_names
        trimmed_symbols: list[dict[str, Any]] = []
        per_art_kept: dict[str, int] = {}
        for sym in sorted(
            flat_symbols,
            key=lambda s: (
                0 if s["name"] in protected else 1,
                0 if s.get("kotlin_defaults_signature") else 1,
                0 if s.get("annotations") else 1,
                s["name"],
            ),
        ):
            ak = sym.get("artifact_key") or ""
            cap = 350 if ak in {"okhttp", "ktor-client-core", "coroutines-core", "kt-stdlib"} else 500
            if sym["name"] not in protected and per_art_kept.get(ak, 0) >= cap:
                continue
            per_art_kept[ak] = per_art_kept.get(ak, 0) + 1
            trimmed_symbols.append(sym)
        trimmed_symbols.sort(key=lambda s: (s.get("artifact_key") or "", s["name"]))
        surface_doc["symbols"] = trimmed_symbols
        flat_symbols = trimmed_symbols
        surface_text = json.dumps(surface_doc, ensure_ascii=False, indent=2) + "\n"

    if len(surface_text.encode("utf-8")) > MAX_SURFACE_JSON_BYTES:
        for sym in flat_symbols:
            if sym["name"] not in watchlist_names:
                sym["kotlin_defaults_signature"] = ""
        surface_text = json.dumps(surface_doc, ensure_ascii=False, indent=2) + "\n"

    surface_path = api_dir / "kotlin-ecosystem-surface.json"
    write_text(surface_path, surface_text)
    print(
        f"Wrote {surface_path} ({len(watchlist_out)} watchlist items, {len(flat_symbols)} surface symbols, "
        f"{len(surface_text.encode('utf-8')) / (1024 * 1024):.2f} MB)",
        flush=True,
    )

    # 5. Render `.corpus/kotlin-maven-api/pages/` Markdown files
    generated_pages = [
        (
            "versions",
            "Live Kotlin 2.x & Multiplatform Ecosystem Maven Versions",
            "versions",
            build_versions_markdown(versions_doc),
            MAVEN_CENTRAL,
        ),
        (
            "ecosystem-api-reference",
            "Kotlin Multiplatform Ecosystem API & Source Reference",
            "api-reference",
            build_ecosystem_reference_markdown(surface_doc),
            MAVEN_CENTRAL,
        ),
    ]

    page_records: list[dict[str, Any]] = []
    for slug, title, section, body, src_url in generated_pages:
        md = render_frontmatter(
            source_id=SOURCE_ID,
            url=src_url,
            title=title,
            section=section,
            fetched_at=fetched_at,
            last_modified=fetched_at,
            body=body,
        )
        write_text(pages_dir / f"{slug}.md", md)
        page_records.append({
            "slug": slug,
            "title": title,
            "section": section,
            "url": src_url,
            "path": f"pages/{slug}.md",
        })

    index_lines = [
        "# Kotlin Maven API & Multiplatform Source Index",
        "",
        f"Updated: `{fetched_at}` (inspected with JDK `javap` + `rtx.kotlin_parser`)",
        "",
        "## Generated Reference Pages",
        "",
    ]
    for rec in page_records:
        index_lines.append(f"- [{rec['title']}]({rec['slug']}.md) (`{rec['section']}`)")
    index_lines.append("")
    write_text(pages_dir / "INDEX.md", wrap_long_lines("\n".join(index_lines)))

    # 6. Write committed & runtime SourceManifest JSON
    section_counts: dict[str, int] = {}
    for rec in page_records:
        sec = rec["section"]
        section_counts[sec] = section_counts.get(sec, 0) + 1

    ver_summary = {
        k.replace("-", "_"): (artifacts_info.get(k) or {}).get("inspected_version") or ""
        for k in (spec.key for spec in KOTLIN_ARTIFACTS)
    }
    upstream_ver = (
        f"kotlin={ver_summary.get('kt_stdlib', '')} / "
        f"coroutines={ver_summary.get('coroutines_core', '')} / "
        f"serialization={ver_summary.get('serialization_json', '')} / "
        f"ktor={ver_summary.get('ktor_client_core', '')} / "
        f"okhttp={ver_summary.get('okhttp', '')}"
    )

    manifest = {
        "source_id": SOURCE_ID,
        "name": "Kotlin 2.x & Multiplatform Ecosystem Bytecode + Source Surface",
        "base_url": MAVEN_CENTRAL,
        "fetched_at": fetched_at,
        "page_count": len(page_records) + 1,
        "asset_count": len(jar_paths) + len(downloaded_source_jars),
        "failed_count": len(errors),
        "status": "ok" if not errors else "partial",
        "upstream_version": upstream_ver,
        "versions": ver_summary,
        "sections": section_counts,
        "notes": (
            f"JDK javap bytecode verification across {len(jar_paths)} JVM JARs + pure-Kotlin iOS source "
            f"extraction for ktor-client-darwin; {len(flat_symbols)} curated surface symbols "
            f"({len(watchlist_out)} watchlist items); {len(downloaded_source_jars)} upstream "
            f"*-sources.jar archives indexed ({len(source_symbols)} Kotlin/Java declarations)."
        ),
        "coordinate_count": len(artifacts_info),
        "watchlist_count": len(watchlist_out),
        "symbol_count": len(flat_symbols),
        "source_jar_count": len(downloaded_source_jars),
        "source_symbol_count": len(source_symbols),
        "modules_inspected": [spec.key for spec in KOTLIN_ARTIFACTS],
        "failures": errors,
    }
    write_json(out / "manifest.json", manifest)
    write_json(sources_manifest_dir / f"{SOURCE_ID}.json", manifest)
    print(f"Done. Pages: {len(page_records) + 1}, Errors: {len(errors)}", flush=True)
    return 0 if not errors else 1


def verify_outputs(out: Path, api_dir: Path, sources_manifest_dir: Path) -> int:
    problems: list[str] = []
    versions_path = api_dir / "kotlin-versions.json"
    surface_path = api_dir / "kotlin-ecosystem-surface.json"
    source_index_path = out / "source-index.json"
    sources_dir = out / "sources"

    for req_json in (
        versions_path,
        surface_path,
        sources_manifest_dir / f"{SOURCE_ID}.json",
        out / "manifest.json",
        source_index_path,
    ):
        if not req_json.exists():
            problems.append(f"missing {req_json}")

    if surface_path.exists():
        surf_bytes = surface_path.stat().st_size
        if surf_bytes > MAX_SURFACE_JSON_BYTES:
            problems.append(
                f"kotlin-ecosystem-surface.json exceeds 4 MB budget: {surf_bytes} bytes > {MAX_SURFACE_JSON_BYTES}"
            )

    versions_doc = read_json(versions_path, {})
    arts_by_key = versions_doc.get("artifacts_by_key") or {}
    if len(arts_by_key) < 12:
        problems.append(f"kotlin-versions.json missing coordinates: got {len(arts_by_key)}/12")
    dt_info = arts_by_key.get("kotlinx-datetime") or {}
    if "compat" in str(dt_info.get("latest_any") or "").lower() or "compat" in str(dt_info.get("inspected_version") or "").lower():
        problems.append(f"kotlinx-datetime polluted by -compat version: {dt_info}")

    pages_dir = out / "pages"
    md_files = sorted(pages_dir.rglob("*.md")) if pages_dir.exists() else []
    for req_md in ("INDEX.md", "versions.md", "ecosystem-api-reference.md"):
        if not (pages_dir / req_md).exists():
            problems.append(f"missing markdown page {req_md}")
    max_len = 0
    for md in md_files:
        for idx, line in enumerate(md.read_text(encoding="utf-8").splitlines(), start=1):
            if len(line) > max_len:
                max_len = len(line)
            if len(line) > MAX_LINE_LENGTH:
                problems.append(f"{md.name}:{idx} line length {len(line)} > {MAX_LINE_LENGTH}")

    surface = read_json(surface_path, {})
    if len(surface.get("watchlist", [])) < 40:
        problems.append(f"watchlist too small: {len(surface.get('watchlist', []))}")
    darwin_surface_syms = [
        s for s in surface.get("symbols", [])
        if s.get("artifact") == "io.ktor:ktor-client-darwin"
    ]
    if not darwin_surface_syms:
        problems.append("ktor-client-darwin missing from kotlin-ecosystem-surface.json symbols")

    src_index = read_json(source_index_path, {})
    if src_index.get("source_id") != SOURCE_ID:
        problems.append(f"source-index.json source_id mismatch: {src_index.get('source_id')}")
    src_jars = src_index.get("jars") or {}
    src_symbols = src_index.get("symbols") or []
    if len(src_jars) < 20:
        problems.append(f"source-index.json jar_count too small: {len(src_jars)}")
    if len(src_symbols) < 5000:
        problems.append(f"source-index.json symbol_count too small: {len(src_symbols)}")

    missing_jars = [jname for jname in src_jars if not (sources_dir / jname).exists()]
    if missing_jars:
        problems.append(f"missing cached source jars: {missing_jars[:5]}")

    spot_checks = [
        ("kt-stdlib", "Duration"),
        ("coroutines-core", "MutableStateFlow"),
        ("coroutines-test", "runTest"),
        ("serialization-json", "JsonBuilder"),
        ("kotlinx-io", "Buffer"),
        ("kotlinx-datetime", "LocalDateTime"),
        ("ktor-client-core", "HttpClient"),
        ("ktor-client-darwin", "DarwinClientEngineConfig"),
        ("okio", "FileSystem"),
        ("okhttp", "OkHttpClient"),
    ]
    spot_results: dict[str, Any] = {}
    for art_key, sym_name in spot_checks:
        matches = [
            s for s in src_symbols
            if s.get("artifact_key") == art_key and (s.get("name") == sym_name or s.get("qualified_name") == sym_name)
        ]
        if not matches:
            problems.append(f"spot-check missing {art_key}:{sym_name} in source-index.json")
            continue
        hit = matches[0]
        jar_file = sources_dir / hit["jar_name"]
        if jar_file.exists():
            try:
                with zipfile.ZipFile(jar_file) as zf:
                    src_lines = zf.read(hit["entry_path"]).decode("utf-8", errors="replace").splitlines()
                sline = int(hit["start_line"])
                eline = int(hit["end_line"])
                if not (1 <= sline <= eline <= len(src_lines)):
                    problems.append(
                        f"spot-check {art_key}:{sym_name} invalid line range {sline}..{eline} (total {len(src_lines)})"
                    )
            except Exception as err:
                problems.append(f"spot-check {art_key}:{sym_name} jar read failed: {err}")
        spot_results[f"{art_key}:{sym_name}"] = {
            "jar_name": hit.get("jar_name"),
            "platform": hit.get("platform"),
            "entry_path": hit.get("entry_path"),
            "lines": f"{hit.get('start_line')}..{hit.get('end_line')}",
        }

    report = {
        "checked_at": utc_now(),
        "markdown_files": len(md_files),
        "max_line_length": max_len,
        "coordinate_count": len(arts_by_key),
        "watchlist_count": len(surface.get("watchlist", [])),
        "surface_symbol_count": len(surface.get("symbols", [])),
        "darwin_surface_symbols": len(darwin_surface_syms),
        "surface_bytes": surface_path.stat().st_size if surface_path.exists() else 0,
        "source_jar_count": len(src_jars),
        "source_symbol_count": len(src_symbols),
        "spot_checks": spot_results,
        "problems": problems,
        "passed": not problems,
    }
    write_json(out / "metadata" / "verify.json", report)
    print(json.dumps(report, indent=2))
    return 0 if not problems else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="runtime output directory")
    parser.add_argument("--workers", type=int, default=6, help="concurrent workers (max 10)")
    parser.add_argument("--no-assets", action="store_true", help="skip non-code visual assets (accepted for CLI parity)")
    parser.add_argument("--refresh", action="store_true", help="ignore local caches and re-download")
    parser.add_argument("--check", action="store_true", help="check upstream Maven Central versions for changes")
    parser.add_argument("--versions-only", action="store_true", help="write kotlin-versions.json and manifest stubs without downloading JARs")
    parser.add_argument("--verify", action="store_true", help="verify generated JSON, *-sources.jar & Markdown fidelity")
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
