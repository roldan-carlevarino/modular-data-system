"""Persistent calendar series and idempotent on-demand occurrences."""
from datetime import date, datetime, time, timedelta


_LOCK = 7_400_009


def migrate(cur):
    cur.execute("""
        CREATE TABLE IF NOT EXISTS calendar_recurrence (
            id SERIAL PRIMARY KEY,
            title TEXT NOT NULL,
            start_date DATE NOT NULL,
            end_date DATE,
            start_minute INTEGER NOT NULL CHECK (start_minute BETWEEN 0 AND 1439),
            duration_minutes INTEGER NOT NULL CHECK (duration_minutes BETWEEN 1 AND 1440),
            frequency TEXT NOT NULL CHECK (frequency IN ('daily', 'weekly', 'monthly', 'yearly')),
            interval_count INTEGER NOT NULL CHECK (interval_count > 0),
            weekdays INTEGER[] NOT NULL DEFAULT '{}',
            active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS calendar_recurrence_occurrence (
            recurrence_id INTEGER NOT NULL REFERENCES calendar_recurrence(id) ON DELETE CASCADE,
            occurrence_date DATE NOT NULL,
            item_id INTEGER REFERENCES calendar_item(id) ON DELETE SET NULL,
            PRIMARY KEY (recurrence_id, occurrence_date)
        )
    """)
    cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS calendar_recurrence_occurrence_item_idx "
                "ON calendar_recurrence_occurrence(item_id) WHERE item_id IS NOT NULL")
    cur.execute("""
        CREATE TABLE IF NOT EXISTS calendar_recurrence_revision (
            id SERIAL PRIMARY KEY,
            recurrence_id INTEGER NOT NULL REFERENCES calendar_recurrence(id) ON DELETE CASCADE,
            effective_date DATE NOT NULL,
            data JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS calendar_recurrence_revision_lookup_idx "
                "ON calendar_recurrence_revision(recurrence_id, effective_date DESC, id DESC)")


def lock(cur):
    cur.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK,))


def occurs_on(start, end, frequency, interval, weekdays, day):
    if day < start or (end is not None and day > end):
        return False
    if frequency == "daily":
        return (day - start).days % interval == 0
    if frequency == "weekly":
        start_week = start - timedelta(days=start.weekday())
        day_week = day - timedelta(days=day.weekday())
        return ((day_week - start_week).days // 7) % interval == 0 and day.weekday() in weekdays
    if frequency == "monthly":
        months = (day.year - start.year) * 12 + day.month - start.month
        return months % interval == 0 and day.day == start.day
    if frequency == "yearly":
        return (day.year - start.year) % interval == 0 and (day.month, day.day) == (start.month, start.day)
    raise ValueError(f"Unknown recurrence frequency: {frequency}")


def materialize_day(cur, day):
    """Create each occurrence at most once; a deleted occurrence remains deleted."""
    lock(cur)
    cur.execute("""
        SELECT r.id, r.title, r.start_date, r.end_date, r.start_minute, r.duration_minutes,
               r.frequency, r.interval_count, r.weekdays, rev.data
        FROM calendar_recurrence r
        LEFT JOIN LATERAL (
            SELECT data FROM calendar_recurrence_revision
            WHERE recurrence_id = r.id AND effective_date <= %s
            ORDER BY effective_date DESC, id DESC LIMIT 1
        ) rev ON TRUE
        WHERE r.active AND r.start_date <= %s
        ORDER BY r.id
    """, (day, day))
    for rid, title, start_date, end_date, start_minute, duration, freq, interval, weekdays, revision in cur.fetchall():
        if revision is not None:
            title = revision["title"]
            end_date = date.fromisoformat(revision["end_date"]) if revision["end_date"] else None
            start_minute = revision["start_minute"]
            duration = revision["duration_minutes"]
            freq, interval, weekdays = revision["frequency"], revision["interval_count"], revision["weekdays"]
        if not occurs_on(start_date, end_date, freq, interval, weekdays, day):
            continue
        cur.execute("""SELECT 1 FROM calendar_recurrence_occurrence
                       WHERE recurrence_id = %s AND occurrence_date = %s""", (rid, day))
        if cur.fetchone():
            continue
        start = datetime.combine(day, time.min) + timedelta(minutes=start_minute)
        end = start + timedelta(minutes=duration)
        slot_start = start.replace(minute=0)
        slot_end = slot_start + timedelta(hours=1)
        cur.execute("SELECT id FROM calendar_slot WHERE start_time = %s AND end_time = %s ORDER BY id LIMIT 1",
                    (slot_start, slot_end))
        slot = cur.fetchone()
        if slot:
            slot_id = slot[0]
        else:
            cur.execute("INSERT INTO calendar_slot (start_time, end_time) VALUES (%s, %s) RETURNING id",
                        (slot_start, slot_end))
            slot_id = cur.fetchone()[0]
        cur.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM calendar_item WHERE calendar_slot_id = %s",
                    (slot_id,))
        position = cur.fetchone()[0]
        cur.execute("""
            INSERT INTO calendar_item
                (calendar_slot_id, item_kind, title, position, duration_minutes, start_minute,
                 start_time, end_time, featured)
            VALUES (%s, 'note', %s, %s, %s, %s, %s, %s, FALSE) RETURNING id
        """, (slot_id, title, position, duration, start.minute, start, end))
        item_id = cur.fetchone()[0]
        cur.execute("""INSERT INTO calendar_recurrence_occurrence (recurrence_id, occurrence_date, item_id)
                       VALUES (%s, %s, %s)""", (rid, day, item_id))


def materialize_range(cur, start, end):
    day = start
    while day <= end:
        materialize_day(cur, day)
        day += timedelta(days=1)
