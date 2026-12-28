"""Ranked full-text search over a Postgres index of the vault.

The vault (S3 or a local folder) stays the source of truth. The index is derived data and can be
dropped and rebuilt from storage at any time.

Indexing: each note becomes one chunk for its name, aliases and frontmatter, plus one chunk per
heading section of its body. Each chunk gets a weighted tsvector: name and aliases A, frontmatter B,
heading C, text D. Contact fields and dates are left out, and email addresses are masked. Accents
are dropped, here and in queries, so "Zoe" finds "Zoë". The note's outgoing [[links]] are stored too.
`sync` compares each note's storage version (S3 ETag, local mtime and size) with the one it was
indexed at, so only notes that changed are indexed again, including edits made outside the server,
such as in Obsidian.

Ranking (`score`) is BM25-like. For each query term it takes the note's best-matching chunk, weights
that by how rare the term is across the vault, and sums over the terms. Then:
- a note whose name or alias is the whole query comes first;
- a note whose name or alias appears in the query is boosted (the query is about that thing);
- notes many others link to, and notes updated recently, get small boosts;
- notes in Archive/ are demoted.
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .config import Settings
from .people import CONTACT_FIELDS
from .vault import FOLDERS, Note, SearchHit, Vault, _as_date, _flatten, redact_emails

log = logging.getLogger("second_brain.index")

# Part of every stored version: bump it when chunking or tsvector building changes, and every note
# is indexed again on the next sync.
INDEX_VERSION = "2"
MAX_CHUNK_CHARS = 2000
MAX_TERMS = 16
# Frontmatter that isn't worth searching (bookkeeping and dates) or shouldn't sit in a second copy
# outside the vault (contact details).
SKIP_META = frozenset({"type", "status", "created", "updated", "date", "last_contact", "follow_up", *CONTACT_FIELDS})
# How much a match counts by where it is, in Postgres order {D, C, B, A}: text, heading, frontmatter,
# name and aliases. Text needs most of a name's weight: with much less, a common word in some title
# outranks a rare word in the right note. With as much, long notes win too often.
RANK_WEIGHTS = [0.6, 0.7, 0.8, 1.0]
MENTION_BOOST = 1.5
BACKLINK_BOOST = 0.1  # x (1 + this * ln(1 + notes linking here))
RECENCY_BOOST = 0.2  # up to +20% for a note updated today, halving every RECENCY_HALF_LIFE_DAYS
RECENCY_HALF_LIFE_DAYS = 90
ARCHIVE_FACTOR = 0.5
RETRY_AFTER_S = 60.0
# Serializes index writes when several replicas sync at once.
LOCK_ID = 0x5B5748

HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
LINK_TEXT_RE = re.compile(r"!?\[\[([^\]|#]*)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]")
BOLD_RE = re.compile(r"\*\*|__")
# Punctuation inside tokens becomes a space before indexing and in queries, so "3vo.ai" matches
# "3vo" and "second-brain-mcp" matches "second brain mcp".
PUNCT_RE = re.compile(r"[^\w\s]+")
# URL schemes aren't content: "https://www.example.com" is indexed as "example com".
URL_SCHEME_RE = re.compile(r"\b(?:https?|ftp)://(?:www\.)?", re.I)
# Letters that Unicode doesn't decompose into a base letter and an accent.
PLAIN_LETTERS = str.maketrans(
    {"ø": "o", "Ø": "O", "ł": "l", "Ł": "L", "đ": "d", "Đ": "D", "ß": "ss", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE"}
)
TERM_RE = re.compile(r"\w+")
LEXEME_RE = re.compile(r"\w+")

SCHEMA = """
CREATE TABLE IF NOT EXISTS search_notes (
    path text PRIMARY KEY,
    version text NOT NULL,
    name text NOT NULL,
    type text,
    tags text[] NOT NULL DEFAULT '{}',
    updated date
);
CREATE TABLE IF NOT EXISTS search_chunks (
    path text NOT NULL REFERENCES search_notes (path) ON DELETE CASCADE,
    ord integer NOT NULL,
    heading text NOT NULL,
    text text NOT NULL,
    tsv tsvector NOT NULL,
    PRIMARY KEY (path, ord)
);
CREATE INDEX IF NOT EXISTS search_chunks_tsv_idx ON search_chunks USING gin (tsv);
CREATE TABLE IF NOT EXISTS search_links (
    src text NOT NULL REFERENCES search_notes (path) ON DELETE CASCADE,
    dst text NOT NULL,
    PRIMARY KEY (src, dst)
);
CREATE INDEX IF NOT EXISTS search_links_dst_idx ON search_links (dst);
"""

INSERT_NOTE = "INSERT INTO search_notes (path, version, name, type, tags, updated) VALUES (%s, %s, %s, %s, %s, %s)"
INSERT_CHUNK = """
INSERT INTO search_chunks (path, ord, heading, text, tsv) VALUES (%s, %s, %s, %s,
    setweight(to_tsvector('english', %s), 'A') || setweight(to_tsvector('english', %s), 'B')
    || setweight(to_tsvector('english', %s), 'C') || setweight(to_tsvector('english', %s), 'D'))
"""
INSERT_LINK = "INSERT INTO search_links (src, dst) VALUES (%s, %s)"
# One row per (note, query term) the note matches: the term's best rank over the note's chunks.
RANK_SQL = """
WITH t AS (SELECT q::tsquery AS q, i FROM unnest(%s::text[]) WITH ORDINALITY AS u (q, i))
SELECT c.path, t.i, max(ts_rank(%s::float4[], c.tsv, t.q, 1))
FROM t JOIN search_chunks c ON c.tsv @@ t.q
GROUP BY c.path, t.i
"""
# For each result, a short excerpt of its best-matching body chunk.
SNIPPET_SQL = """
SELECT b.path, ts_headline('english', b.text, %(q)s::tsquery,
    'MaxWords=30, MinWords=12, MaxFragments=1, StartSel="", StopSel=""')
FROM (
    SELECT DISTINCT ON (path) path, text FROM search_chunks
    WHERE path = ANY(%(paths)s) AND ord > 0
    ORDER BY path, ts_rank(tsv, %(q)s::tsquery, 1) DESC, ord
) b
"""


# --------------------------------------------------------------------------- chunking


@dataclass(frozen=True)
class Chunk:
    ord: int
    heading: str
    text: str
    names: str = ""  # chunk 0 only: the note's name and aliases; its `text` is then the frontmatter


def display(text: str) -> str:
    """Text as a reader sees it: [[Target|alias]] becomes "alias", [[A/Target]] becomes "Target",
    bold markers go, and email addresses are masked."""

    def repl(m: re.Match[str]) -> str:
        return m.group(2) if m.group(2) else m.group(1).strip().split("/")[-1].removesuffix(".md")

    return redact_emails(BOLD_RE.sub("", LINK_TEXT_RE.sub(repl, text)))


def _sections(body: str) -> list[tuple[str, str]]:
    """(heading, text) for each heading section; text before the first heading has heading ""."""
    out: list[tuple[str, str]] = []
    heading, lines, fenced = "", [], False
    for line in body.splitlines():
        if FENCE_RE.match(line):
            fenced = not fenced
        m = None if fenced else HEADING_RE.match(line)
        if m:
            out.append((heading, "\n".join(lines).strip()))
            heading, lines = m.group(2), []
        else:
            lines.append(line)
    out.append((heading, "\n".join(lines).strip()))
    return [(h, t) for h, t in out if t.strip() not in ("", "-")]


def _pieces(text: str, limit: int = MAX_CHUNK_CHARS) -> list[str]:
    """Split text longer than `limit` at line breaks (and long lines anywhere) into pieces."""
    if len(text) <= limit:
        return [text]
    pieces, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(line[:limit])
            line = line[limit:]
        if cur and len(cur) + 1 + len(line) > limit:
            pieces.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur.strip():
        pieces.append(cur)
    return pieces


def _aliases(note: Note) -> list[str]:
    raw = note.meta.get("aliases") or []
    return [str(a) for a in (raw if isinstance(raw, list) else [raw]) if str(a).strip()]


def chunk_note(note: Note) -> list[Chunk]:
    meta = {k: v for k, v in note.meta.items() if k not in SKIP_META and k != "aliases"}
    chunks = [Chunk(0, note.name, display(_flatten(meta)), " ".join([note.name, *_aliases(note)]))]
    for heading, text in _sections(note.body):
        for piece in _pieces(text):
            chunks.append(Chunk(len(chunks), display(heading), display(piece)))
    return chunks


def fold_accents(text: str) -> str:
    """Text without accents or other combining marks: "Zoë Łukasz" becomes "Zoe Lukasz"."""
    if text.isascii():
        return text
    decomposed = unicodedata.normalize("NFD", text.translate(PLAIN_LETTERS))
    return unicodedata.normalize("NFC", "".join(c for c in decomposed if not unicodedata.combining(c)))


def _tokens(text: str) -> str:
    return PUNCT_RE.sub(" ", URL_SCHEME_RE.sub(" ", fold_accents(text)))


def terms(query: str) -> list[str]:
    """Distinct query words, in order, at most MAX_TERMS."""
    words = [w for w in TERM_RE.findall(_tokens(query).lower()) if len(w) > 1]
    return list(dict.fromkeys(words))[:MAX_TERMS]


def _norm(text: str) -> str:
    return " ".join(_tokens(text).lower().split())


# --------------------------------------------------------------------------- ranking


def score(
    matches: dict[str, dict[int, float]],
    notes: dict[str, Note],
    inlinks: dict[str, int],
    query: str,
    today: dt.date,
) -> tuple[dict[str, float], set[str]]:
    """Scores for every candidate note, and the notes whose name or alias is the whole query.

    `matches` maps a note path to {term index: best ts_rank of that term in the note}.
    """
    n = max(len(notes), 1)
    df: dict[int, int] = {}
    for ranks in matches.values():
        for i in ranks:
            df[i] = df.get(i, 0) + 1
    idf = {i: math.log(1 + (n - d + 0.5) / (d + 0.5)) for i, d in df.items()}

    q = _norm(query)
    padded = f" {q} "
    exact: set[str] = set()
    mentioned: set[str] = set()
    for path, note in notes.items():
        keys = {_norm(note.name), *(_norm(a) for a in _aliases(note))} - {""}
        if q in keys:
            exact.add(path)
        elif any(len(k) >= 3 and f" {k} " in padded for k in keys):  # whole words only
            mentioned.add(path)

    scores: dict[str, float] = {}
    for path in matches.keys() | exact | mentioned:
        note = notes.get(path)
        if note is None:  # indexed by another replica, not in this listing yet
            continue
        s = sum(idf[i] * r for i, r in matches.get(path, {}).items())
        if path in mentioned:
            s *= MENTION_BOOST
        links_in = sum(inlinks.get(k, 0) for k in {note.name.lower(), *(a.lower() for a in _aliases(note))})
        s *= 1 + BACKLINK_BOOST * math.log1p(links_in)
        updated = _as_date(note.meta.get("updated"))
        if updated:
            age = max((today - updated).days, 0)
            s *= 1 + RECENCY_BOOST * 0.5 ** (age / RECENCY_HALF_LIFE_DAYS)
        if path.startswith(FOLDERS["archive"] + "/"):
            s *= ARCHIVE_FACTOR
        scores[path] = s
    return scores, exact


def _keep(note: Note, type: str | None, tag: str | None) -> bool:
    if type and note.meta.get("type") != type:
        return False
    return not tag or tag.lower() in [str(t).lower() for t in note.meta.get("tags") or []]


# --------------------------------------------------------------------------- the index


class SearchIndex:
    """The search index in one Postgres database, over one psycopg connection (re)opened lazily.

    Not thread-safe: callers serialize access (the server holds its vault lock around every call).
    """

    def __init__(self, url: str, timeout_s: int = 5, clock: Callable[[], float] = time.monotonic):
        self.url = url
        self.timeout_s = timeout_s
        self.clock = clock
        self._conn: Any = None
        self._migrated = False
        self._known: dict[str, str] | None = None  # path -> version, as stored in search_notes
        self._inlinks: dict[str, int] | None = None  # lowercased link target -> notes linking to it
        self._down_until = 0.0
        self.last_sync: tuple[int, int] = (0, 0)  # notes (indexed, removed) by the latest sync

    def conn(self):
        import psycopg

        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(
                self.url,
                autocommit=True,
                connect_timeout=self.timeout_s,
                options=f"-c statement_timeout={self.timeout_s * 1000}",
            )
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
        self._conn = None
        self._migrated = False
        self._known = None
        self._inlinks = None

    def migrate(self) -> None:
        conn = self.conn()
        with conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
            conn.execute(SCHEMA)
        self._migrated = True

    def sync(self, vault: Vault) -> dict[str, Note]:
        """Index every note that changed since it was last indexed, and drop deleted ones.
        Returns the vault's current notes by path."""
        current = {n.path: (f"{INDEX_VERSION}:{v}", n) for n, v in vault.versioned_notes()}
        if not self._migrated:
            self.migrate()
        conn = self.conn()
        if self._known is None:
            self._known = dict(conn.execute("SELECT path, version FROM search_notes").fetchall())
            self._inlinks = None
        known = self._known
        changed = [p for p, (v, _) in current.items() if known.get(p) != v]
        removed = [p for p in known if p not in current]
        if changed or removed:
            t0 = time.monotonic()
            notes, chunks, links = [], [], []
            for p in changed:
                version, note = current[p]
                tags = [str(t).lower() for t in note.meta.get("tags") or []]
                notes.append((p, version, note.name, note.meta.get("type"), tags, _as_date(note.meta.get("updated"))))
                for c in chunk_note(note):
                    a, b = (_tokens(c.names), _tokens(c.text)) if c.ord == 0 else ("", "")
                    hc, d = ("", "") if c.ord == 0 else (_tokens(c.heading), _tokens(c.text))
                    chunks.append((p, c.ord, c.heading, c.text, a, b, hc, d))
                links.extend((p, dst) for dst in sorted({lk.lower() for lk in note.links}))
            with conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
                conn.execute("DELETE FROM search_notes WHERE path = ANY(%s)", (changed + removed,))
                with conn.cursor() as cur:
                    for sql, rows in ((INSERT_NOTE, notes), (INSERT_CHUNK, chunks), (INSERT_LINK, links)):
                        if rows:
                            cur.executemany(sql, rows)
            for p in removed:
                del known[p]
            known.update({p: current[p][0] for p in changed})
            self._inlinks = None
            log.info(
                "search index: %d notes indexed, %d removed in %.1fs", len(changed), len(removed), time.monotonic() - t0
            )
        self.last_sync = (len(changed), len(removed))
        if self._inlinks is None:
            self._inlinks = dict(conn.execute("SELECT dst, count(*) FROM search_links GROUP BY dst").fetchall())
        return {p: n for p, (_, n) in current.items()}

    def query(
        self, vault: Vault, query: str, limit: int = 10, type: str | None = None, tag: str | None = None
    ) -> list[SearchHit]:
        """Ranked search. Raises on any database error; `search` falls back instead."""
        notes = self.sync(vault)
        words = terms(query)
        if not words:
            return []
        conn = self.conn()
        rows = conn.execute(
            "SELECT tsvector_to_array(to_tsvector('english', t)) FROM unnest(%s::text[]) AS t", (words,)
        ).fetchall()
        # Each word's lexemes as a tsquery; stop words have none and drop out.
        queries = list(
            dict.fromkeys(
                " & ".join(f"'{lx}'" for lx in lexemes)
                for (lexemes,) in rows
                if lexemes and all(LEXEME_RE.fullmatch(lx) for lx in lexemes)
            )
        )
        if not queries:
            return []
        matches: dict[str, dict[int, float]] = {}
        for path, i, rank in conn.execute(RANK_SQL, (queries, RANK_WEIGHTS)):
            matches.setdefault(path, {})[i] = float(rank)
        scores, exact = score(matches, notes, self._inlinks or {}, query, vault.today())
        ranked = sorted(
            (p for p in scores if _keep(notes[p], type, tag)),
            key=lambda p: (p not in exact, -scores[p], notes[p].name.lower()),
        )[:limit]
        if not ranked:
            return []
        any_term = " | ".join(f"({q})" for q in queries)
        snippets = dict(conn.execute(SNIPPET_SQL, {"q": any_term, "paths": ranked}).fetchall())
        return [
            SearchHit(
                path=p,
                name=notes[p].name,
                score=round(scores[p], 4),
                type=notes[p].meta.get("type"),
                snippet=redact_emails(" ".join((snippets.get(p) or "").split())),
            )
            for p in ranked
        ]

    def search(
        self, vault: Vault, query: str, limit: int = 10, type: str | None = None, tag: str | None = None
    ) -> list[SearchHit] | None:
        """Ranked search, or None when the database is unavailable (the caller then falls back).
        After a failure the index isn't tried again for RETRY_AFTER_S seconds."""
        if self.clock() < self._down_until:
            return None
        try:
            return self.query(vault, query, limit, type, tag)
        except Exception as e:  # any database failure: fall back rather than fail the tool call
            log.warning("search index unavailable (%s); using keyword search", e.__class__.__name__)
            self._down_until = self.clock() + RETRY_AFTER_S
            try:
                self.close()
            except Exception:  # noqa: S110 - the connection is already broken
                pass
            return None


def build_index(settings: Settings) -> SearchIndex | None:
    """The search index if it's enabled and a database is configured, else None (keyword search)."""
    if not settings.search_index:
        log.info("Search: keyword search (SB_SEARCH_INDEX=off)")
        return None
    if settings.database_url is None:
        log.info("Search: keyword search (no database is configured)")
        return None
    log.info("Search: ranked full-text index in Postgres")
    return SearchIndex(settings.database_url.get_secret_value())
