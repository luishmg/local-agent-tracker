# Harness attribution lives in its own table, joined by time range

Harness attribution is stored as a `harness_windows` table — one row per
`(repo, commit)` with the time range over which that commit was HEAD — and joined to
`messages` by timestamp range at query time. The obvious alternative, denormalized
`pi_config_commit` / `ai_skills_commit` / `claude_config_commit` columns on `messages`,
was rejected.

Two facts decided it. First, **this schema has no migration mechanism**: `SCHEMA_VERSION = 1`
and `migrate()` is nothing but `CREATE TABLE IF NOT EXISTS`, with no `ALTER` path — the
`shipped_at` column was pre-added specifically to avoid ever migrating `messages`
(`tracker/db/schema.py:12`). Adding columns would mean building that machinery first and
rewriting 26,663 rows. A new table needs neither. Second, git history is **mutable**: three
ai-skills commits already have author ≠ committer date from rebases, and a rewrite changes
window boundaries. Rebuilding a ~113-row table is free; re-attributing every message row is
not.

## Consequences

- Attribution queries pay a range join (`m.ts_epoch_ms BETWEEN w.from_epoch_ms AND
  w.to_epoch_ms`) instead of reading a column. At this scale — hundreds of windows, tens of
  thousands of messages — that is not a cost worth a migration.
- The repo list is free to be configuration (`TRACKER_HARNESS_REPOS`) rather than three fixed
  column names, because nothing about the schema hardcodes which repos exist.
- Messages outside every window resolve to nothing, which is the correct answer for the 3,286
  rows (12.3% of the corpus) that predate the config repos' first commits. They carry an
  explicit no-window state and are excluded from harness comparisons — never assigned a
  commit that did not yet exist, following the same "flag it, never fabricate it" rule
  ADR-0004 applies to unknown pricing.
