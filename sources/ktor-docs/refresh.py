#!/usr/bin/env python3
"""Mirror the official Ktor Client & Multiplatform documentation (`ktor.io/docs/`).

Fetches `https://ktor.io/docs/HelpTOC.json` and `config.json`, respecting
`https://ktor.io/robots.txt` via `ConditionalHttpClient`. By default mirrors
Welcome, General, Ktor Client, Multiplatform / RPC Integrations, I/O
Interoperability, Releases, and FAQ while excluding Ktor Server branches so
homonymous server plugin pages do not pollute client search results (pass
`--include-server` to include Ktor Server pages).

Outputs:
  - .corpus/ktor-docs/pages/**/*.md (with PageMetadata frontmatter + INDEX.md)
  - .corpus/ktor-docs/assets/* (unless --no-assets)
  - .corpus/ktor-docs/manifest.json
  - manifests/sources/ktor-docs.json
"""

from __future__ import annotations

import argparse
import concurrent.futures
import html
import http.client
import json
import os
import random
import re
import ssl
import sys
import threading
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from rtx.config import MAX_LINE_LENGTH, get_paths  # noqa: E402
from rtx.http import ConditionalHttpClient, FetchResult  # noqa: E402
from rtx.models import (  # noqa: E402
    LedgerEntry,
    PageMetadata,
    SourceManifest,
    format_page_frontmatter,
    parse_page_frontmatter,
    sha256_bytes,
    sha256_text,
    utc_now_iso,
    wrap_long_lines,
)

SOURCE_ID = "ktor-docs"
SOURCE_NAME = "Ktor Client & Multiplatform Official Documentation"
BASE_URL = "https://ktor.io"
DOCS_BASE = f"{BASE_URL}/docs"
TOC_URL = f"{DOCS_BASE}/HelpTOC.json"
CONFIG_URL = f"{DOCS_BASE}/config.json"
USER_AGENT = "RoadToExpressive-KtorDocsMirror/1.0 (+local documentation mirror)"

PATHS = get_paths(REPO_ROOT)
DEFAULT_OUT = PATHS.source_corpus_dir(SOURCE_ID)
COMMITTED_MANIFEST = PATHS.source_committed_manifest(SOURCE_ID)

MAX_WORKERS = 20
IMAGE_EXTENSIONS = {".apng", ".avif", ".gif", ".ico", ".jpeg", ".jpg", ".png", ".svg", ".webp"}
RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

SERVER_ONLY_TOP_TITLES = {
    "ktor server",
    "migrating from other frameworks",
}
SERVER_ONLY_INTEGRATION_SLUGS = {
    "htmx-integration.html",
    "openapi-spec-generation.html",
    "migration-from-express-js.html",
}


# ---------------------------------------------------------------------------
# Keep-Alive ConditionalHttpClient subclass
# ---------------------------------------------------------------------------


class KeepAliveConditionalHttpClient(ConditionalHttpClient):
    """`ConditionalHttpClient` with per-thread HTTPS keep-alive connection pooling."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self._local = threading.local()
        self._ssl_ctx = ssl.create_default_context()

    def _get_conn(self, scheme: str, host: str) -> http.client.HTTPConnection:
        pool: dict[tuple[str, str], http.client.HTTPConnection] | None = getattr(self._local, "pool", None)
        if pool is None:
            pool = self._local.pool = {}
        key = (scheme, host)
        conn = pool.get(key)
        if conn is None:
            if scheme == "https":
                conn = http.client.HTTPSConnection(host, timeout=self.timeout, context=self._ssl_ctx)
            else:
                conn = http.client.HTTPConnection(host, timeout=self.timeout)
            pool[key] = conn
        return conn

    def _drop_conn(self, scheme: str, host: str) -> None:
        pool: dict[tuple[str, str], http.client.HTTPConnection] = getattr(self._local, "pool", {})
        conn = pool.pop((scheme, host), None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def close(self) -> None:
        pool: dict[tuple[str, str], http.client.HTTPConnection] = getattr(self._local, "pool", {})
        for conn in pool.values():
            try:
                conn.close()
            except OSError:
                pass
        pool.clear()

    def fetch(
        self,
        url: str,
        *,
        force_refresh: bool = False,
        headers: dict[str, str] | None = None,
        method: str = "GET",
    ) -> FetchResult:
        if self.respect_robots and not self.robots.can_fetch(url):
            res = FetchResult(url=url, final_url=url, status=0, skipped_robots=True, error="Blocked by robots.txt")
            if self.ledger:
                self.ledger.record(LedgerEntry(url=url, status="skipped_robots", error="Blocked by robots.txt"))
            return res

        cached = None if (force_refresh or self.cache_index is None) else self.cache_index.get(url)
        base_headers: dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
        }
        if headers:
            base_headers.update(headers)
        if cached:
            if cached.get("etag"):
                base_headers["If-None-Match"] = str(cached["etag"])
            if cached.get("last_modified"):
                base_headers["If-Modified-Since"] = str(cached["last_modified"])

        last_err = ""
        current_url = url
        redirects_left = 5

        for attempt in range(self.max_retries + 1):
            self._throttle(current_url)
            parsed = urlparse(current_url)
            scheme = parsed.scheme or "https"
            host = parsed.netloc
            target = parsed.path or "/"
            if parsed.query:
                target = f"{target}?{parsed.query}"

            req_headers = dict(base_headers)
            req_headers["Host"] = host

            try:
                conn = self._get_conn(scheme, host)
                conn.request(method, target, headers=req_headers)
                resp = conn.getresponse()
                status = int(resp.status)
                resp_headers = {k.lower(): v for k, v in resp.getheaders()}
                raw = resp.read()
                if method == "HEAD":
                    raw = b""
                if resp_headers.get("connection", "").lower() == "close":
                    self._drop_conn(scheme, host)
            except (http.client.HTTPException, ssl.SSLError, OSError) as exc:
                self._drop_conn(scheme, host)
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt >= self.max_retries:
                    if self.ledger:
                        self.ledger.record(LedgerEntry(url=url, status="failed", error=last_err))
                    return FetchResult(url=url, final_url=current_url, status=0, error=last_err)
                time.sleep(self._retry_delay(attempt))
                continue

            if status in (301, 302, 303, 307, 308):
                loc = resp_headers.get("location", "")
                if loc and redirects_left > 0:
                    current_url = urljoin(current_url, loc)
                    redirects_left -= 1
                    continue
                last_err = f"HTTP {status}: redirect without usable Location"
                if self.ledger:
                    self.ledger.record(LedgerEntry(url=url, status="failed", http_status=status, error=last_err))
                return FetchResult(url=url, final_url=current_url, status=status, error=last_err)

            if status == 304:
                etag = resp_headers.get("etag", "") or (cached.get("etag", "") if cached else "")
                last_mod = resp_headers.get("last-modified", "") or (cached.get("last_modified", "") if cached else "")
                if self.ledger:
                    self.ledger.record(LedgerEntry(url=url, status="not_modified", http_status=304))
                return FetchResult(
                    url=url,
                    final_url=current_url,
                    status=304,
                    etag=etag,
                    last_modified=last_mod,
                    sha256=cached.get("sha256", "") if cached else "",
                    from_cache=True,
                    not_modified=True,
                )

            if status in RETRYABLE_STATUS and attempt < self.max_retries:
                last_err = f"HTTP {status}"
                time.sleep(self._retry_delay(attempt, resp_headers.get("retry-after")))
                continue

            if status >= 400:
                last_err = f"HTTP {status}"
                if self.ledger:
                    self.ledger.record(LedgerEntry(url=url, status="failed", http_status=status, error=last_err))
                return FetchResult(url=url, final_url=current_url, status=status, error=last_err)

            try:
                body = self._decode_body(raw, resp_headers.get("content-encoding", "")) if raw else raw
            except Exception as exc:
                last_err = f"DecodeError: {exc}"
                if self.ledger:
                    self.ledger.record(LedgerEntry(url=url, status="failed", http_status=status, error=last_err))
                return FetchResult(url=url, final_url=current_url, status=0, error=last_err)

            digest = sha256_bytes(body) if body else (cached.get("sha256", "") if cached else "")
            etag = resp_headers.get("etag", "")
            last_mod = resp_headers.get("last-modified", "")
            ctype = resp_headers.get("content-type", "")

            if self.cache_index is not None and method == "GET":
                self.cache_index.put(
                    url,
                    {
                        "etag": etag,
                        "last_modified": last_mod,
                        "sha256": digest,
                        "content_type": ctype,
                        "fetched_at": utc_now_iso(),
                    },
                )
            if self.ledger:
                self.ledger.record(LedgerEntry(url=url, status="ok", http_status=status))
            return FetchResult(
                url=url,
                final_url=current_url,
                status=status,
                body=body,
                etag=etag,
                last_modified=last_mod,
                content_type=ctype,
                sha256=digest,
            )

        return FetchResult(url=url, final_url=current_url, status=0, error=last_err or "Unknown error")


# ---------------------------------------------------------------------------
# Disk & Markdown Helpers
# ---------------------------------------------------------------------------


def write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)


def write_text(path: Path, text: str) -> None:
    write_bytes(path, text.encode("utf-8"))


def write_json(path: Path, value: Any) -> None:
    write_text(path, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return default


def collapse(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def clean_markdown(value: str) -> str:
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = re.sub(r"[ \t]+\n", "\n", value)
    value = re.sub(r"\n[ \t]+\n", "\n\n", value)
    value = re.sub(r"\n{3,}", "\n\n", value)
    return value.strip() + "\n"


def render_with_frontmatter(
    *,
    url: str,
    title: str,
    section: str,
    fetched_at: str,
    last_modified: str,
    etag: str,
    body: str,
) -> str:
    meta = PageMetadata(
        source_id=SOURCE_ID,
        url=url,
        title=title,
        section=section,
        fetched_at=fetched_at,
        last_modified=last_modified,
        sha256=sha256_text(body),
        etag=etag,
    )
    return wrap_long_lines(format_page_frontmatter(meta, style="yaml") + body, MAX_LINE_LENGTH)


# ---------------------------------------------------------------------------
# Writerside HTML -> Markdown Converter
# ---------------------------------------------------------------------------


class Element:
    __slots__ = ("tag", "classes", "attrs", "action", "data")

    def __init__(self, tag: str, classes: set[str], attrs: dict[str, str]) -> None:
        self.tag = tag
        self.classes = classes
        self.attrs = attrs
        self.action = "keep"
        self.data: Any = None


class DocsConverter(HTMLParser):
    DROP_TAGS = {"script", "style", "noscript", "nav", "header", "footer", "svg", "form", "button", "object", "iframe"}
    DROP_CLASSES = {"last-modified", "navigation-links", "video-player", "feedback", "tabs-section"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sinks: list[list[str]] = [[]]
        self.stack: list[Element] = []
        self.started = False
        self.finished = False
        self.suppress = 0
        self.code_depth = 0
        self.list_stack: list[dict[str, Any]] = []
        self.tables: list[dict[str, Any]] = []
        self.base_url = ""
        self.asset_resolver: Callable[[str], str | None] = lambda _url: None
        self.headings = 0
        self.code_blocks = 0
        self.markdown_tables = 0

    def is_root(self, tag: str, classes: set[str], _attrs: dict[str, str]) -> bool:
        return tag == "article" and "article" in classes

    def is_dropped(self, tag: str, classes: set[str], attrs: dict[str, str]) -> bool:
        if tag in self.DROP_TAGS:
            return True
        if classes & self.DROP_CLASSES:
            return True
        if attrs.get("data-feedback-placeholder") or attrs.get("id") == "disqus_thread":
            return True
        return False

    def emit(self, text: str) -> None:
        if text:
            self.sinks[-1].append(text)

    def push_sink(self) -> None:
        self.sinks.append([])

    def pop_sink(self) -> str:
        return "".join(self.sinks.pop())

    def block(self) -> None:
        sink = self.sinks[-1]
        while sink and sink[-1].strip() == "" and "\n\n" not in sink[-1]:
            sink.pop()
        if sink and not "".join(sink[-2:]).endswith("\n\n"):
            sink.append("\n\n")

    def newline(self) -> None:
        sink = self.sinks[-1]
        if sink and not sink[-1].endswith("\n"):
            sink.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attributes = {key.lower(): (value or "") for key, value in attrs}
        classes = set(attributes.get("class", "").split())
        if not self.started:
            if self.is_root(tag, classes, attributes):
                self.started = True
                self.stack.append(Element(tag, classes, attributes))
            return
        if self.finished:
            return
        element = Element(tag, classes, attributes)
        if tag not in VOID_TAGS:
            self.stack.append(element)
        if self.suppress:
            element.action = "suppressed"
            return
        if self.is_dropped(tag, classes, attributes):
            element.action = "drop"
            if tag not in VOID_TAGS:
                self.suppress += 1
            return
        self.open_element(element)
        if element.action == "drop" and tag not in VOID_TAGS:
            self.suppress += 1

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if not self.started or self.finished or tag in VOID_TAGS:
            return
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                break
        else:
            return
        while len(self.stack) > index:
            element = self.stack.pop()
            if len(self.stack) == 0:
                self.finished = True
                return
            if element.action == "drop":
                self.suppress = max(0, self.suppress - 1)
                continue
            if not self.suppress:
                self.close_element(element)

    def handle_data(self, data: str) -> None:
        if not self.started or self.finished or self.suppress:
            return
        if self.code_depth:
            self.emit(data)
            return
        if not data.strip():
            sink = self.sinks[-1]
            if sink and not sink[-1].endswith((" ", "\n")):
                self.emit(" ")
            return
        self.emit(collapse(data))

    def start_code(self, language: str) -> None:
        self.block()
        self.code_depth += 1
        self.push_sink()

    def end_code(self, language: str) -> None:
        body = self.pop_sink()
        self.code_depth = max(0, self.code_depth - 1)
        body = body.strip("\n")
        lang = "" if language.lower() == "none" else language
        fence = "```"
        while fence in body:
            fence += "`"
        self.emit(f"{fence}{lang}\n{body}\n{fence}")
        self.code_blocks += 1
        self.block()

    def close_emphasis(self, marker: str) -> None:
        sink = self.sinks[-1]
        trailing = ""
        while sink and sink[-1].endswith(" ") and sink[-1].strip():
            sink[-1] = sink[-1][:-1]
            trailing = " "
            break
        self.emit(marker)
        self.emit(trailing)

    def heading(self, level: int) -> None:
        self.block()
        self.emit("#" * level + " ")
        self.headings += 1

    def start_link(self) -> None:
        if not self.code_depth:
            self.push_sink()

    def end_link(self, href: str) -> None:
        if self.code_depth:
            return
        label = self.pop_sink().strip()
        if not label:
            return
        href = (href or "").strip()
        if not href or href.startswith(("javascript:", "#")):
            self.emit(label)
            return
        target = urljoin(self.base_url, href)
        self.emit(f"[{label}]({target})")

    def open_list(self, ordered: bool) -> None:
        self.block()
        self.list_stack.append({"ordered": ordered, "index": 0})

    def close_list(self) -> None:
        if self.list_stack:
            self.list_stack.pop()
        self.block()

    def open_item(self, element: Element) -> None:
        context = self.list_stack[-1] if self.list_stack else {"ordered": False, "index": 0}
        context["index"] = int(context.get("index", 0)) + 1
        element.action = "list-item"
        element.data = f"{context['index']}. " if context["ordered"] else "- "
        self.newline()
        self.push_sink()

    def close_item(self, element: Element) -> None:
        body = clean_markdown(self.pop_sink()).strip()
        marker = str(element.data or "- ")
        if not body:
            return
        lines = body.split("\n")
        rendered = marker + lines[0]
        for line in lines[1:]:
            rendered += "\n" + (" " * len(marker) + line if line.strip() else "")
        self.emit(rendered)
        self.newline()

    def image(self, src: str, alt: str) -> None:
        if not src:
            return
        absolute = urljoin(self.base_url, src)
        local = self.asset_resolver(absolute)
        self.block()
        self.emit(f"![{collapse(alt) or 'image'}]({local or absolute})")
        self.block()

    def start_table(self) -> None:
        self.tables.append({"rows": [], "row": None})
        self.block()

    def start_row(self) -> None:
        if self.tables:
            self.tables[-1]["row"] = []

    def end_row(self) -> None:
        if self.tables and self.tables[-1]["row"] is not None:
            self.tables[-1]["rows"].append(self.tables[-1]["row"])
            self.tables[-1]["row"] = None

    def start_cell(self) -> None:
        if self.tables:
            self.push_sink()

    def end_cell(self) -> None:
        if not self.tables:
            return
        text = clean_markdown(self.pop_sink()).strip()
        text = text.replace("|", "\\|").replace("\n", "<br>")
        row = self.tables[-1]["row"]
        if row is None:
            row = self.tables[-1]["row"] = []
        row.append(text)

    def end_table(self) -> None:
        if not self.tables:
            return
        table = self.tables.pop()
        rows: list[list[str]] = [row for row in table["rows"] if row]
        if not rows:
            return
        width = max(len(row) for row in rows)
        padded = [row + [""] * (width - len(row)) for row in rows]
        header, body = padded[0], padded[1:]
        lines = [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join("---" for _ in header) + " |",
        ]
        lines += ["| " + " | ".join(row) + " |" for row in body]
        self.block()
        self.emit("\n".join(lines))
        self.markdown_tables += 1
        self.block()

    def open_element(self, element: Element) -> None:
        tag, classes, attrs = element.tag, element.classes, element.attrs
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.heading(int(tag[1]))
        elif tag == "div" and "code-block" in classes and self.code_depth == 0:
            language = attrs.get("data-lang", "")
            element.action = "code-block"
            element.data = language
            self.start_code(language)
        elif tag == "pre" and self.code_depth == 0:
            element.action = "pre-code"
            element.data = ""
            self.start_code("")
        elif tag == "code" and self.code_depth == 0:
            element.action = "inline-code"
            self.emit("`")
        elif tag == "aside" and "prompt" in classes:
            element.action = "callout"
            kind = attrs.get("data-type", "note").strip().lower()
            custom_title = collapse(attrs.get("data-title", "")).strip()
            default_label = {"tip": "Tip", "note": "Note", "warning": "Warning"}.get(kind, kind.title() or "Note")
            element.data = custom_title or default_label
            self.block()
            self.push_sink()
        elif tag == "div" and "tabs__content" in classes:
            title = attrs.get("data-title", "")
            if title:
                self.block()
                self.emit(f"**{collapse(title)}**")
                self.block()
        elif tag == "dl":
            self.block()
        elif tag == "dt":
            element.action = "dt"
            self.block()
            self.emit("**")
        elif tag == "dd":
            element.action = "dd"
            self.newline()
            self.emit(": ")
        elif tag in {"p", "div", "section", "figure", "figcaption", "blockquote"}:
            self.block()
        elif tag in {"ul", "ol"}:
            self.open_list(tag == "ol")
        elif tag == "li":
            self.open_item(element)
        elif tag in {"strong", "b"} or (tag == "span" and "strong" in classes):
            element.action = "bold"
            self.emit("**")
        elif tag in {"em", "i"} or (tag == "span" and "emphasis" in classes):
            element.action = "italic"
            self.emit("*")
        elif tag == "a":
            element.action = "link"
            self.start_link()
        elif tag == "img":
            self.image(attrs.get("src", ""), attrs.get("alt", ""))
        elif tag == "br":
            self.newline()
        elif tag == "table":
            self.start_table()
        elif tag == "tr":
            self.start_row()
        elif tag in {"td", "th"}:
            self.start_cell()

    def close_element(self, element: Element) -> None:
        tag = element.tag
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            self.block()
        elif element.action in {"code-block", "pre-code"}:
            self.end_code(str(element.data or ""))
        elif element.action == "inline-code":
            self.emit("`")
        elif element.action == "callout":
            body = clean_markdown(self.pop_sink()).strip()
            label = str(element.data or "Note")
            quoted = "\n".join("> " + line if line else ">" for line in body.split("\n"))
            if body:
                self.emit(f"> **{label}**\n>\n{quoted}")
            self.block()
        elif element.action == "dt":
            self.close_emphasis("**")
            self.newline()
        elif element.action == "dd":
            self.block()
        elif element.action == "bold":
            self.close_emphasis("**")
        elif element.action == "italic":
            self.close_emphasis("*")
        elif element.action == "link":
            self.end_link(element.attrs.get("href", ""))
        elif element.action == "list-item":
            self.close_item(element)
        elif tag in {"ul", "ol"}:
            self.close_list()
        elif tag == "table":
            self.end_table()
        elif tag == "tr":
            self.end_row()
        elif tag in {"td", "th"}:
            self.end_cell()
        elif tag in {"p", "section", "figure", "figcaption", "blockquote", "div", "dl"}:
            self.block()

    def run(self, page_html: str, base_url: str, asset_resolver: Callable[[str], str | None]) -> str:
        self.base_url = base_url
        self.asset_resolver = asset_resolver
        self.feed(page_html)
        self.close()
        return clean_markdown("".join(self.sinks[0]) if self.sinks and self.sinks[0] else "")


def page_title(page_html: str) -> str:
    match = re.search(r"<title>(.*?)</title>", page_html, re.S | re.I)
    if not match:
        return ""
    title = html.unescape(collapse(match.group(1))).strip()
    return re.sub(r"\s*\|\s*(Ktor Documentation|Ktor)\s*$", "", title)


def section_topic(page_html: str) -> str:
    match = re.search(r'data-topic="([^"]+)"', page_html)
    return match.group(1) if match else ""


def render_topic_json(
    topic: dict[str, Any], page_url: str, asset_resolver: Callable[[str], str | None]
) -> tuple[str, dict[str, int]]:
    lines: list[str] = []
    title = collapse(str(topic.get("title", "")))
    if title:
        lines += [f"# {title}", ""]
    subtitle = collapse(str(topic.get("subtitle", "")))
    if subtitle:
        lines += [subtitle, ""]

    link_count = 0

    def emit_cards(items: Any, level: int) -> None:
        nonlocal link_count
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            name = collapse(str(item.get("title", "")))
            description = collapse(str(item.get("description", "")))
            href = item.get("url")
            nested = item.get("data")
            if isinstance(nested, list) and nested and not isinstance(href, str):
                if all(isinstance(child, dict) and not child.get("url") for child in nested):
                    if name:
                        lines.extend(["", f"{'#' * min(level, 6)} {name}", ""])
                    emit_cards(nested, min(level + 1, 6))
                    continue
            bullet = "- "
            image = item.get("image") or item.get("icon") or ""
            if isinstance(image, str) and image:
                source = image if image.startswith("http") else urljoin(page_url, image)
                local = asset_resolver(source)
                if local:
                    bullet += f"![{name or 'image'}]({local}) "
            if isinstance(href, str) and href and name:
                target = href if href.startswith(("http", "#")) else urljoin(page_url, href)
                bullet += f"[{name}]({target})"
                link_count += 1
            elif name:
                bullet += f"**{name}**"
            if description:
                bullet += f" — {description}"
            if bullet.strip("- "):
                lines.append(bullet)
            emit_cards(nested, min(level + 1, 6))

    emit_cards(topic.get("tips"), 3)
    for key in ("main", "highlighted"):
        block = topic.get(key)
        if isinstance(block, dict):
            heading = collapse(str(block.get("title", "")))
            if heading:
                lines.extend(["", f"## {heading}", ""])
            emit_cards(block.get("data"), 3)
    groups = topic.get("groups")
    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, dict):
                continue
            heading = collapse(str(group.get("title", "")))
            if heading:
                lines.extend(["", f"## {heading}", ""])
            emit_cards(group.get("data"), 3)
    return clean_markdown("\n".join(lines)), {"links": link_count}


# ---------------------------------------------------------------------------
# Scope Discovery
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Target:
    url: str
    group: str
    kind: str
    title: str
    path: Path
    section: str


def collect_ktor_targets(
    out: Path,
    toc: dict[str, Any],
    include_server: bool = False,
) -> tuple[list[Target], list[str]]:
    pages = toc["entities"]["pages"]
    top_level = toc["topLevelIds"]
    targets: list[Target] = []
    group_order: list[str] = []
    claimed_urls: set[str] = set()
    visited_nodes: set[str] = set()

    def walk(node_id: str, group: str, trail: tuple[str, ...]) -> None:
        if node_id in visited_nodes or node_id not in pages:
            return
        visited_nodes.add(node_id)
        node = pages[node_id]
        node_title = collapse(str(node.get("title", ""))).strip()
        raw_url = str(node.get("url") or "").strip()
        clean_rel = raw_url.split("#", 1)[0].split("?", 1)[0].strip()

        if clean_rel and not clean_rel.startswith(("http://", "https://", "mailto:", "javascript:", "/")):
            if clean_rel.endswith(".html"):
                is_server_slug = (
                    clean_rel.startswith("server-")
                    or clean_rel in SERVER_ONLY_INTEGRATION_SLUGS
                )
                if include_server or not is_server_slug:
                    absolute = f"{DOCS_BASE}/{clean_rel}"
                    if absolute not in claimed_urls:
                        claimed_urls.add(absolute)
                        rel_md = clean_rel[: -len(".html")] + ".md"
                        section_str = " > ".join(trail[:2]) if trail else group
                        targets.append(
                            Target(
                                url=absolute,
                                group=group,
                                kind="docs",
                                title=node_title or clean_rel[: -len(".html")],
                                path=out / "pages" / rel_md,
                                section=section_str,
                            )
                        )

        children = node.get("pages", [])
        if children:
            next_trail = (*trail, node_title) if node_title and (not trail or trail[-1] != node_title) else trail
            for child_id in children:
                walk(child_id, group, next_trail)

    for top_id in top_level:
        if top_id not in pages:
            continue
        top_title = collapse(str(pages[top_id].get("title", ""))).strip() or top_id
        top_lower = top_title.lower()
        if not include_server and (top_lower in SERVER_ONLY_TOP_TITLES or "server" in top_lower):
            continue
        if top_title not in group_order:
            group_order.append(top_title)
        walk(top_id, top_title, (top_title,))

    return targets, group_order


def load_scope(
    out: Path,
    client: ConditionalHttpClient,
    args: argparse.Namespace,
    raw_dir: Path,
    persist: bool,
) -> tuple[list[Target], list[str], str, dict[str, Any]]:
    def fetch_json_doc(url: str, filename: str) -> dict[str, Any]:
        cached_path = raw_dir / filename
        if not args.refresh and args.max_age > 0 and cached_path.is_file():
            age = time.time() - cached_path.stat().st_mtime
            if 0 <= age < args.max_age * 3600:
                loaded = read_json(cached_path, None)
                if isinstance(loaded, dict):
                    return loaded

        res = client.fetch(url, force_refresh=args.refresh or not cached_path.is_file(), headers={"Accept": "application/json"})
        if res.not_modified and cached_path.is_file():
            loaded = read_json(cached_path, None)
            if isinstance(loaded, dict):
                return loaded
        if not res.ok or not res.body:
            raise RuntimeError(f"Failed to fetch {url}: {res.error or res.status}")
        if persist:
            write_bytes(cached_path, res.body)
        return json.loads(res.text())

    toc = fetch_json_doc(TOC_URL, "HelpTOC.json")
    config = fetch_json_doc(CONFIG_URL, "config.json")
    ktor_version = str(config.get("productVersion") or "unknown").strip()

    targets, group_order = collect_ktor_targets(out, toc, include_server=args.include_server)
    if args.limit and args.limit > 0:
        targets = targets[: args.limit]
    return targets, group_order, ktor_version, config


# ---------------------------------------------------------------------------
# Mirror, Check & Verify
# ---------------------------------------------------------------------------


def is_file_fresh(path: Path, max_age_hours: float, force_refresh: bool) -> bool:
    if force_refresh or max_age_hours <= 0 or not path.is_file():
        return False
    age = time.time() - path.stat().st_mtime
    return 0 <= age < max_age_hours * 3600


def build_index_markdown(
    out: Path,
    targets: list[Target],
    records_by_url: dict[str, dict[str, Any]],
    group_order: list[str],
    ktor_version: str,
) -> str:
    lines = [
        "# Ktor Client & Multiplatform Documentation Index",
        "",
        f"Ktor docs version: `{ktor_version}` | Generated: `{utc_now_iso()}`",
        "",
    ]
    by_group: dict[str, list[Target]] = {g: [] for g in group_order}
    for target in targets:
        if target.path.is_file():
            by_group.setdefault(target.group, []).append(target)

    for group in list(by_group.keys()):
        group_targets = by_group[group]
        if not group_targets:
            continue
        lines.append(f"## {group} ({len(group_targets)} pages)")
        lines.append("")
        for target in group_targets:
            rel = target.path.relative_to(out / "pages").as_posix()
            title = records_by_url.get(target.url, {}).get("title") or target.title
            lines.append(f"- [{title}]({rel})")
        lines.append("")

    return wrap_long_lines("\n".join(lines).rstrip() + "\n", MAX_LINE_LENGTH)


def prune_stale_pages(out: Path, kept_paths: set[Path]) -> list[str]:
    pages_dir = out / "pages"
    if not pages_dir.is_dir():
        return []
    wanted = {p.resolve() for p in kept_paths}
    wanted.add((pages_dir / "INDEX.md").resolve())
    removed: list[str] = []
    for md in sorted(pages_dir.rglob("*.md")):
        if md.resolve() in wanted:
            continue
        removed.append(md.relative_to(out).as_posix())
        md.unlink()
    for folder in sorted(pages_dir.rglob("*"), reverse=True):
        if folder.is_dir() and not any(folder.iterdir()):
            folder.rmdir()
    return removed


def run_mirror(
    out: Path,
    client: KeepAliveConditionalHttpClient,
    args: argparse.Namespace,
    raw_dir: Path,
) -> int:
    started = time.time()
    targets, group_order, ktor_version, config = load_scope(out, client, args, raw_dir, persist=True)
    scope_label = "Client + Multiplatform + Server" if args.include_server else "Client + Multiplatform"
    print(f"Scope: {len(targets)} pages ({scope_label}, Ktor {ktor_version})", flush=True)

    asset_jobs: dict[str, str] = {}
    asset_lock = threading.Lock()
    records_path = raw_dir / "page_records.json"
    prior_records: dict[str, dict[str, Any]] = read_json(records_path, {})
    records_by_url: dict[str, dict[str, Any]] = {}
    records_lock = threading.Lock()
    failures: list[dict[str, Any]] = []

    def make_asset_resolver(md_path: Path) -> Callable[[str], str | None]:
        def resolve(asset_url: str) -> str | None:
            if args.no_assets:
                return None
            parsed = urlparse(asset_url)
            if parsed.netloc != urlparse(BASE_URL).netloc:
                return None
            if Path(parsed.path).suffix.lower() not in IMAGE_EXTENSIONS:
                return None
            local_rel = "assets/" + parsed.path.lstrip("/")
            with asset_lock:
                asset_jobs[asset_url.split("#", 1)[0]] = local_rel
            return Path(os.path.relpath(out / local_rel, md_path.parent)).as_posix()

        return resolve

    def process_target(target: Target) -> dict[str, Any]:
        prior = prior_records.get(target.url)
        if is_file_fresh(target.path, args.max_age, args.refresh):
            meta, _ = parse_page_frontmatter(target.path.read_text(encoding="utf-8", errors="replace"))
            return {
                "url": target.url,
                "path": target.path.relative_to(out).as_posix(),
                "group": target.group,
                "kind": target.kind,
                "section": target.section,
                "title": (meta.title if meta and meta.title else target.title),
                "status": "fresh",
                "counts": prior.get("counts", {}) if prior else {},
            }

        accept = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        force = args.refresh or not target.path.is_file()
        res = client.fetch(target.url, force_refresh=force, headers={"Accept": accept})

        if res.not_modified:
            if target.path.is_file():
                os.utime(target.path, None)
                meta, _ = parse_page_frontmatter(target.path.read_text(encoding="utf-8", errors="replace"))
                return {
                    "url": target.url,
                    "path": target.path.relative_to(out).as_posix(),
                    "group": target.group,
                    "kind": target.kind,
                    "section": target.section,
                    "title": (meta.title if meta and meta.title else target.title),
                    "status": "not_modified",
                    "counts": prior.get("counts", {}) if prior else {},
                }
            res = client.fetch(target.url, force_refresh=True, headers={"Accept": accept})

        if not res.ok or res.body is None:
            return {
                "url": target.url,
                "path": target.path.relative_to(out).as_posix(),
                "group": target.group,
                "kind": target.kind,
                "status": "error",
                "error": res.error or f"HTTP {res.status}",
            }

        raw_text = res.text()
        resolver = make_asset_resolver(target.path)
        actual_kind = target.kind
        extra_info: dict[str, Any] = {}

        if "<article" in raw_text:
            conv = DocsConverter()
            body_md = conv.run(raw_text, target.url, resolver)
            resolved_title = page_title(raw_text) or target.title
            counts = {
                "headings": conv.headings,
                "code_blocks": conv.code_blocks,
                "tables": conv.markdown_tables,
            }
        else:
            topic_name = section_topic(raw_text)
            if not topic_name:
                return {
                    "url": target.url,
                    "path": target.path.relative_to(out).as_posix(),
                    "group": target.group,
                    "kind": target.kind,
                    "status": "error",
                    "error": "No <article> body and no data-topic JSON attribute",
                }
            actual_kind = "docs-json"
            topic_url = urljoin(target.url, topic_name)
            topic_res = client.fetch(topic_url, force_refresh=args.refresh, headers={"Accept": "application/json"})
            if not topic_res.ok or not topic_res.body:
                return {
                    "url": target.url,
                    "path": target.path.relative_to(out).as_posix(),
                    "group": target.group,
                    "kind": actual_kind,
                    "status": "error",
                    "error": f"Topic JSON failed ({topic_url}): {topic_res.error or topic_res.status}",
                }
            topic_data = json.loads(topic_res.text())
            body_md, counts = render_topic_json(topic_data, target.url, resolver)
            resolved_title = collapse(str(topic_data.get("title", ""))) or target.title
            extra_info["topic"] = topic_name

        fetched_at = utc_now_iso()
        final_md = render_with_frontmatter(
            url=target.url,
            title=resolved_title,
            section=target.section,
            fetched_at=fetched_at,
            last_modified=res.last_modified,
            etag=res.etag,
            body=body_md,
        )
        write_text(target.path, final_md)
        return {
            "url": target.url,
            "path": target.path.relative_to(out).as_posix(),
            "group": target.group,
            "kind": actual_kind,
            "section": target.section,
            "title": resolved_title,
            "status": "downloaded",
            "counts": counts,
            **extra_info,
        }

    workers = max(1, min(MAX_WORKERS, args.workers))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(process_target, t) for t in targets]
        for idx, fut in enumerate(concurrent.futures.as_completed(futures), start=1):
            rec = fut.result()
            with records_lock:
                records_by_url[rec["url"]] = rec
                if rec["status"] == "error":
                    failures.append(rec)
            if idx % 25 == 0 or idx == len(targets):
                print(f"pages {idx}/{len(targets)}", flush=True)

    if not args.no_assets and asset_jobs:
        def fetch_asset(item: tuple[str, str]) -> None:
            asset_url, local_rel = item
            dest = out / local_rel
            if is_file_fresh(dest, args.max_age, args.refresh):
                return
            res = client.fetch(asset_url, force_refresh=args.refresh or not dest.is_file())
            if res.ok and res.body:
                write_bytes(dest, res.body)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(fetch_asset, list(asset_jobs.items())))

    kept_paths = {t.path for t in targets if t.path.is_file()}
    removed = prune_stale_pages(out, kept_paths) if not args.limit else []

    index_md = build_index_markdown(out, targets, records_by_url, group_order, ktor_version)
    write_text(out / "pages" / "INDEX.md", index_md)
    write_json(records_path, records_by_url)
    if failures:
        write_json(raw_dir / "failures.json", failures)
    elif (raw_dir / "failures.json").is_file():
        (raw_dir / "failures.json").unlink()
    client.save_state()

    section_counts: dict[str, int] = {}
    for target in targets:
        if target.path.is_file():
            section_counts[target.group] = section_counts.get(target.group, 0) + 1

    assets_dir = out / "assets"
    asset_count = sum(1 for p in assets_dir.rglob("*") if p.is_file()) if assets_dir.is_dir() else 0
    elapsed = round(time.time() - started, 1)

    manifest = SourceManifest(
        source_id=SOURCE_ID,
        name=SOURCE_NAME,
        base_url=BASE_URL,
        fetched_at=utc_now_iso(),
        page_count=sum(section_counts.values()),
        asset_count=asset_count,
        failed_count=len(failures),
        status="ok" if not failures else "partial",
        upstream_version=f"Ktor {ktor_version}",
        versions={
            "ktor_docs": ktor_version,
            "product_url": str(config.get("productWebUrl", BASE_URL)),
        },
        sections=section_counts,
        notes=(
            f"Mirrored {scope_label} branches via ktor.io/docs/HelpTOC.json in {elapsed}s. "
            f"Pruned {len(removed)} stale pages."
        ),
    )
    manifest.write_json(out / "manifest.json")
    if out.resolve() == DEFAULT_OUT.resolve() and not args.limit and not args.include_server:
        manifest.write_json(COMMITTED_MANIFEST)

    print(json.dumps(manifest.to_dict(), indent=2, ensure_ascii=False))
    return 0 if not failures else 1


def run_check(
    out: Path,
    client: KeepAliveConditionalHttpClient,
    args: argparse.Namespace,
    raw_dir: Path,
) -> int:
    targets, _, ktor_version, _ = load_scope(out, client, args, raw_dir, persist=False)
    changed: list[dict[str, str]] = []
    missing: list[str] = []
    errors: list[dict[str, str]] = []
    lock = threading.Lock()

    def probe(target: Target) -> None:
        if not target.path.is_file():
            with lock:
                missing.append(target.url)
            return
        cached = client.cache_index.get(target.url) if client.cache_index else None
        if not cached:
            with lock:
                missing.append(target.url)
            return
        res = client.check(target.url)
        if res.error:
            with lock:
                errors.append({"url": target.url, "error": res.error})
            return
        if not res.not_modified:
            etag_changed = bool(res.etag and cached.get("etag") and res.etag != cached.get("etag"))
            lm_changed = bool(res.last_modified and cached.get("last_modified") and res.last_modified != cached.get("last_modified"))
            sha_changed = bool(res.sha256 and cached.get("sha256") and res.sha256 != cached.get("sha256"))
            if etag_changed or lm_changed or sha_changed or (not res.etag and not res.last_modified):
                with lock:
                    changed.append({"url": target.url, "path": target.path.relative_to(out).as_posix()})

    workers = max(1, min(MAX_WORKERS, args.workers))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(probe, targets))

    report = {
        "checked_at": utc_now_iso(),
        "ktor_version": ktor_version,
        "targets": len(targets),
        "changed": sorted(changed, key=lambda x: x["url"]),
        "missing": sorted(missing),
        "errors": errors,
    }
    write_json(raw_dir / "check.json", report)
    print(
        f"checked {len(targets)} targets (Ktor {ktor_version}): "
        f"{len(changed)} changed, {len(missing)} missing, {len(errors)} errors"
    )
    return 0 if not errors else 1


SOURCE_HEADING_RE = re.compile(r"<h[1-6]\b", re.I)
SOURCE_CODE_RE = re.compile(r'<div\b[^>]*class="[^"]*\bcode-block\b[^"]*"|<pre\b', re.I)
SOURCE_TABLE_RE = re.compile(r"<table\b", re.I)


def article_slice(page_html: str) -> str:
    start = page_html.find('<article class="article"')
    if start < 0:
        return ""
    end = page_html.find("</article>", start + 1)
    return page_html[start : end if end > start else len(page_html)]


def run_verify(
    out: Path,
    client: KeepAliveConditionalHttpClient,
    args: argparse.Namespace,
    raw_dir: Path,
) -> int:
    pages_dir = out / "pages"
    md_files = sorted(p for p in pages_dir.rglob("*.md") if p.name != "INDEX.md") if pages_dir.is_dir() else []
    if not md_files:
        print("nothing to verify: no markdown pages found", file=sys.stderr)
        return 1

    over_length: list[tuple[int, str]] = []
    bad_frontmatter: list[str] = []
    max_len = 0

    for md in sorted(pages_dir.rglob("*.md")):
        text = md.read_text(encoding="utf-8")
        for line in text.splitlines():
            line_len = len(line)
            if line_len > max_len:
                max_len = line_len
            if line_len > MAX_LINE_LENGTH:
                over_length.append((line_len, md.relative_to(out).as_posix()))
        if md.name != "INDEX.md":
            meta, body_line = parse_page_frontmatter(text)
            body = "\n".join(text.splitlines()[max(0, body_line - 1) :]).strip()
            if meta is None or meta.source_id != SOURCE_ID or not meta.url or not meta.title or not body:
                bad_frontmatter.append(md.relative_to(out).as_posix())

    records: dict[str, dict[str, Any]] = read_json(raw_dir / "page_records.json", {})
    verifiable = [
        r for r in records.values()
        if r.get("kind") == "docs" and r.get("status") in {"downloaded", "fresh", "not_modified"} and (out / r.get("path", "")).is_file()
    ]

    random.seed(args.seed)
    sample = random.sample(verifiable, min(args.sample, len(verifiable))) if verifiable else []

    def check_sample(entry: dict[str, Any]) -> dict[str, Any]:
        md_path = out / entry["path"]
        markdown = md_path.read_text(encoding="utf-8")
        res = client.fetch(entry["url"], force_refresh=True, headers={"Accept": "text/html,application/xhtml+xml"})
        if not res.ok or not res.body:
            return {"url": entry["url"], "path": entry["path"], "status": "error", "error": res.error, "shortfall": 1}
        source = article_slice(res.text())
        if not source:
            return {"url": entry["url"], "path": entry["path"], "status": "checked-non-article", "shortfall": 0}
        prose = re.sub(r"(?ms)^[ \t>]*```.*?^[ \t>]*```", "", markdown)
        found_code = len(re.findall(r"(?m)^[ \t>]*```", markdown)) // 2
        found_h = len(re.findall(r"(?m)^[ \t>]*#{1,6} ", prose))
        found_t = len(re.findall(r"(?m)^[ \t>]*\|\s*---", prose))
        exp_code = len(SOURCE_CODE_RE.findall(source))
        exp_h = len(SOURCE_HEADING_RE.findall(source))
        exp_t = len(SOURCE_TABLE_RE.findall(source))
        shortfall = max(0, exp_code - found_code) + max(0, exp_h - found_h) + max(0, exp_t - found_t)
        return {
            "url": entry["url"],
            "path": entry["path"],
            "expected": {"code": exp_code, "headings": exp_h, "tables": exp_t},
            "found": {"code": found_code, "headings": found_h, "tables": found_t},
            "shortfall": shortfall,
        }

    workers = max(1, min(MAX_WORKERS, args.workers))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        sample_report = list(pool.map(check_sample, sample))

    shortfalls = [r for r in sample_report if r.get("shortfall", 0) > 0]
    passed = not over_length and not bad_frontmatter and not shortfalls
    summary = {
        "generated_at": utc_now_iso(),
        "total_pages": len(md_files),
        "sample_size": len(sample_report),
        "shortfalls": len(shortfalls),
        "bad_frontmatter": bad_frontmatter,
        "max_line_length": max_len,
        "over_line_limit": len(over_length),
        "passed": passed,
        "sample": sample_report,
    }
    write_json(raw_dir / "verify.json", summary)
    print(
        f"verified {len(md_files)} pages (live sample={len(sample_report)}): "
        f"shortfalls={len(shortfalls)}, bad_frontmatter={len(bad_frontmatter)}, "
        f"max_line={max_len}, over_limit={len(over_length)}, passed={passed}"
    )
    return 0 if passed else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="mirror output directory")
    parser.add_argument("--workers", type=int, default=10, help=f"concurrent workers (max {MAX_WORKERS})")
    parser.add_argument("--no-assets", action="store_true", help="skip downloading images")
    parser.add_argument("--include-server", action="store_true", help="include Ktor Server documentation branches")
    parser.add_argument("--refresh", action="store_true", help="ignore freshness window and revalidate")
    parser.add_argument("--max-age", type=float, default=24.0, help="hours before revalidating cached pages")
    parser.add_argument("--check", action="store_true", help="conditional requests only, report changes")
    parser.add_argument("--verify", action="store_true", help="verify fidelity & line lengths <= 4000")
    parser.add_argument("--sample", type=int, default=10, help="pages to sample in --verify")
    parser.add_argument("--seed", type=int, default=0, help="sampling seed")
    parser.add_argument("--limit", type=int, default=0, help="limit target count (for smoke testing)")
    args = parser.parse_args()

    out = args.out.resolve()
    raw_dir = out / "raw"
    out.mkdir(parents=True, exist_ok=True)
    raw_dir.mkdir(parents=True, exist_ok=True)

    standalone_verify = (
        args.verify
        and not args.refresh
        and not args.no_assets
        and not args.limit
        and (out / "manifest.json").is_file()
        and any((out / "pages").rglob("*.md"))
    )

    client = KeepAliveConditionalHttpClient(
        cache_dir=None if args.check else raw_dir,
        user_agent=USER_AGENT,
        timeout=30.0,
    )
    if args.check and (raw_dir / "http_cache.json").is_file():
        from rtx.http import HttpCacheIndex

        client.cache_index = HttpCacheIndex(raw_dir / "http_cache.json")

    try:
        if args.check:
            return run_check(out, client, args, raw_dir)
        if standalone_verify:
            return run_verify(out, client, args, raw_dir)
        rc = run_mirror(out, client, args, raw_dir)
        if args.verify:
            vrc = run_verify(out, client, args, raw_dir)
            return rc or vrc
        return rc
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
