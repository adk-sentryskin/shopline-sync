"""The ratchet fails on any (file, rule) count above baseline and only then."""
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("lint_ratchet", ROOT / "scripts" / "lint_ratchet.py")
lr = importlib.util.module_from_spec(_spec)
sys.modules["lint_ratchet"] = lr
_spec.loader.exec_module(lr)


def test_counts_group_by_file_and_rule():
    c = lr.counts([("a.py", "F401", ""), ("a.py", "F401", ""), ("b.py", "X-Y", "")])
    assert c == {"a.py": {"F401": 2}, "b.py": {"X-Y": 1}}


def test_increase_and_new_pair_are_regressions():
    base = {"a.py": {"F401": 1}}
    reg, imp = lr.compare({"a.py": {"F401": 2}, "c.py": {"E1": 1}}, base)
    assert reg == ["a.py F401: 1 -> 2", "c.py E1: 0 -> 1"] and imp == []


def test_decrease_is_improvement_not_failure():
    reg, imp = lr.compare({}, {"a.py": {"F401": 3}})
    assert reg == [] and imp == ["a.py F401: 3 -> 0"]
