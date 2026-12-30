"""로컬 관측 스냅샷. 브라우저에는 합계와 수치만 전달한다."""
from collections import Counter
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import median
from uuid import uuid4
import os
import sqlite3

from .observation import stages


def _read(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=.5)
    db.execute('BEGIN')
    return db


def snapshot(source: Path, queue: Path) -> dict:
    if not queue.is_file():
        return {}
    with closing(_read(queue)) as q:
        since = q.execute('SELECT since FROM boundary WHERE id=1').fetchone()[0]
        pending, stuck = q.execute('SELECT count(*), coalesce(sum(tries>=3),0) FROM pending WHERE body IS NOT NULL').fetchone()
        rows = []
        if q.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='performance'").fetchone():
            rows = q.execute('SELECT prefill,decode,gpu,vram,cpu,ram FROM performance ORDER BY rowid DESC LIMIT 500').fetchall()[::-1]
    data: dict[str, object] = {k: [r[i] for r in rows if type(r[i]) is int] for i,k in enumerate(('prefill','decode','gpu','vram','cpu','ram'))}
    with closing(_read(source)) as db:
        events = list(stages(db, since))
        waiting = 0
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='job_versions' AND type='table'").fetchone():
            waiting = db.execute('''SELECT count(*) FROM job_versions j WHERE state='WAIT' AND sent IS NOT NULL
                AND replied IS NULL AND EXISTS (SELECT 1 FROM slack_intake_events e JOIN slack_intake_runs r USING(run_id)
                WHERE e.run_id=j.run_id AND e.kind='APPROVED' AND e.recorded_at>=? AND r.status='APPROVED')
                AND NOT EXISTS (SELECT 1 FROM job_versions v WHERE v.run_id=j.run_id AND v.item=j.item AND v.version>j.version)''', (since,)).fetchone()[0]
    counts = Counter(e['name'] for e in events)
    latest = max((e for e in events if e['name'] == 'llm.extract' and e['status']['code'] == 1),
                 key=lambda e: int(e['endTimeUnixNano']), default=None)
    if latest:
        for attr in latest['attributes']:
            if attr['key'] in ('input_tokens', 'output_tokens') and 'intValue' in attr['value']:
                data[attr['key']] = int(attr['value']['intValue'])
    def runs(*names: str) -> set[str]:
        return {e['traceId'] for e in events if e['name'] in names}
    drafts = runs('draft_extraction_succeeded','draft_extraction_retry_succeeded')
    errors = {e['traceId'] for e in events if e['status']['code']==2}
    data.update(since=since, attempts=len(rows), waiting=waiting, stuck=stuck, pending=pending,
                intake=counts['approved'], drafts=len(drafts), errors=len(errors),
                edited=len(drafts & runs('wait.first_edit','slack_draft_edited')),
                sent=counts['assignment.sent'], review=counts['assignment.review'],
                accepted=counts['assignment.accept'], reassigned=counts['assignment.reassigned'],
                restored=counts['publish.notion_compensated'], retry=counts['draft_extraction_retry_succeeded'])
    for key in ('speech.asr','speech.diarize','llm.extract','wait.speaker','wait.approval.approved'):
        data[key] = [(int(e['endTimeUnixNano'])-int(e['startTimeUnixNano']))/1e9 for e in events
                     if e['name']==key and e['status']['code']==1 and int(e['endTimeUnixNano'])>int(e['startTimeUnixNano'])]
    return data


def render(d: dict) -> str:
    def n(key: str) -> str:
        return f'{d[key]:,}' if key in d else '—'
    def rate(key: str, base: str) -> str:
        return f'{d[key]/d[base]:.1%} · {d[key]}/{d[base]}' if d.get(base) else '—'
    def line(label: str, value: str) -> str:
        return f'<div>{label}<b>{value}</b></div>'
    def measure(key: str, label: str, unit: str, scale: int = 1, peak: bool = False) -> str:
        values = d.get(key, [])
        stat = max if peak else median
        value = f'{stat(values)/scale:,.2f} {unit} · n={len(values)}' if values else '—'
        if key in ('prefill','decode') and len(values)>1:
            recent = values[-30:]
            points = ' '.join(f'{i*100/(len(recent)-1):.2f},{22-v*21/max(1,max(recent)):.2f}' for i,v in enumerate(recent))
            value += f'<svg viewBox="0 0 100 24"><polyline points="{points}" fill="none" stroke="#22b893"/></svg>'
        return line(label,value)
    stamp = datetime.now().strftime('%Y.%m.%d %H:%M:%S')
    status = '관측 시작 전 · 기록 없음' if not d else '집계 시작 '+datetime.fromtimestamp(d['since']).strftime('%Y.%m.%d %H:%M')
    warning = '<aside>전송 한도 도달 · 관측 서버와 인증 상태 확인 필요</aside>' if d.get('stuck') else ''
    return f'''<!doctype html><html lang="ko"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>회의 운영 현황</title>
<style>*{{box-sizing:border-box}}body{{background:#101923;color:#eef5ff;margin:5%;font:14px/1.6 system-ui,sans-serif}}main{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,350px),1fr));gap:16px}}section{{background:#192737;border:1px solid #2a3c50;border-radius:16px;padding:20px}}div{{display:flex;justify-content:space-between;gap:10px;padding:9px 0;border-bottom:1px solid #2b3949;color:#bfcede}}b{{font-variant-numeric:tabular-nums;color:white;text-align:right}}h2{{font-size:17px;margin:0 0 12px}}h1{{margin:6px 0}}a,small{{color:#66dfbe}}a{{float:right}}p{{color:#a9bcd1;font-size:13px}}aside{{padding:14px;background:#734321;margin-bottom:12px}}svg{{display:block;width:110px;margin-left:auto}}</style>
<meta http-equiv="refresh" content="10">
<style>body{{max-width:1120px;margin:4vh auto;padding:0 4%}}header{{background:#123535;border:1px solid #28605a;border-radius:16px;padding:20px;margin:16px 0}}header strong{{display:block;font:600 clamp(23px,4vw,36px) system-ui;color:#8ef4d7;font-variant-numeric:tabular-nums}}header p{{margin:5px 0 0}}button{{border:1px solid #46617c;color:inherit;background:transparent;border-radius:8px;padding:5px 10px;cursor:pointer}}</style>
<a href="http://127.0.0.1:3000/" target="_blank" rel="noreferrer">Langfuse ↗</a><small>LOCAL / OPERATIONS</small><h1>회의 운영 현황</h1><p>{status}　·　마지막 집계 {stamp}　·　10초마다 화면 갱신　<button onclick="location.reload()">새로고침</button></p>{warning}
<header>최근 성공한 초안 추출 · 토큰 수<strong>전체 입력 {n('input_tokens')}　/　출력 {n('output_tokens')}</strong><p>전체 입력은 전사본과 추출 지시문, 화자·날짜 등 요청 정보를 포함합니다.</p></header><main>
<section><h2>01　처리 현황</h2>{line('승인 접수 / 초안 생성',n('intake')+' / '+n('drafts'))}{measure('speech.asr','전사','초')}{measure('speech.diarize','화자 분리','초')}{measure('llm.extract','초안 추출 전체','초')}{measure('wait.speaker','화자 확인 대기','초')}{measure('wait.approval.approved','게시 승인 대기','초')}<p>완료 구간 중앙값 · 사람 대기는 처리 시간과 별도</p></section>
<section><h2>02　모델과 자원</h2>{measure('prefill','프리필','tok/s',1000)}{measure('decode','디코딩','tok/s',1000)}{measure('gpu','GPU 0 최고 사용률','%',100,True)}{measure('vram','VRAM 최고 사용량','GiB',2**30,True)}{measure('cpu','CPU 최고 사용률','%',100,True)}{measure('ram','RAM 최고 사용량','GiB',2**30,True)}<p>최근 추출 {n('attempts')}회 (최대 500) · 속도 중앙값 / 추세 최근 30개 유효값</p></section>
<section><h2>03　검토와 배정</h2>{line('수정된 회의 / 초안',rate('edited','drafts'))}{line('수락 / 발송',rate('accepted','sent'))}{line('재검토 요청 / 발송',rate('review','sent'))}{line('재배정 버전',n('reassigned'))}{line('현재 응답 대기',n('waiting'))}<p>발송은 버전별 집계 · 대기는 최신 버전만 · 수정률은 정확도가 아님</p></section>
<section><h2>04　장애와 복구</h2>{line('오류 이력이 있는 회의',n('errors'))}{line('추출 재시도 성공',n('retry'))}{line('Notion 원복 성공 이벤트',n('restored'))}{line('미전송 관측값',n('pending'))}{line('그중 시도 한도 도달',n('stuck'))}<p>복구 후에도 오류 이력 유지 · 업무 재실행 없음</p></section></main><p>SQLite 기준 · — 는 관측값 또는 분모 없음 · n은 유효 표본 수</p></html>'''


def refresh(source: Path, queue: Path | None, out: Path) -> None:
    page = render(snapshot(source, queue) if queue else {})
    out.parent.mkdir(parents=True, exist_ok=True)
    temp = out.with_name(f'.{uuid4().hex}.tmp')
    try:
        temp.write_text(page, encoding='utf-8')
        temp.replace(out)
    finally:
        temp.unlink(missing_ok=True)


if __name__ == '__main__':
    home = Path(os.environ['LOCALAPPDATA'])
    root = home/'JeonggiSlackPrivateReview/runtime/.runtime'
    queues = list(root.glob('langfuse-*.sqlite3'))
    if len(queues)>1:
        raise SystemExit('여러 프로젝트가 있어 자동 집계를 중단합니다.')
    out = home/'JeonggiLangfuse/dashboard.html'
    refresh(root/'state.sqlite3', queues[0] if queues else None, out)
    print(out)
