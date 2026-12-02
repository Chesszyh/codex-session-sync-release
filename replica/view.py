"""Local normalized history and the durable, read-only viewer change feed."""
import json
import os
import sqlite3
from pathlib import Path

from .store import encode


def session_key(home, thread):
    return encode([home, thread]).decode()


class View:
    def __init__(self, root, readonly=False):
        path = Path(root).resolve() / "view.sqlite"
        self.db = sqlite3.connect(path.as_uri() + ("?mode=ro" if readonly else ""), uri=True, timeout=30)
        self.db.row_factory = sqlite3.Row
        if readonly:
            return
        os.chmod(path, 0o600)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS decoded(
          generation TEXT PRIMARY KEY,end INTEGER NOT NULL,next_ordinal INTEGER NOT NULL,records INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS events(
          generation TEXT NOT NULL,start INTEGER NOT NULL,end INTEGER NOT NULL,payload TEXT NOT NULL,
          PRIMARY KEY(generation,end));
        CREATE TABLE IF NOT EXISTS issues(
          generation TEXT NOT NULL,end INTEGER NOT NULL,kind TEXT NOT NULL,
          PRIMARY KEY(generation,end,kind));
        CREATE TABLE IF NOT EXISTS thread_versions(session TEXT PRIMARY KEY,version TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS entities(
          key TEXT PRIMARY KEY,kind TEXT NOT NULL,session TEXT NOT NULL,data TEXT NOT NULL,seq INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS entities_session ON entities(session,kind);
        CREATE TABLE IF NOT EXISTS journal(
          seq INTEGER PRIMARY KEY AUTOINCREMENT,key TEXT NOT NULL,kind TEXT NOT NULL,
          session TEXT NOT NULL,data TEXT);
        CREATE INDEX IF NOT EXISTS journal_key ON journal(key,seq);
        CREATE INDEX IF NOT EXISTS journal_session ON journal(session,seq);
        """)
        if not self.directory_table_exists("directory_heads"):
            self.db.execute("BEGIN IMMEDIATE")
            with self.db:
                if not self.directory_table_exists("directory_journal"):
                    self.db.execute("CREATE TABLE directory_journal(seq INTEGER PRIMARY KEY,key TEXT NOT NULL)")
                    # The old kind index can backfill directory entries without scanning the body rows.
                    self.db.execute("""INSERT INTO directory_journal
                        SELECT seq,key FROM journal WHERE kind IN ('thread','host')""")
                self.db.execute("CREATE TABLE IF NOT EXISTS directory_heads(key TEXT PRIMARY KEY,seq INTEGER NOT NULL)")
                self.db.execute("""INSERT OR REPLACE INTO directory_heads
                    SELECT key,max(seq) FROM directory_journal GROUP BY key""")
                self.db.execute("DROP TRIGGER IF EXISTS append_directory_change")
                self.db.execute("""CREATE TRIGGER append_directory_change
                    AFTER INSERT ON journal WHEN NEW.kind IN ('thread','host')
                    BEGIN
                      INSERT INTO directory_journal VALUES (NEW.seq,NEW.key);
                      INSERT INTO directory_heads VALUES (NEW.key,NEW.seq)
                        ON CONFLICT(key) DO UPDATE SET seq=excluded.seq;
                    END""")

    def directory_table_exists(self, name):
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    def close(self):
        self.db.close()

    def set_entity(self, key, kind, session, value):
        data = encode(value).decode()
        previous = self.db.execute("SELECT data FROM entities WHERE key=?", (key,)).fetchone()
        if previous and previous[0] == data:
            return
        seq = self.db.execute("INSERT INTO journal(key,kind,session,data) VALUES (?,?,?,?)", (key, kind, session, data)).lastrowid
        self.db.execute("INSERT INTO entities VALUES (?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET data=excluded.data,seq=excluded.seq", (key, kind, session, data, seq))

    def delete_entity(self, key):
        row = self.db.execute("SELECT kind,session FROM entities WHERE key=?", (key,)).fetchone()
        if row:
            self.db.execute("INSERT INTO journal(key,kind,session,data) VALUES (?,?,?,NULL)", (key, row["kind"], row["session"]))
            self.db.execute("DELETE FROM entities WHERE key=?", (key,))

    def seq(self):
        return self.db.execute("SELECT coalesce(max(seq),0) FROM journal").fetchone()[0]

    def feed(self, after=0, limit=100, snapshot=None, scope=None):
        self.db.execute("BEGIN")
        try:
            latest = self.seq()
            maximum = latest if snapshot is None else min(snapshot, latest)
            directory = scope == "directory" and self.directory_table_exists("directory_journal")
            source = "directory_journal" if directory else "journal"
            bounds = f"FROM {source} j WHERE j.seq>? AND j.seq<=?"
            if scope == "directory" and not directory:
                bounds += " AND j.kind IN ('thread','host')"
            if snapshot is not None:
                bounds += " AND j.seq=(SELECT max(p.seq) FROM journal p WHERE p.key=j.key AND p.seq<=?)"
            args = (after, maximum, maximum, limit) if snapshot is not None else (after, maximum, limit)
            if directory and snapshot is not None and self.directory_table_exists("directory_heads"):
                if maximum == latest:
                    page = "SELECT seq FROM directory_heads WHERE seq>? ORDER BY seq LIMIT ?"
                    args = (after, limit)
                else:
                    # Only keys changed after the watermark need to consult journal history.
                    page = """SELECT d.seq FROM directory_heads h JOIN directory_journal d ON d.seq=
                        CASE WHEN h.seq<=? THEN h.seq ELSE
                            (SELECT max(p.seq) FROM journal p WHERE p.key=h.key AND p.seq<=?) END
                        WHERE d.seq>? ORDER BY d.seq LIMIT ?"""
                    args = (maximum, maximum, after, limit)
                query = f"SELECT * FROM journal WHERE seq IN ({page}) ORDER BY seq"
            elif scope == "directory":
                query = f"SELECT * FROM journal WHERE seq IN (SELECT j.seq {bounds} ORDER BY j.seq LIMIT ?) ORDER BY seq"
            else:
                query = f"SELECT j.* {bounds} ORDER BY j.seq LIMIT ?"
            rows, size = [], 0
            for row in self.db.execute(query, args):
                size += len(row["data"] or "")
                rows.append(row)
                if size >= 2 * 1024 * 1024:
                    break
            changes = [{"seq": str(row["seq"]), "key": row["key"], "kind": row["kind"], "session": row["session"],
                        "data": json.loads(row["data"]) if row["data"] is not None else None} for row in rows]
            cursor = rows[-1]["seq"] if rows else maximum
            return {"seq": str(maximum), "cursor": str(cursor), "changes": changes, "done": cursor >= maximum}
        finally:
            self.db.rollback()

    def threads(self):
        return [json.loads(row[0]) for row in self.db.execute("SELECT data FROM entities WHERE kind='thread'")]

    def read_version(self, session):
        return str(self.db.execute("SELECT coalesce(max(seq),0) FROM journal WHERE session=?", (session,)).fetchone()[0])

    def read_index(self, session, version=None):
        self.db.execute("BEGIN")
        try:
            current = self.read_version(session)
            if not self.db.execute("SELECT 1 FROM entities WHERE session=? AND kind='thread'", (session,)).fetchone():
                raise KeyError("session_not_found")
            if version == current:
                return {"version": current, "unchanged": True}
            # Previews exclude tool payloads and attachments; the body travels only on page requests.
            rows = self.db.execute("""SELECT json_extract(data,'$.turn') AS turn,
                json_extract(data,'$.position') AS position,
                json_extract(data,'$.item.type') AS type,
                CASE WHEN json_extract(data,'$.item.type') IN ('userMessage','agentMessage')
                  THEN substr(json_extract(data,'$.text'),1,600) ELSE '' END AS text,
                json_extract(data,'$.startedAtMs') AS startedAtMs,
                CASE WHEN json_extract(data,'$.item.type')='userMessage' THEN
                  (SELECT count(*) FROM json_each(data,'$.item.content')
                   WHERE json_extract(value,'$.type') IN ('image','localImage'))
                  ELSE 0 END AS imageCount
                FROM entities WHERE session=? AND kind='item'""", (session,))
            previews = [{"turn": r["turn"], "position": r["position"], "item": {"type": r["type"]},
                         "text": r["text"], "startedAtMs": r["startedAtMs"], "imageCount": r["imageCount"]} for r in rows]
            turns = [json.loads(r[0]) for r in self.db.execute("SELECT data FROM entities WHERE session=? AND kind='turn'", (session,))]
            return {"version": current, "previews": previews, "turns": turns}
        finally:
            self.db.rollback()

    def read_page(self, session, turn, after=-1, limit=60, version=None):
        self.db.execute("BEGIN")
        try:
            current = self.read_version(session)
            if version != current:
                return {"error": "session_changed", "version": current}
            rows = self.db.execute("""SELECT data FROM entities WHERE session=? AND kind='item'
                AND json_extract(data,'$.turn')=? AND json_extract(data,'$.position')>?
                ORDER BY json_extract(data,'$.position') LIMIT ?""", (session, turn, after, limit + 1))
            items, size, more = [], 0, False
            for row in rows:
                if len(items) >= limit or size >= 2 * 1024 * 1024:
                    more = True
                    break
                items.append(json.loads(row[0]))
                size += len(row[0])
            return {"version": current, "rows": items, "more": more}
        finally:
            self.db.rollback()

    def items(self, session, after=-1, limit=100):
        rows = self.db.execute("SELECT data FROM entities WHERE session=? AND kind='item' AND json_extract(data,'$.position')>? ORDER BY json_extract(data,'$.position') LIMIT ?", (session, after, limit))
        return [json.loads(row[0]) for row in rows]

    def status(self):
        return {"seq": str(self.seq()), "threads": self.db.execute("SELECT count(*) FROM entities WHERE kind='thread'").fetchone()[0],
                "items": self.db.execute("SELECT count(*) FROM entities WHERE kind='item'").fetchone()[0],
                "source_seq": dict(self.db.execute("SELECT key,value FROM state")).get("source_seq", "0")}
