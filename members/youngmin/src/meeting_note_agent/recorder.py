"""녹음 하나를 받아쓰는 일: 시작 → 보내기 → 기다리기 → 받은 글 저장. Slack 을 모르고, 상태가 바뀌면 changed 를 부른다."""
from __future__ import annotations
import logging
import threading
from contextlib import nullcontext
from pathlib import Path
from typing import Callable, ContextManager, Iterable

from .registration import Refused, Unclear, audited
from .store import Store
from .stt import Transcriber, to_transcript, wait

log = logging.getLogger(__name__)

_LOST = "녹음을 보내다 멈춰 맡겨졌는지 알 수 없습니다. 다시 받아쓰면 사용량이 한 번 더 들 수 있습니다"


def in_background(work: Callable, *args) -> None:
    """따로 도는 스레드에 맡긴다. 버튼을 처리하는 스레드를 한 시간씩 붙잡아 두지 않으려는 것이다."""
    threading.Thread(target=work, args=args, daemon=True).start()


class Recorder:
    def __init__(self, store: Store, stt: Transcriber, folder: Path, spawn: Callable = in_background):
        self.store, self.stt, self.folder, self.spawn = store, stt, folder, spawn
        self.names: Callable[[], Iterable[str]] = lambda: ()
        self.changed: Callable[[str], None] = lambda run_id: None
        #: 받아쓰는 동안 화면을 움직이게 감싸는 것. 문이 채운다 (slack_door._alive). 문 없이 쓰면 아무 일도 하지 않는다.
        self.during: Callable[[str], ContextManager] = lambda run_id: nullcontext()
        #: 받아쓴 글을 저장하기 전에 화자별 목소리를 올리고 그 주소를 돌려주는 것. 문이 채운다 (slack_door._voices). 못 올리면 None 이고 받아쓰기는 그대로 끝난다.
        self.voices: Callable[[str, Path, str], str | None] = lambda run_id, path, content: None

    def start(self, run_id: str, user: str) -> bool:
        """받아쓰기를 시작한다. 이미 하고 있거나 끝났으면 False."""
        if not self.store.move_recording(run_id, ("waiting", "failed"), "sending", asked_by=user, reason=None):
            return False
        self.changed(run_id)
        self.spawn(self._work, run_id)
        return True

    def resume(self) -> None:
        """봇을 켤 때 한 번. 맡겨 둔 것은 이어 받고, 보내다 꺼진 것은 사람에게 묻는다."""
        for rec in self.store.transcribing():
            if self._job(rec):
                self.spawn(self._work, rec["run_id"])
            else:
                self.store.move_recording(rec["run_id"], ("sending", "running"), "failed", reason=_LOST)

    def drop(self, run_id: str) -> None:
        """끝난 회의의 녹음 사본을 지운다. 받아쓴 글은 저장소에 남는다."""
        if rec := self.store.recording(run_id):
            Path(rec["path"]).unlink(missing_ok=True)

    def _job(self, rec: dict) -> str | None:
        """이어 받을 작업 번호. 그사이 전사 서비스를 바꿨으면 그 번호는 쓸 수 없다."""
        return rec["job"] if rec["service"] == self.stt.name else None

    def _work(self, run_id: str) -> None:
        #: 이 함수는 따로 도는 스레드에서 돈다. 여기서 오류가 새면 아무도 모르고 화면은 "받아쓰는 중" 에 멈춘다. 그래서 모두 failed 로 적는다.
        #: _write 가 적은 결과(done · failed)는 changed 가 실패해도 저장소에 남고, 봇을 다시 켤 때 그려진다.
        try:
            with self.during(run_id):
                state, facts = self._write(run_id)
                if state == "done":
                    facts["voices"] = self.voices(run_id, Path(self.store.recording(run_id)["path"]), facts["content"])
        except Exception:
            log.exception("받아쓰다 오류 %s", run_id)
            state, facts = "failed", {"reason": "받아쓰다 오류가 났습니다"}
        self.store.move_recording(run_id, ("sending", "running"), state, **facts)
        self.changed(run_id)

    def _write(self, run_id: str) -> tuple[str, dict]:
        """보내고 기다린다. (다음 상태, 함께 적을 것) 을 돌려준다."""
        rec = self.store.recording(run_id)
        job = self._job(rec)
        try:
            if job is None:
                job = audited(self.store.note, run_id, "stt", "submit", self.stt.submit, Path(rec["path"]), list(self.names()))
            self.store.move_recording(run_id, ("sending", "running"), "running", job=job, service=self.stt.name)
            self.changed(run_id)
            lines = audited(self.store.note, run_id, "stt", "receive", wait, self.stt, job)
        except FileNotFoundError:
            return "failed", {"reason": "녹음 파일이 이 컴퓨터에 없습니다. [접수 안 함] 을 누르고 파일을 다시 올려 주세요"}
        except Refused as e:
            #: 거절된 작업의 번호는 버린다. 다시 받아쓰면 새로 맡긴다.
            return "failed", {"reason": str(e), "job": None}
        except Unclear as e:
            #: 작업 번호가 있으면 저쪽에서 아직 돌고 있을 수 있다. 번호를 남겨 두어, 다시 받아쓰기가 새로 맡기지 않고 이어 묻게 한다.
            return "failed", {"reason": f"{e}. 다시 받아쓰면 맡긴 작업을 이어서 묻습니다" if job else _LOST}
        text = to_transcript(lines)
        return ("done", {"content": text}) if text else ("failed", {"reason": "녹음에서 말소리를 찾지 못했습니다"})
