"""프로그램 전용 Notion DB에 등록 시각 표시를 추가하고 기존 빈 시각을 보완한다."""

import argparse
import json

from dotenv import dotenv_values

from members.myeongseok.src.notion_api import NotionAPI
from members.myeongseok.src.workflow import MEMBER


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="사용자가 변경을 승인한 경우에만 적용")
    args = parser.parse_args()
    settings = dotenv_values(MEMBER / ".env", interpolate=False)
    token, source = settings.get("NOTION_TOKEN"), settings.get("NOTION_DATA_SOURCE_ID")
    if not token or not source:
        raise SystemExit(".env의 Notion 연결 설정이 필요합니다.")
    api = NotionAPI(token, source)
    if not args.apply:
        api.request("GET", "data_sources/" + api.source)
        print("연결 확인 완료. 필드 추가·기존 시각 보완은 사용자 승인 후 --apply로 실행합니다.")
        return
    print(json.dumps(api.migrate_timestamps(), ensure_ascii=False))


if __name__ == "__main__":
    main()
