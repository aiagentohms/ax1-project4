"""업무 상태와 분리된 검토자 전용 장애 알림."""
import json
import logging
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from threading import Event

from ..integrations.slack_review import SlackReviewAPI
from ..storage.slack_review import DMRun, SlackReviewStore
from .slack_review_views import section


def healthy() -> bool:
    # 로컬 웹 상태만 확인한다. https://langfuse.com/self-hosting/administration/health-readiness
    try:
        with closing(HTTPConnection('127.0.0.1', 3000, timeout=1)) as client:
            client.request('GET', '/api/public/health')
            response = client.getresponse()
            if response.status != 200:
                return False
            body = json.loads(response.read(4096))
            return isinstance(body, dict) and body.get('status') == 'OK'
    except (OSError, HTTPException, ValueError):
        return False


def _key(*parts: object) -> str:
    return sha256(json.dumps(parts).encode()).hexdigest()


class Alerts:
    def __init__(self, store: SlackReviewStore, api: SlackReviewAPI, probe: Callable[[], bool] = healthy) -> None:
        self.store, self.api, self.probe = store, api, probe
        self.actor = f'slack:{store.team_id}:{store.app_id}:{store.user_id}'
        self.scope = _key(self.actor, store.folder_id, store.path.name)
        self.path = store.path.with_name('review-alerts.sqlite3')
        self.source = store.path.resolve().as_uri() + '?mode=ro'
        # 최초 활성화 이전의 장애를 소급 발송하지 않는다.
        with closing(sqlite3.connect(self.source, uri=True, timeout=.2)) as src:
            seq = src.execute('SELECT coalesce(max(sequence),0) FROM slack_intake_events').fetchone()[0]
        with closing(sqlite3.connect(self.path, timeout=.2)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS monitor(scope TEXT PRIMARY KEY, start_seq INTEGER, misses INTEGER, episode INTEGER)')
            db.execute('CREATE TABLE IF NOT EXISTS notices(id TEXT PRIMARY KEY, state TEXT)')
            db.execute('INSERT OR IGNORE INTO monitor VALUES(?,?,0,0)', (self.scope, seq))
            self.start = db.execute('SELECT start_seq FROM monitor WHERE scope=?', (self.scope,)).fetchone()[0]

    def _health(self, db: sqlite3.Connection) -> tuple[str, str] | None:
        try:
            ok = self.probe()
        except Exception:
            ok = False
        with db:
            db.execute('BEGIN IMMEDIATE')
            misses, episode = db.execute('SELECT misses,episode FROM monitor WHERE scope=?', (self.scope,)).fetchone()
            count = 0 if ok else min(3, misses + 1)
            if count != misses:
                episode += int(count == 3)
                db.execute('UPDATE monitor SET misses=?,episode=? WHERE scope=?', (count, episode, self.scope))
            alarm = _key(self.scope, 'down', episode)
            if count == 3:
                return alarm, '[경고] 로컬 Langfuse 상태 확인이 3회 연속 실패했습니다. Docker를 확인하세요.'
            if ok and episode and db.execute("SELECT 1 FROM notices WHERE id=? AND state='SENT'", (alarm,)).fetchone():
                return _key(self.scope, 'up', episode), '[복구] 로컬 Langfuse 웹 상태가 정상입니다.'
        return None

    def _failures(self, src: sqlite3.Connection, tables: set[str], run: DMRun) -> Iterator[tuple[str, str]]:
        if run.copy_state == 'MANUAL_REQUIRED':
            yield 'drive', '[긴급] Drive 저장 여부를 확인하세요. 다시 제출하지 마세요.'
        if run.speech_state == 'FAILED':
            yield 'speech', '[경고] 전사·화자 분리 단계가 실패했습니다.'
        if run.review_state == 'FAILED':
            yield 'review', '[경고] 초안 생성 단계가 실패했습니다.'
        params = (run.run_id, self.actor)
        if 'notion_publications' in tables:
            for rev, state in src.execute('SELECT approval_revision,state FROM notion_publications WHERE run_id=? AND actor=?', params):
                if state == 'MANUAL_REQUIRED':
                    yield f'notion:{rev}', '[긴급] Notion 등록 결과를 수동 확인하세요.'
                elif state in ('FAILED', 'COMPENSATED'):
                    yield f'notion:{rev}', '[경고] Notion 게시를 완료하지 못했습니다.'
        if 'job_versions' in tables:
            for item, version in src.execute("""SELECT item,version FROM job_versions j
                    WHERE run_id=? AND actor=? AND state='MANUAL' AND NOT EXISTS
                    (SELECT 1 FROM job_versions n WHERE n.run_id=j.run_id AND n.item=j.item AND n.version>j.version)""", params):
                yield f'job:{item}:{version}', '[긴급] 업무 배정 처리 결과를 수동 확인하세요.'

    def tick(self) -> None:
        with closing(sqlite3.connect(self.path, timeout=.2)) as db:
            health = self._health(db)
            candidates: list[tuple[str, str, str]] = []
            with closing(sqlite3.connect(self.source, uri=True, timeout=.2)) as src:
                tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                approved = {r[0] for r in src.execute("SELECT run_id FROM slack_intake_events WHERE kind='APPROVED' AND sequence>?", (self.start,))}
                for run in self.store.dms():
                    if run.run_id not in approved or run.delivery != 'ACTIVE' or not run.channel or not run.message_ts:
                        continue
                    for code, text in self._failures(src, tables, run):
                        if re.fullmatch('[a-f0-9]{32}', run.run_id):
                            text += f' (접수 {run.run_id[:10]})'
                        candidates.append((run.run_id, _key(self.scope, run.run_id, code), text))
                    if health:
                        candidates.append((run.run_id, *health))
                        health = None
            for run_id, notice, text in candidates:
                if db.execute('SELECT 1 FROM notices WHERE id=?', (notice,)).fetchone():
                    continue
                current = self.store.get_dm(run_id)
                if not current or current.delivery != 'ACTIVE' or not current.channel or not current.message_ts:
                    continue
                # 응답 유실 시 재발송하지 않도록 네트워크 호출 전에 선점한다.
                with db:
                    if not db.execute("INSERT OR IGNORE INTO notices VALUES(?,'UNKNOWN')", (notice,)).rowcount:
                        continue
                # https://docs.slack.dev/reference/methods/chat.postMessage/
                try:
                    ts = self.api.post_status(current.channel, text, [section(text)])
                except Exception:
                    return
                if ts:
                    with db:
                        db.execute("UPDATE notices SET state='SENT' WHERE id=?", (notice,))
                return


def monitor(stop: Event, store: SlackReviewStore, api: SlackReviewAPI) -> None:
    alerts = None
    while not stop.is_set():
        try:
            alerts = alerts or Alerts(store, api)
            alerts.tick()
        except Exception:
            logging.getLogger(__name__).warning('장애 알림 점검 실패')
        stop.wait(10)
