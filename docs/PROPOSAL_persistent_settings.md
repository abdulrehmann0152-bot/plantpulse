# Proposal: persistent monitor settings, a log index and a windowed query

Status: **a proposal only. Nothing in this package changes `core/db.py`.** It needs your decision before any code is written.

## Why

Today these settings last only for the browser session and reset when the page is reloaded:

- heat exchanger: heat-balance tolerance, instrument uncertainties, smoothing window, persistence, hysteresis, confidence, which notes mark a cleaning, the clean-U baseline;
- pump: watch and alarm levels, assumed water temperature, instrument uncertainties, NPSH required and margin, smoothing, persistence, hysteresis, confidence.

Only the heat exchanger's warning and alarm levels of U loss are stored (table `alert_settings`). A plant engineer who tunes the settings for a real exchanger has to repeat it every day, and the fleet overview cannot use the tuned values.

## What the code looks like today (read from `core/db.py`)

| Fact | Consequence |
|---|---|
| `operating_logs(id, equipment_id, logged_at TEXT, data TEXT)` has **no index** besides the primary key (PostgreSQL does not index foreign keys on its own). | Every `WHERE equipment_id = ?` scans the whole table, including other users' rows. |
| `list_logs` returns every reading of an equipment, with the JSON parsed. | A page reload moves and parses the full history. There is no way to ask for the last 90 days. |
| `add_logs_bulk` reads all stored `logged_at` values of the equipment to find duplicates. | The cost of an import grows with the history. |
| `alert_settings` has two numeric columns only. | It cannot hold the new settings. |

### Measured, not assumed (PostgreSQL 16, 20 equipment x 20,000 readings = 400,000 rows, local server, so no network time)

| Query | Now | With the proposed index |
|---|---|---|
| `list_logs` for one equipment (20,000 rows) | 79 ms | 50 ms |
| the timestamps only (what the duplicate check reads) | 22 ms | 5 ms |
| the last 90 days only (proposed windowed query) | not possible | **1 ms** |
| newest reading and count (for the fleet overview) | not possible | 2 ms |

The query plan changes from `Seq Scan` to `Index Only Scan`. The gain is modest today because 400,000 rows are still small, and it grows with the table. The windowed query matters most on a hosted database: it moves about 1% of the data of a full reload, and the network, not the server, is what a Streamlit Cloud page will feel.

## Proposed changes (all additive; nothing existing is altered or dropped)

```sql
-- 1. Settings, one row per equipment. JSON text so new settings never need a new migration.
CREATE TABLE IF NOT EXISTS monitor_settings (
    equipment_id INTEGER PRIMARY KEY REFERENCES equipment(id) ON DELETE CASCADE,
    settings TEXT NOT NULL,                  -- JSON, validated by the application, with a "v" version key, at most 4 KB
    updated_at TEXT NOT NULL);

-- 2. The index the log table never had (same statement on SQLite and PostgreSQL).
CREATE INDEX IF NOT EXISTS idx_logs_equipment_time ON operating_logs (equipment_id, logged_at);
```

Three small functions, all with the ownership check that `set_alert_settings` already uses (`_owns`):

```python
get_monitor_settings(user_id, equipment_id)          # {} when nothing is stored
set_monitor_settings(user_id, equipment_id, dict)    # validates ranges with the engine's own check_levels / limits, rejects unknown keys and more than 4 KB
list_logs_since(user_id, equipment_id, since_iso)    # WHERE equipment_id = ? AND logged_at >= ? ORDER BY logged_at
```

Optional, only if you want them: `log_summary(user_id, equipment_id)` returning the newest `logged_at` and the count (2 ms, for the fleet overview), and a table `alert_acks(equipment_id, episode_start, user_id, acked_at, note)` so that a person can acknowledge an alert episode.

## How the deployed database is migrated

`init_db()` already runs `CREATE TABLE IF NOT EXISTS` on start-up, so the same idiom does the migration: **push the code, restart, done**. No data is touched and nothing is locked for long. `CREATE INDEX` on PostgreSQL blocks writes to `operating_logs` while it builds (a few seconds at 400,000 rows); for a much larger table the index would be created once with `CREATE INDEX CONCURRENTLY` outside the application. The old code ignores the new table and index, so the deployed app and the new code can run side by side.

**Rollback:** `DROP TABLE monitor_settings; DROP INDEX idx_logs_equipment_time;`. Nothing else depends on them.

## Tests that would come with it (run on SQLite and on a real PostgreSQL 16)

1. `init_db()` twice is harmless; the table and the index exist afterwards (`sqlite_master`, `pg_indexes`).
2. Settings round trip; unknown keys, out-of-range values and more than 4 KB are refused with a clear message.
3. Another user cannot read or write the settings of your equipment; deleting the equipment deletes its settings.
4. `list_logs_since` returns exactly what filtering `list_logs` in Python would, including the boundary reading.
5. A before-and-after timing test on 100,000 rows, and `EXPLAIN` showing an index scan.
6. The existing suite (1,600+ tests) unchanged.

## What the application would do with it

The session-only settings panels would load the stored values and get a "Save these settings for this equipment" button; the fleet overview would use them; "Readings to use" would query only the window. If the table is missing (an older database that has not restarted yet) the panels fall back to the defaults and say so.

## Risks

- A bad settings JSON must never break the page: it is validated on write and on read, and unusable values fall back to the defaults with a visible note.
- Settings are per equipment, not per user: anyone who can open the equipment (today only its owner) shares them.
- `core/db.py` is the file you asked me never to touch. This is exactly why I am asking first.

## Decisions I need from you

1. Do you authorise a change to `core/db.py` limited to the items above? (Yes, all of it / only the index and the windowed query / no.)
2. Do you want alert acknowledgments (the optional table)?
3. Should settings be per equipment (proposed), or also have an account-wide default?
