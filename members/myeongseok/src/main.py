"""실행 명령과 사람이 읽는 결과 화면."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone

from .budget import metered
from .control import Store
from .workflow import (
    MEMBER,
    ROOT,
    demo_extractor,
    load_api_key,
    openai_extractor,
    read_practice,
    run,
)


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="P1·P2 회의록 추출을 실행합니다.")
    parser.add_argument("meeting", choices=["P1", "P2"])
    parser.add_argument("--trial", type=int, choices=[1, 2, 3], default=1)
    parser.add_argument("--project", default="dispatch", help="비용을 기록할 등록된 프로젝트 ID")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="입력만 확인. API 호출·저장 없음")
    mode.add_argument("--demo", action="store_true", help="P1 고정 응답 시연. 실제 LLM 결과 아님")
    args = parser.parse_args()
    try:
        if args.preview:
            meeting, transcript = read_practice(args.meeting)
            print(f"{meeting.meeting_id} | {meeting.title} | 회의 날짜 {meeting.date}")
            print(f"참석자 {len(meeting.attendees)}명 / 발화 {len(transcript.splitlines())}줄")
            print("\n" + transcript)
            print("\n입력 확인 완료. API 호출 0회, 비용 $0.")
            return 0
        if args.demo and args.meeting != "P1":
            raise ValueError(
                "--demo는 P1에서 사용하세요. P2 입력은 --preview로 확인할 수 있습니다."
            )
        demo_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
        directory = (
            MEMBER / "demo" / demo_id / "practice"
            if args.demo
            else ROOT / "results" / "myeongseok" / "practice"
        )
        output = directory / f"{args.meeting}_transcript_r{args.trial}.json"
        if output.exists():
            raise FileExistsError(
                "이 회차의 결과가 이미 있습니다. --trial 2 또는 --trial 3을 선택하세요."
            )
        extractor = demo_extractor if args.demo else openai_extractor(load_api_key())
        if not args.demo:
            store = Store(MEMBER / "data" / "control.sqlite3")
            store.project(args.project)
            extractor = metered(extractor, store, args.project, str(output.relative_to(ROOT)))
        state = run(args.meeting, args.trial, output, extractor, demo=args.demo)
        result = state["result"]
        print(
            "\n"
            + (
                "[시연] 미리 작성한 고정 응답입니다. 실제 추출 결과가 아닙니다."
                if args.demo
                else "[실제 실행] OpenAI 응답 결과입니다."
            )
        )
        for index, item in enumerate(result.action_items, 1):
            print(f"할 일 {index}: {item.task}")
            print(f"  담당: {item.owner or '미정'} | 기한: {item.due or '미정'} | {item.status}")
        for item in result.decisions:
            print(f"결정: {item.text}")
        for item in result.open_items:
            print(f"미결: {item.text}")
        metrics = result.run.metrics
        cost = f"${metrics.cost_usd:.8f}" if metrics.cost_usd is not None else "미확정"
        print(
            f"호출 {metrics.llm_calls}회 | 입력 토큰 {metrics.input_tokens} | 출력 토큰 {metrics.output_tokens} | 비용 {cost}"
        )
        print(f"저장: {output}")
        for error in result.run.errors:
            print(f"오류: {error}")
        print("형식 검사 통과와 추출 내용의 정답 여부는 별개입니다.")
        return 0 if state["passed"] and not result.run.errors else 1
    except (OSError, ValueError) as exc:
        # 이 메시지는 파일·설정 오류만 출력하며 API 오류 원문은 별도로 숨깁니다.
        print(f"실행 중단: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
