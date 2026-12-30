"""게시된 업무별 배정 버전과 일회용 Slack 검토 창."""
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
from time import time
from typing import Iterator


class AssignmentStore:
    def __init__(self, path: Path, actor: str) -> None:
        self.path, self.actor = path, actor
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS job_forms (
                  ticket TEXT PRIMARY KEY, actor TEXT NOT NULL, viewer TEXT NOT NULL, expires REAL NOT NULL,
                  view_id TEXT, step TEXT NOT NULL, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS job_versions (
                  token TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES notion_publications(run_id),
                  actor TEXT NOT NULL, item INTEGER NOT NULL, version INTEGER NOT NULL,
                  member TEXT NOT NULL, plan TEXT NOT NULL, state TEXT NOT NULL, approved REAL NOT NULL,
                  channel TEXT, ts TEXT, sent REAL, reason TEXT, replied REAL, event_id TEXT,
                  UNIQUE(run_id,item,version));
                CREATE INDEX IF NOT EXISTS job_states ON job_versions(actor,state);
            """)

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=0.4)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE")
            yield db

    def published(self, run: str, target: str) -> dict[int, str]:
        with self.db() as db:
            return {int(r[0].split(":")[-1]): r[1] for r in db.execute("""
              SELECT e.effect_key,e.page_id FROM notion_publish_events e JOIN notion_publications p
              ON p.run_id=e.run_id AND e.approval_revision=p.approval_revision
              WHERE p.run_id=? AND p.state='SUCCEEDED' AND p.data_source_id=? AND p.actor=?
              AND e.event='NOTION_VERIFIED' AND e.page_id IS NOT NULL""", (run,target,self.actor))
                    if r[0].startswith(f"jp1:{run}:") and not r[0].endswith(":0")}

    def latest(self, run: str) -> dict[int, dict]:
        with self.db() as db:
            return {r["item"]: dict(r) for r in db.execute(
                "SELECT * FROM job_versions WHERE run_id=? AND actor=? ORDER BY version", (run,self.actor))}

    def form(self, ticket: str, viewer: str, step: str, data: dict) -> bool:
        with self.db() as db:
            db.execute("DELETE FROM job_forms WHERE expires<?", (time(),))
            return bool(db.execute("INSERT OR IGNORE INTO job_forms VALUES (?,?,?,?,NULL,?,?)",
                                   (ticket,self.actor,viewer,time()+900,step,json.dumps(data))).rowcount)

    def bind(self, ticket: str, vid: str) -> None:
        with self.db() as db:
            db.execute("UPDATE job_forms SET view_id=? WHERE ticket=? AND view_id IS NULL", (vid,ticket))

    def read(self, ticket: str, viewer: str, vid: str, step: str) -> dict | None:
        with self.db() as db:
            row = db.execute("""SELECT data FROM job_forms WHERE ticket=? AND viewer=? AND view_id=?
                              AND step=? AND actor=? AND expires>?""", (ticket,viewer,vid,step,self.actor,time())).fetchone()
            return json.loads(row[0]) if row else None

    def preview(self, ticket: str, data: dict) -> bool:
        with self.db() as db:
            return bool(db.execute("UPDATE job_forms SET data=?,step='job_confirm' WHERE ticket=? AND step='job_edit'",
                                   (json.dumps(data),ticket)).rowcount)

    def approve(self, ticket: str, data: dict) -> bool:
        with self.db() as db:
            if not db.execute("UPDATE job_forms SET step='done' WHERE ticket=? AND step='job_confirm' AND expires>?",
                              (ticket,time())).rowcount:
                return False
            row = db.execute("SELECT * FROM job_versions WHERE run_id=? AND item=? ORDER BY version DESC LIMIT 1",
                             (data['run'],data['item'])).fetchone()
            if (row and (row['actor'] != self.actor or row['state'] not in ('WAIT','REVIEW')
                         or row['state'] != data['before'])) or (row['version'] if row else 0) != data['version']:
                return False
            db.execute("INSERT INTO job_versions(token,run_id,actor,item,version,member,plan,state,approved) "
                       "VALUES(?,?,?,?,?,?,?,'QUEUED',?)", (ticket,data['run'],self.actor,data['item'],
                        data['version']+1,data['member'],json.dumps(data),time()))
            return True

    def recipient(self, token: str, member: str) -> dict | None:
        with self.db() as db:
            row = db.execute("""SELECT * FROM job_versions j WHERE token=? AND member=? AND actor=? AND state='WAIT'
                AND NOT EXISTS(SELECT 1 FROM job_versions n WHERE n.run_id=j.run_id AND n.item=j.item
                               AND n.version>j.version)""", (token,member,self.actor)).fetchone()
            return dict(row) if row else None

    def reply(self, token: str, member: str, reason: str | None) -> bool:
        with self.db() as db:
            return bool(db.execute("""UPDATE job_versions AS j SET state=?,reason=?,replied=?
              WHERE token=? AND member=? AND actor=? AND state='WAIT' AND NOT EXISTS(
                SELECT 1 FROM job_versions n WHERE n.run_id=j.run_id AND n.item=j.item AND n.version>j.version)""",
                ('REVIEWING' if reason else 'ACCEPTING',reason,time(),token,member,self.actor)).rowcount)

    def claim(self) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM job_versions WHERE actor=? AND state IN ('QUEUED','REVIEWING','ACCEPTING') "
                             "ORDER BY rowid LIMIT 1", (self.actor,)).fetchone()
            if not row:
                return None
            db.execute("UPDATE job_versions SET state='RUNNING' WHERE token=?", (row['token'],))
            return dict(row)

    def finish(self, token: str, status: str, channel: str | None = None, ts: str | None = None,
               event: str | None = None) -> None:
        with self.db() as db:
            db.execute("""UPDATE job_versions SET state=?,channel=coalesce(?,channel),ts=coalesce(?,ts),
                          sent=coalesce(?,sent),event_id=coalesce(?,event_id) WHERE token=? AND state='RUNNING'""",
                       (status,channel,ts,time() if ts else None,event,token))
