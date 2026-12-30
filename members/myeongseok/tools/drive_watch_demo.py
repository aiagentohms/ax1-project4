"""사람이 승인한 가상 전사본 한 개만 전용 폴더에 준비하는 직접 입력 시연."""

import argparse
import hashlib
import json
import sys

from members.myeongseok.src.drive_api import DriveAPI, DriveSettings
from members.myeongseok.src.workflow import MEMBER


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--execute-approved", action="store_true")
    args = parser.parse_args()
    source = MEMBER / "examples" / "drive_watch_demo.txt"
    data = source.read_bytes()
    if not args.execute_approved:
        print("계획: examples/drive_watch_demo.txt 가상 전사본 1개를 기존 전용 폴더에 생성합니다.")
        print(
            "새 업무·결정·미결이 없는 연결 시험이며, 사람의 분석 시작 승인 전에는 LLM 호출하지 않습니다."
        )
        return 0
    settings = DriveSettings.load()
    api = DriveAPI(settings)
    api.check_folder(settings.folder_id)
    digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    record = MEMBER / "data" / "drive_watch_demo.json"
    if record.exists():
        saved = json.loads(record.read_text(encoding="utf-8"))
        if saved["folder"] != settings.folder_id or saved["digest"] != digest:
            raise ValueError("기존 시연의 원본 또는 폴더가 달라 자동 변경하지 않습니다.")
    else:
        saved = {
            "id": api.generate_id(),
            "folder": settings.folder_id,
            "digest": digest,
            "phase": "PREPARED",
        }
        with record.open("x", encoding="utf-8") as handle:
            handle.write(json.dumps(saved))
    metadata = api.metadata(saved["id"])
    if metadata is None:
        if saved["phase"] != "PREPARED":
            raise ValueError("이전 생성 결과가 불명확합니다. 자동으로 새 파일을 만들지 않습니다.")
        saved["phase"] = "CREATING"
        record.write_text(json.dumps(saved), encoding="utf-8")
        # https://developers.google.com/workspace/drive/api/guides/manage-uploads
        api.request(
            "POST",
            "files",
            conflict_ok=True,
            json={
                "id": saved["id"],
                "name": "Drive_직접입력_가상시연.txt",
                "parents": [settings.folder_id],
                "mimeType": "text/plain",
                "appProperties": {"dispatch_test_source": "direct_watch"},
            },
        )
        metadata = api.metadata(saved["id"])
    if (
        not metadata
        or metadata.get("trashed")
        or settings.folder_id not in metadata.get("parents", [])
    ):
        raise ValueError("생성한 시험 파일의 위치를 확인해야 합니다.")
    if int(metadata.get("size", 0)) == 0:
        api.request(
            "PATCH",
            "files/" + saved["id"],
            upload=True,
            params={"uploadType": "media"},
            headers={"Content-Type": "text/plain; charset=utf-8"},
            content=data,
        )
        metadata = api.metadata(saved["id"])
    if metadata.get("md5Checksum") != digest:
        raise ValueError("시연 파일 내용이 다릅니다. 기존 파일을 덮어쓰지 않습니다.")
    saved["phase"] = "READY"
    record.write_text(json.dumps(saved), encoding="utf-8")
    print("가상 전사본 1개 생성·무결성 검사 완료. 감지 후 Slack 회의정보·분석 승인이 필요합니다.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print("직접 입력 시연 중단:", type(exc).__name__, "인증·원문은 출력하지 않습니다.")
        raise SystemExit(1)
