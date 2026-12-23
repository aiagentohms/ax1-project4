"""외부 서비스에 연결하지 않는 로컬 HTTP 진입점."""

import argparse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .config import LOOPBACK, Settings


class _Handler(BaseHTTPRequestHandler):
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

    def log_message(self, format: str, *args: object) -> None:
        # 요청 경로·쿼리를 로컬 로그에 그대로 남기지 않는다.
        return


def create_server(settings: Settings) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((LOOPBACK, settings.port), _Handler)


def main() -> None:
    defaults = Settings(project_dir=Path.cwd())
    parser = argparse.ArgumentParser(description="팀원용 로컬 상태 확인 서버")
    parser.add_argument("--port", type=int, default=defaults.port, help="로컬 포트 (0은 자동 할당)")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535:
        parser.error("--port는 0~65535 사이여야 합니다.")

    settings = Settings(project_dir=defaults.project_dir, port=args.port)
    with create_server(settings) as server:
        print(f"로컬 상태 확인: http://{LOOPBACK}:{server.server_port}/health", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
