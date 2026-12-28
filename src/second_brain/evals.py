"""Measure search quality on queries with known answers.

    uv run second-brain-eval examples/search-evals.yaml
    uv run second-brain-eval --note "Search Evals"     # cases kept in a note in your vault

A case file is a YAML list. Each case is a query and the notes a good search should return for it:

    - query: who is the CTO at Acme
      expect: [Sam Okafor]
    - query: what did we decide about the launch
      expect: [2026-01-05 Robot Launch kickoff]
      type: meeting        # optional, as in the search tool; so is `tag`

In a vault note, put that list in a ```yaml code block. That note is left out of the results, since it
contains every query word for word. Cases about your real notes belong in your vault, never in this
repo.

For each method (keyword search, and the index when a database is configured) it reports:
- hit@1: how often the first result is an expected note;
- recall@k: the share of expected notes that appear in the top k;
- MRR: the mean of 1 / (rank of the first expected note), counting 0 when none is in the top k;
then the cases each method got wrong. It reads the vault named by the usual SB_* settings and never
writes to it. It does sync the search index into the database, so pass a scratch database with
--database-url rather than pointing it at production.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from .config import Settings
from .index import SearchIndex
from .vault import Note, SearchHit, Vault

YAML_BLOCK_RE = re.compile(r"```ya?ml[^\n]*\n(.*?)```", re.S)


@dataclass(frozen=True)
class Case:
    query: str
    expect: tuple[str, ...]
    type: str | None = None
    tag: str | None = None


@dataclass
class Result:
    method: str
    cases: int
    hit1: float
    recall: float
    mrr: float
    misses: list[tuple[Case, list[str]]] = field(default_factory=list)


def parse_cases(text: str) -> list[Case]:
    data = yaml.safe_load(text)
    if isinstance(data, dict):
        data = data.get("cases")
    if not isinstance(data, list) or not data:
        raise ValueError("Expected a non-empty YAML list of cases")
    out = []
    for i, item in enumerate(data, 1):
        if not isinstance(item, dict) or not item.get("query") or not item.get("expect"):
            raise ValueError(f"Case {i}: each case needs a `query` and an `expect` list")
        expect = item["expect"]
        expect = [expect] if isinstance(expect, str) else expect
        out.append(Case(str(item["query"]), tuple(str(e) for e in expect), item.get("type"), item.get("tag")))
    return out


def cases_from_note(note: Note) -> list[Case]:
    blocks = YAML_BLOCK_RE.findall(note.body)
    if not blocks:
        raise ValueError(f"No ```yaml block in {note.name!r}")
    return [c for block in blocks for c in parse_cases(block)]


def canonical(vault: Vault, cases: list[Case]) -> list[Case]:
    """Expected notes by their canonical names (aliases and paths resolved); unknown names are an error."""
    unknown: set[str] = set()
    out = []
    for c in cases:
        names = []
        for e in c.expect:
            note = vault.resolve(e)
            if note is None:
                unknown.add(e)
            else:
                names.append(note.name)
        out.append(replace(c, expect=tuple(names)))
    if unknown:
        raise ValueError("Expected notes not found in the vault: " + ", ".join(sorted(unknown)))
    return out


def evaluate(method: str, search: Callable[[Case], list[str]], cases: list[Case], k: int) -> Result:
    hit1 = recall = mrr = 0.0
    misses = []
    for c in cases:
        got = search(c)[:k]
        want = {e.lower() for e in c.expect}
        found = [i for i, name in enumerate(got, 1) if name.lower() in want]
        hit1 += bool(found and found[0] == 1)
        recall += len(found) / len(want)
        mrr += 1 / found[0] if found else 0.0
        if not found or found[0] != 1 or len(found) < len(want):
            misses.append((c, got))
    n = len(cases)
    return Result(method, n, hit1 / n, recall / n, mrr / n, misses)


def report(results: list[Result], k: int) -> str:
    lines = [f"{results[0].cases} cases, top {k}", f"{'method':<10}{'hit@1':>8}{f'recall@{k}':>11}{'MRR':>8}"]
    lines += [f"{r.method:<10}{r.hit1:>8.2f}{r.recall:>11.2f}{r.mrr:>8.2f}" for r in results]
    for r in results:
        if r.misses:
            lines += ["", f"{r.method} got wrong:"]
            for c, got in r.misses:
                lines.append(f"  {c.query!r}: expected {', '.join(c.expect)}; got {', '.join(got) or 'nothing'}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    from .server import build_storage

    parser = argparse.ArgumentParser(
        prog="second-brain-eval", description="Score search on queries with known answers."
    )
    parser.add_argument("cases", nargs="?", help="a YAML file of cases")
    parser.add_argument("--note", help="read the cases from the ```yaml block of this vault note instead")
    parser.add_argument("-k", type=int, default=5, help="results to look at per query (default 5)")
    parser.add_argument("--database-url", help="scratch Postgres for the index (default: SB_DATABASE_URL)")
    parser.add_argument("--keyword-only", action="store_true", help="skip the index")
    args = parser.parse_args(argv)
    if bool(args.cases) == bool(args.note):
        parser.error("give a cases file or --note (one of them)")

    settings = Settings()
    vault = Vault(build_storage(settings), listing_ttl=3600)
    case_note = None  # path of the note holding the cases
    try:
        if args.note:
            note = vault.require(args.note)
            case_note, cases = note.path, cases_from_note(note)
        else:
            cases = parse_cases(Path(args.cases).read_text())
        cases = canonical(vault, cases)
    except (OSError, ValueError) as e:
        print(f"second-brain-eval: {e}", file=sys.stderr)
        return 2

    def names(hits: list[SearchHit]) -> list[str]:
        return [h.name for h in hits if h.path != case_note]

    # One extra result, so there are still k without the case note; `evaluate` keeps the first k.
    def keyword(c: Case) -> list[str]:
        return names(vault.search(c.query, args.k + 1, c.type, c.tag))

    methods: dict[str, Callable[[Case], list[str]]] = {"keyword": keyword}
    url = args.database_url or (settings.database_url.get_secret_value() if settings.database_url else None)
    index = SearchIndex(url, timeout_s=120) if url and not args.keyword_only else None
    if index is not None:
        idx = index

        def ranked(c: Case) -> list[str]:
            return names(idx.query(vault, c.query, args.k + 1, c.type, c.tag))

        methods["index"] = ranked
    try:
        print(report([evaluate(m, fn, cases, args.k) for m, fn in methods.items()], args.k))
    finally:
        if index is not None:
            index.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
