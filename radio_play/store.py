"""Disk-backed store for closed script lines, effect marks and timing receipts.

Keeping every closed line in RAM would make the process footprint grow with
the number of backlogged sentences, which the task explicitly forbids once
the chunk size and maximum line length are fixed.  Completed lines are
therefore spooled to a local SQLite database; only the current line's text
lives in parser memory and claim queries ever load a single row.

Sound-effect cue points (``<mark name="..."/>``) travel with their line into
``marks``.  Synthesis timing receipts are streamed in one line at a time and
staged in ``timing_stage``; each line's aligned result is written as soon as
its duration receipt arrives.  A re-record writes a separate ``open`` timing
version, so readers keep answering from the last committed version until the
new stream finishes; an aborted stream simply drops its version.  All of
these are fixed-size SQLite rows, so memory stays bounded no matter how many
sentences are pending.

All access is serialised by the owning :class:`~radio_play.session.Session`
lock, and the conditional ``UPDATE ... WHERE delivered = 0`` makes a
duplicate delivery impossible even at the SQL level.
"""

from __future__ import annotations

import bisect
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable, Optional

__all__ = ["LineStore", "align_marks"]


def align_marks(
    text: str,
    marks: list[tuple[str, int]],
    words: list[tuple[int, int, int]],
    duration_ms: int,
) -> list[dict[str, Any]]:
    """Map character-offset marks onto speech time.

    ``marks`` are ``(name, char_offset)`` cue points in the decoded line text.
    ``words`` are ``(start_byte, end_byte, time_ms)`` in text order, using
    **[start, end) UTF-8 byte offsets** into ``text``.

    A mark at character index ``c`` sits at the corresponding byte offset.  If
    that byte lies inside a word's half-open ``[start, end)`` range, the mark
    takes that word's time.  Otherwise (between words, exactly at a word's end,
    or past the last word) it takes the *next* word's time; with no next word
    it takes the line duration (``duration_ms``).
    """
    # Character index -> UTF-8 byte offset, incl. the one-past-the-end slot.
    byte_at = [0] * (len(text) + 1)
    running = 0
    for i, ch in enumerate(text):
        byte_at[i] = running
        running += len(ch.encode("utf-8"))
    byte_at[len(text)] = running

    starts = [w[0] for w in words]
    aligned: list[dict[str, Any]] = []
    for name, char_offset in marks:
        pos = byte_at[char_offset]
        time_ms = duration_ms
        for start, end, t in words:
            if start <= pos < end:
                time_ms = t
                break
        else:
            nxt = bisect.bisect_left(starts, pos)
            if nxt < len(words):
                time_ms = words[nxt][2]
        aligned.append({"name": name, "offset": char_offset, "time": time_ms})
    return aligned


def _decode_marks(raw: Optional[str]) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


class LineStore:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # Bounded cache; the workload is point queries / ordered scans.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA cache_size=-2048")  # ~2 MiB page cache
        self.conn.execute("PRAGMA temp_store=FILE")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._create_schema()

    def _create_schema(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS lines (
                seq          INTEGER PRIMARY KEY,
                role         TEXT NOT NULL,
                text         TEXT NOT NULL,
                delivered    INTEGER NOT NULL DEFAULT 0,
                voice        TEXT,
                delivered_at REAL,
                created_at   REAL NOT NULL,
                marks        TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_lines_pending
                ON lines(delivered, seq);
            CREATE INDEX IF NOT EXISTS idx_lines_role
                ON lines(role, seq);

            -- Staged Amazon Polly word marks for the current upload, one row
            -- per (line, word index).  Cleared after each line's duration.
            CREATE TABLE IF NOT EXISTS timing_stage (
                seq       INTEGER NOT NULL,
                idx       INTEGER NOT NULL,
                start_b   INTEGER NOT NULL,
                end_b     INTEGER NOT NULL,
                value     TEXT NOT NULL,
                time_ms   INTEGER NOT NULL,
                PRIMARY KEY (seq, idx)
            );

            -- Timing published per line.  A first recording's line is written
            -- here as soon as its duration receipt arrives, so it is
            -- queryable immediately.  A re-recorded line waits in
            -- timing_pending until its whole stream finishes successfully.
            CREATE TABLE IF NOT EXISTS timing_current (
                seq         INTEGER PRIMARY KEY,
                data        TEXT NOT NULL,
                duration_ms INTEGER NOT NULL,
                stream_id   TEXT,
                version     INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS timing_pending (
                upload      TEXT NOT NULL,
                seq         INTEGER NOT NULL,
                data        TEXT NOT NULL,
                duration_ms INTEGER NOT NULL,
                stream_id   TEXT,
                version     INTEGER NOT NULL,
                PRIMARY KEY (upload, seq)
            );

            -- Undo log for first-record lines published by an unfinished
            -- upload.  If that upload errors out, the snapshot (if any) is
            -- restored and rows it created are deleted, so only this
            -- submission's effects are reversed.  Fixed-size rows: memory
            -- does not grow with backlog.
            CREATE TABLE IF NOT EXISTS timing_undo (
                upload       TEXT NOT NULL,
                seq          INTEGER NOT NULL,
                had_old      INTEGER NOT NULL,
                old_data     TEXT,
                old_duration INTEGER,
                old_stream   TEXT,
                old_version  INTEGER,
                PRIMARY KEY (upload, seq)
            );
            """
        )
        # Older spools predate the marks column; add it in place.
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(lines)")}
        if "marks" not in cols:
            self.conn.execute("ALTER TABLE lines ADD COLUMN marks TEXT")
        self.conn.commit()

    # -- writes -------------------------------------------------------------

    def insert_closed_line(
        self,
        seq: int,
        role: str,
        text: str,
        marks: Optional[list[tuple[str, int]]] = None,
    ) -> None:
        payload = (
            json.dumps([{"name": n, "offset": o} for n, o in marks],
                       ensure_ascii=False, separators=(",", ":"))
            if marks else None
        )
        self.conn.execute(
            "INSERT INTO lines(seq, role, text, delivered, created_at, marks) "
            "VALUES (?, ?, ?, 0, ?, ?)",
            (seq, role, text, time.time(), payload),
        )
        self.conn.commit()

    def mark_delivered(self, seq: int, voice: str) -> bool:
        """Atomically mark a line delivered.  Returns False if already sent."""
        cur = self.conn.execute(
            "UPDATE lines SET delivered = 1, voice = ?, delivered_at = ? "
            "WHERE seq = ? AND delivered = 0",
            (voice, time.time(), seq),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def insert_staged_tokens(
        self, seq: int, tokens: list[tuple[int, int, int, str, int]]
    ) -> None:
        """Stage word marks for the current upload (idempotent on re-send)."""
        if not tokens:
            return
        self.conn.executemany(
            "INSERT OR IGNORE INTO timing_stage"
            "(seq, idx, start_b, end_b, value, time_ms) VALUES (?, ?, ?, ?, ?, ?)",
            [(seq, idx, s, e, v, t) for idx, s, e, v, t in tokens],
        )
        self.conn.commit()

    def reset(self) -> None:
        self.conn.execute("DELETE FROM lines")
        self.reset_timing()
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.close()
        except sqlite3.Error:
            pass

    # -- reads --------------------------------------------------------------

    def get_line(self, seq: int) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT seq, role, text, delivered, voice, delivered_at, marks "
            "FROM lines WHERE seq = ?",
            (seq,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["marks"] = _decode_marks(result.get("marks"))
        return result

    def earliest_claimable(
        self, determined_roles: Iterable[str]
    ) -> Optional[dict[str, Any]]:
        """Earliest closed, undelivered line whose role is settled."""
        roles = list(determined_roles)
        if not roles:
            return None
        placeholders = ",".join("?" for _ in roles)
        row = self.conn.execute(
            f"SELECT seq, role, text, marks FROM lines "
            f"WHERE delivered = 0 AND role IN ({placeholders}) "
            f"ORDER BY seq ASC LIMIT 1",
            roles,
        ).fetchone()
        return dict(row) if row else None

    def list_lines(
        self,
        status: str = "all",
        after_seq: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 1000))
        sql = (
            "SELECT seq, role, text, delivered, voice, delivered_at, marks "
            "FROM lines WHERE seq > ?"
        )
        params: list[Any] = [int(after_seq)]
        if status == "pending":
            sql += " AND delivered = 0"
        elif status == "delivered":
            sql += " AND delivered = 1"
        sql += " ORDER BY seq ASC LIMIT ?"
        params.append(limit)
        rows = [dict(r) for r in self.conn.execute(sql, params).fetchall()]
        for row in rows:
            row["marks"] = _decode_marks(row.get("marks"))
        return rows

    def counts(self) -> dict[str, int]:
        row = self.conn.execute(
            "SELECT COUNT(*) AS total, "
            "COALESCE(SUM(delivered), 0) AS delivered FROM lines"
        ).fetchone()
        return {"closed": int(row["total"]), "delivered": int(row["delivered"])}

    def counts_by_role(self) -> dict[str, dict[str, int]]:
        rows = self.conn.execute(
            "SELECT role, COUNT(*) AS total, "
            "COALESCE(SUM(delivered), 0) AS delivered "
            "FROM lines GROUP BY role"
        ).fetchall()
        return {
            r["role"]: {"line_count": int(r["total"]),
                        "delivered_count": int(r["delivered"])}
            for r in rows
        }

    def max_seq(self) -> int:
        row = self.conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM lines"
        ).fetchone()
        return int(row["m"])

    def delivered_locks(self) -> dict[str, str]:
        """Recover frozen role voices from already-delivered lines.

        The service invariant guarantees all delivered lines of one role
        used the same (locked) voice.
        """
        rows = self.conn.execute(
            "SELECT role, voice FROM lines "
            "WHERE delivered = 1 AND voice IS NOT NULL "
            "GROUP BY role"
        ).fetchall()
        return {r["role"]: r["voice"] for r in rows}

    # -- timing reads -------------------------------------------------------

    def staged_words(self, seq: int) -> list[tuple[int, int, str, int]]:
        rows = self.conn.execute(
            "SELECT start_b, end_b, value, time_ms FROM timing_stage "
            "WHERE seq = ? ORDER BY idx ASC",
            (seq,),
        ).fetchall()
        return [(r["start_b"], r["end_b"], r["value"], r["time_ms"]) for r in rows]

    def clear_stage(self) -> None:
        self.conn.execute("DELETE FROM timing_stage")
        self.conn.commit()

    def line_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS n FROM lines").fetchone()
        return int(row["n"])

    def next_version(self) -> int:
        """Monotonic timing-stream version tag (diagnostics only)."""
        row = self.conn.execute(
            "SELECT COALESCE(MAX(version), 0) + 1 AS v FROM timing_current"
        ).fetchone()
        return int(row["v"])

    def snapshot_line(self, seq: int) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT seq, data, duration_ms, stream_id, version "
            "FROM timing_current WHERE seq = ?", (seq,)
        ).fetchone()
        return dict(row) if row else None

    def put_line_timing(
        self, upload: str, seq: int, data: dict[str, Any], duration_ms: int,
        stream_id: str, version: int, *, pending: bool,
    ) -> None:
        """Publish or stage one line's timing.

        A first recording is written to ``timing_current`` immediately and an
        undo entry is recorded (a snapshot of the prior row, normally none).
        A re-record goes to ``timing_pending`` and becomes visible only when
        :meth:`publish_pending` runs at the stream's successful end.
        """
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        if pending:
            self.conn.execute(
                "INSERT OR REPLACE INTO timing_pending"
                "(upload, seq, data, duration_ms, stream_id, version) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (upload, seq, payload, int(duration_ms), stream_id,
                 int(version)),
            )
        else:
            old = self.snapshot_line(seq)
            if old is not None:
                self.conn.execute(
                    "INSERT OR REPLACE INTO timing_undo"
                    "(upload, seq, had_old, old_data, old_duration, "
                    " old_stream, old_version) VALUES (?, ?, 1, ?, ?, ?, ?)",
                    (upload, seq, old["data"], old["duration_ms"],
                     old["stream_id"], old["version"]),
                )
            else:
                self.conn.execute(
                    "INSERT OR IGNORE INTO timing_undo"
                    "(upload, seq, had_old) VALUES (?, ?, 0)",
                    (upload, seq),
                )
            self.conn.execute(
                "INSERT OR REPLACE INTO timing_current"
                "(seq, data, duration_ms, stream_id, version) "
                "VALUES (?, ?, ?, ?, ?)",
                (seq, payload, int(duration_ms), stream_id, int(version)),
            )
        self.conn.commit()

    def has_timing(self, seq: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM timing_current WHERE seq = ?", (seq,)
        ).fetchone()
        return row is not None

    def publish_pending(self, upload: str) -> int:
        """Atomically move this stream's staging rows into the live table."""
        cur = self.conn.execute(
            "INSERT OR REPLACE INTO timing_current"
            "(seq, data, duration_ms, stream_id, version) "
            "SELECT seq, data, duration_ms, stream_id, version "
            "FROM timing_pending WHERE upload = ? "
            "ORDER BY seq ASC",
            (upload,),
        )
        moved = cur.rowcount
        self.conn.execute(
            "DELETE FROM timing_pending WHERE upload = ?", (upload,))
        self.conn.execute(
            "DELETE FROM timing_undo WHERE upload = ?", (upload,))
        self.conn.commit()
        return moved

    def rollback_upload(self, upload: str) -> int:
        """Undo every live change this upload made; drop its staged rows.

        Returns the number of live rows that were reverted.
        """
        reverted = 0
        rows = self.conn.execute(
            "SELECT seq, had_old, old_data, old_duration, old_stream, "
            "old_version FROM timing_undo WHERE upload = ? ORDER BY seq DESC",
            (upload,),
        ).fetchall()
        for row in rows:
            seq = int(row["seq"])
            if int(row["had_old"]):
                self.conn.execute(
                    "UPDATE timing_current SET data = ?, duration_ms = ?, "
                    "stream_id = ?, version = ? WHERE seq = ?",
                    (row["old_data"], row["old_duration"], row["old_stream"],
                     row["old_version"], seq),
                )
            else:
                self.conn.execute(
                    "DELETE FROM timing_current WHERE seq = ?", (seq,))
            reverted += 1
        self.conn.execute(
            "DELETE FROM timing_undo WHERE upload = ?", (upload,))
        self.conn.execute(
            "DELETE FROM timing_pending WHERE upload = ?", (upload,))
        self.conn.commit()
        return reverted

    def clear_upload_state(self) -> None:
        """Drop all staged/undo rows (used by reset)."""
        self.conn.execute("DELETE FROM timing_pending")
        self.conn.execute("DELETE FROM timing_undo")
        self.conn.commit()

    def timing_line(self, seq: int) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT data FROM timing_current WHERE seq = ?", (seq,)
        ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["data"])
        except (TypeError, ValueError):  # pragma: no cover - defensive
            return None
        return data if isinstance(data, dict) else None

    def timed_prefix(self, seq: int) -> Optional[int]:
        """Sum of durations of lines 1..seq-1 if all of them have timing.

        Returns ``None`` when any earlier line is still untimed (so the
        whole-play offset of ``seq`` is not yet knowable).
        """
        rows = self.conn.execute(
            "SELECT seq, duration_ms FROM timing_current "
            "WHERE seq < ? ORDER BY seq ASC",
            (seq,),
        ).fetchall()
        if len(rows) != seq - 1:
            return None
        total = 0
        expected = 1
        for row in rows:
            if int(row["seq"]) != expected:
                return None
            total += int(row["duration_ms"])
            expected += 1
        return total

    def timing_line_count(self) -> int:
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM timing_current").fetchone()
        return int(row["n"])

    def timing_complete(self) -> tuple[bool, Optional[int]]:
        """(every line has timing, whole-play duration or None)."""
        total = self.line_count()
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(duration_ms), 0) AS d "
            "FROM timing_current"
        ).fetchone()
        if int(row["n"]) != total or total == 0:
            return (total == 0, 0 if total == 0 else None)
        return True, int(row["d"])

    def reset_timing(self) -> None:
        self.conn.execute("DELETE FROM timing_stage")
        self.conn.execute("DELETE FROM timing_current")
        self.conn.execute("DELETE FROM timing_pending")
        self.conn.execute("DELETE FROM timing_undo")
        self.conn.commit()
