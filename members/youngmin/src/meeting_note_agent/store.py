"""시스템 저장소(SQLite): 실행 상태 · 초안의 판 · 누름 기록 · Slack 접수. 실행 상태의 기준은 여기다."""
#: ──────────────────────────────────────────────────────────────────────
#: 2단계 읽는 순서 2/4 — store.py   (1/4 graph.py → 2/4 store.py → 3/4 approval.py → 4/4 approval_run.py)
#: 왜 체크포인터 말고 저장소가 또 필요한가:
#:   체크포인터 : 그래프가 "어디까지 갔고 상태가 무엇인가" 를 저장한다. LangGraph 가 표를 만들고 관리한다
#:   저장소     : "지금 버튼을 눌러도 되는가, 누가 눌렀는가" 를 저장한다. 우리가 묻고 우리가 바꾼다
#: 버튼 두 번 누름을 막으려면 "대기 중일 때만 한 번 바꾼다" 가 필요한데, 체크포인터에는 그런 명령이 없다.
#:
#: 3단계 읽는 순서 2/6 — store.py   (transcript → store → graph → approval → slack_view → slack_door)
#: 3단계에서 더한 것 셋:
#:   events          : 이미 받은 Slack 이벤트. 같은 이벤트가 다시 오면 아무것도 하지 않는다
#:   intakes         : Slack 에서 온 실행의 파일 내용과 메시지 자리. 실행 하나에 한 줄
#:   runs.material   : 그래프에 넣을 재료(회의 정보 + 발화). 꺼져도 처음부터 다시 돌릴 수 있다
#: 설계 문서의 files · meetings 표는 만들지 않았다. 회의 키를 파일 내용의 해시로 정하니
#: "같은 파일을 다시 올렸는가" 를 아래 one_open_run 색인이 이미 대답하기 때문이다 (D-027).
#: ledger · tasks 는 4단계(등록)에서 더한다.
#: 확인한 문서: https://docs.python.org/3/library/sqlite3.html · https://www.sqlite.org/partialindex.html
#: ──────────────────────────────────────────────────────────────────────
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path

#: 부분 유일 색인(one_open_run): WHERE 에 걸리는 줄끼리만 meeting_key 가 겹치지 않아야 한다.
#: 거절 · 실패 · 되돌림으로 끝난 회의는 다시 올릴 수 있고, 진행 중이거나 등록이 끝난 회의는 두 번째 실행을 만들 수 없다.
#: MANUAL_REQUIRED 도 막는다. 밖에 남은 것이 있는데 다시 돌리면 겹쳐 쌓이기 때문이다.
#: approver 는 [접수] 를 누르기 전까지 비어 있다. 누른 사람이 그 회의의 승인자가 된다 (D-006).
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
"""

#: 누름마다 (지금 있어야 할 상태, 바뀔 상태). 여기에 없는 누름은 없다.
#: open_ 으로 시작하는 셋은 창을 여는 누름이다. 상태를 같은 값으로 "바꾸므로" 판정과 기록만 하고 아무것도 달라지지 않는다.
_PRESS = {
    "open_accept": ("RECEIVED", "RECEIVED"),
    "accept": ("RECEIVED", "VALIDATED"),
    "decline": ("RECEIVED", "REJECTED"),
    "open_edit": ("WAITING_APPROVAL", "WAITING_APPROVAL"),
    "open_reject": ("WAITING_APPROVAL", "WAITING_APPROVAL"),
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
        #: 일 하나마다 연결을 새로 연다. Slack 처리기는 여러 스레드에서 부르는데, SQLite 연결은 스레드끼리 나눠 쓰지 못한다.
        #: 아래에서 되풀이되는 `with closing(...) as db, db:` 는 둘을 한다.
        #:   closing(...) : 끝나면 연결을 닫는다
        #:   db           : 블록이 잘 끝나면 commit, 예외가 나면 rollback 한다 (블록 하나 = 트랜잭션 하나)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def create_run(self, meeting_key: str, approver: str | None = None, material: dict | None = None, intake: dict | None = None) -> str:
        """실행을 하나 만들고 실행 ID 를 돌려준다. 같은 회의가 이미 진행 중이면 AlreadyRunning.

        재료(material)까지 있으면 VALIDATED, 없으면 [접수] 를 기다리는 RECEIVED 로 시작한다.
        """
        #: 터미널(approval_run)은 재료를 들고 시작하고, Slack 은 파일만 있는 채로 시작해 [접수] 때 재료가 생긴다.
        #: 실행 ID 는 LangGraph 의 thread_id 로도 쓴다. 저장소의 한 줄과 체크포인트 한 묶음이 같은 이름으로 이어진다.
        run_id = "r_" + uuid.uuid4().hex[:12]
        now = _now()
        try:
            with closing(self._connect()) as db, db:
                db.execute(
                    "INSERT INTO runs (run_id, meeting_key, status, approver, material, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (run_id, meeting_key, "VALIDATED" if material else "RECEIVED", approver, _dump(material) if material else None, now, now),
                )
                if intake:
                    #: 실행과 접수를 한 트랜잭션에 넣는다. "실행은 있는데 어느 Slack 메시지인지 모르는" 줄이 생기지 않는다.
                    db.execute(
                        "INSERT INTO intakes (run_id, channel, thread_ts, file_name, content) VALUES (:run_id, :channel, :thread_ts, :file_name, :content)",
                        {"run_id": run_id, **intake},
                    )
        except sqlite3.IntegrityError as e:
            #: "있는지 먼저 조회하고 없으면 넣기" 로 하지 않는다. 조회와 넣기 사이에 다른 요청이 끼어들 수 있다.
            #: 그냥 넣어 보고, 색인이 거절하면 이미 있는 것이다.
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
        #: 이 파일에서 가장 중요한 한 문장이다. 상태를 바꾸는 SQL 은 여기에만 있다.
        #: 확인(WHERE status = 기대값)과 변경(SET status = 새값)이 한 문장이라 그 사이에 아무도 끼어들지 못한다.
        #: rowcount 1 = 내가 바꿨다. 0 = 남이 먼저 바꿨거나 기대한 상태가 아니다.
        #: 칸 이름(changes 의 키)은 코드에만 적혀 있고 밖에서 들어오지 않는다. 밖에서 온 값은 모두 ? 자리로 들어간다.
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
            return [r["run_id"] for r in db.execute("SELECT run_id FROM runs WHERE status IN ('VALIDATED', 'EXECUTING') ORDER BY created_at")]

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
        #: 내용이 조금이라도 다른 파일은 회의 키가 달라 색인에 걸리지 않는다. 같은 회의의 고친 전사본이 그렇다.
        #: 그대로 두면 한 회의가 두 번 등록되므로 접수 창에서 사람에게 묻는다.
        query = f"SELECT 1 FROM runs WHERE material ->> '$.meeting.title' = ? AND material ->> '$.meeting.date' = ? AND {_OPEN}"
        with closing(self._connect()) as db:
            return db.execute(query, (title, date)).fetchone() is not None

    def known_roles(self) -> dict[str, str]:
        """지금까지 접수한 회의에서 이름마다 마지막으로 적은 역할."""
        with closing(self._connect()) as db:
            rows = db.execute("SELECT material FROM runs WHERE material IS NOT NULL ORDER BY created_at").fetchall()
        return {a["name"]: a["role"] for r in rows for a in json.loads(r["material"])["meeting"]["attendees"]}

    def unannounced(self) -> list[str]:
        """지금 상태를 아직 Slack 에 알리지 못한 실행. 알리기 직전에 꺼진 것들이다."""
        #: IS NOT 은 비어 있는 값(NULL)도 "다르다" 로 본다. != 는 NULL 과 견주면 참도 거짓도 아니어서 줄이 빠진다.
        with closing(self._connect()) as db:
            return [r["run_id"] for r in db.execute("SELECT run_id FROM runs JOIN intakes USING (run_id) WHERE announced IS NOT status ORDER BY runs.created_at")]
