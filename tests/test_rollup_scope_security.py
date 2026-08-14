"""
Security pins for the incremental rollup scope (`rebuild_sessions(since_ingested_at=...)`)
and the message-grain doctor check.

Three things are load-bearing here, and none of them are covered elsewhere: the
incremental branch of `rebuild_sessions` has never been exercised by a test at all
(`grep -r since_epoch_ms tests/` returns nothing), so every property it has is
unpinned.

1. `:since` must stay a BOUND PARAMETER. `tracker/derive/rollups.py` builds its
   statement with `_ROLLUP_SQL.format(where=where)` where `where` is a module-level
   literal. That is safe today only because the interpolated fragment is a constant.
   Changing the scope argument from `int` to `str` is exactly the moment an
   implementer reaches for an f-string ("it is a string now, and the contract says
   compare it as raw TEXT"). These tests fail loudly if that happens.

2. `session_id`, `agent`, `cwd`, `project_slug` and `git_branch` all originate in
   JSONL transcripts, i.e. in whatever the user happened to be working on. They flow
   into `GROUP BY m.agent, m.session_id` in the rollup and into the doctor check's
   `LEFT JOIN ... GROUP BY`. Both are static SQL, so a hostile session_id must
   round-trip as inert data and count as exactly one Session.

3. architecture.md §8 / ADR-0005: message CONTENT is never stored. The existing
   sweep in `test_pipeline_idempotency.py` has only ever run the FULL-REBUILD
   branch. This change makes the incremental branch the production path, so the
   invariant is re-proved on the branch that is actually new.

TIMESTAMP SPELLING IS PART OF THE CONTRACT. `since_ingested_at` is a
`datetime.now(tz=timezone.utc).isoformat()` string: it ends in `+00:00`, never `Z`,
and it is compared against `messages.ingested_at` as raw TEXT with no parsing or
normalisation on either side. `'...T10:00:00+00:00' < '...T10:00:00Z'` under TEXT
comparison, so mixing the two spellings silently inverts the predicate for the same
instant. Every fabricated `ingested_at` value in this module therefore ends in
`+00:00`. The separate `now=` argument writes `sessions.updated_at`, a different
column, and its spelling is not constrained.

Note on the expected failure mode: these are written against the contracted
signature `rebuild_sessions(conn, *, now, since_ingested_at=None)`.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from tests.factories import (
    CANARY,
    claude_assistant_lines,
    claude_session_file,
    claude_usage,
    claude_user_line,
)
from tracker.config import Settings, get_settings
from tracker.db.store import open_db, upsert_messages
from tracker.derive.rollups import rebuild_sessions
from tracker.ingest.pipeline import collect
from tracker.pricing import get_pricing_table
from tracker.report import run_doctor

#: `sessions.updated_at`. A different column from `ingested_at`; the existing test
#: modules spell this one with `Z` and that is fine.
NOW = "2026-07-26T00:00:00Z"

#: The `+00:00` spelling the contract binds for anything compared against
#: `messages.ingested_at`.
PAST_INGESTED_AT = "2026-07-01T10:00:00+00:00"
SINCE_SELECTS_EVERYTHING = "2026-07-01T09:00:00+00:00"

#: The doctor check whose SQL this change rewrites. The name string is contractually
#: byte-identical before and after, which is what lets a test address it by name.
GRAIN_CHECK = "session rollups agree with the message grain"


# --------------------------------------------------------------------------- #
# Fixtures and local helpers (DAMP: this module owns its own builders)
# --------------------------------------------------------------------------- #

@pytest.fixture
def settings() -> Settings:
    return get_settings()


@pytest.fixture
def conn(settings: Settings):
    with open_db(settings.database_path) as c:
        yield c


def _message_row(**overrides: Any) -> dict[str, Any]:
    """A minimal `messages` row. `messages` is STRICT, so types must match exactly,
    and every NOT NULL column without an applicable DEFAULT must be supplied."""
    row: dict[str, Any] = {
        "dedup_key": "cc:msg_1|req_1",
        "agent": "claude-code",
        "kind": "assistant",
        "session_id": "sess-a",
        "source_file": "/x.jsonl",
        "ts": "2026-07-01T10:00:00Z",
        "ts_epoch_ms": 1_782_000_000_000,
        "is_sidechain": 0,
        "input_tokens": 100,
        "output_tokens": 50,
        "reasoning_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_5m_tokens": 0,
        "cache_write_1h_tokens": 0,
        "cache_write_tokens": 0,
        "total_tokens": 150,
        "retry_count": 0,
        "cost_usd": 0.001,
        "cost_source": "reported",
        # Contract-spelled. Never `Z`.
        "ingested_at": PAST_INGESTED_AT,
    }
    row.update(overrides)
    return row


def _seed_sessions(conn: sqlite3.Connection, session_ids: list[str]) -> None:
    """One Message per given session_id, all with a normal past `ingested_at`."""
    upsert_messages(conn, [
        _message_row(
            dedup_key=f"cc:msg_{i}|req_{i}",
            session_id=session_id,
            provider_msg_id=f"msg_{i}",
        )
        for i, session_id in enumerate(session_ids)
    ])


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def _session_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]


def _grain_check(conn: sqlite3.Connection) -> dict[str, Any]:
    """The single doctor result row for the message-grain rollup check."""
    matches = [r for r in run_doctor(conn) if r["check"] == GRAIN_CHECK]
    assert len(matches) == 1, (
        f"expected exactly one {GRAIN_CHECK!r} doctor check, found {len(matches)}"
    )
    return matches[0]


class SpyConnection:
    """Records `(sql, params)` for every statement, then delegates to the real
    connection. This is how a test can tell a bound parameter from an interpolated
    one even when both happen to produce the same rows."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        # Must be first: __getattr__ reads self._conn.
        self._conn = conn
        self.calls: list[tuple[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def execute(self, sql: str, params: Any = None) -> sqlite3.Cursor:
        self.calls.append((sql, params))
        if params is None:
            return self._conn.execute(sql)
        return self._conn.execute(sql, params)

    def rollup_call(self) -> tuple[str, Any]:
        """The one statement that writes the rollup."""
        rollups = [c for c in self.calls if "INSERT INTO sessions" in c[0]]
        assert len(rollups) == 1, (
            f"expected exactly one rollup statement, recorded {len(rollups)}. "
            "NOTE: this spy only intercepts `conn.execute(sql, params)`. A count of "
            "0 therefore does NOT prove the production code is broken -- it may mean "
            "the spy has gone blind: `tracker/derive/rollups.py` is expected to call "
            "`conn.execute(sql, params)` directly, and a refactor to "
            "`conn.cursor().execute(...)` or `executemany(...)` would record nothing "
            "here. In that case update SpyConnection to intercept the new path before "
            "hunting for a regression in rollups.py. A count above 1 is a different "
            "claim: the recompute issued more than one `INSERT INTO sessions`, and "
            "these tests assume a single statement carries the whole rollup."
        )
        return rollups[0]


# --------------------------------------------------------------------------- #
# CWE-89, first-order: the `{where}` fragment
# --------------------------------------------------------------------------- #

#: Far-future `+00:00` prefixes: under a correctly BOUND comparison no seeded row
#: can be `>=` these, so the safe outcome is zero rollups written. Under string
#: interpolation the trailing clause makes the EXISTS predicate universally true.
SINCE_INJECTION_PAYLOADS = [
    pytest.param("2099-01-01T00:00:00+00:00' OR '1'='1", id="or-1-equals-1"),
    pytest.param("2099-01-01T00:00:00+00:00'; DROP TABLE sessions;--", id="drop-table"),
    # Double-quoted: SQLite falls back to treating an unresolvable double-quoted
    # identifier as a string literal, so an implementation that escapes only single
    # quotes is still injectable here.
    pytest.param('2099-01-01T00:00:00+00:00" OR "1"="1', id="double-quoted-or"),
]


class TestSinceIngestedAtIsBoundNotInterpolated:
    """`since_ingested_at` must reach SQLite as a bound `:since` parameter, never
    as text spliced into the `{where}` fragment."""

    @pytest.mark.parametrize("payload", SINCE_INJECTION_PAYLOADS)
    def test_rejects_sql_injection_via_since_ingested_at_by_matching_no_rows(
        self, conn: sqlite3.Connection, payload: str
    ) -> None:
        """A hostile scope value is compared as an opaque string. Its far-future
        prefix matches nothing, so the recompute writes zero rollups; an
        interpolated `OR '1'='1'` would instead recompute every Session."""
        _seed_sessions(conn, ["sess-a", "sess-b", "sess-c"])

        written = rebuild_sessions(conn, now=NOW, since_ingested_at=payload)

        assert written == 0, (
            "a far-future scope value matched rows -- the payload was interpolated "
            "into the predicate instead of bound"
        )
        assert _session_count(conn) == 0, (
            "rollups were written for Sessions with no Message at or after the "
            "requested scope: the injected clause widened the predicate"
        )

    @pytest.mark.parametrize("payload", SINCE_INJECTION_PAYLOADS)
    def test_rejects_drop_table_payload_leaving_the_schema_intact(
        self, conn: sqlite3.Connection, payload: str
    ) -> None:
        """`; DROP TABLE sessions;--` must be inert data, not a second statement."""
        _seed_sessions(conn, ["sess-a", "sess-b"])

        rebuild_sessions(conn, now=NOW, since_ingested_at=payload)

        for table in ("sessions", "messages", "tool_calls", "ingest_files"):
            assert _table_exists(conn, table), f"{table} was dropped by the payload"

    @pytest.mark.parametrize("payload", SINCE_INJECTION_PAYLOADS)
    def test_binds_since_ingested_at_as_a_parameter_not_as_sql_text(
        self, conn: sqlite3.Connection, payload: str
    ) -> None:
        """The structural pin: the payload appears in the parameters and nowhere in
        the statement text. This catches an interpolation that happens to produce
        the same row count."""
        _seed_sessions(conn, ["sess-a", "sess-b"])
        spy = SpyConnection(conn)

        rebuild_sessions(spy, now=NOW, since_ingested_at=payload)

        sql, params = spy.rollup_call()
        assert payload not in sql, (
            "the scope value was interpolated into the SQL text; it must be bound"
        )
        assert isinstance(params, dict), (
            f"expected a named-parameter mapping, got {type(params).__name__}"
        )
        assert payload in params.values(), (
            "the scope value never reached the parameter mapping"
        )
        assert ":since" in sql, "the `:since` bind marker is missing from the predicate"


# --------------------------------------------------------------------------- #
# CWE-89, second-order / stored: transcript-supplied identifiers
# --------------------------------------------------------------------------- #

HOSTILE_SESSION_IDS = [
    pytest.param("sess-drop'; DROP TABLE sessions;--", id="drop-table"),
    pytest.param("sess-or' OR '1'='1", id="or-1-equals-1"),
]


class TestHostileSessionIdsRoundTripAsInertData:
    """`session_id` comes from a JSONL transcript. It reaches `GROUP BY m.agent,
    m.session_id` in the rollup and the doctor check's `LEFT JOIN`; both are static
    SQL, so it must behave as one ordinary Session and nothing more."""

    @pytest.mark.parametrize("session_id", HOSTILE_SESSION_IDS)
    def test_stores_a_sql_shaped_session_id_as_exactly_one_inert_rollup_row(
        self, conn: sqlite3.Connection, session_id: str
    ) -> None:
        _seed_sessions(conn, [session_id, "sess-benign"])

        rebuild_sessions(conn, now=NOW, since_ingested_at=SINCE_SELECTS_EVERYTHING)

        rows = conn.execute(
            "SELECT session_id, message_count FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        assert len(rows) == 1, (
            f"a SQL-shaped session_id produced {len(rows)} rollup rows, not one"
        )
        assert rows[0]["session_id"] == session_id, (
            "the session_id did not round-trip byte-identically -- it was parsed as "
            "syntax somewhere rather than carried as data"
        )
        assert rows[0]["message_count"] == 1
        assert _session_count(conn) == 2, "the hostile id perturbed the Session grain"

    @pytest.mark.parametrize("session_id", HOSTILE_SESSION_IDS)
    def test_hostile_session_id_does_not_drop_any_table(
        self, conn: sqlite3.Connection, session_id: str
    ) -> None:
        _seed_sessions(conn, [session_id])

        rebuild_sessions(conn, now=NOW, since_ingested_at=SINCE_SELECTS_EVERYTHING)

        for table in ("sessions", "messages", "tool_calls", "ingest_files", "meta"):
            assert _table_exists(conn, table), (
                f"{table} was dropped by a stored session_id"
            )

    @pytest.mark.parametrize("session_id", HOSTILE_SESSION_IDS)
    def test_doctor_grain_check_passes_for_an_agreeing_hostile_session(
        self, conn: sqlite3.Connection, session_id: str
    ) -> None:
        """A hostile id whose rollup agrees is not a violation -- the check must not
        be tricked into reporting drift by the identifier's shape."""
        _seed_sessions(conn, [session_id, "sess-benign"])
        rebuild_sessions(conn, now=NOW, since_ingested_at=SINCE_SELECTS_EVERYTHING)

        result = _grain_check(conn)

        assert result["violations"] == 0
        assert result["passed"] is True

    @pytest.mark.parametrize("session_id", HOSTILE_SESSION_IDS)
    def test_doctor_grain_check_counts_a_missing_rollup_as_exactly_one_violation(
        self, conn: sqlite3.Connection, session_id: str
    ) -> None:
        """B6: a Session present in `messages` with no `sessions` row is a violation.
        The `LEFT JOIN ... GROUP BY m.agent, m.session_id` is what makes the count
        come out per-Session rather than per-Message, and a hostile id must count as
        exactly one unit like any other."""
        _seed_sessions(conn, [session_id, "sess-benign"])
        rebuild_sessions(conn, now=NOW, since_ingested_at=SINCE_SELECTS_EVERYTHING)

        conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))

        result = _grain_check(conn)

        assert result["violations"] == 1, (
            "a Session with Messages but no rollup row must be counted once; "
            f"got {result['violations']}"
        )
        assert result["passed"] is False


# --------------------------------------------------------------------------- #
# CWE-20: the scope argument must fail CLOSED, never open
# --------------------------------------------------------------------------- #

DEGENERATE_SCOPE_VALUES = [
    pytest.param(PAST_INGESTED_AT + "\x00", id="nul-byte-suffix"),
    pytest.param(PAST_INGESTED_AT + "A" * 100_000, id="oversized"),
]


class TestScopeArgumentFailsClosed:
    """The contract deliberately performs no parsing, normalisation or validation of
    `since_ingested_at` -- that raw TEXT comparison is what keeps
    `idx_messages_ingested` usable. So these tests do NOT assert that a malformed
    timestamp is rejected. What they assert is that a degenerate value can never
    WIDEN the scope or corrupt the store."""

    def test_empty_scope_string_does_not_silently_become_a_full_rebuild(
        self, conn: sqlite3.Connection
    ) -> None:
        """`""` is falsy but is not `None`. The branch condition is identity. An
        implementation written `if not since_ingested_at:` would promote an
        operator's empty value into an unbounded recompute of every Session -- the
        exact fail-open this change exists to prevent (B3)."""
        _seed_sessions(conn, ["sess-a", "sess-b"])
        spy = SpyConnection(conn)

        rebuild_sessions(spy, now=NOW, since_ingested_at="")

        sql, params = spy.rollup_call()
        assert ":since" in sql, (
            'since_ingested_at="" took the full-rebuild branch: an empty scope was '
            "silently widened to every Session"
        )
        assert "WHERE EXISTS" in sql, (
            'since_ingested_at="" produced an unfiltered statement'
        )
        assert isinstance(params, dict) and params.get("since") == "", (
            "the empty scope value was not bound as :since"
        )

    def test_omitting_the_scope_still_takes_the_unfiltered_full_rebuild_branch(
        self, conn: sqlite3.Connection
    ) -> None:
        """The counterpart pin: only `None` -- the documented default that keeps the
        five existing `rebuild_sessions(conn, now=...)` call sites legal -- may
        produce the unfiltered statement."""
        _seed_sessions(conn, ["sess-a", "sess-b"])
        spy = SpyConnection(conn)

        rebuild_sessions(spy, now=NOW, since_ingested_at=None)

        sql, params = spy.rollup_call()
        assert ":since" not in sql, "the full-rebuild branch must carry no scope filter"
        assert "WHERE EXISTS" not in sql
        assert isinstance(params, dict) and "since" not in params
        assert _session_count(conn) == 2, "the full rebuild wrote no rollups"

    @pytest.mark.parametrize("scope", DEGENERATE_SCOPE_VALUES)
    def test_degenerate_scope_value_cannot_widen_the_recompute_or_corrupt_the_store(
        self, conn: sqlite3.Connection, scope: str
    ) -> None:
        """A NUL-bearing or oversized scope value is compared as raw TEXT. Both
        payloads are `PAST_INGESTED_AT` plus a non-empty suffix, so both sort
        STRICTLY AFTER the only `ingested_at` in the store and `ingested_at >= :since`
        is false for every seeded row. Zero rollups is therefore the one correct
        answer, not merely a permitted one -- and the schema must survive intact."""
        seeded = ["sess-a", "sess-b", "sess-c"]
        _seed_sessions(conn, seeded)

        written = rebuild_sessions(conn, now=NOW, since_ingested_at=scope)

        assert written == 0, (
            f"recompute reported {written} Sessions written; the only correct answer "
            "is 0. Every seeded Message carries exactly PAST_INGESTED_AT, and this "
            "scope value is that same string plus a non-empty suffix, so it sorts "
            "strictly after it under raw TEXT comparison and matches nothing. A "
            "range bound like `0 <= written <= 3` would NOT catch this: an "
            "implementation that ignored since_ingested_at entirely and rebuilt every "
            "Session writes exactly 3 and sits inside those bounds -- which is "
            "precisely the fail-open regression this test exists to catch."
        )
        assert _session_count(conn) == 0, (
            f"a degenerate scope value wrote {_session_count(conn)} rollup rows; no "
            "Session has a Message at or after this scope, so the correct count is 0. "
            "Any non-zero count means the degenerate value WIDENED the recompute -- "
            "and a count equal to the 3 seeded Sessions means it was widened all the "
            "way to a full rebuild."
        )
        for table in ("sessions", "messages", "meta"):
            assert _table_exists(conn, table), f"{table} did not survive {scope!r:.60}"

    @pytest.mark.parametrize("scope", DEGENERATE_SCOPE_VALUES)
    def test_degenerate_scope_value_is_bound_not_spliced_into_the_statement(
        self, conn: sqlite3.Connection, scope: str
    ) -> None:
        _seed_sessions(conn, ["sess-a"])
        spy = SpyConnection(conn)

        rebuild_sessions(spy, now=NOW, since_ingested_at=scope)

        sql, params = spy.rollup_call()
        assert scope not in sql, "a degenerate scope value was spliced into the SQL"
        assert ":since" in sql
        assert isinstance(params, dict) and params.get("since") == scope


# --------------------------------------------------------------------------- #
# CWE-200: architecture.md §8 -- content never reaches the store
# --------------------------------------------------------------------------- #

def _text_columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")
            if r["type"] == "TEXT"]


def _canary_leaks(conn: sqlite3.Connection, table: str) -> list[str]:
    """Every TEXT column of `table` that holds the canary, as `table.column (N rows)`
    -- the same reporting shape as the existing §8 sweep."""
    leaks: list[str] = []
    for col in _text_columns(conn, table):
        hits = conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {col} LIKE ?", (f"%{CANARY}%",)
        ).fetchone()[0]
        if hits:
            leaks.append(f"{table}.{col} ({hits} rows)")
    return leaks


class TestNoMessageContentReachesIncrementalRollups:
    """architecture.md §8 / ADR-0005, re-proved on the branch that is actually new.
    The existing sweep in `test_pipeline_idempotency.py` has only ever exercised the
    full-rebuild branch; the incremental branch is what production will run, and it
    is what makes previously-absent `sessions` rows appear."""

    @pytest.fixture
    def ingested(self, conn: sqlite3.Connection, settings: Settings) -> Settings:
        """A canary-laden transcript through the REAL pipeline, with `ingested_at`
        pinned to a known `+00:00` value so the incremental branch can select it.
        The pipeline stamps `ingested_at` at wall-clock now, which is not
        deterministic enough to compare against."""
        claude_session_file(
            settings.claude_projects_dir, session_id="sess-canary",
            entries=[
                *claude_assistant_lines(
                    msg_id="msg_canary", session_id="sess-canary",
                    blocks=("thinking", "text", "tool_use"),
                    usage=claude_usage(input_tokens=1000, output_tokens=500),
                ),
                claude_user_line(
                    session_id="sess-canary", tool_use_id="toolu_msg_canary_2",
                    is_error=False,
                ),
            ],
        )
        collect(conn, settings=settings, pricing=get_pricing_table())
        conn.execute("UPDATE messages SET ingested_at = ?", (PAST_INGESTED_AT,))
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] > 0, (
            "the fixture ingested no Messages, so the sweep would be vacuous"
        )
        return settings

    def test_incremental_rollup_leaks_no_conversation_content_into_sessions(
        self, conn: sqlite3.Connection, ingested: Settings
    ) -> None:
        rebuild_sessions(conn, now=NOW, since_ingested_at=SINCE_SELECTS_EVERYTHING)

        assert _session_count(conn) > 0, (
            "the incremental branch wrote no rollups, so the sweep proves nothing"
        )
        leaks = _canary_leaks(conn, "sessions")
        assert not leaks, f"conversation content leaked into: {leaks}"

    def test_incremental_rollup_leaks_no_content_into_any_table(
        self, conn: sqlite3.Connection, ingested: Settings
    ) -> None:
        """Widened to every table, because a rollup that reads content could stash it
        anywhere the recompute touches."""
        rebuild_sessions(conn, now=NOW, since_ingested_at=SINCE_SELECTS_EVERYTHING)

        tables = [
            r["name"] for r in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        leaks: list[str] = []
        for table in tables:
            leaks.extend(_canary_leaks(conn, table))

        assert not leaks, f"conversation content leaked into: {leaks}"

    def test_doctor_output_reports_counts_never_row_values(
        self, conn: sqlite3.Connection, ingested: Settings
    ) -> None:
        """The grain check now reads `FROM messages m` rather than `FROM sessions s`,
        so it selects from the table nearest the transcripts. It must still surface
        only a violation count -- never a row value."""
        rebuild_sessions(conn, now=NOW, since_ingested_at=SINCE_SELECTS_EVERYTHING)

        results = run_doctor(conn)

        assert CANARY not in repr(results), (
            "doctor output carries conversation content; checks must report counts only"
        )
        assert all(isinstance(r["violations"], int) for r in results)

    def test_doctor_output_reports_counts_never_row_values_when_a_rollup_is_missing(
        self, conn: sqlite3.Connection, ingested: Settings
    ) -> None:
        """The failing path is the one that actually has rows in hand (B6)."""
        rebuild_sessions(conn, now=NOW, since_ingested_at=SINCE_SELECTS_EVERYTHING)
        conn.execute("DELETE FROM sessions")

        results = run_doctor(conn)

        assert _grain_check(conn)["violations"] > 0, (
            "deleting every rollup must be a violation, or this test proves nothing"
        )
        assert CANARY not in repr(results), (
            "doctor output carries conversation content on the violation path"
        )
