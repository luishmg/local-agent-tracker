"""
The scope of an incremental rollup recompute is *ingest provenance*, not
transcript time.

`rebuild_sessions` narrows the recompute to the sessions a run actually touched.
Keying that window on `messages.ts_epoch_ms` asks the wrong question: it asks
"when did the model answer?" when the only safe question is "what did this run
ingest?". The two diverge the moment a transcript is discovered late — an agent
run from weeks ago, a file restored from a backup, a session directory copied in
from another machine. Those Messages land in the store now but carry transcript
timestamps far outside any plausible activity window, so the session they belong
to is skipped and its Rollup is either stale or (for a first-time session) absent
entirely, because `rollups.py` is the only writer of `sessions`.

The contract replaces the window with `since_ingested_at`, a `+00:00`-spelled
ISO string compared against `messages.ingested_at` as raw TEXT. The spelling is
load-bearing rather than cosmetic: `'…T10:00:00+00:00' < '…T10:00:00Z'` under
byte-wise TEXT ordering, so a `Z`-spelled fixture for the same instant inverts
the predicate and every test here goes quietly green for the wrong reason. Every
`ingested_at` literal in this module therefore ends in `+00:00`; transcript
`timestamp` values and `now=` stay `Z`, because those belong to the agents and to
`sessions.updated_at` respectively.

The `doctor` half is the same defect seen from the store: a rollup check that
inner-joins `FROM sessions` cannot report a Session whose Rollup row was never
inserted. A LEFT JOIN driven from `messages` can.
"""

from __future__ import annotations

import inspect
import sqlite3
from typing import Any

import pytest

from tests._codescan import code_only
from tests.factories import (
    append_jsonl,
    claude_assistant_lines,
    claude_session_file,
    claude_usage,
)
from tracker import cli
from tracker.config import Settings, get_settings
from tracker.db.store import open_db
from tracker.derive.rollups import rebuild_sessions
from tracker.ingest.pipeline import RunStats, collect
from tracker.pricing import get_pricing_table
from tracker.report import run_doctor

#: `now=` only ever lands in `sessions.updated_at`; the agent-native spelling is fine.
NOW = "2026-07-26T00:00:00Z"
#: Transcript timestamps, as Claude Code writes them: weeks before the ingest below.
OLD_TS = "2026-06-01T10:00:00.000Z"
OLD_TS_LATER = "2026-06-01T10:00:30.000Z"
#: Ingest stamps and the recompute window. `+00:00`, never `Z` — see the module docstring.
INGESTED_BEFORE = "2026-08-01T00:00:00+00:00"
RUN_STARTED_AT = "2026-08-13T11:00:00+00:00"
INGESTED_IN_RUN = "2026-08-13T12:00:00+00:00"
#: A second, microsecond-bearing spelling for the `>=` boundary case. `isoformat()`
#: emits this shape whenever the clock does *not* land on a whole second, so both
#: spellings have to sit inside the window when stamp and window are byte-identical.
RUN_STARTED_AT_MICROS = "2026-08-13T11:00:00.123456+00:00"

#: The doctor check under test. §2 pins this string byte-for-byte.
ROLLUP_CHECK_NAME = "session rollups agree with the message grain"


@pytest.fixture
def settings() -> Settings:
    return get_settings()


@pytest.fixture
def conn(settings: Settings):
    with open_db(settings.database_path) as c:
        yield c


def run(conn, settings: Settings, **kwargs) -> RunStats:
    return collect(conn, settings=settings, pricing=get_pricing_table(), **kwargs)


def cli_collect(*argv: str) -> int:
    """One real Collector Run, driven through `tracker collect`'s own entry point.

    `_cmd_collect` opens and closes its own connection to `settings.database_path`,
    so nothing here may hold the module `conn` fixture open across the call. Nothing
    fabricates `ingested_at` either: the point of driving the CLI is to compare the
    real wall-clock stamp the pipeline writes against the real `run_started_at` the
    CLI captured. `--quiet` only suppresses the run summary.
    """
    return cli.main(["collect", "--quiet", *argv])


def scalar(conn: sqlite3.Connection, sql: str):
    row = conn.execute(sql).fetchone()
    return row[0] if row else None


# --------------------------------------------------------------------------- #
# Local helpers
# --------------------------------------------------------------------------- #

def write_session(
    settings: Settings,
    *,
    session_id: str,
    messages: tuple[tuple[str, str, int, int], ...],
) -> Any:
    """Write one Claude transcript holding `messages` API responses.

    Each entry is `(msg_id, transcript_ts, input_tokens, output_tokens)`. One
    `text` block per response keeps the Message grain equal to the entry count.
    """
    entries: list[dict[str, Any]] = []
    for msg_id, ts, input_tokens, output_tokens in messages:
        entries.extend(
            claude_assistant_lines(
                msg_id=msg_id,
                session_id=session_id,
                blocks=("text",),
                ts=ts,
                usage=claude_usage(input_tokens=input_tokens, output_tokens=output_tokens),
            )
        )
    return claude_session_file(
        settings.claude_projects_dir, session_id=session_id, entries=entries
    )


def stamp_ingested_at(conn: sqlite3.Connection, value: str, *, msg_ids: tuple[str, ...]) -> None:
    """Fabricate the per-file ingest stamp (F5) deterministically.

    `ingested_at` is written from the real wall clock at ingest, which would make
    every window assertion below a coin flip against the current date. Overwriting
    it keyed on `provider_msg_id` lets each test state its provenance as data.
    The rowcount guard matters: a stamp that matched nothing would leave the real
    wall-clock value in place and quietly make the test vacuous.
    """
    placeholders = ", ".join("?" for _ in msg_ids)
    cur = conn.execute(
        f"UPDATE messages SET ingested_at = ? WHERE provider_msg_id IN ({placeholders})",
        (value, *msg_ids),
    )
    assert cur.rowcount == len(msg_ids), (
        f"fixture guard: stamping ingested_at={value!r} for {list(msg_ids)} must hit "
        f"{len(msg_ids)} message row(s), hit {cur.rowcount}. The window assertions below "
        f"prove nothing unless the provenance is really fabricated."
    )


def grain(conn: sqlite3.Connection, session_id: str) -> tuple[int, float]:
    """The Message-grain truth for one session: (count, summed cost)."""
    row = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(cost_usd), 0.0) AS cost "
        "FROM messages WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return row["n"], row["cost"]


def rollup_row(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()


def snapshot(conn: sqlite3.Connection) -> list[tuple]:
    return [
        tuple(r)
        for r in conn.execute("SELECT * FROM sessions ORDER BY agent, session_id")
    ]


def session_columns(conn: sqlite3.Connection) -> list[str]:
    cur = conn.execute("SELECT * FROM sessions LIMIT 0")
    return [d[0] for d in cur.description]


def differing_cells(
    columns: list[str], first: list[tuple], second: list[tuple]
) -> list[tuple[str, Any, Any]]:
    """Every `(column, first_value, second_value)` that moved between snapshots."""
    diffs: list[tuple[str, Any, Any]] = []
    for a, b in zip(first, second):
        for name, va, vb in zip(columns, a, b):
            if va != vb:
                diffs.append((name, va, vb))
    return diffs


def rollup_check(conn: sqlite3.Connection) -> dict:
    """The doctor row for the rollup/grain check, located by its contracted name."""
    results = run_doctor(conn)
    named = [r for r in results if r["check"] == ROLLUP_CHECK_NAME]
    assert len(named) == 1, (
        f"doctor must expose exactly one check named {ROLLUP_CHECK_NAME!r}; found "
        f"{len(named)} among {[r['check'] for r in results]}. §2: the check's name string "
        f"and its note stay byte-identical when the SQL is rewritten — renaming it breaks "
        f"every consumer that greps the doctor output."
    )
    return named[0]


class TestIncrementalRecomputeScope:
    """`rebuild_sessions`'s window selects on ingest provenance, not transcript time."""

    def test_the_fixture_timestamps_order_as_text(self) -> None:
        """Spelling guard for the other seven tests in this module.

        `since_ingested_at` is compared against `messages.ingested_at` as raw TEXT.
        For one and the same instant `'…+00:00' < '…Z'` byte-wise, so a single
        `Z`-spelled ingest fixture would invert the predicate silently — the test
        would still run, just against the wrong window.
        """
        assert INGESTED_BEFORE < RUN_STARTED_AT, (
            f"the first run's ingest stamp must sort BEFORE the second run's window under "
            f"TEXT comparison — INGESTED_BEFORE={INGESTED_BEFORE!r}, "
            f"RUN_STARTED_AT={RUN_STARTED_AT!r}."
        )
        assert RUN_STARTED_AT < INGESTED_IN_RUN, (
            f"the second run's ingest stamp must sort AFTER its own window under TEXT "
            f"comparison — RUN_STARTED_AT={RUN_STARTED_AT!r}, "
            f"INGESTED_IN_RUN={INGESTED_IN_RUN!r}."
        )
        for name, value in (
            ("INGESTED_BEFORE", INGESTED_BEFORE),
            ("RUN_STARTED_AT", RUN_STARTED_AT),
            ("INGESTED_IN_RUN", INGESTED_IN_RUN),
        ):
            assert not value.endswith("Z"), (
                f"§2: every ingest-provenance literal is a "
                f"`datetime.now(tz=timezone.utc).isoformat()` string ending in '+00:00' — "
                f"{name}={value!r} ends in 'Z', which sorts after '+00:00' for the same "
                f"instant and inverts the predicate without any error."
            )

    def test_a_session_that_gains_old_messages_is_recomputed(
        self, conn, settings: Settings
    ) -> None:
        """B2: a Session that gains Messages with weeks-old transcript timestamps
        must still be recomputed, and its Rollup must then equal the Message grain.

        This discriminates the fix from a bare rename. With `recent.ts_epoch_ms >=
        :since` and the new keyword, `:since` binds as TEXT and SQLite orders every
        INTEGER before every TEXT, so the predicate is false for every row and this
        Session is skipped. Coercing the window to epoch-ms does not help either:
        the transcript timestamps are 2026-06-01, far outside the run's window, so
        the Session is skipped again. Either way the Rollup stays at the pre-append
        value and the grain assertion below fails.
        """
        write_session(
            settings,
            session_id="sess-stale",
            messages=(("msg_first", OLD_TS, 1000, 500),),
        )
        run(conn, settings)
        stamp_ingested_at(conn, INGESTED_BEFORE, msg_ids=("msg_first",))

        seeded = rebuild_sessions(conn, now=NOW)
        assert seeded >= 1, (
            f"fixture guard: the full rebuild must establish the pre-existing Rollup for "
            f"sess-stale — rebuild_sessions wrote {seeded} row(s)."
        )

        path = settings.claude_projects_dir / "-home-user-Projects-demo" / "sess-stale.jsonl"
        append_jsonl(
            path,
            claude_assistant_lines(
                msg_id="msg_appended",
                session_id="sess-stale",
                blocks=("text",),
                ts=OLD_TS_LATER,
                usage=claude_usage(input_tokens=9000, output_tokens=4000),
            ),
        )

        stats = run(conn, settings)
        assert stats.messages_upserted == 1, (
            f"fixture guard: the later run must actually ingest the appended Message, or "
            f"this test proves nothing — messages_upserted={stats.messages_upserted}, "
            f"expected 1."
        )
        stamp_ingested_at(conn, INGESTED_IN_RUN, msg_ids=("msg_appended",))

        written = rebuild_sessions(conn, now=NOW, since_ingested_at=RUN_STARTED_AT)

        assert written >= 1, (
            f"B1/B2: the run ingested a Message into sess-stale, so that Session is in "
            f"scope and its Rollup must have been rewritten — rebuild_sessions wrote "
            f"{written} row(s), expected at least 1. Scope is ingest provenance "
            f"(ingested_at={INGESTED_IN_RUN} >= {RUN_STARTED_AT}), not transcript time."
        )

        grain_count, grain_cost = grain(conn, "sess-stale")
        assert grain_count == 2, (
            f"fixture guard: sess-stale must hold both Messages at the grain — "
            f"COUNT(*)={grain_count}, expected 2."
        )

        row = rollup_row(conn, "sess-stale")
        assert row is not None, (
            "B2: sess-stale has Messages, so it must have a Rollup row; rollups.py is the "
            "only writer of `sessions`, so a Session outside the recompute scope has no row "
            "at all."
        )
        assert row["message_count"] == grain_count, (
            f"B2: sess-stale gained a Message in the later run, so its Rollup must equal the "
            f"Message grain — rollup message_count={row['message_count']}, "
            f"grain={grain_count}. A scope predicate keyed on ts_epoch_ms leaves it at the "
            f"pre-append value, because the appended Message's transcript timestamp is "
            f"{OLD_TS_LATER}, weeks before the run."
        )
        assert row["cost_usd"] == pytest.approx(grain_cost, abs=1e-9), (
            f"B2: sess-stale's Rollup cost must equal the summed Message cost — "
            f"rollup cost_usd={row['cost_usd']}, grain={grain_cost}. A scope predicate keyed "
            f"on ts_epoch_ms leaves it at the pre-append value; the appended Message carries "
            f"a deliberately different token vector so a stale Rollup cannot coincide."
        )

    def test_a_run_that_ingests_nothing_recomputes_no_rollup(
        self, conn, settings: Settings
    ) -> None:
        """B3: steady state stays cheap. A run that ingests nothing must leave every
        Rollup alone — otherwise the "fix" is just "recompute everything, always".
        """
        write_session(
            settings, session_id="sess-a", messages=(("msg_a1", OLD_TS, 1000, 500),)
        )
        write_session(
            settings, session_id="sess-b", messages=(("msg_b1", OLD_TS, 2000, 700),)
        )
        run(conn, settings)
        stamp_ingested_at(conn, INGESTED_BEFORE, msg_ids=("msg_a1", "msg_b1"))
        rebuild_sessions(conn, now=NOW)

        before = snapshot(conn)
        assert len(before) == 2, (
            f"fixture guard: the seeding rebuild must establish both Rollups — "
            f"`sessions` holds {len(before)} row(s), expected 2."
        )

        stats = run(conn, settings)
        assert stats.messages_upserted == 0, (
            f"fixture guard: the second run must really be a no-op over unchanged sources — "
            f"messages_upserted={stats.messages_upserted}, expected 0."
        )

        written = rebuild_sessions(conn, now=NOW, since_ingested_at=RUN_STARTED_AT)

        assert written == 0, (
            f"B3: a steady-state run ingested no Message, so no Session is in scope and no "
            f"Rollup must be rewritten; it rewrote {written} of {len(before)}. Every "
            f"ingested_at in the store is {INGESTED_BEFORE}, which sorts before the window "
            f"{RUN_STARTED_AT}."
        )

        after = snapshot(conn)
        assert after == before, (
            f"B3: a no-op run must leave the stored Rollups byte-identical — "
            f"{sum(1 for a, b in zip(before, after) if a != b)} of {len(before)} row(s) "
            f"changed. before={before!r} after={after!r}"
        )

    def test_a_first_time_session_gets_a_rollup_row(self, conn, settings: Settings) -> None:
        """B4: a Session seen for the first time gets a Rollup row.

        The upsert makes F4's missing-row case and F2's stale-row case one behavior,
        and the missing-row case is the harsher one: there is nothing to inspect
        afterwards, only an absence.
        """
        write_session(
            settings, session_id="sess-known", messages=(("msg_known", OLD_TS, 1000, 500),)
        )
        run(conn, settings)
        stamp_ingested_at(conn, INGESTED_BEFORE, msg_ids=("msg_known",))
        rebuild_sessions(conn, now=NOW)

        write_session(
            settings,
            session_id="sess-fresh",
            messages=(
                ("msg_fresh_1", OLD_TS, 3000, 800),
                ("msg_fresh_2", OLD_TS_LATER, 400, 200),
            ),
        )
        stats = run(conn, settings)
        assert stats.messages_upserted == 2, (
            f"fixture guard: the later run must ingest the brand-new Session's two Messages "
            f"— messages_upserted={stats.messages_upserted}, expected 2."
        )
        stamp_ingested_at(conn, INGESTED_IN_RUN, msg_ids=("msg_fresh_1", "msg_fresh_2"))

        rebuild_sessions(conn, now=NOW, since_ingested_at=RUN_STARTED_AT)

        row = rollup_row(conn, "sess-fresh")
        assert row is not None, (
            f"B4: sess-fresh was ingested by this run (ingested_at={INGESTED_IN_RUN} >= "
            f"{RUN_STARTED_AT}) and must get a Rollup row. A Session seen for the first time "
            f"has no Rollup row at all (F4), not a stale one — rollups.py is the only writer "
            f"of `sessions`, so being outside the scope predicate means being invisible to "
            f"every report. Its transcript timestamps are {OLD_TS}, so a ts_epoch_ms "
            f"predicate skips it."
        )

        grain_count, grain_cost = grain(conn, "sess-fresh")
        assert row["message_count"] == grain_count, (
            f"B4: the new Rollup must equal the Message grain — rollup "
            f"message_count={row['message_count']}, grain={grain_count}."
        )
        assert row["cost_usd"] == pytest.approx(grain_cost, abs=1e-9), (
            f"B4: the new Rollup's cost must equal the summed Message cost — rollup "
            f"cost_usd={row['cost_usd']}, grain={grain_cost}."
        )

    def test_since_ingested_at_none_recomputes_every_session(
        self, conn, settings: Settings
    ) -> None:
        """B5: `--full-rebuild` keeps its meaning. `since_ingested_at=None` emits no
        `WHERE`, so every Session is recomputed however old its ingest stamp is —
        which is also what keeps the five existing `rebuild_sessions(conn, now=…)`
        call sites legal once the keyword is renamed.
        """
        write_session(
            settings, session_id="sess-1", messages=(("msg_1", OLD_TS, 1000, 500),)
        )
        write_session(
            settings,
            session_id="sess-2",
            messages=(("msg_2a", OLD_TS, 2000, 300), ("msg_2b", OLD_TS_LATER, 500, 100)),
        )
        write_session(
            settings, session_id="sess-3", messages=(("msg_3", OLD_TS, 700, 900),)
        )
        run(conn, settings)
        stamp_ingested_at(
            conn, INGESTED_BEFORE, msg_ids=("msg_1", "msg_2a", "msg_2b", "msg_3")
        )

        assert scalar(conn, "SELECT COUNT(*) FROM sessions") == 0, (
            "fixture guard: no Rollup may exist yet, so the write count below is "
            "unambiguous."
        )
        distinct = scalar(
            conn, "SELECT COUNT(*) FROM (SELECT DISTINCT agent, session_id FROM messages)"
        )
        assert distinct == 3, (
            f"fixture guard: the store must hold three distinct Sessions at the grain — "
            f"COUNT(DISTINCT agent, session_id)={distinct}."
        )

        written = rebuild_sessions(conn, now=NOW, since_ingested_at=None)

        assert written == distinct, (
            f"B5: since_ingested_at=None means no WHERE, so every Session is recomputed "
            f"regardless of how old its ingest stamp is — rebuild_sessions wrote {written} "
            f"row(s), the Message grain holds {distinct} Session(s). Every ingested_at here "
            f"is {INGESTED_BEFORE}, far in the past on purpose."
        )
        rollups = scalar(conn, "SELECT COUNT(*) FROM sessions")
        assert rollups == distinct, (
            f"B5: a full rebuild must leave one Rollup per Session — `sessions` holds "
            f"{rollups} row(s), the Message grain holds {distinct}."
        )

    def test_a_second_incremental_recompute_is_identical(
        self, conn, settings: Settings
    ) -> None:
        """B8/ADR-0005: recompute, not increment. Running the same incremental
        recompute twice over unchanged Messages must produce identical Rollups — a
        counter would double here, and the whole store rests on re-running the
        collector changing nothing.
        """
        write_session(
            settings, session_id="sess-stale", messages=(("msg_first", OLD_TS, 1000, 500),)
        )
        run(conn, settings)
        stamp_ingested_at(conn, INGESTED_BEFORE, msg_ids=("msg_first",))
        rebuild_sessions(conn, now=NOW)

        path = settings.claude_projects_dir / "-home-user-Projects-demo" / "sess-stale.jsonl"
        append_jsonl(
            path,
            claude_assistant_lines(
                msg_id="msg_appended",
                session_id="sess-stale",
                blocks=("text",),
                ts=OLD_TS_LATER,
                usage=claude_usage(input_tokens=9000, output_tokens=4000),
            ),
        )
        stats = run(conn, settings)
        assert stats.messages_upserted == 1, (
            f"fixture guard: the appended Message must actually be ingested — "
            f"messages_upserted={stats.messages_upserted}, expected 1."
        )
        stamp_ingested_at(conn, INGESTED_IN_RUN, msg_ids=("msg_appended",))

        rebuild_sessions(conn, now=NOW, since_ingested_at=RUN_STARTED_AT)
        first = snapshot(conn)
        rebuild_sessions(conn, now=NOW, since_ingested_at=RUN_STARTED_AT)
        second = snapshot(conn)

        assert len(first) == len(second), (
            f"B8: a second identical recompute must not add or drop Rollup rows — "
            f"{len(first)} row(s) after the first, {len(second)} after the second."
        )
        diffs = differing_cells(session_columns(conn), first, second)
        assert not diffs, (
            f"B8/ADR-0005: Rollups are recomputed, not incremented, so a second recompute "
            f"over unchanged Messages with the same now={NOW!r} must be a no-op — these "
            f"columns moved (column, first, second): {diffs}. A counter would double them."
        )

    @pytest.mark.parametrize(
        "boundary",
        (RUN_STARTED_AT, RUN_STARTED_AT_MICROS),
        ids=("whole-second-spelling", "microsecond-spelling"),
    )
    def test_a_message_ingested_exactly_at_the_window_is_in_scope(
        self, conn, settings: Settings, boundary: str
    ) -> None:
        """B1's boundary is `>=`, not `>`: `ingested_at == since_ingested_at` is IN scope.

        The equality is reachable in production, not a theoretical edge.
        `datetime.now(tz=timezone.utc).isoformat()` omits the fractional part
        *entirely* when microseconds happen to be 0, so `run_started_at` and the
        `ingested_at` a file is stamped with a moment later can be byte-identical
        strings — and the predicate compares raw TEXT, so byte-identical means equal.
        Both spellings are parametrized because the collision costs a whole Session
        either way: a `>` predicate skips it, and `rollups.py` is the only writer of
        `sessions`, so the Session gets no Rollup row at all (F4) rather than a stale
        one. Every other fixture in this module uses strictly-greater stamps, which is
        exactly why `>` would otherwise pass the entire file.
        """
        assert INGESTED_BEFORE < boundary, (
            f"fixture guard: the out-of-scope Session's stamp must sort strictly before the "
            f"window under TEXT comparison — INGESTED_BEFORE={INGESTED_BEFORE!r}, "
            f"boundary={boundary!r}."
        )
        assert boundary.endswith("+00:00"), (
            f"§2: the window and the stamp are `isoformat()` strings ending in '+00:00' — "
            f"boundary={boundary!r}. A 'Z' spelling sorts after '+00:00' for the same instant "
            f"and would make this boundary test compare two different instants."
        )

        write_session(
            settings,
            session_id="sess-boundary",
            messages=(
                ("msg_edge_1", OLD_TS, 1200, 600),
                ("msg_edge_2", OLD_TS_LATER, 350, 90),
            ),
        )
        write_session(
            settings, session_id="sess-earlier", messages=(("msg_earlier", OLD_TS, 800, 400),)
        )
        run(conn, settings)
        stamp_ingested_at(conn, INGESTED_BEFORE, msg_ids=("msg_earlier",))
        stamp_ingested_at(conn, boundary, msg_ids=("msg_edge_1", "msg_edge_2"))

        assert scalar(conn, "SELECT COUNT(*) FROM sessions") == 0, (
            "fixture guard: rebuild_sessions has deliberately not run yet, so the write "
            "count below is unambiguous."
        )

        written = rebuild_sessions(conn, now=NOW, since_ingested_at=boundary)

        assert written == 1, (
            f"B1: the window is `ingested_at >= :since`, so a Message stamped exactly at the "
            f"window ({boundary!r}) is INSIDE it and its Session must be recomputed — "
            f"rebuild_sessions wrote {written} row(s), expected exactly 1 (sess-boundary in, "
            f"sess-earlier at {INGESTED_BEFORE} out). 0 means the predicate is `>` rather "
            f"than `>=`; 2 means the window was dropped and everything is being recomputed."
        )

        row = rollup_row(conn, "sess-boundary")
        assert row is not None, (
            f"B1/B4: sess-boundary's Messages carry ingested_at={boundary!r}, byte-identical "
            f"to the run's window, so the Session is in scope and must get a Rollup row. A "
            f"`>` predicate excludes it, and since rollups.py is the only writer of "
            f"`sessions` the Session then has no row at all — invisible to every report, "
            f"with nothing stale left behind to notice."
        )

        grain_count, grain_cost = grain(conn, "sess-boundary")
        assert grain_count == 2, (
            f"fixture guard: sess-boundary must hold both Messages at the grain — "
            f"COUNT(*)={grain_count}, expected 2."
        )
        assert row["message_count"] == grain_count, (
            f"B1: the boundary Session's Rollup must equal the Message grain — rollup "
            f"message_count={row['message_count']}, grain={grain_count}."
        )
        assert row["cost_usd"] == pytest.approx(grain_cost, abs=1e-9), (
            f"B1: the boundary Session's Rollup cost must equal the summed Message cost — "
            f"rollup cost_usd={row['cost_usd']}, grain={grain_cost}."
        )

        assert rollup_row(conn, "sess-earlier") is None, (
            f"B3: sess-earlier's only Message was ingested at {INGESTED_BEFORE}, strictly "
            f"before the window {boundary!r}, so it is out of scope and must have no Rollup "
            f"row. A row here means the `>=` boundary was widened into 'recompute "
            f"everything', which is the failure mode the narrow window exists to prevent."
        )


class TestDoctorSeesAMissingRollupRow:
    """The rollup check must see a Session that has Messages but no `sessions` row.

    Today's check inner-joins `FROM sessions`, so the row it most needs to report is
    exactly the row it cannot reach (F10): a Session skipped by the recompute scope
    is absent from `sessions` entirely (F4), and an absent row joins to nothing.
    """

    def test_doctor_counts_a_session_with_no_rollup_row(
        self, conn, settings: Settings
    ) -> None:
        """B6: a Session present in `messages` with no `sessions` row is a violation."""
        write_session(
            settings, session_id="sess-orphan", messages=(("msg_o1", OLD_TS, 1000, 500),)
        )
        run(conn, settings)

        rollups = scalar(conn, "SELECT COUNT(*) FROM sessions")
        assert rollups == 0, (
            f"fixture guard: rebuild_sessions was deliberately not called, so no Rollup may "
            f"exist — `sessions` holds {rollups} row(s). The ingest path never writes "
            f"`sessions`."
        )
        messages = scalar(conn, "SELECT COUNT(*) FROM messages")
        assert messages == 1, (
            f"fixture guard: the Session must exist at the Message grain — `messages` holds "
            f"{messages} row(s), expected 1."
        )

        check = rollup_check(conn)
        assert check["passed"] is False, (
            f"B6: sess-orphan has a Message and no Rollup row, so the rollup check must "
            f"fail — passed={check['passed']}, violations={check['violations']}. An inner "
            f"join `FROM sessions` cannot see a Session that was never inserted (F10); the "
            f"check has to be driven from `messages` with a LEFT JOIN."
        )
        assert check["violations"] == 1, (
            f"B6: exactly one Session is missing its Rollup, so the check must report one "
            f"violation with the same 'N violation(s)' output shape as today — reported "
            f"{check['violations']}, expected 1."
        )

    def test_each_session_missing_a_rollup_is_counted_separately(
        self, conn, settings: Settings
    ) -> None:
        """B6's count shape: violations are counted per Session, not per Message.

        The three Sessions hold 1, 2 and 3 Messages, so a check that forgot to
        `GROUP BY m.agent, m.session_id` would report 6 rather than 3 and be caught
        here rather than in production output.
        """
        write_session(
            settings, session_id="sess-one", messages=(("msg_one_1", OLD_TS, 1000, 500),)
        )
        write_session(
            settings,
            session_id="sess-two",
            messages=(
                ("msg_two_1", OLD_TS, 900, 200),
                ("msg_two_2", OLD_TS_LATER, 800, 100),
            ),
        )
        write_session(
            settings,
            session_id="sess-three",
            messages=(
                ("msg_three_1", OLD_TS, 700, 300),
                ("msg_three_2", OLD_TS_LATER, 600, 250),
                ("msg_three_3", "2026-06-01T10:01:00.000Z", 500, 150),
            ),
        )
        run(conn, settings)

        messages = scalar(conn, "SELECT COUNT(*) FROM messages")
        assert messages == 6, (
            f"fixture guard: the three Sessions must hold 1 + 2 + 3 Messages, so a "
            f"per-Message count is distinguishable from a per-Session one — `messages` holds "
            f"{messages} row(s), expected 6."
        )
        rollups = scalar(conn, "SELECT COUNT(*) FROM sessions")
        assert rollups == 0, (
            f"fixture guard: rebuild_sessions was deliberately not called — `sessions` holds "
            f"{rollups} row(s), expected 0."
        )

        check = rollup_check(conn)
        assert check["violations"] == 3, (
            f"B6: three Sessions are missing their Rollup, so the check must report three "
            f"violations — reported {check['violations']}, expected 3 (6 would mean the "
            f"count is per-Message). `GROUP BY m.agent, m.session_id` is what makes the "
            f"count come out per-Session, since violations are len(rows)."
        )

    def test_the_check_still_passes_on_a_fully_rebuilt_store(
        self, conn, settings: Settings
    ) -> None:
        """A check that always fails is not a check: after a full rebuild every
        Session has a Rollup that equals its grain, so the check must be clean.
        """
        write_session(
            settings, session_id="sess-p", messages=(("msg_p1", OLD_TS, 1000, 500),)
        )
        write_session(
            settings,
            session_id="sess-q",
            messages=(("msg_q1", OLD_TS, 2000, 400), ("msg_q2", OLD_TS_LATER, 300, 90)),
        )
        run(conn, settings)
        written = rebuild_sessions(conn, now=NOW)
        assert written == 2, (
            f"fixture guard: the full rebuild must produce one Rollup per Session — "
            f"rebuild_sessions wrote {written} row(s), expected 2."
        )

        check = rollup_check(conn)
        assert check["passed"] is True, (
            f"the rewritten rollup check must still pass on a fully rebuilt store, or it is "
            f"not a check but an alarm — passed={check['passed']}, "
            f"violations={check['violations']}."
        )
        assert check["violations"] == 0, (
            f"a fully rebuilt store has no missing and no drifted Rollup — the check "
            f"reported {check['violations']} violation(s), expected 0."
        )

    def test_the_check_still_flags_a_stale_rollup(self, conn, settings: Settings) -> None:
        """The grain-agreement half must survive the rewrite: a Rollup whose cost has
        drifted from `SUM(m.cost_usd)` is still a violation once the join is a LEFT
        JOIN driven from `messages`.
        """
        write_session(
            settings, session_id="sess-p", messages=(("msg_p1", OLD_TS, 1000, 500),)
        )
        write_session(
            settings,
            session_id="sess-q",
            messages=(("msg_q1", OLD_TS, 2000, 400), ("msg_q2", OLD_TS_LATER, 300, 90)),
        )
        run(conn, settings)
        rebuild_sessions(conn, now=NOW)

        cur = conn.execute(
            "UPDATE sessions SET cost_usd = COALESCE(cost_usd, 0) + 1.0 "
            "WHERE session_id = 'sess-q'"
        )
        assert cur.rowcount == 1, (
            f"fixture guard: exactly one Rollup must be made stale — the UPDATE hit "
            f"{cur.rowcount} row(s), expected 1."
        )

        check = rollup_check(conn)
        assert check["violations"] == 1, (
            f"one Rollup's cost was moved $1.00 off the Message grain, so the check must "
            f"report exactly one violation — reported {check['violations']}, expected 1. "
            f"Switching to a LEFT JOIN from `messages` must not lose the grain-agreement "
            f"half of the check."
        )
        assert check["passed"] is False, (
            f"a drifted Rollup must make the check fail — passed={check['passed']}, "
            f"violations={check['violations']}."
        )


class TestRunStartedAtIsCapturedBeforeIngest:
    """§2's ordering constraint, driven through the real CLI: `run_started_at` is
    captured BEFORE ingest begins, never after.

    `_cmd_collect` captures `run_started_at = datetime.now(tz=timezone.utc).isoformat()`
    and only then opens the store and calls `collect(...)`; that same string is passed
    to `rebuild_sessions` as `since_ingested_at`. Move the one assignment below
    `collect(...)` and nothing raises — but the window is then strictly later than
    every `ingested_at` the run just wrote (F5 stamps it per file when that file's
    ingest *starts*), so `recent.ingested_at >= :since` matches nothing, zero Rollups
    are written, and because `rollups.py` is the only writer of `sessions` (F4) the
    store regresses silently to the original bug: `messages` populated, `sessions`
    empty, every report blind.

    Every other test in this module fabricates provenance with `stamp_ingested_at()`
    and calls `rebuild_sessions` directly, so none of them can observe that ordering.
    These tests deliberately fabricate nothing: the wall-clock stamp the pipeline
    writes is compared against the wall-clock window the CLI captured, which is the
    only way the two clocks are ever really tested against each other.
    """

    def test_collect_writes_a_rollup_for_every_session_it_just_ingested(
        self, settings: Settings
    ) -> None:
        """B1/B4 end to end: after one real `tracker collect` over a fresh store,
        `sessions` covers the whole Message grain.

        The two Sessions hold 1 and 2 Messages so the grain (2 Sessions, 3 Messages)
        distinguishes a per-Session count from a per-Message one.
        """
        write_session(
            settings, session_id="sess-cli-one", messages=(("msg_cli_1", OLD_TS, 1000, 500),)
        )
        write_session(
            settings,
            session_id="sess-cli-two",
            messages=(
                ("msg_cli_2a", OLD_TS, 2500, 700),
                ("msg_cli_2b", OLD_TS_LATER, 400, 150),
            ),
        )

        exit_code = cli_collect()

        assert exit_code == 0, (
            f"`tracker collect` must succeed over two well-formed synthetic transcripts — "
            f"main(['collect', '--quiet']) returned {exit_code}, expected 0."
        )

        with open_db(settings.database_path) as conn:
            messages = scalar(conn, "SELECT COUNT(*) FROM messages")
            assert messages == 3, (
                f"fixture guard: the run must really have ingested all three Messages, or "
                f"every assertion below is vacuous — `messages` holds {messages} row(s), "
                f"expected 3."
            )
            distinct = scalar(
                conn,
                "SELECT COUNT(*) FROM (SELECT DISTINCT agent, session_id FROM messages)",
            )
            assert distinct == 2, (
                f"fixture guard: the Message grain must hold two distinct Sessions — "
                f"COUNT(DISTINCT agent, session_id)={distinct}, expected 2. A grain of 0 "
                f"would make the equality below pass as 0 == 0 and prove nothing."
            )

            rollups = scalar(conn, "SELECT COUNT(*) FROM sessions")
            assert rollups == distinct, (
                f"B1/B4: every Session this run ingested is in scope, so `sessions` must "
                f"cover the whole Message grain — `sessions` holds {rollups} row(s), the "
                f"grain holds {distinct}. A count of 0 against a non-empty `messages` is the "
                f"signature of `run_started_at` being captured AFTER collect(...): the "
                f"window then sits later than every ingested_at the run stamped, the `>=` "
                f"predicate matches nothing, and rollups.py — the only writer of `sessions` "
                f"— writes nothing at all."
            )

            message_cost = scalar(
                conn, "SELECT COALESCE(SUM(cost_usd), 0.0) FROM messages"
            )
            assert message_cost > 0, (
                f"fixture guard: the ingested Messages must carry a priced cost, or the cost "
                f"equality below is 0.0 == 0.0 — SUM(messages.cost_usd)={message_cost}."
            )
            rollup_cost = scalar(conn, "SELECT COALESCE(SUM(cost_usd), 0.0) FROM sessions")
            assert rollup_cost == pytest.approx(message_cost, abs=1e-9), (
                f"A6: the Rollups' summed cost must equal the Messages' summed cost after a "
                f"run that ingested everything — SUM(sessions.cost_usd)={rollup_cost}, "
                f"SUM(messages.cost_usd)={message_cost}. A gap is spend that exists at the "
                f"grain and is invisible in every report."
            )

    def test_a_second_collect_run_recomputes_the_session_it_appended_to(
        self, settings: Settings
    ) -> None:
        """B2 end to end, and the harder half of the ordering constraint: the second
        run's window must still admit the Messages that second run ingested.

        The appended Message carries a transcript timestamp weeks old and a
        deliberately different token vector, so a Rollup left at its first-run value
        cannot coincide with the grain by accident.
        """
        write_session(
            settings,
            session_id="sess-cli-append",
            messages=(("msg_cli_before", OLD_TS, 1000, 500),),
        )
        first_exit = cli_collect()
        assert first_exit == 0, (
            f"fixture guard: the seeding run must succeed — main(['collect', '--quiet']) "
            f"returned {first_exit}, expected 0."
        )

        with open_db(settings.database_path) as conn:
            seeded = rollup_row(conn, "sess-cli-append")
            assert seeded is not None and seeded["message_count"] == 1, (
                f"fixture guard: the first run must leave a Rollup holding exactly the one "
                f"Message it ingested, so the change below is attributable — "
                f"row={dict(seeded) if seeded is not None else None}. A None row here is "
                f"already the ordering defect: the run's own window excluded its own ingest, "
                f"so rollups.py — the only writer of `sessions` — wrote nothing."
            )

        path = (
            settings.claude_projects_dir
            / "-home-user-Projects-demo"
            / "sess-cli-append.jsonl"
        )
        append_jsonl(
            path,
            claude_assistant_lines(
                msg_id="msg_cli_appended",
                session_id="sess-cli-append",
                blocks=("text",),
                ts=OLD_TS_LATER,
                usage=claude_usage(input_tokens=9000, output_tokens=4000),
            ),
        )

        second_exit = cli_collect()
        assert second_exit == 0, (
            f"the second `tracker collect` must succeed — main(['collect', '--quiet']) "
            f"returned {second_exit}, expected 0."
        )

        with open_db(settings.database_path) as conn:
            grain_count, grain_cost = grain(conn, "sess-cli-append")
            assert grain_count == 2, (
                f"fixture guard: the second run must actually ingest the appended Message — "
                f"the grain holds {grain_count} Message(s) for sess-cli-append, expected 2."
            )

            row = rollup_row(conn, "sess-cli-append")
            assert row is not None, (
                "B2: sess-cli-append has Messages, so it must have a Rollup row after two "
                "runs; rollups.py is the only writer of `sessions`."
            )
            assert row["message_count"] == grain_count, (
                f"B2: the second run ingested a Message into sess-cli-append, so the second "
                f"run's window must admit it and the Rollup must equal the Message grain — "
                f"rollup message_count={row['message_count']}, grain={grain_count}. A stale "
                f"1 here means the second run's `run_started_at` was captured after its own "
                f"ingest, so the Session fell outside its own run's window; the appended "
                f"Message's transcript timestamp is {OLD_TS_LATER}, weeks old, so nothing "
                f"else brings it back into scope."
            )
            assert row["cost_usd"] == pytest.approx(grain_cost, abs=1e-9), (
                f"B2: the Rollup's cost must equal the summed Message cost after the second "
                f"run — rollup cost_usd={row['cost_usd']}, grain={grain_cost}."
            )
            assert grain_cost > 0, (
                f"fixture guard: the two Messages must be priced, or the cost comparison "
                f"above is 0.0 == 0.0 — SUM(cost_usd)={grain_cost} for sess-cli-append."
            )

    def test_the_run_started_at_capture_precedes_the_collect_call_in_source(self) -> None:
        """A fast diagnostic companion to the two end-to-end tests above, not a
        replacement for them.

        When the ordering breaks, the end-to-end tests report "0 Rollups against a
        non-empty grain" — true, alarming, and one inference away from the cause.
        This one names the cause outright: the `run_started_at` assignment moved below
        `collect(...)`. It scans `_cmd_collect`'s source with STRING and COMMENT tokens
        stripped (`tests/_codescan.py`), so the prose in this module and in `cli.py`
        that must quote both names cannot satisfy or break it.
        """
        code = code_only(inspect.getsource(cli._cmd_collect))

        assert code.count("run_started_at =") == 1, (
            f"the scan is anchored on a single `run_started_at =` assignment in "
            f"_cmd_collect's code; found {code.count('run_started_at =')}. If the capture "
            f"was renamed or split, re-anchor this test — do not delete it: §2's ordering "
            f"constraint is what the whole recompute window rests on."
        )
        assert code.count("= collect (") == 1, (
            f"the scan is anchored on a single `… = collect(…)` call in _cmd_collect's code; "
            f"found {code.count('= collect (')}. Re-anchor rather than drop the check."
        )

        capture_at = code.index("run_started_at =")
        collect_at = code.index("= collect (")
        assert capture_at < collect_at, (
            f"§2 ordering constraint: `run_started_at` must be captured BEFORE ingest "
            f"begins, never after — the assignment is at character {capture_at} of "
            f"_cmd_collect's stripped source and the collect(...) call at {collect_at}. "
            f"Captured afterwards, the window is later than every ingested_at the run just "
            f"stamped, `recent.ingested_at >= :since` matches nothing, and no Rollup is "
            f"written for anything this run ingested."
        )
