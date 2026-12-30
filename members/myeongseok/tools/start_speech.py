"""앱 가상환경에서 실행해 분리된 로컬 전사 서버를 시작한다."""

import os
import secrets
import socket
import subprocess
import sys
from pathlib import Path

import httpx
from dotenv import dotenv_values, set_key

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT.parents[1]) not in sys.path:
    sys.path.insert(0, str(ROOT.parents[1]))
from members.myeongseok.tools.launch_dispatch import launch_lock  # noqa: E402


def reuse_existing() -> bool:
    with socket.socket() as connection:
        connection.settimeout(1)
        occupied = connection.connect_ex(("127.0.0.1", 8100)) == 0
    if not occupied:
        return False
    settings = dotenv_values(ROOT / ".env", interpolate=False)
    if not settings.get("SPEECH_TOKEN"):
        raise SystemExit("8100 포트 사용 중: 기존 토큰이 없으므로 새 토큰으로 덮어쓰지 않았습니다.")
    response = httpx.get(
        "http://127.0.0.1:8100/health",
        headers={"Authorization": "Bearer " + str(settings["SPEECH_TOKEN"])},
        timeout=10,
        follow_redirects=False,
        trust_env=False,
    )
    try:
        info = response.json() if response.status_code == 200 else {}
    except ValueError:
        info = {}
    if not isinstance(info, dict) or not isinstance(info.get("models"), list) or not info["models"]:
        raise SystemExit("8100 포트 사용 중: 기존 서버와 전용 토큰을 확인하세요.")
    print("로컬 전사 서버가 이미 실행 중입니다.")
    return True


def run_server() -> None:
    settings_path = ROOT / ".env"
    settings = dotenv_values(settings_path, interpolate=False)
    if not settings.get("SPEECH_TOKEN"):
        set_key(settings_path, "SPEECH_TOKEN", secrets.token_urlsafe(40))
        settings = dotenv_values(settings_path, interpolate=False)
    environment = os.environ.copy()
    temporary = ROOT / "data" / "speech_tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    environment.update(
        {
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
        }
    )
    executable = ROOT / "data" / "speech-venv" / "Scripts" / "python.exe"
    subprocess.run(
        [str(executable), str(ROOT / "speech_service" / "server.py")], env=environment, check=True
    )


def main() -> None:
    if reuse_existing():
        return
    # 포트가 열리기 전 모델 로딩 단계에도 중복 GPU 로드·토큰 재생성을 막는다.
    with launch_lock(ROOT / "data/runtime/speech-start"):
        if not reuse_existing():
            run_server()


if __name__ == "__main__":
    main()
