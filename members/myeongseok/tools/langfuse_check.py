"""키를 출력하지 않고 Langfuse 인증·가상 지표 전송과 재조회를 확인한다."""

from __future__ import annotations

import argparse
import json
import time
from datetime import datetime, timedelta, timezone

from members.myeongseok.src.observability import Telemetry, TraceSettings, make_client
from members.myeongseok.src.workflow import MEMBER

RECORD = MEMBER / "data/runtime/langfuse_smoke.json"


def verify(client, trace_id: str, before: datetime) -> bool:
    # SDK 송신 직후 조회 반영이 늦을 수 있어 쓰기 없이 최대 3회만 확인한다.
    # https://langfuse.com/docs/api-and-data-platform/features/query-via-sdk
    for attempt in range(3):
        result = client.api.observations.get_many(
            trace_id=trace_id,
            from_start_time=before,
            to_start_time=datetime.now(timezone.utc) + timedelta(minutes=1),
            fields="core,basic",
            limit=10,
            request_options={"max_retries": 0, "timeout_in_seconds": 3},
        )
        if result.data:
            return True
        if attempt < 2:
            time.sleep(5)
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--smoke", action="store_true", help="회의 없는 가상 지표 1건 전송·확인")
    action.add_argument(
        "--verify", action="store_true", help="이전 가상 지표를 새 전송 없이 재조회"
    )
    args = parser.parse_args()
    client = None
    try:
        settings = TraceSettings.load()
        if settings is None:
            raise SystemExit("LANGFUSE_ENABLED=true와 키·주소를 .env에 입력해 주세요.")
        client = make_client(settings)
        if not client.auth_check():
            raise RuntimeError("AuthFailed")
        print("Langfuse 인증 성공. 키는 출력하지 않습니다.", flush=True)
        if not (args.smoke or args.verify):
            return
        if args.verify:
            record = json.loads(RECORD.read_text(encoding="utf-8"))
            trace_id = record["trace_id"]
            before = datetime.fromisoformat(record["created_at"]) - timedelta(minutes=1)
        else:
            telemetry = Telemetry(client, state="configured")
            before = datetime.now(timezone.utc) - timedelta(minutes=1)
            with telemetry.span("dispatch.connection_test", metadata={"synthetic": True}) as span:
                if span.raw is None:
                    raise RuntimeError("ObservationFailed")
                trace_id = span.raw.trace_id
            RECORD.parent.mkdir(parents=True, exist_ok=True)
            RECORD.write_text(
                json.dumps({"trace_id": trace_id, "created_at": before.isoformat()}),
                encoding="utf-8",
            )
            client.flush()
        if verify(client, trace_id, before):
            print("가상 지표 저장·재조회 성공: dispatch.connection_test")
            print("LLM 호출·회의 원문·Notion/Calendar 변경은 없습니다.")
            return
        raise SystemExit(
            "지표 저장은 아직 미확인입니다. 잠시 후 --verify로 새 전송 없이 확인하세요."
        )
    except Exception as exc:
        # 서비스의 응답 원문·인증 헤더는 화면에 출력하지 않는다.
        raise SystemExit("Langfuse 연결 확인 실패: " + type(exc).__name__) from None
    finally:
        if client is not None:
            Telemetry(client).shutdown()


if __name__ == "__main__":
    main()
