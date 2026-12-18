#!/usr/bin/env python3
"""Lint ratchet: existing violations are tolerated, new ones fail the build.

Counts violations per (file, rule) from ``ruff check --output-format json`` and
``scripts/lint_invariants.py --format json`` and compares them with the
committed ``lint-baseline.json``. Any count above its baseline (including a
(file, rule) pair absent from the baseline) fails. Counts below baseline pass
but are reported so the baseline can be tightened with ``--update``.

    python scripts/lint_ratchet.py            # check
    python scripts/lint_ratchet.py --update   # rewrite lint-baseline.json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "lint-baseline.json"


def _rel(path: str) -> str:
    p = Path(path)
    return (p.resolve().relative_to(ROOT) if p.is_absolute() else p).as_posix()


def ruff_violations() -> list[tuple[str, str, str]]:
    proc = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--output-format", "json", "--exit-zero", "."],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        sys.exit(f"ruff failed to run:\n{proc.stderr}")
    out = []
    for v in json.loads(proc.stdout or "[]"):
        loc = v.get("location") or {}
        where = f"{_rel(v['filename'])}:{loc.get('row')}:{loc.get('column')}"
        out.append((_rel(v["filename"]), v.get("code") or "ruff-syntax", f"{where} {v.get('code')} {v['message']}"))
    return out


def invariant_violations() -> list[tuple[str, str, str]]:
    proc = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "lint_invariants.py"), "--format", "json"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    if proc.returncode not in (0, 1):
        sys.exit(f"lint_invariants failed to run:\n{proc.stderr}")
    return [
        (v["path"], v["rule"], f"{v['path']}:{v['line']}:{v['col']} {v['rule']} {v['message']}")
        for v in json.loads(proc.stdout or "[]")
    ]


def counts(violations) -> dict[str, dict[str, int]]:
    c = Counter((f, r) for f, r, _ in violations)
    nested: dict[str, dict[str, int]] = {}
    for (f, r), n in sorted(c.items()):
        nested.setdefault(f, {})[r] = n
    return nested


def compare(current: dict, baseline: dict) -> tuple[list[str], list[str]]:
    """Return (regressions, improvements) as human-readable lines."""
    regressions, improvements = [], []
    for f in sorted(set(current) | set(baseline)):
        for r in sorted(set(current.get(f, {})) | set(baseline.get(f, {}))):
            now, was = current.get(f, {}).get(r, 0), baseline.get(f, {}).get(r, 0)
            if now > was:
                regressions.append(f"{f} {r}: {was} -> {now}")
            elif now < was:
                improvements.append(f"{f} {r}: {was} -> {now}")
    return regressions, improvements


def total(c: dict) -> int:
    return sum(n for rules in c.values() for n in rules.values())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ruff + invariants ratchet")
    ap.add_argument("--update", action="store_true", help="rewrite lint-baseline.json")
    args = ap.parse_args(argv)

    violations = ruff_violations() + invariant_violations()
    current = counts(violations)

    if args.update:
        BASELINE.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
        print(f"lint-baseline.json updated: {total(current)} tolerated violation(s).")
        return 0

    baseline = json.loads(BASELINE.read_text()) if BASELINE.exists() else {}
    regressions, improvements = compare(current, baseline)
    print(f"lint ratchet: {total(current)} violation(s) now, baseline {total(baseline)}.")
    if improvements:
        print("Improved (run `python scripts/lint_ratchet.py --update` to lock in):")
        for line in improvements:
            print(f"  {line}")
    if regressions:
        bad = {(f, r) for line in regressions for f, r in [line.split(":")[0].split(" ", 1)]}
        print("New violations (fix them; do not raise the baseline):", file=sys.stderr)
        for f, r, detail in violations:
            if (f, r) in bad:
                print(f"  {detail}", file=sys.stderr)
        print("Counts above baseline:", file=sys.stderr)
        for line in regressions:
            print(f"  {line}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
