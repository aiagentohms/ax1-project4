"""사용자가 필요할 때 세 서비스를 한 번에 시작하는 로컬 실행 도구."""

from __future__ import annotations

import ctypes
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values

from members.myeongseok.src.workflow import MEMBER, ROOT


class LaunchError(RuntimeError):
    pass


def alive(pid: int) -> bool:
    if not 0 < pid <= 0xFFFFFFFF:
        return False
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    try:
        code = wintypes.DWORD()
        return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259
    finally:
        kernel.CloseHandle(handle)


@contextmanager
def launch_lock(folder: Path) -> Iterator[None]:
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "launcher.lock").open("a+b") as stream:
        stream.seek(0)
        if not stream.read(1):
            stream.write(b"1")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LaunchError(
                "다른 실행 창에서 준비 중입니다. 그 창의 완료 안내를 기다리세요."
            ) from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def ready(name: str) -> bool:
    settings = dotenv_values(MEMBER / ".env", interpolate=False)
    try:
        with httpx.Client(timeout=3, follow_redirects=False, trust_env=False) as client:
            if name == "slack":
                response = client.get("http://127.0.0.1:8000/healthz")
                data = response.json() if response.status_code == 200 else {}
                return isinstance(data, dict) and data.get("scope") == "slack-intake"
            if name == "speech":
                token = settings.get("SPEECH_TOKEN") or ""
                response = client.get(
                    "http://127.0.0.1:8100/health", headers={"Authorization": "Bearer " + token}
                )
                if response.status_code in {401, 403}:
                    raise LaunchError(
                        "전사 서버의 인증 설정을 확인하세요. 다른 서버를 중복 실행하지 않았습니다."
                    )
                data = response.json() if response.status_code == 200 else {}
                return (
                    isinstance(data, dict)
                    and isinstance(data.get("models"), list)
                    and bool(data["models"])
                )
            if name == "tunnel":
                response = client.get("http://127.0.0.1:4040/api/endpoints")
                data = response.json() if response.status_code == 200 else {}
                endpoints = data.get("endpoints", []) if isinstance(data, dict) else []
                endpoint = (settings.get("NGROK_DEV_URL") or "").rstrip("/")
                target = urlsplit(endpoint)
                if (
                    not isinstance(endpoints, list)
                    or target.scheme != "https"
                    or not target.hostname
                    or target.username
                    or target.password
                    or target.port not in {None, 443}
                    or target.path not in {"", "/"}
                    or target.query
                    or target.fragment
                    or not target.hostname.endswith(
                        (".ngrok-free.app", ".ngrok-free.dev", ".ngrok.app", ".ngrok.dev")
                    )
                    or not any(
                        isinstance(item, dict)
                        and isinstance(item.get("url"), str)
                        and item["url"].rstrip("/") == endpoint
                        for item in endpoints
                    )
                ):
                    return False
                # 검사 API가 켜진 것만으로 성공하지 않고 실제 공개 경로도 확인한다.
                public = client.get(
                    endpoint + "/healthz", headers={"ngrok-skip-browser-warning": "1"}
                )
                body = public.json() if public.status_code == 200 else {}
                return isinstance(body, dict) and body.get("scope") == "slack-intake"
    except (httpx.HTTPError, ValueError):
        return False
    return False


def port_open(name: str) -> bool:
    with socket.socket() as connection:
        connection.settimeout(0.5)
        return (
            connection.connect_ex(
                ("127.0.0.1", {"slack": 8000, "speech": 8100, "tunnel": 4040}[name])
            )
            == 0
        )


def ensure_service(name: str, arguments: list[str], folder: Path, timeout: int) -> None:
    if ready(name):
        print(name + ": 이미 실행 중인 서비스 재사용", flush=True)
        return
    record = folder / (name + ".pid.json")
    pid = None
    if record.exists():
        try:
            pid = int(json.loads(record.read_text())["pid"])
        except (ValueError, KeyError, TypeError):
            pass
    process = None
    existing = pid is not None and alive(pid)
    if not existing and port_open(name):
        raise LaunchError(
            name + ": 포트가 사용 중이지만 서비스 확인에 실패했습니다. 중복 실행하지 않았습니다."
        )
    if not existing:
        flags = (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            if os.name == "nt"
            else 0
        )
        with (
            (folder / (name + ".stdout.log")).open("ab") as output,
            (folder / (name + ".stderr.log")).open("ab") as errors,
        ):
            process = subprocess.Popen(
                [sys.executable, "-X", "utf8", "-u", *arguments],
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=errors,
                creationflags=flags,
                close_fds=True,
                start_new_session=os.name != "nt",
            )
        record.write_text(json.dumps({"pid": process.pid}), encoding="utf-8")
    print(name + ": 준비 중 (전사 모델의 첫 로딩은 수 분 걸릴 수 있습니다)", flush=True)
    began, next_notice = time.monotonic(), 15
    deadline = began + timeout
    while time.monotonic() < deadline:
        if ready(name):
            print(name + ": 준비 완료", flush=True)
            return
        if process is not None and process.poll() is not None:
            raise LaunchError(name + ": 실행이 종료됐습니다. data/runtime 로그를 확인하세요.")
        if existing and pid is not None and not alive(pid):
            raise LaunchError(
                name + ": 준비 중 기존 프로세스가 종료됐습니다. 로그 확인 후 다시 실행하세요."
            )
        elapsed = int(time.monotonic() - began)
        if elapsed >= next_notice:
            print(name + f": {elapsed}초째 준비 중", flush=True)
            next_notice = elapsed + 15
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(1, remaining))
    raise LaunchError(name + ": 준비 시간 한도를 넘었습니다. 중복 실행하지 말고 로그를 확인하세요.")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
    folder = MEMBER / "data/runtime"
    try:
        with launch_lock(folder):
            ensure_service(
                "slack", ["-m", "members.myeongseok.src.slack_server", "--port", "8000"], folder, 45
            )
            settings = dotenv_values(MEMBER / ".env", interpolate=False)
            if (settings.get("STT_ENABLED") or "false").lower() == "true":
                ensure_service("speech", [str(MEMBER / "tools/start_speech.py")], folder, 300)
            else:
                print("speech: 음성 기능이 꺼져 있어 모델 기동 생략", flush=True)
            ensure_service("tunnel", ["-m", "members.myeongseok.src.tunnel"], folder, 75)
        print("준비 완료. #test-oms에 파일을 올리세요. 이 창은 닫아도 됩니다.")
        print("PC 종료·재부팅 후에는 Start_Dispatch.cmd를 다시 실행하세요.")
        return 0
    except LaunchError as exc:
        print(str(exc))
    except Exception as exc:
        print(
            "실행 준비 실패: " + type(exc).__name__ + ". 키 값 없이 data/runtime 로그를 확인하세요."
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
