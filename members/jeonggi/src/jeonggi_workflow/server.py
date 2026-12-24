"""루프백에서만 수신하는 로컬 HTTP 진입점."""

import argparse
import json
from contextlib import nullcontext
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import socket
from socketserver import BaseServer

from .config import DRIVE_NOTIFICATION_PATH, LOOPBACK, DriveSettings, Settings, SlackSettings
from .integrations.drive import DriveOAuth, GoogleDriveAPI
from .integrations.local_speech.arguments import add_engine_arguments, engine_config
from .integrations.local_speech.backend import LocalSpeechBackend
from .integrations.slack import SlackWebAPI
from .storage.drive_intake import DriveStore
from .storage.slack_intake import IntakeStore
from .workflow.drive_intake import DRIVE_HEADERS, DriveFeed, DriveIntake
from .workflow.drive_transcription import DriveTranscriber
from .workflow.slack_intake import SlackIntake
from .workflow.speech import SpeechError

_MAX_CALLBACK_BYTES = 128 * 1024


class _Handler(BaseHTTPRequestHandler):
    def __init__(
        self, request: socket, client_address: tuple[str, int], server: BaseServer,
        *, intake: SlackIntake | None, drive_feed: DriveFeed | None,
    ) -> None:
        self._intake = intake
        self._drive_feed = drive_feed
        super().__init__(request, client_address, server)

    def do_GET(self) -> None:
        if self.path != "/health":
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        body = b'{"status":"ok"}\n'
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        if self.path == DRIVE_NOTIFICATION_PATH and self._drive_feed is not None:
            self._drive_callback(self._drive_feed)
            return
        if self.path != "/slack/interactions" or self._intake is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            self.send_error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
            return
        lengths = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or len(lengths[0]) > 9 or not lengths[0].isascii() or not lengths[0].isdecimal()):
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        length = int(lengths[0])
        if not 0 < length <= _MAX_CALLBACK_BYTES:
            self.send_error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return
        signature_headers: dict[str, str] = {}
        for name in ("X-Slack-Signature", "X-Slack-Request-Timestamp"):
            values = self.headers.get_all(name, [])
            if len(values) != 1:
                self.send_error(HTTPStatus.UNAUTHORIZED)
                return
            signature_headers[name] = values[0]
        self.connection.settimeout(2)
        try:
            raw = self.rfile.read(length)
        except TimeoutError:
            self.send_error(HTTPStatus.REQUEST_TIMEOUT)
            return
        if len(raw) != length:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return

        result = self._intake.handle(raw, signature_headers)
        body = json.dumps(result.payload, ensure_ascii=False).encode("utf-8") if result.payload else b""
        self.send_response(result.status)
        self.send_header("Content-Length", str(len(body)))
        if body:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.wfile.flush()
        if result.after_ack:
            result.after_ack()

    def _drive_callback(self, feed: DriveFeed) -> None:
        headers: dict[str, str] = {}
        for name in DRIVE_HEADERS:
            values = self.headers.get_all(name, [])
            if len(values) != 1:
                self.send_error(HTTPStatus.UNAUTHORIZED)
                return
            headers[name] = values[0]
        # 알림의 본문은 입력으로 받지 않고 HTTP/1.0 응답 뒤 연결을 닫는다.
        self.send_response(feed.notify(headers))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        # 요청 경로·쿼리를 로컬 로그에 그대로 남기지 않는다.
        return


def create_server(
    settings: Settings, intake: SlackIntake | None = None, *, drive_feed: DriveFeed | None = None,
) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((LOOPBACK, settings.port), partial(_Handler, intake=intake, drive_feed=drive_feed))


def main(argv: list[str] | None = None) -> None:
    defaults = Settings(project_dir=Path.cwd())
    parser = argparse.ArgumentParser(description="팀원용 로컬 상태 확인 서버")
    parser.add_argument("--port", type=int, default=defaults.port, help="로컬 포트 (0은 자동 할당)")
    parser.add_argument("--slack-intake", action="store_true", help=".env를 읽어 Slack 접수 콜백 활성화")
    parser.add_argument("--drive-intake", action="store_true", help="승인된 Drive 테스트 복사와 변경 알림 활성화")
    parser.add_argument("--drive-transcribe", action="store_true", help="별도로 승인된 Drive 원본의 로컬 전사 활성화")
    add_engine_arguments(parser)
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port는 0~65535 사이여야 합니다.")
    if args.drive_intake and not args.slack_intake:
        parser.error("--drive-intake에는 --slack-intake가 필요합니다.")
    if args.drive_transcribe and not args.drive_intake:
        parser.error("--drive-transcribe에는 --drive-intake가 필요합니다.")
    backend = None
    if args.drive_transcribe:
        try:
            backend = LocalSpeechBackend(engine_config(args))
        except SpeechError as error:
            parser.error(f"로컬 전사 설정을 확인해 주세요: {error.code}")

    settings = Settings(project_dir=defaults.project_dir, port=args.port)
    intake = None
    drive_feed = None
    transcriber = None
    if args.slack_intake:
        env = settings.project_dir / ".env"
        try:
            slack = SlackSettings.from_dotenv(env)
            drive_settings = DriveSettings.from_dotenv(env) if args.drive_intake else None
            drive_api = GoogleDriveAPI(DriveOAuth.from_dotenv(drive_settings.auth_env)) if drive_settings else None
        except ValueError as error:
            parser.error(str(error))
        slack_api = SlackWebAPI(slack.bot_token)
        if drive_settings is not None and drive_api is not None:
            store = DriveStore(settings.sqlite_path)
            drive_feed = DriveFeed(store, drive_api, drive_settings.folder_id)
            drive_intake = DriveIntake(store, slack_api, drive_api, drive_settings.folder_id,
                                       transcribe=backend is not None)
            intake = SlackIntake(slack, store, slack_api, drive=drive_intake)
            if backend is not None:
                transcriber = DriveTranscriber(store, drive_api, drive_settings.folder_id, backend,
                                               runtime_dir=settings.runtime_dir)
        else:
            intake = SlackIntake(slack, IntakeStore(settings.sqlite_path), slack_api)
    lifecycle = transcriber.running() if transcriber is not None else nullcontext()
    with create_server(settings, intake, drive_feed=drive_feed) as server, lifecycle:
        print(f"로컬 상태 확인: http://{LOOPBACK}:{server.server_port}/health", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
