"""루프백에서만 수신하는 로컬 HTTP 진입점."""

import argparse
import json
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import socket
from socketserver import BaseServer

from .config import LOOPBACK, Settings, SlackSettings
from .integrations.slack import SlackWebAPI
from .storage.slack_intake import IntakeStore
from .workflow.slack_intake import SlackIntake

_MAX_CALLBACK_BYTES = 128 * 1024


class _Handler(BaseHTTPRequestHandler):
    def __init__(
        self, request: socket, client_address: tuple[str, int], server: BaseServer,
        *, intake: SlackIntake | None,
    ) -> None:
        self._intake = intake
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

    def log_message(self, format: str, *args: object) -> None:
        # 요청 경로·쿼리를 로컬 로그에 그대로 남기지 않는다.
        return


def create_server(settings: Settings, intake: SlackIntake | None = None) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((LOOPBACK, settings.port), partial(_Handler, intake=intake))


def main() -> None:
    defaults = Settings(project_dir=Path.cwd())
    parser = argparse.ArgumentParser(description="팀원용 로컬 상태 확인 서버")
    parser.add_argument("--port", type=int, default=defaults.port, help="로컬 포트 (0은 자동 할당)")
    parser.add_argument("--slack-intake", action="store_true", help=".env를 읽어 Slack 접수 콜백 활성화")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port는 0~65535 사이여야 합니다.")

    settings = Settings(project_dir=defaults.project_dir, port=args.port)
    intake = None
    if args.slack_intake:
        try:
            slack = SlackSettings.from_dotenv(settings.project_dir / ".env")
        except ValueError as error:
            parser.error(str(error))
        intake = SlackIntake(slack, IntakeStore(settings.sqlite_path), SlackWebAPI(slack.bot_token))
    with create_server(settings, intake) as server:
        print(f"로컬 상태 확인: http://{LOOPBACK}:{server.server_port}/health", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
