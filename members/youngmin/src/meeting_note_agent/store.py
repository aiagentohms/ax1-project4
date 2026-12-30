"""시스템 저장소(SQLite): 실행 상태 · 초안의 판 · 누름 기록 · Slack 접수 · 등록 대장 · 사람별 캘린더 · 할 일의 체크 · 현황판 캔버스 · 다시 보낸 알림 · 녹음. 실행 상태의 기준"""
from __future__ import annotations
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Callable

_OPEN = "status NOT IN ('REJECTED', 'FAILED', 'COMPENSATED')"
#: 현황에서 뺀 회의(runs.hidden_at)의 체크와 고침은 밖으로 옮기지 않는다. 지운 Notion 페이지에 켤 때마다 다시 쓰려 하기 때문이다.
_SHOWN = "run_id NOT IN (SELECT run_id FROM runs WHERE hidden_at IS NOT NULL)"
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    meeting_key   TEXT NOT NULL,
    status        TEXT NOT NULL,
    approver      TEXT,
    material      TEXT,
    draft_version TEXT,
    decision      TEXT,
    decided_at    TEXT,
    reason        TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    hidden_at     TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_run ON runs(meeting_key)
    WHERE {_OPEN};
CREATE TABLE IF NOT EXISTS drafts (
    run_id     TEXT NOT NULL REFERENCES runs(run_id),
    version    TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, version)
);
CREATE TABLE IF NOT EXISTS presses (
    press_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL REFERENCES runs(run_id),
    user       TEXT NOT NULL,
    action     TEXT NOT NULL,
    version    TEXT,
    result     TEXT NOT NULL,
    pressed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    event_id    TEXT PRIMARY KEY,
    received_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intakes (
    run_id      TEXT PRIMARY KEY REFERENCES runs(run_id),
    channel     TEXT NOT NULL,
    thread_ts   TEXT,
    file_name   TEXT NOT NULL,
    content     TEXT NOT NULL,
    intake_ts   TEXT,
    approval_ts TEXT,
    reminder_id TEXT,
    announced   TEXT,
    minutes_ts  TEXT
);
CREATE TABLE IF NOT EXISTS ledger (
    item_key    TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL REFERENCES runs(run_id),
    tool        TEXT NOT NULL,
    action      TEXT NOT NULL,
    state       TEXT NOT NULL,
    external_id TEXT,
    sent_at     TEXT NOT NULL,
    received_at TEXT
);
CREATE TABLE IF NOT EXISTS archives (
    run_id   TEXT PRIMARY KEY REFERENCES runs(run_id),
    file_id  TEXT NOT NULL,
    saved_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calendars (
    name        TEXT PRIMARY KEY,
    calendar_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS calendar_makers (
    name   TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id)
);
CREATE TABLE IF NOT EXISTS checks (
    check_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL REFERENCES runs(run_id),
    item_key   TEXT NOT NULL,
    user       TEXT NOT NULL,
    done       INTEGER NOT NULL,
    checked_at TEXT NOT NULL,
    copied_at  TEXT
);
CREATE TABLE IF NOT EXISTS canvases (
    channel   TEXT PRIMARY KEY,
    canvas_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reminders (
    reminder_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user        TEXT NOT NULL,
    item_keys   TEXT NOT NULL,
    run_id      TEXT,
    asked_by    TEXT,
    state       TEXT NOT NULL,
    place       TEXT,
    sent_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS changes (
    change_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL REFERENCES runs(run_id),
    item_key   TEXT NOT NULL,
    user       TEXT NOT NULL,
    owner      TEXT,
    due        TEXT,
    cancelled  INTEGER NOT NULL,
    was_owner  TEXT,
    changed_at TEXT NOT NULL,
    told_at    TEXT,
    copied_at  TEXT,
    moved_at   TEXT
);
CREATE TABLE IF NOT EXISTS recordings (
    run_id   TEXT PRIMARY KEY REFERENCES runs(run_id),
    path     TEXT NOT NULL,
    state    TEXT NOT NULL,
    asked_by TEXT,
    service  TEXT,
    job      TEXT,
    reason   TEXT,
    voices   TEXT
);
"""

_PRESS = {
    "transcribe": ("RECEIVED", "RECEIVED"),
    "open_accept": ("RECEIVED", "RECEIVED"),
    "accept": ("RECEIVED", "VALIDATED"),
    "decline": ("RECEIVED", "REJECTED"),
    "open_edit": ("WAITING_APPROVAL", "WAITING_APPROVAL"),
    "open_reject": ("WAITING_APPROVAL", "WAITING_APPROVAL"),
    "unchecked": ("WAITING_APPROVAL", "WAITING_APPROVAL"),
    "take_over": ("WAITING_APPROVAL", "WAITING_APPROVAL"),
    "approve": ("WAITING_APPROVAL", "EXECUTING"),
    "reject": ("WAITING_APPROVAL", "REJECTED"),
}


class AlreadyRunning(Exception):
    """같은 회의의 실행이 이미 진행 중이거나 등록이 끝났다."""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _dump(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False)


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.note: Callable[..., None] = lambda run_id, event, **facts: None
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript(_SCHEMA)
            #: CREATE TABLE IF NOT EXISTS 는 이미 있는 표에 칸을 더해 주지 않는다. 전부터 쓰던 저장소에는 여기서 더한다.
            if "minutes_ts" not in [c["name"] for c in db.execute("PRAGMA table_info(intakes)")]:
                db.execute("ALTER TABLE intakes ADD COLUMN minutes_ts TEXT")
            if "voices" not in [c["name"] for c in db.execute("PRAGMA table_info(recordings)")]:
                db.execute("ALTER TABLE recordings ADD COLUMN voices TEXT")
            if "hidden_at" not in [c["name"] for c in db.execute("PRAGMA table_info(runs)")]:
                db.execute("ALTER TABLE runs ADD COLUMN hidden_at TEXT")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def create_run(self, meeting_key: str, approver: str | None = None, material: dict | None = None, intake: dict | None = None, recording: dict | None = None) -> str:
        """실행을 하나 만들고 실행 ID 를 돌려준다. 같은 회의가 이미 진행 중이면 AlreadyRunning.

        재료(material)까지 있으면 VALIDATED, 없으면 [접수] 를 기다리는 RECEIVED 로 시작한다.
        """
        run_id = "r_" + uuid.uuid4().hex[:12]
        now, status = _now(), "VALIDATED" if material else "RECEIVED"
        try:
            with closing(self._connect()) as db, db:
                db.execute(
                    "INSERT INTO runs (run_id, meeting_key, status, approver, material, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (run_id, meeting_key, status, approver, _dump(material) if material else None, now, now),
                )
                if intake:
                    db.execute(
                        "INSERT INTO intakes (run_id, channel, thread_ts, file_name, content, intake_ts) VALUES (:run_id, :channel, :thread_ts, :file_name, :content, :intake_ts)",
                        {"run_id": run_id, "intake_ts": None, **intake},
                    )
                #: 녹음이면 접수 정보와 함께 적는다. 따로 적으면 그 사이에 꺼졌을 때 빈 전사본으로 보인다.
                if recording:
                    db.execute("INSERT INTO recordings (run_id, path, state) VALUES (:run_id, :path, :state)", {"run_id": run_id, **recording})
        except sqlite3.IntegrityError as e:
            raise AlreadyRunning(meeting_key) from e
        self.note(run_id, "status", status_to=status, meeting_key=meeting_key)
        return run_id

    def get_run(self, run_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def transition(self, run_id: str, expected: str, new: str, **changes) -> bool:
        """상태가 expected 일 때만 new 로 바꾼다. changes 는 함께 바꿀 다른 칸이다. 내가 바꿨으면 True."""
        with closing(self._connect()) as db, db:
            changed = self._transition(db, run_id, expected, new, changes)
        if changed:
            self.note(run_id, "status", status_from=expected, status_to=new)
        return changed

    @staticmethod
    def _transition(db: sqlite3.Connection, run_id: str, expected: str, new: str, changes: dict) -> bool:
        changes = {"status": new, "updated_at": _now(), **changes}
        columns = ", ".join(f"{name} = ?" for name in changes)
        cur = db.execute(f"UPDATE runs SET {columns} WHERE run_id = ? AND status = ?", (*changes.values(), run_id, expected))
        return cur.rowcount == 1

    def save_draft(self, run_id: str, version: str, draft: dict) -> None:
        """초안의 판을 얼려 두고, 지금 승인받을 판으로 표시한다."""
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO drafts VALUES (?, ?, ?, ?)", (run_id, version, _dump(draft), _now()))
            db.execute("UPDATE runs SET draft_version = ?, updated_at = ? WHERE run_id = ?", (version, _now(), run_id))

    def get_draft(self, run_id: str, version: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT content FROM drafts WHERE run_id = ? AND version = ?", (run_id, version)).fetchone()
        return json.loads(row["content"]) if row else None

    def press(
        self, run_id: str, user: str, action: str, version: str | None = None, *,
        allowed: bool | None = None, new_draft: tuple[str, dict] | None = None, **changes,
    ) -> str:
        """버튼 누름 하나를 판정하고 기록한다. 결과: applied / denied / already / stale.

        allowed 를 주지 않으면 그 실행의 승인자만 누를 수 있다. new_draft 는 사람이 고친 (판, 초안) 이다.
        """
        expected, new_status = _PRESS[action]
        if action in ("approve", "reject"):
            changes |= {"decision": action, "decided_at": _now()}
        if new_draft:
            changes["draft_version"] = new_draft[0]
        with closing(self._connect()) as db, db:
            run = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            if not (run["approver"] == user if allowed is None else allowed):
                result = "denied"
            elif run["status"] != expected:
                result = "already"
            elif run["draft_version"] != version:
                result = "stale"
            elif self._transition(db, run_id, expected, new_status, changes):
                result = "applied"
                if new_draft:
                    db.execute("INSERT OR IGNORE INTO drafts VALUES (?, ?, ?, ?)", (run_id, new_draft[0], _dump(new_draft[1]), _now()))
            else:
                result = "already"
            db.execute(
                "INSERT INTO presses (run_id, user, action, version, result, pressed_at) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, user, action, version, result, _now()),
            )
        self.note(run_id, "press", actor=user, action=action, result=result, version=version, edits=new_draft and new_draft[1].get("edits"))
        if result == "applied" and new_status != expected:
            self.note(run_id, "status", status_from=expected, status_to=new_status)
        return result

    def presses(self, run_id: str) -> list[dict]:
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute("SELECT * FROM presses WHERE run_id = ? ORDER BY press_id", (run_id,))]

    def unfinished(self) -> list[str]:
        """그래프를 이어서 돌려야 하는 실행. 접수 대기와 승인 대기는 사람을 기다리는 중이므로 뺀다."""
        with closing(self._connect()) as db:
            return [r["run_id"] for r in db.execute("SELECT run_id FROM runs WHERE status IN ('VALIDATED', 'EXECUTING', 'COMPENSATING') ORDER BY created_at")]

    #: ── 여기부터 3단계(Slack 문)에서 더한 것 ──

    def new_event(self, event_id: str) -> bool:
        """처음 받은 이벤트면 적어 두고 True. 이미 받은 것이면 False."""
        with closing(self._connect()) as db, db:
            return db.execute("INSERT OR IGNORE INTO events VALUES (?, ?)", (event_id, _now())).rowcount == 1

    def get_intake(self, run_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM intakes WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def update_intake(self, run_id: str, **changes) -> None:
        columns = ", ".join(f"{name} = ?" for name in changes)
        with closing(self._connect()) as db, db:
            db.execute(f"UPDATE intakes SET {columns} WHERE run_id = ?", (*changes.values(), run_id))

    def open_run(self, meeting_key: str) -> dict | None:
        """이 회의 키로 진행 중이거나 등록이 끝난 실행."""
        with closing(self._connect()) as db:
            row = db.execute(f"SELECT * FROM runs WHERE meeting_key = ? AND {_OPEN}", (meeting_key,)).fetchone()
        return dict(row) if row else None

    def same_meeting(self, title: str, date: str) -> bool:
        """제목과 날짜가 같은 회의가 진행 중이거나 등록이 끝났는가."""
        query = f"SELECT 1 FROM runs WHERE material ->> '$.meeting.title' = ? AND material ->> '$.meeting.date' = ? AND {_OPEN}"
        with closing(self._connect()) as db:
            return db.execute(query, (title, date)).fetchone() is not None

    def known_roles(self) -> dict[str, str]:
        """등록이 끝난 회의에서 이름마다 마지막으로 적은 역할."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT material FROM runs WHERE status = 'SUCCEEDED' ORDER BY created_at").fetchall()
        return {a["name"]: a["role"] for r in rows for a in json.loads(r["material"])["meeting"]["attendees"]}

    def known_contacts(self) -> dict[str, str]:
        """등록이 끝난 회의에서 이름마다 마지막으로 고른 사람 (멤버 ID · '외부' · 'Slack 을 쓰지 않음'). 전사본의 이름과 초안의 이름을 모두 찾는다."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT material FROM runs WHERE status = 'SUCCEEDED' ORDER BY created_at").fetchall()
        return {name: contact for r in rows for part in ("contacts", "links") for name, contact in json.loads(r["material"]).get(part, {}).items()}

    def known_names(self) -> dict[str, str | None]:
        """등록이 끝난 회의에 적힌 이름과 그때 고른 사람. 최근에 접수한 회의의 이름이 앞이다."""
        with closing(self._connect()) as db:
            #: 시각은 초까지만 적는다. 같은 초에 접수한 것은 나중에 넣은 줄(rowid)이 앞이다.
            rows = db.execute("SELECT material FROM runs WHERE status = 'SUCCEEDED' ORDER BY created_at DESC, rowid DESC").fetchall()
        names: dict[str, str | None] = {}
        for m in (json.loads(r["material"]) for r in rows):
            for name in [a["name"] for a in m["meeting"]["attendees"]] + m.get("absent_recipients", []):
                #: setdefault 는 이미 있는 이름을 건드리지 않는다. 그래서 가장 최근 것이 남는다.
                names.setdefault(name, m.get("contacts", {}).get(name))
        return names

    def unannounced(self) -> list[str]:
        """지금 상태를 아직 Slack 에 알리지 못한 실행. 알리기 직전에 꺼진 것들이다."""
        with closing(self._connect()) as db:
            return [r["run_id"] for r in db.execute("SELECT run_id FROM runs JOIN intakes USING (run_id) WHERE announced IS NOT status ORDER BY runs.created_at")]


    def ledger_begin(self, run_id: str, item_key: str, tool: str, action: str) -> tuple[bool, dict]:
        """보내기 전에 적는다. (처음 적는 줄인가, 그 줄) 을 돌려준다."""
        with closing(self._connect()) as db, db:
            first = db.execute(
                "INSERT OR IGNORE INTO ledger (item_key, run_id, tool, action, state, sent_at) VALUES (?, ?, ?, ?, 'sending', ?)",
                (item_key, run_id, tool, action, _now()),
            ).rowcount == 1
            return first, dict(db.execute("SELECT * FROM ledger WHERE item_key = ?", (item_key,)).fetchone())

    def ledger_end(self, item_key: str, state: str, external_id: str | None = None) -> None:
        """답을 받은 뒤(또는 받지 못한 채로) 결과를 적는다."""
        with closing(self._connect()) as db, db:
            db.execute("UPDATE ledger SET state = ?, external_id = ?, received_at = ? WHERE item_key = ?", (state, external_id, _now(), item_key))

    def ledger(self, run_id: str) -> list[dict]:
        """이 실행의 대장. 보낸 순서대로."""
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute("SELECT * FROM ledger WHERE run_id = ? ORDER BY rowid", (run_id,))]

    def archive(self, run_id: str) -> str | None:
        """이 실행이 Drive 에 보관한 원본의 파일 ID."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT file_id FROM archives WHERE run_id = ?", (run_id,)).fetchone()
        return row["file_id"] if row else None

    def save_archive(self, run_id: str, file_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO archives VALUES (?, ?, ?)", (run_id, file_id, _now()))

    def calendar(self, name: str) -> str | None:
        """이 이름으로 만들어 둔 캘린더의 ID."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT calendar_id FROM calendars WHERE name = ?", (name,)).fetchone()
        return row["calendar_id"] if row else None

    def save_calendar(self, name: str, calendar_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO calendars VALUES (?, ?)", (name, calendar_id))

    def drop_calendar(self, name: str) -> None:
        """적어 둔 ID 를 잊는다. 사람이 Google 에서 그 캘린더를 지웠거나 되돌리면서 지웠을 때 쓴다."""
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM calendars WHERE name = ?", (name,))

    def making_calendar(self, name: str, run_id: str) -> None:
        """이 실행이 이 이름의 캘린더를 새로 만들려 한다."""
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO calendar_makers VALUES (?, ?)", (name, run_id))

    def made_calendars(self, run_id: str) -> list[str]:
        """이 실행이 만들었거나 만들려던 캘린더의 이름."""
        with closing(self._connect()) as db:
            return [r["name"] for r in db.execute("SELECT name FROM calendar_makers WHERE run_id = ? ORDER BY rowid", (run_id,))]

    #: ── 여기부터 6단계(완료 보고)에서 더한 것 ──
    #: checks 는 체크를 켜고 끌 때마다 한 줄씩 쌓는다. 고치지 않으므로 누가 언제 켜고 껐는지가 남고, 할 일의 지금 상태는 마지막 줄이다.
    #: copied_at 은 그 줄을 Notion 에 옮긴 시각이다. 비어 있으면 아직 옮기지 못한 것이다.

    def check(self, run_id: str, item_key: str, user: str, done: bool, seen: int = 0) -> bool:
        """할 일의 완료를 켜거나 끈다. 이미 그 상태거나, seen(마지막으로 본 고침) 뒤에 승인자가 또 고쳤으면 적지 않고 False."""
        #: 지금 상태를 보는 것과 적는 것을 문장 하나로 한다. 두 번 눌러도, 두 요청이 겹쳐도 한 줄만 남는다.
        query = """
            INSERT INTO checks (run_id, item_key, user, done, checked_at) SELECT :run_id, :item_key, :user, :done, :now
            WHERE :done != COALESCE((SELECT done FROM checks WHERE item_key = :item_key ORDER BY check_id DESC LIMIT 1), 0)
              AND :seen = COALESCE((SELECT MAX(change_id) FROM changes WHERE item_key = :item_key), 0)
        """
        with closing(self._connect()) as db, db:
            return db.execute(query, {"run_id": run_id, "item_key": item_key, "user": user, "done": int(done), "seen": seen, "now": _now()}).rowcount == 1

    def checks(self, run_id: str) -> dict[str, dict]:
        """이 실행의 할 일마다 마지막 체크. 한 번도 누르지 않은 할 일은 없다."""
        #: SQLite 는 MAX 와 함께 고른 다른 칸들을 그 최댓값이 있는 줄에서 가져온다 (https://www.sqlite.org/lang_select.html#bareagg).
        with closing(self._connect()) as db:
            rows = db.execute("SELECT *, MAX(check_id) FROM checks WHERE run_id = ? GROUP BY item_key", (run_id,)).fetchall()
        return {r["item_key"]: dict(r) for r in rows}

    def uncopied(self) -> list[dict]:
        """마지막 체크를 아직 Notion 에 옮기지 못한 할 일. 방금 누른 것부터."""
        #: 켰다가 바로 끈 것처럼 뒤의 줄이 있으면 앞의 줄은 옮기지 않는다. 마지막 상태만 맞으면 된다.
        query = f"SELECT * FROM (SELECT *, MAX(check_id) FROM checks GROUP BY item_key) WHERE copied_at IS NULL AND {_SHOWN} ORDER BY check_id DESC"
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(query)]

    def check_copied(self, check_id: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute("UPDATE checks SET copied_at = ? WHERE check_id = ?", (_now(), check_id))

    #: ── 여기부터 현황판(캔버스)에서 더한 것 ──

    def runs_in(self, *statuses: str, hidden: bool = False) -> list[dict]:
        """이 상태들에 있는 실행. 오래된 것부터. 현황에서 뺀 회의는 없고, hidden 이면 뺀 회의만 있다."""
        #: 현황판 · 홈 탭 · 60일 알림이 모두 이 함수로 회의를 고른다. 여기서 한 번 거르면 세 곳에서 함께 빠진다.
        #: 물음표의 수만 코드가 만들고 값은 따로 넘긴다. 값을 글로 이어 붙이지 않는다.
        with closing(self._connect()) as db:
            rows = db.execute(f"SELECT * FROM runs WHERE status IN ({', '.join('?' * len(statuses))}) AND (hidden_at IS NOT NULL) = ? ORDER BY created_at", (*statuses, hidden))
            return [dict(r) for r in rows]

    def hide(self, run_id: str, hidden: bool = True) -> bool:
        """등록이 끝난 회의를 현황에서 빼거나(hidden) 되돌린다. 기록은 지우지 않는다. 바뀌었으면 True."""
        query = "UPDATE runs SET hidden_at = ? WHERE run_id = ? AND status IN ('SUCCEEDED', 'MANUAL_REQUIRED') AND (hidden_at IS NOT NULL) != ?"
        with closing(self._connect()) as db, db:
            return db.execute(query, (_now() if hidden else None, run_id, hidden)).rowcount == 1

    def canvas(self, channel: str) -> str | None:
        """이 채널의 현황판으로 만든 캔버스의 ID."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT canvas_id FROM canvases WHERE channel = ?", (channel,)).fetchone()
        return row and row["canvas_id"]

    def save_canvas(self, channel: str, canvas_id: str | None) -> None:
        """None 이면 잊는다. 사람이 캔버스를 지웠을 때다."""
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM canvases WHERE channel = ?", (channel,))
            if canvas_id:
                db.execute("INSERT INTO canvases VALUES (?, ?)", (channel, canvas_id))

    #: ── 여기부터 다시 알리기에서 더한 것 ──
    #: reminders 는 등록한 뒤에 새로 보낸 DM 이다. item_keys 는 거기 실린 할 일들, asked_by 는 [다시 알리기] 나 [알리기] 를 누른 승인자다.
    #: run_id 는 누른 회의이고, 홈 탭에서 모든 회의의 일을 모아 보낸 것이면 "all" 이다 (followup.EVERY).
    #: asked_by 와 run_id 가 비어 있으면 오래 열려 있어 봇이 스스로 보낸 것이고, 여러 회의의 일이 섞일 수 있다.

    def begin_reminder(self, user: str, item_keys: list[str], run_id: str | None = None, asked_by: str | None = None) -> int | None:
        """보내기 전에 적고 번호를 돌려준다. 사람이 시킨 것(run_id 가 있음)이면 같은 할 일은 하루 한 번이고, 하나라도 겹치면 None."""
        #: 보는 것과 적는 것을 문장 하나로 한다. 버튼을 두 번 눌러도 하나만 통과한다. 거절당해 가지 않은 것(failed)은 세지 않는다.
        #: 회의가 아니라 할 일로 견준다. DM 의 [다시 알리기] 는 한 회의의 일을, 홈 탭의 [알리기] 는 여러 회의의 일을 한 통에 보내기 때문이다.
        #: json_each 는 JSON 목록을 한 값에 한 줄씩 편다 (https://www.sqlite.org/json1.html#jeach).
        query = """
            INSERT INTO reminders (user, item_keys, run_id, asked_by, state, sent_at) SELECT :user, :item_keys, :run_id, :asked_by, 'sending', :now
            WHERE :run_id IS NULL OR NOT EXISTS (
                SELECT 1 FROM reminders AS r, json_each(r.item_keys) AS told
                WHERE r.user = :user AND r.run_id IS NOT NULL AND r.state != 'failed' AND substr(r.sent_at, 1, 10) = substr(:now, 1, 10)
                  AND told.value IN (SELECT value FROM json_each(:item_keys))
            )
        """
        values = {"user": user, "item_keys": json.dumps(item_keys), "run_id": run_id, "asked_by": asked_by, "now": _now()}
        with closing(self._connect()) as db, db:
            cur = db.execute(query, values)
            return cur.lastrowid if cur.rowcount == 1 else None

    def end_reminder(self, reminder_id: int, state: str, place: str | None = None) -> None:
        """보낸 결과를 적는다. place 는 그 DM 의 자리(대화 ID/시각)로, 나중에 고칠 때 쓴다."""
        with closing(self._connect()) as db, db:
            db.execute("UPDATE reminders SET state = ?, place = ? WHERE reminder_id = ?", (state, place, reminder_id))

    def reminders(self) -> list[dict]:
        """다시 보낸 알림 가운데 가지 않은 것이 확실한 것을 뺀 전부. 오래된 것부터."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM reminders WHERE state != 'failed' ORDER BY reminder_id").fetchall()
        return [{**r, "item_keys": json.loads(r["item_keys"])} for r in map(dict, rows)]

    def change(self, run_id: str, item_key: str, user: str, now: dict, was_owner: str | None, seen: int) -> bool:
        """할 일을 now(담당자 · 기한 · 취소)로 고친다. 이미 끝난 일이거나, 창을 연 뒤에 누가 또 고쳤으면 적지 않고 False."""
        query = """
            INSERT INTO changes (run_id, item_key, user, owner, due, cancelled, was_owner, changed_at)
            SELECT :run_id, :item_key, :user, :owner, :due, :cancelled, :was_owner, :now
            WHERE COALESCE((SELECT done FROM checks WHERE item_key = :item_key ORDER BY check_id DESC LIMIT 1), 0) = 0
              AND :seen = COALESCE((SELECT MAX(change_id) FROM changes WHERE item_key = :item_key), 0)
        """
        values = {"owner": now["owner"], "due": now["due"], "cancelled": int(now["cancelled"]), "was_owner": was_owner, "seen": seen, "now": _now()}
        with closing(self._connect()) as db, db:
            return db.execute(query, {"run_id": run_id, "item_key": item_key, "user": user, **values}).rowcount == 1

    def changes(self, run_id: str) -> dict[str, dict]:
        """이 실행의 할 일마다 마지막으로 고친 값. 고친 적이 없는 할 일은 없다."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT *, MAX(change_id) FROM changes WHERE run_id = ? GROUP BY item_key", (run_id,)).fetchall()
        return {r["item_key"]: dict(r) for r in rows}

    def pending(self, mark: str) -> list[dict]:
        """mark(told_at · copied_at · moved_at)가 비어 있는 고침. 오래된 것부터."""
        #: 칸 이름은 물음표로 넘길 수 없다. 부르는 코드가 정한 이름만 들어오고, 사람이 적은 글은 오지 않는다.
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(f"SELECT * FROM changes WHERE {mark} IS NULL AND {_SHOWN} ORDER BY change_id")]

    def mark(self, change_id: int, mark: str) -> bool:
        """이 고침의 mark 에 지금 시각을 적는다. 이미 적혀 있으면 False."""
        with closing(self._connect()) as db, db:
            return db.execute(f"UPDATE changes SET {mark} = ? WHERE change_id = ? AND {mark} IS NULL", (_now(), change_id)).rowcount == 1

    #: ── 녹음 받기에서 더한 것 (상태의 뜻은 recorder.py 맨 위) ──

    def recording(self, run_id: str) -> dict | None:
        """이 실행이 녹음에서 왔으면 그 녹음."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM recordings WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def move_recording(self, run_id: str, expected: tuple[str, ...], state: str, content: str | None = None, **changes) -> bool:
        """녹음의 상태가 expected 가운데 하나일 때만 state 로 바꾼다. content 는 받아쓴 글이다. 내가 바꿨으면 True."""
        changes = {"state": state, **changes}
        columns = ", ".join(f"{name} = ?" for name in changes)
        with closing(self._connect()) as db, db:
            marks = ", ".join("?" * len(expected))
            if db.execute(f"UPDATE recordings SET {columns} WHERE run_id = ? AND state IN ({marks})", (*changes.values(), run_id, *expected)).rowcount != 1:
                return False
            if content is not None:
                db.execute("UPDATE intakes SET content = ? WHERE run_id = ?", (content, run_id))
            #: "알린 상태" 를 비워 화면을 다시 그리게 한다. 그리기 전에 꺼져도 켤 때 그려진다. 그사이 [접수 안 함] 으로 끝난 회의는 건드리지 않는다.
            db.execute("UPDATE intakes SET announced = NULL WHERE run_id = ? AND (SELECT status FROM runs WHERE run_id = ?) = 'RECEIVED'", (run_id, run_id))
        return True

    def transcribing(self) -> list[dict]:
        """받아쓰다 꺼진 녹음."""
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute("SELECT * FROM recordings WHERE state IN ('sending', 'running') ORDER BY rowid")]

    def heard(self, meeting_key: str) -> str | None:
        """같은 녹음을 전에 받아쓴 글. 거절한 뒤 다시 올렸을 때 또 맡기지 않는다."""
        query = "SELECT content FROM recordings JOIN runs USING (run_id) JOIN intakes USING (run_id) WHERE meeting_key = ? AND state = 'done' ORDER BY recordings.rowid DESC"
        with closing(self._connect()) as db:
            row = db.execute(query, (meeting_key,)).fetchone()
        return row["content"] if row else None
