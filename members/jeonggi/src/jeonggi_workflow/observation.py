"""비공개 실행기 전용: 감사 원장은 읽기만 하고 별도 DB에서 관측만 재시도한다."""
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, closing, contextmanager, suppress
from types import TracebackType
from datetime import datetime
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
from queue import Empty, Full, Queue
import sqlite3
from threading import Event, Thread
from time import time
from uuid import uuid4

from dotenv import dotenv_values
from contextvars import ContextVar
from .resource_trace import Monitor


INTAKE = set('''APPROVED DRIVE_COPY_QUEUED DRIVE_COPY_STARTED DRIVE_COPY_RECHECK DRIVE_STORED
DRIVE_DUPLICATE_SOURCE DRIVE_CHANGE_CONFIRMED DRIVE_COPY_MANUAL_REQUIRED DRIVE_TRANSCRIPTION_STARTED
DRIVE_TRANSCRIPTION_SUCCEEDED DRIVE_TRANSCRIPTION_FAILED DRIVE_TRANSCRIPTION_QUEUED
SPEAKER_REVIEW_WAITING SPEAKER_REVIEW_CONFIRMED DRAFT_EXTRACTION_STARTED DRAFT_EXTRACTION_FAILED
DRAFT_EXTRACTION_SUCCEEDED DRAFT_EXTRACTION_RETRY_SUCCEEDED SLACK_DM_AUTHORIZED SLACK_DM_VERIFIED
SLACK_DM_UNVERIFIED SLACK_DM_UPDATED SLACK_DM_UPDATE_UNVERIFIED SLACK_SAMPLES_APPROVED
SLACK_SPEAKERS_SUBMITTED SLACK_DRAFT_EDITED SLACK_PUBLICATION_HELD SLACK_PUBLICATION_DECISION_FAILED
SLACK_PUBLICATION_DECISION_APPLIED'''.split())
NOTION = set('''WAITING_APPROVAL REJECTED REVISION_REQUESTED NOTION_PLANNED APPROVED EXECUTING
NOTION_CREATED NOTION_CREATE_STARTED NOTION_VERIFIED NOTION_PAGE_OBSERVED NOTION_CREATE_ERROR
NOTION_READBACK_FAILED NOTION_KEY_ALREADY_PRESENT NOTION_OUTCOME_UNKNOWN NOTION_COMPENSATED
NOTION_COMPENSATION_FAILED NOTION_COMPENSATION_STARTED SUCCEEDED FAILED COMPENSATED MANUAL_REQUIRED'''.split())
SPEECH = {'drive_download', 'preprocess', 'asr', 'diarize', 'align', 'speaker_samples', 'run'}
TIMED = {'notion.assignment', 'calendar.create', 'calendar.change', 'assignment.send',
         'assignment.undo', 'llm.validate', 'llm.load', 'llm.unload'}
TIMED.update({'llm.inference', 'llm.review'} | {'hardware.' + s for s in SPEECH if s != 'run'})
_ACTIVE: Queue | None = None
_MONITOR: Monitor | None = None
_REQUEST: ContextVar[dict[str, int] | None] = ContextVar('request_metrics', default=None)
LLM_FIELDS = {'llm_requested_gemma4_31b', 'llm_actual_gemma4_31b', 'llm_prompt_tokens',
              'llm_completion_tokens', 'llm_cached_tokens', 'llm_prefill_us', 'llm_decode_us',
              'llm_prefill_milli_tps', 'llm_decode_milli_tps', 'llm_read_milli_tps'}


def report_metrics(metrics: dict[str, int]) -> None:
    target = _REQUEST.get()
    if target is not None:
        target.update({k: v for k, v in metrics.items() if k in LLM_FIELDS and type(v) is int and 0 <= v < 2**63})


@contextmanager
def measured(run: str, stage: str) -> Iterator[None]:
    queue = _ACTIVE
    if queue is None or stage not in TIMED:
        yield
        return
    monitor = _MONITOR
    item = None
    metrics: dict[str, int] = {}
    token = _REQUEST.set(metrics if stage in ('llm.inference', 'llm.review') else None)
    if monitor is not None and stage.startswith(('llm.', 'hardware.')):
        with suppress(Exception):
            item = monitor.begin()
    start = time()
    failed = True
    try:
        yield
        failed = False
    finally:
        end = time()
        _REQUEST.reset(token)
        if monitor is not None and item is not None:
            with suppress(Exception):
                metrics.update(monitor.finish(item))
        with suppress(Full):
            queue.put_nowait((run, stage, start, end, failed, metrics))


class TimedSession:
    def __init__(self, run: str, session: AbstractContextManager[None]) -> None:
        self.run = run
        self.session = session

    def __enter__(self) -> None:
        with measured(self.run, 'llm.load'):
            self.session.__enter__()

    def __exit__(self, kind: type[BaseException] | None, error: BaseException | None,
                 tb: TracebackType | None) -> bool | None:
        with measured(self.run, 'llm.unload'):
            return self.session.__exit__(kind, error, tb)


def seconds(value: float | str) -> float:
    return datetime.fromisoformat(value).timestamp() if isinstance(value, str) else value


def span(run: str, key: str, name: str, start: float, end: float, failed: bool = False,
         **metrics: int | None) -> dict:
    # https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding
    trace = sha256(('meeting:' + run).encode()).hexdigest()[:32]
    sid = sha256((trace + key).encode()).hexdigest()[:16]
    attrs = {'session.id': trace, 'langfuse.trace.name': 'meeting',
             'langfuse.observation.type': 'generation' if name == 'llm.extract' else 'span'}
    if failed:
        attrs['langfuse.observation.level'] = 'ERROR'
    attributes = [{'key': k, 'value': {'stringValue': v}} for k, v in attrs.items()]
    attributes.extend({'key': k, 'value': {'intValue': str(v)}} for k, v in metrics.items()
                      if type(v) is int and 0 <= v < 2**63)
    result = {'name': name, 'traceId': trace, 'spanId': sid, 'kind': 1,
              'startTimeUnixNano': str(int(start * 1e9)), 'endTimeUnixNano': str(int(end * 1e9)),
              'attributes': attributes, 'status': {'code': 2 if failed else 1}}
    if name != 'approved':
        result['parentSpanId'] = sha256((trace + 'root').encode()).hexdigest()[:16]
    return result


def stages(db: sqlite3.Connection, since: float) -> Iterator[dict]:
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    approved = dict(db.execute("""SELECT run_id,recorded_at FROM slack_intake_events
        JOIN slack_intake_runs USING(run_id) WHERE kind='APPROVED' AND status='APPROVED' AND recorded_at>=?""", (since,)))
    if not approved:
        return
    for run, at in approved.items():
        yield span(run, 'root', 'approved', at, at)
    clocks: dict[tuple[str, str], float] = {}
    pairs = {'DRIVE_COPY_STARTED': ('DRIVE_COPY_QUEUED', 'queue.drive'),
             'DRIVE_STORED': ('DRIVE_COPY_STARTED', 'drive.upload'),
             'DRIVE_CHANGE_CONFIRMED': ('DRIVE_STORED', 'drive.notification'),
             'DRIVE_TRANSCRIPTION_STARTED': ('DRIVE_CHANGE_CONFIRMED', 'queue.transcription'),
             'SPEAKER_REVIEW_CONFIRMED': ('SPEAKER_REVIEW_WAITING', 'wait.speaker'),
             'DRAFT_EXTRACTION_STARTED': ('SPEAKER_REVIEW_CONFIRMED', 'queue.extract'),
             'SLACK_DRAFT_EDITED': ('DRAFT_EXTRACTION_SUCCEEDED', 'wait.first_edit')}
    for run, seq, event, at in db.execute('SELECT run_id,sequence,kind,recorded_at FROM slack_intake_events WHERE recorded_at>=? ORDER BY sequence', (since,)):
        if run not in approved or event not in INTAKE or event == 'APPROVED':
            continue
        origin, label = pairs.get(event, ('', event.lower()))
        start = clocks.pop((run, origin), None)
        clocks[run, event] = at
        yield span(run, f'i{seq}', label if start is not None else event.lower(),
                   start if start is not None and start <= at else at, at,
                   event.endswith(('FAILED', 'MANUAL_REQUIRED', 'UNVERIFIED')))
    if 'speech_audit_events' in tables:
        for run, seq, stage, state, stamp, ms, audio in db.execute('SELECT run_id,sequence,stage,state,occurred_at,elapsed_ms,audio_ms FROM speech_audit_events'):
            if run in approved and stage in SPEECH and state in ('SUCCEEDED', 'FAILED'):
                end = seconds(stamp)
                yield span(run, f's{seq}', 'speech.' + stage, end - (ms or 0)/1000, end,
                           state == 'FAILED', elapsed_ms=ms, audio_ms=audio,
                           rtf_milli=round(ms*1000/audio) if audio and audio > 0 and ms is not None else None)
    if 'extraction_attempts' in tables:
        for run, trial, state, start, end, ms, load, inp, out in db.execute('SELECT run_id,trial,status,started_at,finished_at,model_elapsed_ms,model_load_ms,input_tokens,output_tokens FROM extraction_attempts WHERE finished_at IS NOT NULL'):
            if run in approved:
                yield span(run, f'l{trial}:{start}', 'llm.extract', seconds(start), seconds(end), state == 'FAILED',
                           trial=trial, model_elapsed_ms=ms, model_load_ms=load, input_tokens=inp, output_tokens=out)
    if 'notion_publish_events' in tables:
        for run, seq, event, stamp in db.execute('SELECT run_id,seq,event,at FROM notion_publish_events ORDER BY seq'):
            if run not in approved or event not in NOTION:
                continue
            at = seconds(stamp)
            origin = {'APPROVED':'WAITING_APPROVAL', 'REVISION_REQUESTED':'WAITING_APPROVAL',
                      'REJECTED':'WAITING_APPROVAL', 'NOTION_VERIFIED':'NOTION_CREATE_STARTED',
                      'NOTION_COMPENSATED':'NOTION_COMPENSATION_STARTED'}.get(event, '')
            start = clocks.pop((run, 'n'+origin), at)
            clocks[run, 'n'+event] = at
            label = 'wait.approval.' if origin == 'WAITING_APPROVAL' else 'publish.'
            yield span(run, f'n{seq}', label + event.lower(), min(start, at), at,
                       event.endswith(('FAILED', 'ERROR', 'UNKNOWN', 'MANUAL_REQUIRED')))
    if 'job_versions' in tables:
        for run, item, version, at, sent, replied, dispute, state in db.execute('SELECT run_id,item,version,approved,sent,replied,reason IS NOT NULL,state FROM job_versions WHERE approved>=?', (since,)):
            if run not in approved:
                continue
            key = f'j{item}:{version}:'
            yield span(run, key+'a', 'assignment.reassigned' if version > 1 else 'assignment.approved', at, at, item=item, version=version)
            if sent:
                yield span(run, key+'s', 'assignment.sent', at, sent, item=item, version=version)
            if replied and sent:
                yield span(run, key+'r', 'assignment.review' if dispute else 'assignment.accept', sent, replied, item=item, version=version)
            if state == 'MANUAL':
                # 원장에 상태 변경 시각이 없으므로 관측한 시각임을 명시한다.
                observed = time()
                yield span(run, key+'m', 'assignment.manual_observed', observed, observed, True, item=item, version=version)


class Relay:
    def __init__(self, source: Path, queue: Path, since: float) -> None:
        self.source, self.queue = source, queue
        self.samples: Queue = Queue(maxsize=512)
        with closing(sqlite3.connect(queue)) as db, db:
            db.execute('CREATE TABLE IF NOT EXISTS boundary(id INTEGER PRIMARY KEY, since REAL)')
            db.execute('INSERT OR IGNORE INTO boundary VALUES(1,?)', (since,))
            self.since = db.execute('SELECT since FROM boundary WHERE id=1').fetchone()[0]
            db.execute('CREATE TABLE IF NOT EXISTS pending(id TEXT PRIMARY KEY, body TEXT, tries INTEGER DEFAULT 0)')

    def tick(self, send: Callable[[list], None], *, scan: bool = True) -> None:
        if scan or not self.samples.empty():
            self.collect()
        self.deliver(send)

    def collect(self) -> None:
        with closing(sqlite3.connect(self.source.resolve().as_uri()+'?mode=ro', uri=True, timeout=.1)) as src:
            src.execute('BEGIN')
            records = list(stages(src, self.since))
        roots = {s['traceId'] for s in records if s['name'] == 'approved'}
        for _ in range(512):
            try:
                args, metrics = self._sample()
                record = span(*args, **metrics)
            except Empty:
                break
            if record['traceId'] in roots:
                records.append(record)
        with closing(sqlite3.connect(self.queue, timeout=.2)) as db:
            with db:
                db.executemany('INSERT OR IGNORE INTO pending(id,body) VALUES(?,?)',
                               ((s['spanId'], json.dumps(s)) for s in records))

    def deliver(self, send: Callable[[list], None]) -> None:
        with closing(sqlite3.connect(self.queue, timeout=.2)) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                batch = db.execute('SELECT id,body FROM pending WHERE body IS NOT NULL AND tries<3 ORDER BY rowid LIMIT 100').fetchall()
                if not batch:
                    return
                db.executemany('UPDATE pending SET tries=tries+1 WHERE id=?', [(i,) for i,_ in batch])
            try:
                send([json.loads(body) for _,body in batch])
            except Exception:
                return
            with db:
                db.executemany('UPDATE pending SET body=NULL WHERE id=?', [(i,) for i,_ in batch])

    def _sample(self) -> tuple:
        run, *values, metrics = self.samples.get_nowait()
        return (run, uuid4().hex, *values), metrics


def exporter(env: Path) -> tuple[str, Callable[[list], None]]:
    # https://langfuse.com/docs/opentelemetry/get-started
    config = dotenv_values(env, encoding='utf-8-sig', interpolate=False)
    project, secret = config.get('LANGFUSE_PROJECT_ID'), config.get('LANGFUSE_SECRET_KEY')
    if (config.get('LANGFUSE_BASE_URL') != 'http://127.0.0.1:3000' or not project or not project.isalnum()
            or not secret or not secret.startswith('sk-lf-')):
        raise ValueError('invalid_local_configuration')

    def send(batch: list) -> None:
        body = {'resourceSpans': [{'resource': {'attributes': [{'key':'service.name','value':{'stringValue':'jeonggi-workflow'}}]},
                                  'scopeSpans': [{'scope': {'name':'jeonggi'}, 'spans':batch}]}]}
        headers = {'Authorization': 'Bearer '+secret, 'langfuse-project-id':project,
                   'Content-Type':'application/json', 'x-langfuse-ingestion-version':'4'}
        with closing(HTTPConnection('127.0.0.1', 3000, timeout=2)) as conn:
            conn.request('POST', '/api/public/otel/v1/traces', json.dumps(body).encode(), headers)
            response = conn.getresponse()
            if response.status != 200 or response.headers.get_content_type() != 'application/json':
                raise OSError('otel_unavailable')
            result = json.loads(response.read(4096) or b'{}')
            if int(result.get('partialSuccess', {}).get('rejectedSpans', 0)):
                raise OSError('otel_partial')
    return sha256(project.encode()).hexdigest()[:16], send


@contextmanager
def observe(source: Path, env: Path) -> Iterator[None]:
    global _ACTIVE, _MONITOR
    stop = Event()
    thread = None
    try:
        if env.is_file():
            project, send = exporter(env)
            relay = Relay(source, source.with_name(f'langfuse-{project}.sqlite3'), time())

            def worker() -> None:
                previous = None
                while True:
                    final = stop.is_set()
                    try:
                        current = tuple(p.stat().st_mtime_ns if p.exists() else None
                                        for p in (source, Path(str(source)+'-wal')))
                        relay.tick(send, scan=final or current != previous)
                        previous = current
                    except Exception:
                        previous = None
                    if final:
                        break
                    stop.wait(3)

            thread = Thread(target=worker, daemon=True, name='local-observer')
            thread.start()
            _ACTIVE = relay.samples
            with suppress(Exception):
                monitor = Monitor()
                monitor.thread.start()
                _MONITOR = monitor
    except Exception:
        thread = None
    try:
        yield
    finally:
        if thread is not None:
            _ACTIVE = None
            if _MONITOR is not None:
                _MONITOR.close()
                _MONITOR = None
            stop.set()
            thread.join(timeout=.4)
