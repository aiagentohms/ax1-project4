"""시스템 저장소(SQLite): 실행 상태 · 초안의 판 · 누름 기록 · Slack 접수 · 등록 대장 · 사람별 캘린더. 실행 상태의 기준"""
from __future__ import annotations
import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path

_OPEN = "status NOT IN ('REJECTED', 'FAILED', 'COMPENSATED')"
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
    updated_at    TEXT NOT NULL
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
    announced   TEXT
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
"""

_PRESS = {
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
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def create_run(self, meeting_key: str, approver: str | None = None, material: dict | None = None, intake: dict | None = None) -> str:
        """실행을 하나 만들고 실행 ID 를 돌려준다. 같은 회의가 이미 진행 중이면 AlreadyRunning.

        재료(material)까지 있으면 VALIDATED, 없으면 [접수] 를 기다리는 RECEIVED 로 시작한다.
        """
        run_id = "r_" + uuid.uuid4().hex[:12]
        now = _now()
        try:
            with closing(self._connect()) as db, db:
                db.execute(
                    "INSERT INTO runs (run_id, meeting_key, status, approver, material, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (run_id, meeting_key, "VALIDATED" if material else "RECEIVED", approver, _dump(material) if material else None, now, now),
                )
                if intake:
                    db.execute(
                        "INSERT INTO intakes (run_id, channel, thread_ts, file_name, content) VALUES (:run_id, :channel, :thread_ts, :file_name, :content)",
                        {"run_id": run_id, **intake},
                    )
        except sqlite3.IntegrityError as e:
            raise AlreadyRunning(meeting_key) from e
        return run_id

    def get_run(self, run_id: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def transition(self, run_id: str, expected: str, new: str, **changes) -> bool:
        """상태가 expected 일 때만 new 로 바꾼다. changes 는 함께 바꿀 다른 칸이다. 내가 바꿨으면 True."""
        with closing(self._connect()) as db, db:
            return self._transition(db, run_id, expected, new, changes)

    @staticmethod
    def _transition(db: sqlite3.Connection, run_id: str, expected: str, new: str, changes: dict) -> bool:
        changes = {"status": new, "updated_at": _now(), **changes}
        columns = ", ".join(f"{name} = ?" for name in changes)
        cur = db.execute(f"UPDATE runs SET {columns} WHERE run_id = ? AND status = ?", (*changes.values(), run_id, expected))
        return cur.rowcount == 1

    def save_draft(self, run_id: str, version: str, draft: dict) -> None:
        """초안의 판을 얼려 두고, 지금 승인받을 판으로 표시한다."""
        #: INSERT OR IGNORE: 꺼졌다 켜져 같은 판을 다시 저장해도 처음 것이 남는다.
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
        #: 설계 문서 ① 7절 "버튼 처리기가 확인하는 다섯 가지" 의 2 ~ 5번이다. (1번 "3초 안에 응답" 은 slack_door 의 ack)
        #: 접수 전에는 승인자가 아직 없다. 그래서 [접수] 를 누를 자격은 부르는 쪽이 승인자 목록을 보고 allowed 로 알려 준다.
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
                #: 버튼에 실려 있던 판과 지금 판이 다르다. 사람이 본 내용과 등록될 내용이 다르다는 뜻이라 받지 않는다.
                result = "stale"
            elif self._transition(db, run_id, expected, new_status, changes):
                #: 결정 · 승인자 · 고친 초안의 판이 상태와 한 문장으로 바뀐다. 바로 뒤에 꺼져도 "바뀌었는데 누가 정했는지 모르는" 줄이 남지 않는다.
                result = "applied"
                if new_draft:
                    #: 처음 판(AI 가 낸 것)은 그대로 남고 고친 판이 한 줄 더 생긴다. 무엇을 고쳤는지는 두 줄을 견주면 나온다.
                    db.execute("INSERT OR IGNORE INTO drafts VALUES (?, ?, ?, ?)", (run_id, new_draft[0], _dump(new_draft[1]), _now()))
            else:
                #: 위에서 읽을 때는 대기 중이었는데 바꾸려니 이미 바뀌어 있다. 거의 동시에 누른 두 번째 누름이다.
                result = "already"
            #: 받아들이지 않은 누름도 전부 남긴다. 누가 언제 무엇을 눌렀는지가 추적 기록이다.
            db.execute(
                "INSERT INTO presses (run_id, user, action, version, result, pressed_at) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, user, action, version, result, _now()),
            )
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
        #: 여기서도 "있는지 보고 넣기" 가 아니라 넣어 보고 몇 줄이 들어갔는지를 본다.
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
        #: 거절하거나 실패한 회의에 잘못 적은 이름 · 역할 · 멤버 ID 가 다음 접수 창으로 번지지 않게 한다 (D-040).
        with closing(self._connect()) as db:
            rows = db.execute("SELECT material FROM runs WHERE status = 'SUCCEEDED' ORDER BY created_at").fetchall()
        return {a["name"]: a["role"] for r in rows for a in json.loads(r["material"])["meeting"]["attendees"]}

    def known_contacts(self) -> dict[str, str]:
        """등록이 끝난 회의에서 이름마다 마지막으로 적은 셋째 칸 (멤버 ID 나 '외부')."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT material FROM runs WHERE status = 'SUCCEEDED' ORDER BY created_at").fetchall()
        return {name: contact for r in rows for name, contact in json.loads(r["material"]).get("contacts", {}).items()}

    def unannounced(self) -> list[str]:
        """지금 상태를 아직 Slack 에 알리지 못한 실행. 알리기 직전에 꺼진 것들이다."""
        #: IS NOT 은 비어 있는 값(NULL)도 "다르다" 로 본다. != 는 NULL 과 견주면 참도 거짓도 아니어서 줄이 빠진다.
        with closing(self._connect()) as db:
            return [r["run_id"] for r in db.execute("SELECT run_id FROM runs JOIN intakes USING (run_id) WHERE announced IS NOT status ORDER BY runs.created_at")]


    def ledger_begin(self, run_id: str, item_key: str, tool: str, action: str) -> tuple[bool, dict]:
        """보내기 전에 적는다. (처음 적는 줄인가, 그 줄) 을 돌려준다."""
        #: 이 함수가 끝난 뒤에야 밖으로 보낸다. 그래서 "대장에 없으면 보낸 적이 없다" 가 언제나 참이다.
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

    #: 보관은 등록이 아니라서 등록 대장(ledger)에 적지 않는다. 섞으면 "밖에 쓴 것이 하나도 없다" 를 대장으로 가릴 수 없게 된다.

    def archive(self, run_id: str) -> str | None:
        """이 실행이 Drive 에 보관한 원본의 파일 ID."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT file_id FROM archives WHERE run_id = ?", (run_id,)).fetchone()
        return row["file_id"] if row else None

    def save_archive(self, run_id: str, file_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO archives VALUES (?, ?, ?)", (run_id, file_id, _now()))

    #: 캘린더는 회의마다 만들지 않고 사람마다 하나를 만들어 다음 회의에 다시 쓴다. 그래서 실행(run_id)에 묶지 않고 이름에 묶는다.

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
