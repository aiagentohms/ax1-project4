"""앱 가상환경에서 실행해 분리된 로컬 전사 서버를 시작한다."""
from pathlib import Path
import os
import subprocess
import secrets
import socket
import httpx

from dotenv import dotenv_values, set_key

ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    settings_path = ROOT / ".env"
    settings = dotenv_values(settings_path, interpolate=False)
    if not settings.get("SPEECH_TOKEN"):
        set_key(settings_path, "SPEECH_TOKEN", secrets.token_urlsafe(40))
        settings = dotenv_values(settings_path, interpolate=False)
    with socket.socket() as connection:
        occupied = connection.connect_ex(("127.0.0.1", 8100)) == 0
    if occupied:
        response = httpx.get("http://127.0.0.1:8100/health",
            headers={"Authorization": "Bearer " + str(settings["SPEECH_TOKEN"])}, timeout=10,
            follow_redirects=False)
        if response.status_code != 200:
            raise SystemExit("8100 포트 사용 중: 기존 서버와 전용 토큰을 확인하세요.")
        print("로컬 전사 서버가 이미 실행 중입니다.")
        return
    environment = os.environ.copy()
    temporary = ROOT / "data" / "speech_tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    environment.update({
        "SPEECH_TOKEN": str(settings["SPEECH_TOKEN"]),
        "SPEECH_HOST": "127.0.0.1",
        "SPEECH_PORT": "8100",
        "HF_HOME": str(ROOT / "data" / "speech_models"),
        "HF_HUB_DISABLE_TELEMETRY": "1",
        "USE_HUB_KERNELS": "0",
        "PYTHONUTF8": "1",
        "TEMP": str(temporary),
        "TMP": str(temporary),
        "PATH": str(ROOT / "data" / "bin") + os.pathsep + environment.get("PATH", ""),
    })
    executable = ROOT / "data" / "speech-venv" / "Scripts" / "python.exe"
    subprocess.run([str(executable), str(ROOT / "speech_service" / "server.py")],
                   env=environment, check=True)


if __name__ == "__main__":
    main()
