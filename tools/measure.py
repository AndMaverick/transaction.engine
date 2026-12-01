#!/usr/bin/env python
"""Measure the repository and print the figures that DOSSIER.md reports.

    python tools/measure.py            # human-readable
    python tools/measure.py --json     # machine-readable

Nothing here is estimated: every number is counted from the files, the AST, git or pytest at the moment it runs.
Definitions (also stated in the output):
  physical lines   every line in the file, including blanks and comments
  code lines       non-blank lines that are not comments and not part of a docstring
  complexity       McCabe-style: 1 + branch points (if, elif, for, while, except, with-free, boolean operators, comprehension
                   conditions, match cases) counted per function; a count of decision points, not a certified metric
  duplication      share of 6-line windows (normalised, blank lines and comments removed) that occur more than once in a tree
"""
import argparse
import ast
import collections
import hashlib
import json
import os
import re
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TREES = {"application": "src/txengine", "tests": "tests", "tools": "tools", "bench": "bench"}


def py_files(rel):
    base = os.path.join(ROOT, rel)
    for dp, dn, fn in os.walk(base):
        dn[:] = [d for d in dn if d not in ("__pycache__", "fixtures", "results", "work")]
        for f in sorted(fn):
            if f.endswith(".py"):
                yield os.path.join(dp, f)


def docstring_lines(tree):
    lines = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                lines.update(range(first.lineno, first.end_lineno + 1))
    return lines


def count_file(path):
    src = open(path, encoding="utf-8").read()
    physical = src.count("\n") + (0 if src.endswith("\n") or not src else 1)
    tree = ast.parse(src)
    doc = docstring_lines(tree)
    code = 0
    for i, line in enumerate(src.splitlines(), 1):
        s = line.strip()
        if s and not s.startswith("#") and i not in doc:
            code += 1
    return src, tree, physical, code


def complexity(fn):
    n = 1
    for node in ast.walk(fn):
        if isinstance(node, (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.IfExp, ast.comprehension, ast.Assert)):
            n += 1
        elif isinstance(node, ast.BoolOp):
            n += len(node.values) - 1
        elif isinstance(node, ast.match_case):
            n += 1
    return n


def measure_tree(rel):
    out = {"files": 0, "physical_lines": 0, "code_lines": 0, "classes": 0, "functions": 0, "methods": 0, "test_functions": 0}
    cx, windows, per_file = [], collections.Counter(), {}
    for path in py_files(rel):
        src, tree, physical, code = count_file(path)
        out["files"] += 1
        out["physical_lines"] += physical
        out["code_lines"] += code
        per_file[os.path.relpath(path, ROOT)] = physical
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                out["classes"] += 1
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test_"):
                    out["test_functions"] += 1
                cx.append((complexity(node), os.path.relpath(path, ROOT), node.name))
        # a method is a function whose direct parent is a class
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                out["methods"] += sum(isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef)) for b in node.body)
        norm = [re.sub(r"\s+", " ", ln.strip()) for ln in src.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        for i in range(len(norm) - 5):
            windows[hashlib.md5("\n".join(norm[i:i + 6]).encode()).hexdigest()] += 1
    out["functions"] = len(cx)                      # every function and method, nested included
    if cx:
        vals = sorted(c for c, _, _ in cx)
        out["complexity"] = {"mean": round(sum(vals) / len(vals), 2), "median": vals[len(vals) // 2], "max": vals[-1],
                             "over_15": sum(v > 15 for v in vals), "top": [{"complexity": c, "file": f, "function": n}
                                                                          for c, f, n in sorted(cx, reverse=True)[:5]]}
    total = sum(windows.values())
    out["duplication_6line_windows_pct"] = round(100 * sum(v for v in windows.values() if v > 1) / total, 2) if total else 0.0
    out["largest_files"] = dict(sorted(per_file.items(), key=lambda kv: -kv[1])[:5])
    return out


def git(*args):
    r = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    return r.stdout.strip()


def history():
    log = git("log", "--format=%h|%an|%ae|%cn|%ad|%s", "--date=format:%Y-%m-%d %H:%M")
    rows = [ln.split("|", 5) for ln in log.splitlines()]
    return {"commits": len(rows), "authors": sorted({f"{r[1]} <{r[2]}>" for r in rows}), "committers": sorted({r[3] for r in rows}),
            "first_commit": rows[-1][4] if rows else None, "last_commit": rows[0][4] if rows else None,
            "head": rows[0][0] if rows else None, "log": [{"hash": r[0], "date": r[4], "subject": r[5]} for r in rows]}


def tests_collected():
    r = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "-p", "no:cacheprovider"],
                       cwd=ROOT, capture_output=True, text=True)
    m = re.search(r"(\d+) tests? collected", r.stdout) or re.search(r"^(\d+)/\d+ tests collected", r.stdout, re.M)
    if m:
        return int(m.group(1))
    return sum(1 for ln in r.stdout.splitlines() if "::" in ln)


def licence_findings():
    from importlib import metadata
    dev = {}
    for name in ("pytest", "hypothesis", "coverage", "pluggy", "iniconfig", "packaging", "Pygments", "sortedcontainers"):
        try:
            md = metadata.metadata(name)
            dev[name] = {"version": metadata.version(name), "license": (md.get("License-Expression") or md.get("License") or "").strip()[:80]
                         or "; ".join(c for c in md.get_all("Classifier", []) if c.startswith("License"))}
        except metadata.PackageNotFoundError:
            dev[name] = None
    imports = set()
    for path in py_files("src/txengine"):
        for node in ast.walk(ast.parse(open(path).read())):
            if isinstance(node, ast.Import):
                imports.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                imports.add(node.module.split(".")[0])
    stdlib = set(sys.stdlib_module_names)
    third = sorted(i for i in imports if i not in stdlib and i != "txengine")
    return {"runtime_third_party_imports": third, "project_licence": "proprietary (LICENSE)", "development_tools": dev}


def tree_hygiene():
    files = git("ls-files", "--cached", "--others", "--exclude-standard").splitlines()
    em = [f for f in files if os.path.isfile(os.path.join(ROOT, f)) and chr(0x2014) in open(os.path.join(ROOT, f), errors="ignore").read()]
    return {"files_tracked_or_unignored": len(files), "files_with_em_dash": em}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    res = {"trees": {k: measure_tree(v) for k, v in TREES.items()}, "tests_collected_by_pytest": tests_collected(),
           "git": history(), "licences": licence_findings(), "hygiene": tree_hygiene(),
           "definitions": __doc__.strip().split("Definitions", 1)[1].strip() if "Definitions" in __doc__ else ""}
    if a.json:
        print(json.dumps(res, indent=2, sort_keys=True))
        return
    for k, v in res["trees"].items():
        print(f"{k:12} files {v['files']:3}  physical {v['physical_lines']:6}  code {v['code_lines']:6}  classes {v['classes']:3}  "
              f"functions {v['functions']:4}  tests {v['test_functions']:4}  dup6 {v['duplication_6line_windows_pct']}%")
        if "complexity" in v:
            c = v["complexity"]
            print(f"{'':12} complexity mean {c['mean']} median {c['median']} max {c['max']} functions over 15: {c['over_15']}")
    print("pytest collected:", res["tests_collected_by_pytest"])
    g = res["git"]
    print(f"git: {g['commits']} commits, {g['first_commit']} to {g['last_commit']}, authors {g['authors']}")
    print("runtime third-party imports:", res["licences"]["runtime_third_party_imports"] or "none")
    print("em dashes:", res["hygiene"]["files_with_em_dash"] or "none")


if __name__ == "__main__":
    main()
