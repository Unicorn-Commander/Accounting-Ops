"""AO-RETIRED-PRICE-1: no retired price or plan name in customer-facing text.

Another app shipped "Solo, $49/mo" weeks after that plan was retired. Nothing
stopped it. This guard scans every customer-facing source file (web/ and the
server-rendered templates under app/) for the retired patterns in
retired-pricing.json and fails with file:line:match for every hit.

Runs in the no-stack CI tier: the unit job runs a bare `pytest -v` whose set is
decided by testpaths = ["tests"] in pyproject.toml, so a file added under
tests/smoke is gated the day it lands (test_ci_gate pins the no-path
invocation). CI's web job also builds the app first (next build), so a built
bundle (web/.next, web/dist, web/build) is scanned too when present.
"""
from __future__ import annotations

import json
import pathlib
import re

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
PATTERN_FILE = pathlib.Path(__file__).with_name("retired-pricing.json")

# Customer-facing source. web/ is the app; app/ may hold server-rendered
# templates (the FastAPI backend). Extensions are the customer-facing set;
# everything else (python, css, images, ...) is out of scope by design.
SOURCE_DIRS = ("web", "app")
EXTENSIONS = (
    ".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue",
    ".json", ".html", ".md", ".jinja", ".j2", ".txt",
)
# Directories that are never customer-facing source.
SKIP_DIRS = {"node_modules", "dist", "build", ".next", "coverage", "test", "tests"}

# Built bundle locations, checked in order; the first that exists is scanned.
BUNDLE_DIRS = (
    REPO_ROOT / "web" / ".next",
    REPO_ROOT / "web" / "dist",
    REPO_ROOT / "web" / "build",
)


def _load_patterns() -> list[tuple[re.Pattern[str], str]]:
    entries = json.loads(PATTERN_FILE.read_text())["patterns"]
    patterns = []
    for entry in entries:
        patterns.append((re.compile(entry["pattern"]), entry["why"]))
    assert patterns, "retired-pricing.json must not be empty"
    return patterns


def _iter_source_files() -> list[pathlib.Path]:
    files = []
    for name in SOURCE_DIRS:
        base = REPO_ROOT / name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file():
                continue
            if PATTERN_FILE in path.parents or path == PATTERN_FILE:
                continue
            if path.suffix not in EXTENSIONS:
                continue
            if any(part in SKIP_DIRS for part in path.relative_to(base).parts):
                continue
            files.append(path)
    return files


def _scan(paths: list[pathlib.Path], patterns: list[tuple[re.Pattern[str], str]]) -> list[str]:
    hits = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise AssertionError(f"could not read {path}: {exc}") from exc
        rel = path.relative_to(REPO_ROOT)
        for lineno, line in enumerate(text.splitlines(), start=1):
            for rx, why in patterns:
                for match in rx.finditer(line):
                    hits.append(f"{rel}:{lineno}:{match.group(0)!r} ({why})")
    return hits


def test_no_retired_pricing_in_customer_facing_text():
    patterns = _load_patterns()
    source_files = _iter_source_files()
    hits = _scan(source_files, patterns)
    bundle_files: list[pathlib.Path] = []
    for bundle in BUNDLE_DIRS:
        if bundle.is_dir():
            bundle_files = [
                p
                for p in sorted(bundle.rglob("*"))
                if p.is_file() and p.suffix in EXTENSIONS
            ]
            break
    else:
        print("SKIP: no built bundle (web/.next, web/dist, web/build) present; "
              "scanned source only")
    if bundle_files:
        hits += _scan(bundle_files, patterns)
    print(f"files scanned: {len(source_files)} source"
          + (f", {len(bundle_files)} bundle" if bundle_files else " (no bundle)"))
    assert not hits, "retired price/plan name found in customer-facing text:\n" + "\n".join(hits)


def test_retired_pricing_patterns_are_well_formed():
    """The pattern file is the contract; a typo would make the guard vacuous."""
    entries = json.loads(PATTERN_FILE.read_text())["patterns"]
    assert [e["pattern"] for e in entries] == [
        "\\$49(\\.00)?\\s*(/\\s*mo|/\\s*month|per month)",
        "\\$149\\b",
        "\\$1,?500\\b",
        "\\$25\\s*(/|per)\\s*(seat|user)",
        "\\bSolo\\s+(plan|tier)\\b",
        "Unicorn Commander Solo",
        "\\(Solo or Squad\\)",
        "Professional\\s*\\(\\$",
        "Starter\\s*\\(\\$",
    ], "the retired-pricing pattern list drifted from the AO-RETIRED-PRICE-1 spec"
    for entry in entries:
        assert set(entry) == {"pattern", "why"}
        re.compile(entry["pattern"])
        assert entry["why"].strip()


def test_retired_pricing_patterns_actually_match():
    """Prove each pattern fires on its canonical string, or it guards nothing."""
    samples = {
        "\\$49(\\.00)?\\s*(/\\s*mo|/\\s*month|per month)": "Solo, $49/mo",
        "\\$149\\b": "Team $149",
        "\\$1,?500\\b": "$1,500 flat",
        "\\$25\\s*(/|per)\\s*(seat|user)": "$25/seat",
        "\\bSolo\\s+(plan|tier)\\b": "the Solo plan",
        "Unicorn Commander Solo": "Unicorn Commander Solo",
        "\\(Solo or Squad\\)": "(Solo or Squad)",
        "Professional\\s*\\(\\$": "Professional ($99)",
        "Starter\\s*\\(\\$": "Starter ($19)",
    }
    for entry in json.loads(PATTERN_FILE.read_text())["patterns"]:
        rx = re.compile(entry["pattern"])
        assert rx.search(samples[entry["pattern"]]), (
            f"pattern {entry['pattern']!r} does not match {samples[entry['pattern']]!r}"
        )
