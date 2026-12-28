""".env 토큰으로 ngrok의 계정 고정 개발 주소를 실행합니다."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values, set_key

from .workflow import MEMBER


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True, write_through=True)
    path = MEMBER / ".env"
    values = dotenv_values(path, interpolate=False)
    token = values.get("NGROK_AUTHTOKEN")
    if not token or not token.strip():
        print(".env의 NGROK_AUTHTOKEN을 입력해 주세요. 토큰을 대화에 보내지 마세요.")
        return 1
    binary = MEMBER / "data" / "bin" / "ngrok.exe"
    if not binary.is_file():
        print("공식 ngrok Windows 실행 파일을 data/bin/ngrok.exe에 준비해 주세요.")
        return 1
    with httpx.Client(timeout=2, trust_env=False) as client:
        try:
            local = client.get("http://127.0.0.1:8000/healthz")
            if local.status_code != 200 or local.json().get("scope") != "slack-intake":
                raise ValueError()
        except (httpx.HTTPError, ValueError):
            print("먼저 Slack 서버를 포트 8000에서 실행해 주세요.")
            return 1
        try:
            client.get("http://127.0.0.1:4040/api/endpoints")
        except httpx.HTTPError:
            pass
        else:
            print("포트 4040에서 다른 ngrok이 실행 중입니다. 해당 실행 상태부터 확인해 주세요.")
            return 1
    # https://ngrok.com/docs/gateway/agent/config
    # 토큰은 .env에서 읽고 자식 프로세스에만 전달합니다. CLI 인수·설정파일·로그에는 넣지 않습니다.
    environment = os.environ.copy()
    environment.pop("NGROK_API_KEY", None)
    environment["NGROK_AUTHTOKEN"] = token.strip()
    config = MEMBER / "data" / "ngrok-local.yml"
    config.write_text(
        'version: "3"\nagent:\n  console_ui: false\n  web_addr: 127.0.0.1:4040\n', encoding="utf-8"
    )
    # https://ngrok.com/docs/gateway/agent/cli
    # --url을 지정하지 않으면 계정에 배정된 고정 개발 주소를 사용합니다.
    process = subprocess.Popen(
        [
            str(binary),
            "http",
            "http://127.0.0.1:8000",
            "--inspect=false",
            "--log=false",
            "--config",
            str(config),
        ],
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    try:
        endpoint = ""
        print("ngrok 고정 개발 주소에 연결 중입니다.")
        # https://ngrok.com/docs/gateway/agent/api#list-endpoints
        with httpx.Client(timeout=2, trust_env=False) as client:
            for _ in range(60):
                if process.poll() is not None:
                    raise RuntimeError(
                        "ngrok 연결에 실패했습니다. 계정 인증·토큰·동시 실행 상태를 확인해 주세요."
                    )
                try:
                    response = client.get("http://127.0.0.1:4040/api/endpoints")
                    response.raise_for_status()
                    endpoints = response.json().get("endpoints", [])
                    if len(endpoints) == 1:
                        endpoint = endpoints[0].get("url", "")
                        if endpoint:
                            break
                except (httpx.HTTPError, ValueError):
                    pass
                time.sleep(1)
        target = urlsplit(endpoint)
        if (
            target.scheme != "https"
            or not target.hostname
            or target.username
            or target.password
            or target.port not in {None, 443}
            or target.path not in {"", "/"}
            or not target.hostname.endswith(
                (".ngrok-free.app", ".ngrok-free.dev", ".ngrok.app", ".ngrok.dev")
            )
        ):
            raise RuntimeError("계정의 HTTPS 개발 주소를 확인할 수 없습니다.")
        endpoint = endpoint.rstrip("/")
        previous = values.get("NGROK_DEV_URL")
        if previous and previous != endpoint:
            raise RuntimeError(
                "저장된 개발 주소와 연결된 계정 주소가 다릅니다. 계정 설정을 확인해 주세요."
            )
        with httpx.Client(timeout=15, follow_redirects=False) as client:
            response = client.get(
                endpoint + "/healthz", headers={"ngrok-skip-browser-warning": "1"}
            )
            if response.status_code != 200 or response.json().get("scope") != "slack-intake":
                raise RuntimeError("공개 주소에서 Slack 서버를 확인하지 못했습니다.")
        set_key(str(path), "NGROK_DEV_URL", endpoint)
        set_key(str(path), "PUBLIC_BASE_URL", endpoint)
        print("공개 연결 확인 완료: " + endpoint)
        print("Event URL: " + endpoint + "/slack/events")
        print("Interactivity URL: " + endpoint + "/slack/interactions")
        print("이 프로세스와 Slack 서버를 켜 두세요. Ctrl+C로 터널을 종료합니다.")
        return process.wait()
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        # HTTP·인증 오류 원문은 출력하지 않습니다.
        print(
            str(exc)
            if isinstance(exc, RuntimeError)
            else "터널 실행 중 오류가 발생했습니다. 설정과 연결을 확인해 주세요."
        )
        return 1
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    raise SystemExit(main())
