"""받아쓰기 실행기: 녹음 파일 하나를 터미널에서 받아써 본다. Slack 과 저장소는 쓰지 않는다.

사용법 (저장소 루트에서). 실제 전사 서비스를 부르고 사용량이 든다. 평가셋과 가상 회의의 녹음만 넣는다.
  uv run --project members/youngmin python -m meeting_note_agent.stt_run 녹음.m4a --names 배수현,노아름
  uv run --project members/youngmin python -m meeting_note_agent.stt_run 녹음.m4a --job <작업 번호>      (전에 맡긴 것의 결과만 받기)
"""
from __future__ import annotations

import argparse
import time
from pathlib import Path

from . import config
from .registration import ToolError
from .stt import Transcriber, open_transcriber, problem, to_transcript, wait
from .transcript import parse_transcript


def run(service: Transcriber, path: Path, names: list[str], job: str | None, folder: Path) -> Path:
    """받아쓴 글을 folder 에 적고 그 자리를 돌려준다."""
    if job is None:
        if why := problem(service, path.name, path.stat().st_size):
            raise SystemExit(why)
        job = service.submit(path, names)
        #: 기다리다 꺼도 이 번호로 결과를 받을 수 있다. 다시 맡기면 사용량이 또 든다.
        print(f"맡겼습니다. 작업 번호: {job}", flush=True)
    text = to_transcript(wait(service, job))
    if not text:
        raise SystemExit("녹음에서 말소리를 찾지 못했습니다.")
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / f"{path.stem}.txt"
    out.write_text(text + "\n", encoding="utf-8")
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="녹음 파일 하나를 받아쓰기 (실제 호출)")
    parser.add_argument("file", type=Path)
    parser.add_argument("--names", default="", help="녹음에 나오는 사람 이름. 쉼표로 여럿")
    parser.add_argument("--job", help="전에 맡긴 작업 번호")
    args = parser.parse_args()
    if not args.job and not args.file.is_file():
        raise SystemExit(f"파일이 없습니다: {args.file}")
    began = time.monotonic()
    names = [n.strip() for n in args.names.split(",") if n.strip()]
    try:
        #: data/ 는 저장소에 올라가지 않는 폴더다.
        out = run(open_transcriber(), args.file, names, args.job, config.MEMBER_DIR / "data" / "transcripts")
    except ToolError as e:
        raise SystemExit(f"받아쓰지 못했습니다: {e}")
    utterances, unread = parse_transcript(out.read_text(encoding="utf-8"))
    speakers = dict.fromkeys(u["speaker"] for u in utterances)
    print(f"{len(utterances)}줄 · 화자 {len(speakers)}명 · 읽지 못한 줄 {unread} · {time.monotonic() - began:.0f}초\n{out}")


if __name__ == "__main__":
    main()
