"""로컬 Google 로그인과 앱 전용 보관 폴더 초기화 도구."""

from __future__ import annotations

import argparse
import sys

from dotenv import set_key
from google_auth_oauthlib.flow import InstalledAppFlow

from .drive_api import SCOPE, DriveAPI, DriveSettings
from .workflow import MEMBER


def login(watch: bool = False) -> None:
    # https://developers.google.com/identity/protocols/oauth2/native-app
    settings = DriveSettings.load(require_ready=False)
    flow = InstalledAppFlow.from_client_config(
        {
            "installed": {
                "client_id": settings.client_id.get_secret_value(),
                "client_secret": settings.client_secret.get_secret_value(),
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://localhost"],
            }
        },
        scopes=["https://www.googleapis.com/auth/drive.readonly"] if watch else [SCOPE],
        autogenerate_code_verifier=True,
    )
    print("브라우저에서 보관할 Google 계정으로 로그인하고 Drive 파일 접근을 허용해 주세요.")
    credentials = flow.run_local_server(
        host="localhost",
        bind_addr="127.0.0.1",
        port=0,
        authorization_prompt_message="",
        success_message="Google 연결이 완료됐습니다. 이 창을 닫고 작업 화면으로 돌아가 주세요.",
        timeout_seconds=180,
        access_type="offline",
        prompt="consent",
    )
    if not credentials.refresh_token:
        raise ValueError("갱신 토큰을 받지 못했습니다. 다시 로그인해 주세요.")
    set_key(
        str(MEMBER / ".env"),
        "GOOGLE_DRIVE_WATCH_REFRESH_TOKEN" if watch else "GOOGLE_REFRESH_TOKEN",
        credentials.refresh_token,
    )
    print("로그인 완료. 갱신 토큰을 .env에 저장했습니다. 값은 출력하지 않습니다.")


def init_folder() -> None:
    settings = DriveSettings.load(require_ready=False)
    if not settings.refresh_token.get_secret_value():
        raise ValueError("먼저 drive_setup login을 실행해 주세요.")
    api = DriveAPI(settings)
    identity = settings.folder_id
    if not identity:
        identity = api.generate_id()
        set_key(str(MEMBER / ".env"), "GOOGLE_DRIVE_FOLDER_ID", identity)
    api.create_folder(identity)
    print("전용 보관 폴더 준비 완료: https://drive.google.com/drive/folders/" + identity)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Google Drive 연결 준비")
    parser.add_argument("command", choices=["login", "watch-login", "init-folder", "check"])
    command = parser.parse_args().command
    try:
        if command == "login":
            login()
        elif command == "watch-login":
            login(watch=True)
        elif command == "init-folder":
            init_folder()
        else:
            settings = DriveSettings.load()
            DriveAPI(settings).check_folder(settings.folder_id)
            print("Drive 인증·전용 보관 폴더 확인 성공.")
    except Exception as exc:
        # OAuth·HTTP 오류 원문에는 키나 인증 코드가 포함될 수 있습니다.
        print(
            "Drive 연결 준비 실패 (" + type(exc).__name__ + "). 설정·계정 권한을 확인해 주세요.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
