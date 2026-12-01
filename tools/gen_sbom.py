#!/usr/bin/env python
"""Generate sbom.cdx.json (CycloneDX 1.5, JSON) from requirements.lock and the installed package metadata.

    python tools/gen_sbom.py            write sbom.cdx.json
    python tools/gen_sbom.py --check    exit 1 if the components in sbom.cdx.json differ from requirements.lock

The application itself has no third-party runtime dependency, so its `dependencies` entry is empty. The development
tools in the lock file are listed with scope "optional" because they are used to build and test but never shipped.
Licences come from each package's own metadata; a classifier is mapped to its SPDX identifier where the mapping is
unambiguous (the table below), otherwise the metadata string is reported as a licence name.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import uuid
from importlib import metadata

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
CLASSIFIER_TO_SPDX = {"Apache Software License": "Apache-2.0", "MIT License": "MIT", "BSD License": "BSD-3-Clause"}


def parse_lock(path):
    pins = []
    text = open(path).read()
    for m in re.finditer(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)((?:\s*\\\n\s+--hash=sha256:[0-9a-f]{64})+)", text, re.M):
        pins.append((m.group(1), m.group(2), re.findall(r"sha256:([0-9a-f]{64})", m.group(3))))
    return pins


def licence_of(name):
    md = metadata.metadata(name)
    expr = (md.get("License-Expression") or "").strip()
    raw = (md.get("License") or "").strip()
    cls = [c.split("::")[-1].strip() for c in md.get_all("Classifier", []) if c.startswith("License ::")]
    if expr:
        return {"expression": expr}
    for c in cls:
        if c in CLASSIFIER_TO_SPDX:
            return {"license": {"id": CLASSIFIER_TO_SPDX[c]}}
    if raw and len(raw) < 60:
        return {"license": {"name": raw}}
    if cls:
        return {"license": {"name": cls[0]}}
    return {"license": {"name": "unknown"}}


def build():
    lock = os.path.join(ROOT, "requirements.lock")
    pins = parse_lock(lock)
    digest = hashlib.sha256(open(lock, "rb").read()).hexdigest()
    version = "0.1.0"
    for line in open(os.path.join(ROOT, "pyproject.toml")):
        if line.startswith("version"):
            version = line.split("=")[1].strip().strip('"')
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(os.environ.get("SOURCE_DATE_EPOCH", time.time()))))
    comps = []
    for name, ver, hashes in sorted(pins, key=lambda p: p[0].lower()):
        norm = name.lower().replace("_", "-")
        c = {"type": "library", "bom-ref": f"pkg:pypi/{norm}@{ver}", "name": name, "version": ver, "scope": "optional",
             "purl": f"pkg:pypi/{norm}@{ver}", "licenses": [licence_of(name)],
             "properties": [{"name": "txe:role", "value": "development and test tooling, not distributed"},
                            {"name": "txe:lock-hashes", "value": str(len(hashes))}]}
        comps.append(c)
    return {
        "bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
        "serialNumber": "urn:uuid:" + str(uuid.uuid5(uuid.NAMESPACE_URL, "transaction.engine/" + digest)),
        "metadata": {
            "timestamp": ts,
            "tools": {"components": [{"type": "application", "name": "tools/gen_sbom.py", "version": version}]},
            "component": {"type": "application", "bom-ref": "transaction-engine", "name": "transaction-engine", "version": version,
                          "description": "Double-entry ledger and financial transaction processing engine",
                          "licenses": [{"license": {"name": "Proprietary, all rights reserved (AndMaverick LLC)"}}],
                          "supplier": {"name": "AndMaverick LLC"}, "purl": f"pkg:pypi/transaction-engine@{version}"},
            "properties": [{"name": "txe:runtime-dependencies", "value": "none (Python standard library only)"},
                           {"name": "txe:python", "value": ">=3.13"}, {"name": "txe:lock-sha256", "value": digest}]},
        "components": comps,
        "dependencies": [{"ref": "transaction-engine", "dependsOn": []}] + [{"ref": c["bom-ref"], "dependsOn": []} for c in comps],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    out = os.path.join(ROOT, "sbom.cdx.json")
    bom = build()
    if a.check:
        have = json.load(open(out))
        want = {(c["name"], c["version"]) for c in bom["components"]}
        got = {(c["name"], c["version"]) for c in have["components"]}
        if want != got or have["metadata"]["properties"][2] != bom["metadata"]["properties"][2]:
            print("sbom.cdx.json does not match requirements.lock; run python tools/gen_sbom.py", file=sys.stderr)
            return 1
        return 0
    with open(out, "w") as f:
        json.dump(bom, f, indent=2, sort_keys=True)
        f.write("\n")
    print("wrote", out, f"({len(bom['components'])} components)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
