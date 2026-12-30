"""평가 실행기: 평가셋 회의 하나를 전사본부터(transcript) 또는 녹음부터(audio) 돌려 팀 결과 파일을 쓴다.

사용법 (저장소 루트에서)
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P1
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P2 --trial 2
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P1 --preview   (API 호출 없이 입력만 본다)

녹음부터. 실제 전사 서비스를 부르고 사용량이 든다. 회차마다 새로 맡긴다.
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P1 --audio 녹음.m4a
  uv run --project members/youngmin python -m meeting_note_agent.eval_run P1 --audio 녹음.m4a --job <작업 번호>   (맡기고 끊긴 것을 이어서)
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import config, naming
from .graph import build_graph
from .prompt import SYSTEM_PROMPT, build_user_message
from .registration import ToolError
from .stt import Transcriber, open_transcriber, problem, to_transcript, wait
from .transcript import Meeting, Utterance, load_eval_meeting, load_meeting, parse_transcript
from .usage import build_metrics, require_price, stt_row

from shared.schemas.result import ModelUse, ResultFile, RunInfo
from shared.tools.validate import check

PRACTICE = {"P1", "P2", "P3"}


def _workflow_version() -> tuple[str | None, bool]:
    """(커밋 해시 앞 7자리, 내 폴더에 커밋하지 않은 변경이 있는가)."""
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], cwd=config.REPO_ROOT, capture_output=True, text=True).stdout.strip()

    return git("rev-parse", "--short=7", "HEAD") or None, bool(git("status", "--porcelain", "--", "members/" + config.MEMBER))


def result_path(meeting_id: str, trial: int, out_dir: Path | None = None, mode: str = "transcript") -> Path:
    """팀 규약 C4 의 파일 이름: results/<이름>/[practice/]<회의ID>_<방식>_r<회차>.json"""
    base = out_dir or config.RESULTS_DIR
    if meeting_id in PRACTICE:
        #: 연습용 결과는 practice/ 아래에 둔다. 팀 검사기가 폴더 이름까지 본다.
        base = base / "practice"
    return base / f"{meeting_id}_{mode}_r{trial}.json"


def audio_seconds(path: Path) -> float:
    """녹음의 길이. 비용을 정가로 적으려면 필요한데 전사 서비스의 답에는 없어서 여기서 잰다."""
    #: afinfo 는 맥에 처음부터 있는 명령이다. 새로 설치할 것이 없다.
    said = subprocess.run(["afinfo", str(path)], capture_output=True, text=True).stdout
    found = re.search(r"estimated duration: ([\d.]+) sec", said)
    if not found:
        raise SystemExit(f"녹음의 길이를 잴 수 없습니다. 재생되는 파일인지 확인해 주세요: {path}")
    return float(found[1])


@dataclass
class Heard:
    """녹음에서 얻은 것."""

    utterances: list[Utterance]
    usage: list[dict]
    errors: list[str]
    models: list[ModelUse]
    note: str


def hear(meeting: Meeting, audio: Path, job: str | None, service: Transcriber, ask_names) -> Heard:
    """녹음을 맡겨 받아쓰고, 화자 번호에 이름을 붙인다."""
    if why := problem(service, audio.name, audio.stat().st_size):
        raise SystemExit(why)
    #: 맡기기 전에 비용부터 셈한다. 길이를 못 재거나 가격을 모르면 돈을 쓰기 전에 멈춘다.
    usage = [stt_row(service.name, service.model, audio_seconds(audio))]
    resumed = job is not None
    try:
        if job is None:
            job = service.submit(audio, [a["name"] for a in meeting["attendees"]])
            print(f"맡겼습니다. 작업 번호: {job}   (끊기면 같은 명령에 --job {job} 을 붙여 이어 받습니다)", flush=True)
        text = to_transcript(wait(service, job))
    except ToolError as e:
        raise SystemExit(f"받아쓰지 못했습니다: {e}. 결과 파일은 쓰지 않았습니다.")
    utterances, _ = parse_transcript(text)
    if not utterances:
        raise SystemExit("녹음에서 말소리를 찾지 못했습니다. 결과 파일은 쓰지 않았습니다.")

    answer = ask_names(meeting, utterances)
    #: 이름을 못 붙여도 멈추지 않는다. 화자 번호인 채로도 할 일은 뽑히고, 담당자만 규칙 검사가 비운다.
    names = naming.accepted(answer.extraction, meeting)
    labels = dict.fromkeys(u["speaker"] for u in utterances)
    note = f"전사 작업 …{job[-4:]} · 이름 붙이기: " + ", ".join(f"{x}={names.get(x, '모름')}" for x in labels)
    if resumed:
        note += " · 작업 번호로 이어 받아 stt_seconds 와 total_seconds 가 실제보다 짧음"
    return Heard(
        naming.with_names(utterances, names),
        usage + answer.usage,
        [f"이름 붙이기 {e}" for e in answer.errors],
        [
            ModelUse(step="stt", provider=service.name, model=service.model),
            ModelUse(step=naming.STEP, provider="openai", model=config.OPENAI_MODEL, version=answer.model_version, effort=config.OPENAI_REASONING_EFFORT),
        ],
        note,
    )


def run(
    meeting_id: str,
    trial: int,
    out_dir: Path | None = None,
    llm_extract=None,
    *,
    audio: Path | None = None,
    job: str | None = None,
    service: Transcriber | None = None,
    ask_names=naming.ask_names,
) -> Path:
    """회의 하나를 돌려 결과 파일을 쓰고 그 경로를 돌려준다. audio 를 주면 녹음부터 돌린다."""
    mode = "audio" if audio else "transcript"
    path = result_path(meeting_id, trial, out_dir, mode)
    if path.exists():
        #: 팀 규칙: 실패한 실행 결과도 지우지 않는다. 그래서 덮어쓰지 않고, API 를 부르기 전에 멈춘다.
        raise SystemExit(f"이미 있는 결과입니다: {path}\n다시 돌리려면 --trial 로 다른 회차(1~3)를 주세요.")

    try:
        #: 녹음부터 돌릴 때는 대본(script.md)을 열지 않는다.
        meeting, utterances = (load_meeting(meeting_id), []) if audio else load_eval_meeting(meeting_id)
    except FileNotFoundError as e:
        raise SystemExit(f"{meeting_id}: 평가셋에 input.json 또는 script.md 가 없습니다 (M2 · M3 · P3 는 --audio 로 녹음을 주어야 돌립니다). {e.filename}")

    graph = build_graph(llm_extract) if llm_extract else build_graph()
    started_at = datetime.now().astimezone()
    t0 = time.perf_counter()
    heard, stt_seconds = None, None
    if audio:
        heard = hear(meeting, audio, job, service or open_transcriber(), ask_names)
        utterances, stt_seconds = heard.utterances, time.perf_counter() - t0
    #: 여기부터는 두 방식이 같은 길이다. 같은 프롬프트에 `이름: 발언` 만 들어간다 (시각은 보내지 않는다).
    final = graph.invoke({"meeting": meeting, "utterances": utterances, "absent_recipients": [], "usage": heard.usage if heard else [], "errors": heard.errors if heard else []})
    total_seconds = time.perf_counter() - t0
    finished_at = datetime.now().astimezone()

    draft = final.get("draft") or {"action_items": [], "decisions": [], "open_items": []}
    changes = final.get("auto_changes") or []
    version, dirty = _workflow_version()
    notes = [heard.note] if heard else []
    if changes:
        notes.append("규칙 검사가 바꾼 것 %d건: " % len(changes) + " | ".join(f"{c['field']} ← {c['reason']}" for c in changes))
    if dirty:
        notes.append("커밋하지 않은 변경이 있는 코드로 실행")

    result = ResultFile(
        meeting_id=meeting_id,
        input_mode=mode,
        **draft,
        run=RunInfo(
            member=config.MEMBER,
            trial=trial,
            practice=meeting_id in PRACTICE,
            workflow_version=version,
            started_at=started_at,
            finished_at=finished_at,
            models=[
                *(heard.models if heard else []),
                ModelUse(
                    step="extract",
                    provider="openai",
                    model=config.OPENAI_MODEL,
                    version=final.get("model_version"),
                    effort=config.OPENAI_REASONING_EFFORT,
                ),
            ],
            metrics=build_metrics(final.get("usage", []), total_seconds, stt_seconds),
            final_status=final["status"],
            errors=final.get("errors", []),
            notes=" / ".join(notes),
        ),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    if audio:
        #: 팀 규약: 녹음부터 돌렸으면 이름을 붙인 전사본을 옆에 함께 둔다.
        lines = [f"[{u['time']}] {u['speaker']}: {u['text']}" for u in utterances]
        path.with_name(path.stem + ".transcript.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="평가셋 회의 하나를 전사본부터 또는 녹음부터 실행")
    parser.add_argument("meeting_id", help="예: P1, P2, M1")
    parser.add_argument("--trial", type=int, default=1, choices=[1, 2, 3], help="회차 (기본 1)")
    parser.add_argument("--audio", type=Path, help="녹음 파일. 주면 녹음부터 돌린다 (실제 전사, 사용량이 든다)")
    parser.add_argument("--job", help="맡기고 끊긴 녹음의 작업 번호. --audio 와 함께 쓴다")
    parser.add_argument("--preview", action="store_true", help="API 를 부르지 않고 LLM 에 보낼 글만 출력")
    parser.add_argument("--out-dir", type=Path, default=None, help="결과를 쓸 폴더 (기본: results/youngmin)")
    args = parser.parse_args()
    if args.audio and args.preview:
        parser.error("--preview 는 전사본부터 돌릴 때만 됩니다. 녹음은 받아써 봐야 글이 나옵니다")
    if args.job and not args.audio:
        parser.error("--job 은 --audio 와 함께 씁니다")
    if args.audio and not args.audio.is_file():
        parser.error(f"녹음 파일이 없습니다: {args.audio}")

    if args.preview:
        meeting, utterances = load_eval_meeting(args.meeting_id)
        print(SYSTEM_PROMPT)
        print("=" * 60)
        print(build_user_message(meeting, utterances, []))
        return

    require_price(config.OPENAI_MODEL)
    if not os.getenv("OPENAI_API_KEY"):
        raise SystemExit("OPENAI_API_KEY 가 없습니다. members/youngmin/.env.example 을 .env 로 복사해 키를 넣으세요.")

    try:
        path = run(args.meeting_id, args.trial, args.out_dir, audio=args.audio, job=args.job)
    except ToolError as e:
        #: 전사 서비스를 열지 못한 것이다 (키가 없거나 모르는 서비스). 아직 맡긴 것이 없다.
        raise SystemExit(str(e))
    sys.exit(0 if check(path) else 1)


if __name__ == "__main__":
    main()
