"""Repository hygiene: generated reference documents match the code, documentation links resolve, and the tree is free of
em dashes, placeholder markers and any tool attribution."""
import os
import re
import subprocess
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

REQUIRED = ["README.md", "LICENSE", "NOTICE.md", "STATUS.md", "CHANGELOG.md", "DOSSIER.md", "Dockerfile", "requirements.lock", "sbom.cdx.json",
            ".github/workflows/ci.yml", "deploy/docker-compose.yml", "bench/bench.py", "tools/measure.py", "tools/gen_docs.py",
            "docs/ARCHITECTURE.md", "docs/DATA_MODEL.md", "docs/API.md", "docs/QUICKSTART.md", "docs/DEPLOYMENT.md", "docs/OPERATIONS.md",
            "docs/TROUBLESHOOTING.md", "docs/SECURITY.md", "docs/TESTING.md", "docs/BENCHMARKS.md", "docs/LIMITATIONS.md",
            "docs/DEVELOPMENT.md", "docs/DEPENDENCIES.md", "docs/adr/README.md"]


def tree_files():
    out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True, check=True)
    return [f for f in out.stdout.splitlines() if os.path.isfile(os.path.join(ROOT, f))]


def text_files():
    skip = ("tests/fixtures/",)
    for f in tree_files():
        if f.startswith(skip) or f.endswith((".png", ".gz", ".log")):
            continue
        p = os.path.join(ROOT, f)
        try:
            yield f, open(p, encoding="utf-8").read()
        except UnicodeDecodeError:
            continue


def test_generated_reference_documents_match_the_code():
    r = subprocess.run([sys.executable, "tools/gen_docs.py", "--check"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_required_deliverables_exist():
    missing = [f for f in REQUIRED if not os.path.exists(os.path.join(ROOT, f))]
    assert not missing, missing


def test_no_em_dashes_anywhere():
    bad = [f for f, t in text_files() if chr(0x2014) in t]
    assert not bad, bad


def test_no_placeholder_markers_in_documentation():
    rx = re.compile(r"\b(TODO|TBD|FIXME|lorem ipsum)\b", re.I)
    bad = [f for f, t in text_files() if f.endswith(".md") and rx.search(t)]
    assert not bad, bad


def test_no_tool_attribution_anywhere_in_the_tree():
    needles = ["co-authored" + "-by", "claude" + ".ai", "generated " + "by claude", "anthro" + "pic", "claude" + "-session", "noreply@" + "anthro" + "pic"]
    hits = [(f, n) for f, t in text_files() for n in needles if n in t.lower()]
    assert not hits, hits


def test_relative_markdown_links_resolve():
    link = re.compile(r"\[[^\]]*\]\((?!https?:|#|mailto:)([^)#\s]+)")
    bad = []
    for f, t in text_files():
        if f.endswith(".md"):
            for target in link.findall(t):
                if not os.path.exists(os.path.normpath(os.path.join(ROOT, os.path.dirname(f), target))):
                    bad.append((f, target))
    assert not bad, bad


@pytest.mark.parametrize("path", ["LICENSE", "NOTICE.md"])
def test_licence_files_state_the_proprietary_terms(path):
    t = open(os.path.join(ROOT, path)).read()
    assert "proprietary" in t.lower() and "AndMaverick LLC" in t
