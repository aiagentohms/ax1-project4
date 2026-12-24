"""시스템 저장소(SQLite): 실행 상태 · 초안의 판 · 누름 기록. 실행 상태의 기준은 여기다."""
#: ──────────────────────────────────────────────────────────────────────
#: 2단계 읽는 순서 2/4 — store.py   (1/4 graph.py → 2/4 store.py → 3/4 approval.py → 4/4 approval_run.py)
#: 왜 체크포인터 말고 저장소가 또 필요한가:
#:   체크포인터 : 그래프가 "어디까지 갔고 상태가 무엇인가" 를 저장한다. LangGraph 가 표를 만들고 관리한다
#:   저장소     : "지금 버튼을 눌러도 되는가, 누가 눌렀는가" 를 저장한다. 우리가 묻고 우리가 바꾼다
#: 버튼 두 번 누름을 막으려면 "대기 중일 때만 한 번 바꾼다" 가 필요한데, 체크포인터에는 그런 명령이 없다.
#:
#: 설계 문서 ① 6절의 표 여덟 개 가운데 2단계가 쓰는 셋만 만든다.
#:   events · files · meetings 는 3단계(Slack 문), ledger · tasks 는 4단계(등록)에서 더한다.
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
_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    meeting_key   TEXT NOT NULL,
    status        TEXT NOT NULL,
    approver      TEXT NOT NULL,
    draft_version TEXT,
    decision      TEXT,
    decided_at    TEXT,
    reason        TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_run ON runs(meeting_key)
    WHERE status NOT IN ('REJECTED', 'FAILED', 'COMPENSATED');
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
    version    TEXT NOT NULL,
    result     TEXT NOT NULL,
    pressed_at TEXT NOT NULL
);
"""


class AlreadyRunning(Exception):
    """같은 회의의 실행이 이미 진행 중이거나 등록이 끝났다."""


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        #: 일 하나마다 연결을 새로 연다. 3단계의 Slack 처리기는 여러 스레드에서 부르는데, SQLite 연결은 스레드끼리 나눠 쓰지 못한다.
        #: 아래에서 되풀이되는 `with closing(...) as db, db:` 는 둘을 한다.
        #:   closing(...) : 끝나면 연결을 닫는다
        #:   db           : 블록이 잘 끝나면 commit, 예외가 나면 rollback 한다 (블록 하나 = 트랜잭션 하나)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def create_run(self, meeting_key: str, approver: str) -> str:
        """실행을 하나 만들고 실행 ID 를 돌려준다. 같은 회의가 이미 진행 중이면 AlreadyRunning."""
        #: 실행 ID 는 LangGraph 의 thread_id 로도 쓴다. 저장소의 한 줄과 체크포인트 한 묶음이 같은 이름으로 이어진다.
        run_id = "r_" + uuid.uuid4().hex[:12]
        now = _now()
        try:
            with closing(self._connect()) as db, db:
                db.execute(
                    "INSERT INTO runs (run_id, meeting_key, status, approver, created_at, updated_at) VALUES (?, ?, 'RECEIVED', ?, ?, ?)",
                    (run_id, meeting_key, approver, now, now),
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

    def transition(self, run_id: str, expected: str, new: str, reason: str | None = None) -> bool:
        """상태가 expected 일 때만 new 로 바꾼다. 내가 바꿨으면 True."""
        with closing(self._connect()) as db, db:
            return self._transition(db, run_id, expected, new, reason)

    @staticmethod
    def _transition(db: sqlite3.Connection, run_id: str, expected: str, new: str, reason: str | None = None) -> bool:
        #: 이 파일에서 가장 중요한 한 문장이다. 상태를 바꾸는 SQL 은 여기에만 있다.
        #: 확인(WHERE status = 기대값)과 변경(SET status = 새값)이 한 문장이라 그 사이에 아무도 끼어들지 못한다.
        #: rowcount 1 = 내가 바꿨다. 0 = 남이 먼저 바꿨거나 기대한 상태가 아니다.
        cur = db.execute(
            "UPDATE runs SET status = ?, reason = COALESCE(?, reason), updated_at = ? WHERE run_id = ? AND status = ?",
            (new, reason, _now(), run_id, expected),
        )
        return cur.rowcount == 1

    def save_draft(self, run_id: str, version: str, draft: dict) -> None:
        """초안의 판을 얼려 두고, 지금 승인받을 판으로 표시한다."""
        #: INSERT OR IGNORE: 꺼졌다 켜져 같은 판을 다시 저장해도 처음 것이 남는다.
        with closing(self._connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO drafts VALUES (?, ?, ?, ?)", (run_id, version, json.dumps(draft, ensure_ascii=False), _now()))
            db.execute("UPDATE runs SET draft_version = ?, updated_at = ? WHERE run_id = ?", (version, _now(), run_id))

    def get_draft(self, run_id: str, version: str) -> dict | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT content FROM drafts WHERE run_id = ? AND version = ?", (run_id, version)).fetchone()
        return json.loads(row["content"]) if row else None

    def press(self, run_id: str, user: str, action: str, version: str, reason: str | None = None) -> str:
        """버튼 누름 하나를 판정하고 기록한다. 결과: applied / denied / already / stale."""
        #: 설계 문서 ① 7절 "버튼 처리기가 확인하는 다섯 가지" 의 2 ~ 5번이다. (1번 "3초 안에 응답" 은 3단계 Slack 의 몫)
        new_status = {"approve": "EXECUTING", "reject": "REJECTED"}[action]
        with closing(self._connect()) as db, db:
            run = db.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if run is None:
                raise KeyError(run_id)
            if run["approver"] != user:
                result = "denied"
            elif run["status"] != "WAITING_APPROVAL":
                result = "already"
            elif run["draft_version"] != version:
                #: 버튼에 실려 있던 판과 지금 판이 다르다. 사람이 본 내용과 등록될 내용이 다르다는 뜻이라 받지 않는다.
                result = "stale"
            elif self._transition(db, run_id, "WAITING_APPROVAL", new_status, reason):
                result = "applied"
                #: 결정을 상태 변경과 같은 트랜잭션에 적는다. 바로 뒤에 꺼져도 "바뀌었는데 누가 정했는지 모르는" 줄이 남지 않는다.
                db.execute("UPDATE runs SET decision = ?, decided_at = ? WHERE run_id = ?", (action, _now(), run_id))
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
        """그래프를 이어서 돌려야 하는 실행. 승인 대기는 사람을 기다리는 중이므로 뺀다."""
        with closing(self._connect()) as db:
            return [r["run_id"] for r in db.execute("SELECT run_id FROM runs WHERE status IN ('RECEIVED', 'EXECUTING') ORDER BY created_at")]
