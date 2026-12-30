"""창에서 연 HTTPS 시험 수신기의 확인 및 해당 Drive 구독만 종료한다."""
from collections.abc import Callable
from contextlib import AbstractContextManager, closing
from http.client import HTTPException, HTTPSConnection
from http.server import ThreadingHTTPServer
from threading import Event, Thread
from time import time
from urllib.parse import urlsplit

from .config import DRIVE_NOTIFICATION_PATH
from .integrations.drive import DriveRequestError
from .server import LISTENER_HEADER
from .workflow.drive_intake import DriveFeed


class WindowError(RuntimeError):
    """운영자에게 표시해도 되는 설정·준비 오류."""


def https_host(address: str, *, path: str = "") -> str:
    try:
        parsed = urlsplit(address)
        host = parsed.hostname
    except ValueError:
        raise WindowError("지정된 ngrok HTTPS 주소가 유효하지 않습니다.") from None
    if (parsed.scheme != "https" or not host or parsed.netloc != host or "." not in host
            or parsed.path != path or parsed.query or parsed.fragment):
        raise WindowError("지정된 ngrok HTTPS 호스트와 콜백 경로를 확인하세요.")
    return host


def _probe(host: str, identity: str) -> bool:
    # HTTPS가 살아 있다는 것만으로는 이 실행의 수신기인지 알 수 없다. 리디렉션을 따르지 않는다.
    try:
        headers = {"ngrok-skip-browser-warning": "1"}
        with closing(HTTPSConnection(host, timeout=3)) as conn:
            conn.request("GET", "/health", headers=headers)
            with conn.getresponse() as result:
                if (result.status != 200 or result.getheader(LISTENER_HEADER) != identity
                        or result.read(128) != b'{"status":"ok"}\n'):
                    return False
        with closing(HTTPSConnection(host, timeout=3)) as conn:
            conn.request("POST", "/slack/interactions", b"payload=%7B%7D",
                         {**headers, "Content-Type": "application/x-www-form-urlencoded"})
            with conn.getresponse() as result:
                if result.status != 401:
                    return False
        with closing(HTTPSConnection(host, timeout=3)) as conn:
            conn.request("POST", DRIVE_NOTIFICATION_PATH, b"", headers)
            with conn.getresponse() as result:
                return result.status == 401
    except (OSError, ValueError, HTTPException):
        return False


def run_window(server: ThreadingHTTPServer, feed: DriveFeed, address: str, identity: str, stop: Event,
               display: Callable[[str], None], *, tunnel: AbstractContextManager[None],
               workers: AbstractContextManager[None]) -> None:
    host = https_host(address, path=DRIVE_NOTIFICATION_PATH)
    if stop.is_set():
        return
    # 시작된 요청은 서버 종료 때까지 마칠 수 있도록 받는 스레드와 분리한다.
    server.daemon_threads = False
    thread = Thread(target=server.serve_forever, name="slack-window-callback")
    thread.start()
    try:
        # 이 수신기의 바인딩이 끝난 다음에만 로컬 콜백 포트를 공개한다.
        with tunnel:
            display("이 실행의 공개 HTTPS 수신 경로 확인 중…")
            for _ in range(8):
                if stop.is_set():
                    return
                if _probe(host, identity):
                    break
                stop.wait(0.7)
            else:
                raise WindowError("다른 서버 또는 터널이거나 HTTPS 콜백이 준비되지 않았습니다. ngrok 주소와 포트를 확인하세요.")
            if stop.is_set():
                return
            try:
                watch = feed.register_watch(address)
            except (DriveRequestError, ValueError) as error:
                raise WindowError(f"Drive 구독을 시작하지 못했습니다: {error}") from None
            try:
                if not watch.active:
                    raise WindowError("Google Drive가 유효한 구독을 반환하지 않았습니다.")
                with workers:
                    display("준비 완료 — Slack 접수 및 DM 검토 가능. 로컬 창과 PC를 켜 두세요.")
                    try:
                        stop.wait(max(0, watch.expires_at - time()))
                    finally:
                        server.shutdown()
                        display("접수를 닫았습니다. 작업을 마무리하는 중…")
            finally:
                try:
                    feed.stop_watch(expected=watch)
                except DriveRequestError as error:
                    raise WindowError(f"수신기는 닫았지만 Drive 구독 종료는 확인하지 못했습니다: {error} 이전 접수·구독 기록을 확인하세요.") from None
    finally:
        server.shutdown()
        thread.join()
