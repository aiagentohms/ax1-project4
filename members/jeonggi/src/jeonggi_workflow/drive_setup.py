"""운영자가 명시적으로 실행하는 비공개 Drive 테스트 준비 명령."""

import argparse
import json
import logging
import os
import sqlite3
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

from .config import DRIVE_FILE_SCOPE, LOOPBACK, DriveSettings, Settings, external_drive_env
from .integrations.drive import GOOGLE_TOKEN_URI, DriveOAuth, DriveRequestError, GoogleDriveAPI
from .storage.drive_intake import DriveStore
from .workflow.drive_intake import DriveFeed

_AUTH_URIS = frozenset({"https://accounts.google.com/o/oauth2/auth", "https://accounts.google.com/o/oauth2/v2/auth"})


def _authorize(client_json: Path, out_env: Path) -> None:
    destination = external_drive_env(out_env)
    if destination.exists():
        raise ValueError("Drive 인증 .env가 이미 있습니다. 기존 파일을 덮어쓰지 않습니다.")
    if not destination.parent.is_dir():
        raise ValueError("저장소 밖의 개인 인증 폴더를 먼저 만드세요.")

    try:
        config = json.loads(client_json.read_text(encoding="utf-8-sig"))
        client = config.get("installed") if isinstance(config, dict) else None
        if not isinstance(client, dict):
            raise ValueError
        allowed = {key: client[key] for key in ("client_id", "client_secret", "auth_uri", "token_uri")}
        if (not all(isinstance(value, str) and value for value in allowed.values())
                or allowed["auth_uri"] not in _AUTH_URIS or allowed["token_uri"] != GOOGLE_TOKEN_URI):
            raise ValueError
    except (OSError, ValueError, KeyError):
        raise ValueError("다운로드한 Google Desktop OAuth 클라이언트 JSON을 지정하세요.") from None

    # https://developers.google.com/workspace/drive/api/quickstart/python
    # 로컬 OAuth 콜백의 요청 로그에는 일회용 코드가 들어갈 수 있다.
    logger = logging.getLogger("google_auth_oauthlib.flow")
    previous = logger.level
    logger.setLevel(logging.WARNING)
    try:
        flow = InstalledAppFlow.from_client_config({"installed": allowed}, [DRIVE_FILE_SCOPE],
                                                   autogenerate_code_verifier=True)
        credentials = flow.run_local_server(host=LOOPBACK, port=0, timeout_seconds=180,
                                            authorization_prompt_message=None, access_type="offline",
                                            prompt="consent select_account")
    except Exception:
        raise ValueError("Google 동의를 완료하지 못했습니다. 테스트 계정 설정과 동의 화면을 확인하세요.") from None
    finally:
        logger.setLevel(previous)
    if not credentials.refresh_token:
        raise ValueError("Drive 갱신 토큰이 발급되지 않았습니다.")
    if credentials.granted_scopes is not None and set(credentials.granted_scopes) != {DRIVE_FILE_SCOPE}:
        raise ValueError("Drive 앱별 파일 권한(drive.file)만 허용해야 합니다.")

    auth = DriveOAuth(allowed["client_id"], allowed["client_secret"], credentials.refresh_token)
    GoogleDriveAPI(auth).start_cursor()
    values = {"DRIVE_CLIENT_ID": auth.client_id, "DRIVE_CLIENT_SECRET": auth.client_secret,
              "DRIVE_REFRESH_TOKEN": auth.refresh_token}
    try:
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            for key, value in values.items():
                stream.write(f"{key}={json.dumps(value)}\n")
    except OSError:
        raise ValueError("별도 Drive 인증 .env를 새로 저장하지 못했습니다. 기존 파일은 덮어쓰지 않습니다.") from None


def main() -> None:
    parser = argparse.ArgumentParser(description="비공개 Drive 테스트 폴더와 변경 알림 구독 준비")
    commands = parser.add_subparsers(dest="command", required=True)
    auth = commands.add_parser("authorize", help="사용자가 직접 Google 동의 후 별도 로컬 .env를 새로 생성")
    auth.add_argument("--client-json", type=Path, required=True)
    auth.add_argument("--out-env", type=Path, required=True)
    folder = commands.add_parser("create-folder", help="앱 전용 비공개 테스트 폴더 한 개를 만들고 조회")
    folder.add_argument("--auth-env", type=Path, required=True)
    watch = commands.add_parser("watch", help="서버와 터널 확인 후 Drive 변경 알림 구독")
    watch.add_argument("--callback", required=True)
    commands.add_parser("stop-watch", help="구독은 중지하고 마지막 처리 위치는 보존")
    args = parser.parse_args()
    try:
        if args.command == "authorize":
            _authorize(args.client_json, args.out_env)
            print("Drive OAuth 읽기 확인을 마치고 로컬 인증 .env를 생성했습니다.")
        elif args.command == "create-folder":
            api = GoogleDriveAPI(DriveOAuth.from_dotenv(args.auth_env))
            print(f"DRIVE_SANDBOX_FOLDER_ID={api.create_sandbox_folder()}")
        else:
            local = Settings(project_dir=Path.cwd())
            settings = DriveSettings.from_dotenv(local.project_dir / ".env")
            api = GoogleDriveAPI(DriveOAuth.from_dotenv(settings.auth_env))
            feed = DriveFeed(DriveStore(local.sqlite_path), api, settings.folder_id)
            if args.command == "watch":
                feed.register_watch(args.callback)
                print("Drive 구독을 등록했습니다. 실제 파일 변경 알림 수신은 별도로 확인하세요.")
            else:
                feed.stop_watch()
                print("Drive 구독을 중지했습니다. 마지막으로 확인한 변경 위치는 유지합니다.")
    except (ValueError, DriveRequestError) as error:
        parser.error(str(error))
    except (OSError, sqlite3.Error):
        parser.error("로컬 Drive 설정 또는 SQLite 기록을 확인하지 못했습니다.")


if __name__ == "__main__":
    main()
