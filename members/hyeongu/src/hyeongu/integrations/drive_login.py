"""회의 파일을 저장할 Google 계정을 한 번 연결한다. 브라우저에서 직접 허락한다.

실행: python -m hyeongu.integrations.drive_login <OAuth 클라이언트 JSON 파일>
"""

import sys
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

from hyeongu import ROOT
from hyeongu.core.config import settings
from hyeongu.integrations.drive import SCOPES

WAIT_SECONDS = 300


def login(client_file: Path) -> Path:
    """허락받은 토큰을 GOOGLE_DRIVE_TOKEN_FILE에 저장한다. 토큰은 화면에 보여 주지 않는다."""
    if not settings.google_drive_token_file:
        raise SystemExit(".env에 GOOGLE_DRIVE_TOKEN_FILE을 먼저 넣어 주세요.")

    token_file = Path(settings.google_drive_token_file).resolve()

    for path in (token_file, client_file.resolve()):
        if path.is_relative_to(ROOT):
            raise SystemExit(f"저장소 밖에 두어야 합니다: {path}")

    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), SCOPES)
    # consent를 붙여야 다시 연결할 때도 refresh token을 준다
    credentials = flow.run_local_server(port=0, prompt="consent", timeout_seconds=WAIT_SECONDS)

    if not credentials.refresh_token:
        raise SystemExit("오래 쓰는 토큰을 받지 못했습니다. 다시 실행해 주세요.")

    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(credentials.to_json(), encoding="utf-8")

    return token_file


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    print("연결했습니다. 토큰 파일:", login(Path(sys.argv[1])))
