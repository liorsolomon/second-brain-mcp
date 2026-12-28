"""Search index: chunking, ranking and evals (pure), plus sync and queries against a real Postgres.

Tests marked `postgres` need a real database in SB_TEST_DATABASE_URL (CI runs a Postgres service
container) and are skipped without one.
"""

import datetime as dt
import os
import time
from pathlib import Path

import pytest
from fastmcp import Client

import second_brain.index as index_mod
from second_brain.config import Settings
from second_brain.evals import Case, canonical, cases_from_note, evaluate, main, parse_cases, report
from second_brain.index import MAX_CHUNK_CHARS, SearchIndex, build_index, chunk_note, display, score, terms
from second_brain.server import build_server
from second_brain.vault import Note

TEST_DB = os.environ.get("SB_TEST_DATABASE_URL")
EVALS = Path(__file__).parent.parent / "examples" / "search-evals.yaml"
TODAY = dt.date(2026, 1, 10)  # the vault fixture's today


def settings(**kw) -> Settings:
    return Settings(_env_file=None, **({"transport": "stdio", "auth": "none"} | kw))  # type: ignore[call-arg]


# --------------------------------------------------------------------------- chunking


def test_chunks_follow_headings_and_skip_empty_sections(vault):
    chunks = chunk_note(vault.require("Dana Rivers"))
    head = chunks[0]
    assert head.ord == 0 and head.names == "Dana Rivers Dana"
    assert "Acme Robotics" in head.text and "CEO" in head.text and "[[" not in head.text
    assert "2026-01-12" not in head.text  # follow_up and other dates aren't indexed
    # The "# Dana Rivers" title has no text of its own, so it isn't a chunk.
    assert [c.heading for c in chunks[1:]] == ["Who they are", "What we do together", "Personal", "Log"]
    assert [c.ord for c in chunks] == list(range(len(chunks)))


def test_contact_details_and_emails_stay_out_of_chunks():
    n = Note(
        "People/Reed Poe.md",
        {"type": "person", "email": "reed@example.com", "phone": "+1-555-0100", "role": "Chef"},
        "# Reed Poe\n\n## Who they are\n- Write to reed.poe@example.org any time.\n",
    )
    text = " ".join(c.text for c in chunk_note(n))
    assert "Chef" in text and "[email]" in text
    assert "@" not in text and "555" not in text


def test_headings_inside_code_fences_are_text():
    n = Note("Resources/Bash.md", {}, "# Bash\n\n## Snippets\n```bash\n# not a heading\necho hi\n```\n")
    chunks = chunk_note(n)
    assert [c.heading for c in chunks[1:]] == ["Snippets"]
    assert "# not a heading" in chunks[1].text


def test_long_sections_are_split():
    body = "## Transcript\n" + "\n".join(f"line {i} " + "word " * 40 for i in range(60))
    chunks = chunk_note(Note("Resources/Talk.md", {}, body))[1:]
    assert len(chunks) > 1 and all(len(c.text) <= MAX_CHUNK_CHARS for c in chunks)
    assert {c.heading for c in chunks} == {"Transcript"}
    assert "line 0 " in chunks[0].text and "line 59 " in chunks[-1].text


def test_display_text():
    assert (
        display("See [[Projects/Robot Launch|the launch]] with [[Dana Rivers]].") == "See the launch with Dana Rivers."
    )
    assert display("**Bold** and [[Note#Section]]") == "Bold and Note"
    assert display("mail me@example.com") == "mail [email]"


def test_query_terms():
    assert terms("second-brain-mcp storage & GBrain's index; index") == [
        "second",
        "brain",
        "mcp",
        "storage",
        "gbrain",
        "index",
    ]
    assert terms("a ? !") == []
    assert len(terms(" ".join(f"w{i}" for i in range(40)))) == index_mod.MAX_TERMS


# --------------------------------------------------------------------------- ranking


def _note(path: str, **meta) -> Note:
    return Note(path, meta, "")


def test_score_boosts_and_demotions():
    notes = {
        "Projects/Plain.md": _note("Projects/Plain.md"),
        "Projects/Linked.md": _note("Projects/Linked.md"),
        "Projects/Fresh.md": _note("Projects/Fresh.md", updated=TODAY.isoformat()),
        "Archive/Projects/Old.md": _note("Archive/Projects/Old.md"),
        "Projects/Robot Launch.md": _note("Projects/Robot Launch.md", aliases=["RL"]),
    }
    matches = {p: {1: 0.2} for p in notes}
    s, exact = score(matches, notes, {"linked": 20}, "notes on the robot launch", TODAY)
    assert not exact
    plain = s["Projects/Plain.md"]
    assert s["Projects/Linked.md"] > plain  # many backlinks
    assert s["Projects/Fresh.md"] > plain  # updated today
    assert s["Archive/Projects/Old.md"] == pytest.approx(plain * index_mod.ARCHIVE_FACTOR)
    assert s["Projects/Robot Launch.md"] == pytest.approx(plain * index_mod.MENTION_BOOST)  # named in the query


def test_score_rare_terms_count_more_and_exact_names_are_flagged():
    notes = {f"N/{i}.md": _note(f"N/{i}.md") for i in range(10)}
    notes["People/Dana Rivers.md"] = _note("People/Dana Rivers.md", aliases=["Dana"])
    # Term 1 is in every note, term 2 only in two of them.
    matches = {p: {1: 0.1} for p in notes} | {"N/0.md": {1: 0.1, 2: 0.1}, "N/1.md": {2: 0.1}}
    s, exact = score(matches, notes, {}, "dana", TODAY)
    assert exact == {"People/Dana Rivers.md"}
    assert s["N/1.md"] > s["N/2.md"]  # one rare term beats one common term
    assert s["N/0.md"] > s["N/1.md"]


# --------------------------------------------------------------------------- evals (no database)


def test_parse_cases_and_note_blocks(vault):
    cases = parse_cases(
        "- query: who is dana\n  expect: Dana\n- query: launch\n  expect: [Robot Launch]\n  type: project\n"
    )
    assert cases[0] == Case("who is dana", ("Dana",)) and cases[1].type == "project"
    assert canonical(vault, cases)[0].expect == ("Dana Rivers",)  # aliases resolve
    with pytest.raises(ValueError, match="not found"):
        canonical(vault, [Case("x", ("Nobody Here",))])
    with pytest.raises(ValueError, match="query"):
        parse_cases("- expect: [A]\n")
    note = Note("Projects/Search Evals.md", {}, "Intro\n\n```yaml\n- query: sam\n  expect: [Sam Okafor]\n```\n")
    assert cases_from_note(note) == [Case("sam", ("Sam Okafor",))]


def test_evaluate_metrics():
    cases = [Case("a", ("A",)), Case("b", ("B", "C")), Case("c", ("C",))]
    results = {"a": ["A", "X"], "b": ["X", "B", "C"], "c": ["X", "Y"]}
    r = evaluate("m", lambda c: results[c.query], cases, k=5)
    assert r.hit1 == pytest.approx(1 / 3)
    assert r.recall == pytest.approx(2 / 3)
    assert r.mrr == pytest.approx((1 + 0.5 + 0) / 3)
    assert [c.query for c, _ in r.misses] == ["b", "c"]
    assert "recall@5" in report([r], 5)


def test_eval_cli_keyword_only(vault_dir, monkeypatch, capsys):
    monkeypatch.setenv("SB_VAULT_PATH", str(vault_dir))
    assert main([str(EVALS), "--keyword-only"]) == 0
    out = capsys.readouterr().out
    assert "keyword" in out and "index" not in out.split("\n")[2]


def test_eval_case_note_is_left_out_of_its_own_results(vault_dir, monkeypatch, capsys):
    # The note holds every query word for word, so keyword search ranks it first for all of them.
    cases = "- query: quilting zebra\n  expect: [Dana Rivers]\n- query: Dana Rivers\n  expect: [Dana Rivers]\n"
    (vault_dir / "Projects" / "Search Evals.md").write_text(f"# Search Evals\n\n```yaml\n{cases}```\n")
    monkeypatch.setenv("SB_VAULT_PATH", str(vault_dir))
    assert main(["--note", "Search Evals", "--keyword-only", "-k", "1"]) == 0
    out = capsys.readouterr().out
    assert "'quilting zebra': expected Dana Rivers; got nothing" in out
    assert "got Search Evals" not in out
    assert "0.50" in out  # the other case still gets its full k results


# --------------------------------------------------------------------------- server wiring (no database)


def test_build_index_needs_a_database_and_can_be_turned_off():
    assert build_index(settings()) is None
    assert build_index(settings(database_url="postgresql://u:p@localhost/db", search_index=False)) is None
    assert isinstance(build_index(settings(database_url="postgresql://u:p@localhost/db")), SearchIndex)


async def test_unreachable_database_falls_back_to_keyword_search(vault):
    # Nothing listens on port 1: the index fails at once, and isn't retried for a while.
    mcp = build_server(settings(database_url="postgresql://x:y@127.0.0.1:1/none"), vault=vault)
    async with Client(mcp) as c:
        t0 = time.monotonic()
        for _ in range(3):
            hits = (await c.call_tool("search", {"query": "Dana"})).data
        ctx = (await c.call_tool("context", {"topic": "robot launch"})).data
    assert time.monotonic() - t0 < 3
    assert [h["name"] for h in hits] == names(vault.search("Dana", 10))
    assert [h["name"] for h in ctx["relevant"]] == names(vault.search("robot launch", 8))


# --------------------------------------------------------------------------- real Postgres

postgres = pytest.mark.skipif(not TEST_DB, reason="set SB_TEST_DATABASE_URL to run Postgres tests")


@pytest.fixture
def index():
    assert TEST_DB
    idx = SearchIndex(TEST_DB)
    try:
        idx.conn().execute("DROP TABLE IF EXISTS search_links, search_chunks, search_notes CASCADE")
    except Exception as e:  # pragma: no cover - local runs without a server
        if os.environ.get("CI"):
            raise  # CI provides a database: a failure there is a real failure, not a skip
        pytest.skip(f"Postgres unavailable: {type(e).__name__}")
    yield idx
    idx.close()


def names(hits) -> list[str]:
    return [h.name for h in hits]


@postgres
def test_sync_indexes_only_what_changed(vault, vault_dir, index):
    total = len(vault.notes())
    index.query(vault, "Dana")
    assert index.last_sync == (total, 0)
    index.query(vault, "Dana")
    assert index.last_sync == (0, 0)

    # A write through the server.
    n = vault.require("Priya Nair")
    vault.append_to_section(n, "Personal", "- Plays the cello.")
    vault.save(n)
    assert names(index.query(vault, "cello")) == ["Priya Nair"]
    assert index.last_sync == (1, 0)

    # An edit made elsewhere (Obsidian), seen once the listing is refreshed.
    (vault_dir / "Resources" / "MCP" / "MCP Transports.md").write_text(
        "---\ntype: resource\n---\n# MCP\nSSE is deprecated.\n"
    )
    vault.expire_listing()
    assert names(index.query(vault, "deprecated")) == ["MCP Transports"]
    assert index.last_sync == (1, 0)

    # Archiving moves the note: one path removed, one indexed.
    vault.archive("Sam Okafor")
    hits = index.query(vault, "Sam Okafor")
    assert index.last_sync == (1, 1) and hits[0].path == "Archive/People/Sam Okafor.md"

    # A restarted server picks up where the database left off.
    fresh = SearchIndex(index.url)
    fresh.query(vault, "Dana")
    assert fresh.last_sync == (0, 0)
    fresh.close()


@postgres
def test_index_version_change_reindexes_everything(vault, index, monkeypatch):
    index.query(vault, "Dana")
    monkeypatch.setattr(index_mod, "INDEX_VERSION", "test")
    fresh = SearchIndex(index.url)
    fresh.query(vault, "Dana")
    assert fresh.last_sync == (len(vault.notes()), 0)
    fresh.close()


@postgres
def test_ranking_filters_and_stemming(vault, index):
    assert names(index.query(vault, "Dana"))[0] == "Dana Rivers"  # alias, so first
    assert names(index.query(vault, "who is the CTO at Acme"))[0] == "Sam Okafor"
    assert set(names(index.query(vault, "launches"))[:2]) == {"Robot Launch", "2026-01-05 Robot Launch kickoff"}
    assert names(index.query(vault, "Dana", type="meeting")) == ["2026-01-05 Robot Launch kickoff"]
    assert names(index.query(vault, "launch", tag="ACME")) == ["Robot Launch"]
    assert index.query(vault, "the of and") == []
    hit = index.query(vault, "marathons")[0]
    assert hit.name == "Dana Rivers" and "marathons" in hit.snippet and hit.type == "person"


@postgres
def test_rare_word_in_the_text_beats_common_word_in_titles(vault, index):
    vault.create(
        "Areas/Home",
        "Balcony Garden Notes",
        {"type": "area-note"},
        "# Balcony Garden Notes\n\n## Watering\nTwice a week, more in July.\n\n"
        "## Pests\nAphids on the pepper plants. Spray soapy water every few days until they are gone.\n",
    )
    for name in ("Kitchen renovation plan and budget for spring", "Team offsite plan with travel and hotel options"):
        vault.create("Projects/Plans", name, {"type": "project"}, f"# {name}\n\nSteps taken and what is left.\n")
    # Enough other notes for "plan" to be a common word and "aphids" a rare one.
    for i in range(60):
        text = "Changed the plan again." if i % 4 == 0 else "Nothing to report. Dana asked about the renovation."
        vault.create("Resources/Notes", f"Week {i}", {"type": "resource"}, f"# Week {i}\n\n{text}\n")
    assert names(index.query(vault, "plan for the aphids"))[0] == "Balcony Garden Notes"
    # A title match still beats passing mentions in the text.
    assert names(index.query(vault, "renovation"))[0] == "Kitchen renovation plan and budget for spring"


@postgres
def test_accents_are_optional(vault, people, index):
    people.upsert("Zoë Müller", notes="Runs the Kraków office with Łukasz.")
    for query in ("Zoe Muller", "Zoë Müller", "Zoe\u0308 Mu\u0308ller", "krakow", "Kraków", "lukasz"):
        hits = index.query(vault, query)
        assert names(hits)[0] == "Zoë Müller", query
    assert "Kraków" in index.query(vault, "krakow")[0].snippet  # shown as written


@postgres
def test_non_english_text_is_searchable(vault, index):
    vault.create("Resources/Games", "Trivia Game", {"type": "resource"}, "# Trivia Game\n\nמשחק טריוויה עם חברים\n")
    assert names(index.query(vault, "טריוויה")) == ["Trivia Game"]


@postgres
def test_contact_details_and_emails_never_reach_the_database(vault, people, index):
    people.upsert("Reed Poe", email="reed@example.com", phone="+1-555-0100", notes="Write to reed.poe@example.org")
    index.query(vault, "Reed")
    leaked = (
        index.conn()
        .execute("SELECT count(*) FROM search_chunks WHERE text LIKE '%%@%%' OR text LIKE '%%555%%'")
        .fetchone()[0]
    )
    assert leaked == 0
    assert "Reed Poe" not in names(index.query(vault, "555 0100"))


@postgres
def test_archived_notes_rank_below_live_ones(vault, index):
    for name in ("Hiring Plan", "Hiring Plan 2025"):
        vault.create("Projects/Hiring", name, {"type": "project"}, f"# {name}\n\nInterview loop and rubric.\n")
    vault.archive("Hiring Plan 2025")
    assert names(index.query(vault, "interview rubric")) == ["Hiring Plan", "Hiring Plan 2025"]


@postgres
def test_example_evals_index_beats_keyword(vault, index):
    cases = canonical(vault, parse_cases(EVALS.read_text()))

    def keyword(c):
        return names(vault.search(c.query, 5, c.type, c.tag))

    def ranked(c):
        return names(index.query(vault, c.query, 5, c.type, c.tag))

    kw, ix = evaluate("keyword", keyword, cases, 5), evaluate("index", ranked, cases, 5)
    assert ix.recall == 1.0 and ix.mrr >= 0.9
    assert ix.hit1 > kw.hit1 and ix.mrr > kw.mrr


@postgres
async def test_server_search_and_context_use_the_index(vault, index):
    mcp = build_server(settings(database_url=TEST_DB), vault=vault)
    async with Client(mcp) as c:
        # Keyword search finds nothing for "launches"; the index stems it to "launch".
        hits = (await c.call_tool("search", {"query": "launches"})).data
        ctx = (await c.call_tool("context", {"topic": "pilot warehouses"})).data
    assert {h["name"] for h in hits} >= {"Robot Launch", "2026-01-05 Robot Launch kickoff"}
    assert ctx["relevant"] and ctx["relevant"][0]["name"] in {"Robot Launch", "2026-01-05 Robot Launch kickoff"}
