#!/usr/bin/env python3
"""Mirror Android Core Platform (non-Compose) documentation from developer.android.com.

Reuses the DevSite SSR crawler and HTML-to-Markdown renderer from
`sources/compose-android/refresh.py`, scoped strictly to core Android platform
path prefixes: components, background work, performance, architecture, and
core Views layout/input.

Outputs:
  - .corpus/android-platform/pages/**/*.md (YAML frontmatter + INDEX.md)
  - .corpus/android-platform/assets/* (unless --no-assets)
  - .corpus/android-platform/manifest.json
  - manifests/sources/android-platform.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT = REPO_ROOT / ".corpus" / "android-platform"
SOURCE_ID = "android-platform"

GROUPS: dict[str, dict[str, tuple[str, ...]]] = {
    "components": {
        "seeds": (
            "/guide/components/fundamentals",
            "/guide/components/activities/intro-activities",
            "/guide/components/processes-and-threads",
            "/guide/components/aidl",
        ),
        "prefixes": ("/guide/components/",),
    },
    "background-work": {
        "seeds": ("/develop/background-work/background-tasks",),
        "prefixes": ("/develop/background-work/",),
    },
    "performance": {
        "seeds": (
            "/topic/performance/overview",
            "/topic/performance/memory-overview",
            "/topic/performance/vitals/anr",
        ),
        "prefixes": ("/topic/performance/",),
    },
    "architecture": {
        "seeds": (
            "/topic/architecture",
            "/topic/libraries/architecture/lifecycle",
        ),
        "prefixes": (
            "/topic/architecture/",
            "/topic/libraries/architecture/lifecycle",
        ),
    },
    "views-core": {
        "seeds": (
            "/develop/ui/views/layout/declaring-layout",
            "/develop/ui/views/layout/recyclerview",
            "/develop/ui/views/touch-and-input/gestures",
        ),
        "prefixes": (
            "/develop/ui/views/layout/",
            "/develop/ui/views/touch-and-input/",
        ),
    },
}

GROUP_TITLES: dict[str, str] = {
    "components": "App Components & IPC (Activities, Services, Binder/AIDL, Processes)",
    "background-work": "Background Work (WorkManager, Services, Alarms)",
    "performance": "Performance, Memory & Vitals (ANR, Profiling)",
    "architecture": "App Architecture & Lifecycle",
    "views-core": "Core Views, Layout, RecyclerView & Input/Gestures",
}


def _load_devsite_base():
    base_script = REPO_ROOT / "sources" / "compose-android" / "refresh.py"
    spec = importlib.util.spec_from_file_location("_rtx_devsite_base", base_script)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load base DevSite crawler from {base_script}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.SOURCE_ID = SOURCE_ID
    mod.DEFAULT_OUT = DEFAULT_OUT
    mod.GROUPS = GROUPS
    mod.GROUP_TITLES = GROUP_TITLES
    return mod


def build_index(base_url: str, records: list[dict[str, Any]], groups: dict[str, Any], fetched_at: str) -> str:
    lines = [
        "# Android Core Platform Documentation Index",
        "",
        f"Updated: `{fetched_at}` | Source: {base_url}",
        "",
    ]
    by_group: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        by_group.setdefault(record["group"], []).append(record)
    for name in groups:
        pages = sorted(by_group.get(name, []), key=lambda item: item["path"])
        if not pages:
            continue
        lines.append(f"## {GROUP_TITLES.get(name, name)} ({len(pages)} pages)")
        lines.append("")
        for record in pages:
            title = record.get("title") or record["path"].rsplit("/", 1)[-1]
            lines.append(f"- [{title}]({record['path'].strip('/')}.md)")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    base = _load_devsite_base()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="mirror output directory")
    parser.add_argument("--workers", type=int, default=8, help=f"concurrent workers (max {base.MAX_WORKERS})")
    parser.add_argument("--no-assets", action="store_true", help="skip downloading images")
    parser.add_argument("--refresh", action="store_true", help="revalidate everything with conditional requests")
    parser.add_argument("--only", action="append", choices=sorted(GROUPS), help="restrict crawl to one group")
    parser.add_argument("--max-pages", type=int, default=0, help="stop after this many pages")
    parser.add_argument("--drop-html", action="store_true", help="discard raw HTML cache when finished")
    parser.add_argument("--render-only", action="store_true", help="rebuild Markdown from cached HTML")
    parser.add_argument("--check", action="store_true", help="conditional check only, report changes")
    parser.add_argument("--verify", action="store_true", help="verify fidelity & line lengths <= 4000")
    parser.add_argument("--sample", type=int, default=30, help="pages to sample in --verify (0=all)")
    parser.add_argument("--seed", type=int, default=0, help="sampling seed")
    args = parser.parse_args()

    mirror = base.Mirror(args)
    mirror.out.mkdir(parents=True, exist_ok=True)
    (mirror.out / "metadata").mkdir(parents=True, exist_ok=True)

    if args.verify:
        if not mirror.load_previous():
            print("nothing to verify: run a crawl first", file=sys.stderr)
            return 1
        return base.verify(mirror, args.sample, args.seed)

    mirror.load_robots()
    fetched_at = base.utc_now()

    if args.check:
        if not mirror.load_previous():
            print("nothing to check: run a crawl first", file=sys.stderr)
            return 1
        return base.check(mirror)

    if args.render_only:
        if not mirror.load_previous():
            print("nothing to render: run a crawl first", file=sys.stderr)
            return 1
    else:
        mirror.crawl()

    assets = mirror.collect_assets()
    mirror.download_assets(assets)
    mirror.render_all(fetched_at)

    metadata = mirror.out / "metadata"
    records = [mirror.page_records[path] for path in sorted(mirror.page_records)]
    base.write_text(mirror.out / "pages" / "INDEX.md", build_index(base.BASE_URL, records, mirror.groups, fetched_at))
    base.write_json(metadata / "pages.json", records)
    base.write_json(metadata / "assets.json", [mirror.asset_records[url] for url in sorted(mirror.asset_records)])
    base.write_json(
        metadata / "failures.json",
        sorted(mirror.failures, key=lambda item: (item.get("path", ""), item.get("url", ""))),
    )

    group_counts = {
        GROUP_TITLES[name]: len([r for r in mirror.page_records.values() if r["group"] == name])
        for name in mirror.groups
    }
    downloaded_assets = len(
        [r for r in mirror.asset_records.values() if r.get("status") in {"downloaded", "cached"}]
    )
    gone = {404, 410}
    hard_failures = [f for f in mirror.failures if f.get("reason") != "not-found" and f.get("status") not in gone]

    manifest = {
        "source_id": SOURCE_ID,
        "name": "Android Core Platform Documentation",
        "base_url": base.BASE_URL,
        "fetched_at": fetched_at,
        "page_count": len(mirror.page_records),
        "asset_count": downloaded_assets,
        "failed_count": len(hard_failures),
        "status": "ok" if not hard_failures else "partial",
        "upstream_version": "developer.android.com",
        "versions": {},
        "sections": group_counts,
        "notes": (
            "Mirrored /guide/components/, /develop/background-work/, /topic/performance/, "
            "/topic/architecture/, /topic/libraries/architecture/lifecycle, /develop/ui/views/layout/, "
            f"/develop/ui/views/touch-and-input/ (upstream 404s ignored: {len(mirror.failures) - len(hard_failures)})."
        ),
    }
    base.write_json(mirror.out / "manifest.json", manifest)
    base.write_json(REPO_ROOT / "manifests" / "sources" / f"{SOURCE_ID}.json", manifest)
    mirror.save_state()

    if args.drop_html:
        for record in mirror.page_records.values():
            cached = base.raw_path(mirror.out, record["slug"])
            if cached.exists():
                cached.unlink()

    print(json.dumps(group_counts, indent=2))
    return base.exit_code(mirror)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        raise SystemExit(130)
