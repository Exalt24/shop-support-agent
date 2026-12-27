"""Every mutant in the mutation check must still find its line, exactly once.

A mutant whose anchor no longer matches stops the whole run, and nothing else notices until someone runs all of
them: a fourth model provider was added and the mutant for the third kept the old tuple. Line endings are
normalised the same way the harness reads them, so a Windows checkout gives the same answer as CI.

mutation_check.py leaves this file out of its own runs: a mutated source file would fail here for every mutant
and count as caught without any real test behind it.
"""
import importlib.util
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("mutation_check", ROOT / "tests" / "mutation_check.py")
HARNESS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(HARNESS)


def stale_anchors(mutants):
    texts = {}
    stale = []
    for rel, old, _new, consequence in mutants:
        if rel not in texts:
            texts[rel] = (ROOT / rel).read_bytes().decode("utf-8").replace("\r\n", "\n")
        found = texts[rel].count(old)
        if found != 1:
            stale.append("%s: %r found %d times (%s)" % (rel, old[:60], found, consequence))
    return stale


def test_every_mutant_finds_its_line_exactly_once():
    assert stale_anchors(HARNESS.MUTANTS) == []


def test_a_stale_anchor_is_reported():
    rel, old, new, consequence = HARNESS.MUTANTS[0]
    assert len(stale_anchors([(rel, old + " no such line", new, consequence)])) == 1


def test_the_published_mutant_counts_match_the_harness():
    total = len(HARNESS.MUTANTS)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    groups = (ROOT / "docs" / "mutation-groups.md").read_text(encoding="utf-8")
    said = re.findall(r"# (\d+) mutants: each guard", readme)[:1] + re.findall(r"each of (\d+) guards", readme) + re.findall(r"All (\d+) mutants are caught", readme) + re.findall(r"(\d+) mutants, all caught\.", groups)
    assert [int(n) for n in said] == [total] * 4
    assert sum(int(n) for n in re.findall(r"^\|[^\n]*\| (\d+) \|$", groups, re.M)) == total
