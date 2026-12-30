"""공개 콜백 포트와 분리한 로컬 화자 확인 화면."""
import json
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from secrets import token_urlsafe
from socket import socket
from threading import Thread

from .config import LOOPBACK
from .workflow.extract_contract import ExtractionError
from .workflow.local_meeting import LocalMeeting
from .workflow.speaker_review import SpeakerReview
from .workflow.speech import AUDIO_FORMATS, MAX_AUDIO_BYTES, SpeechError

_RUN = re.compile(r"/api/runs/([0-9a-f]{32})(?:/(confirm|draft|samples/([0-9]{1,2})))?")
_UPLOAD = re.compile(r"/api/local-recordings/([a-z0-9]{1,8})")
_MAX_FORM_BYTES = 256 * 1024
_CONFLICTS = {"speaker_review_stale", "speaker_review_source_changed", "speaker_review_invalid_sample",
              "extract_output_unverified"}
_PROXY_HEADERS = ("Forwarded", "X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "X-Real-IP")


class _ReviewHandler(BaseHTTPRequestHandler):
    def __init__(self, request: socket, client_address: tuple[str, int], server: ThreadingHTTPServer,
                 *, review: SpeakerReview, page: str, intake: LocalMeeting | None) -> None:
        self._review, self._page = review, page
        self._local = intake
        self._host = f"{LOOPBACK}:{server.server_port}"
        self._origin = f"http://{self._host}"
        request.settimeout(4)
        super().__init__(request, client_address, server)

    def _send(self, status: HTTPStatus, body: bytes, content_type: str, *, nonce: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        if nonce:
            self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
                             f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; "
                             "media-src 'self'; form-action 'self'")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status: HTTPStatus, payload: object) -> None:
        self._send(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _error(self, status: HTTPStatus, code: str) -> None:
        self._json(status, {"error": code})

    def _allowed(self, *, mutating: bool = False) -> bool:
        origins = self.headers.get_all("Origin", [])
        origin_allowed = origins == [self._origin] or (not mutating and not origins)
        if (self.headers.get_all("Host", []) != [self._host]
                or any(self.headers.get_all(name) for name in _PROXY_HEADERS)
                or self.headers.get("Sec-Fetch-Site") not in (None, "none", "same-origin")
                or not origin_allowed):
            self._error(HTTPStatus.FORBIDDEN, "speaker_review_local_only")
            return False
        return True

    def _handle_error(self, error: ExtractionError) -> None:
        if error.code == "speaker_review_not_found":
            status = HTTPStatus.NOT_FOUND
        elif error.code in _CONFLICTS:
            status = HTTPStatus.CONFLICT
        else:
            status = HTTPStatus.UNPROCESSABLE_ENTITY
        self._error(status, error.code)

    def do_GET(self) -> None:
        if not self._allowed():
            return
        try:
            if self.path == "/":
                nonce = token_urlsafe(24)
                body = self._page.replace("__REVIEW_NONCE__", nonce).encode("utf-8")
                self._send(HTTPStatus.OK, body, "text/html; charset=utf-8", nonce=nonce)
            elif self.path == "/api/runs":
                self._json(HTTPStatus.OK, self._review.list_runs())
            elif (match := _RUN.fullmatch(self.path)) and match[2] != "confirm":
                if match[3] is not None:
                    self._send(HTTPStatus.OK, self._review.sample(match[1], int(match[3])), "audio/wav")
                elif match[2] == "draft":
                    if self._local is None:
                        raise ExtractionError("speaker_review_not_found")
                    self._send(HTTPStatus.OK, self._local.draft(match[1]), "application/json; charset=utf-8")
                elif self._local is not None and (stage := self._local.speech_status(match[1])) is not None:
                    self._json(HTTPStatus.OK, stage)
                else:
                    self._json(HTTPStatus.OK, self._review.detail(match[1]))
            else:
                self._error(HTTPStatus.NOT_FOUND, "speaker_review_not_found")
        except ExtractionError as error:
            self._handle_error(error)
        except (OSError, sqlite3.Error):
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "speaker_review_io_failed")

    def _length(self, max_digits: int) -> int | None:
        values = self.headers.get_all("Content-Length", [])
        if (self.headers.get("Transfer-Encoding") is not None or len(values) != 1
                or len(values[0]) > max_digits or not values[0].isascii() or not values[0].isdecimal()):
            return None
        return int(values[0])

    def _upload(self, intake: LocalMeeting, suffix: str) -> None:
        if self.headers.get_content_type() != "application/octet-stream":
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "unsupported_audio_input")
            return
        length = self._length(9)
        if length is None or length == 0:
            self._error(HTTPStatus.BAD_REQUEST, "local_audio_incomplete")
            return
        if length > MAX_AUDIO_BYTES:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "audio_too_large")
            return
        try:
            self._json(HTTPStatus.ACCEPTED, intake.submit(suffix, self.rfile, length))
        except SpeechError as error:
            status = {"local_intake_busy": HTTPStatus.CONFLICT, "local_audio_timeout": HTTPStatus.REQUEST_TIMEOUT,
                      "audio_stage_failed": HTTPStatus.SERVICE_UNAVAILABLE}.get(error.code, HTTPStatus.BAD_REQUEST)
            self._error(status, error.code)
        except (OSError, sqlite3.Error):
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "speaker_review_io_failed")

    def do_POST(self) -> None:
        if not self._allowed(mutating=True):
            return
        if self._local is not None and (audio := _UPLOAD.fullmatch(self.path)) and f".{audio[1]}" in AUDIO_FORMATS:
            self._upload(self._local, f".{audio[1]}")
            return
        match = _RUN.fullmatch(self.path)
        if not match or match[2] != "confirm":
            self._error(HTTPStatus.NOT_FOUND, "speaker_review_not_found")
            return
        if self.headers.get_content_type() != "application/json":
            self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "speaker_review_invalid_form")
            return
        length = self._length(6)
        if length is None:
            self._error(HTTPStatus.BAD_REQUEST, "speaker_review_invalid_form")
            return
        if not 0 < length <= _MAX_FORM_BYTES:
            self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "speaker_review_invalid_form")
            return
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                self._error(HTTPStatus.BAD_REQUEST, "speaker_review_invalid_form")
                return
            job = self._review.confirm(match[1], raw)
            self._json(HTTPStatus.OK, {"run_id": job.run_id, "status": job.status})
        except ExtractionError as error:
            self._handle_error(error)
        except TimeoutError:
            self._error(HTTPStatus.REQUEST_TIMEOUT, "speaker_review_invalid_form")
        except (OSError, sqlite3.Error):
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "speaker_review_io_failed")

    def log_message(self, format: str, *args: object) -> None:
        return


def create_review_server(port: int, review: SpeakerReview, *, intake: LocalMeeting | None = None) -> ThreadingHTTPServer:
    page = files("jeonggi_workflow").joinpath("speaker_review.html").read_text(encoding="utf-8")
    page = page.replace("__REVIEW_MODE__", "local" if intake is not None else "sandbox")
    return ThreadingHTTPServer((LOOPBACK, port), partial(_ReviewHandler, review=review, page=page, intake=intake))


@contextmanager
def serve_reviews(port: int, review: SpeakerReview) -> Iterator[None]:
    with create_review_server(port, review) as server:
        worker = Thread(target=server.serve_forever, name="speaker-review-http", daemon=True)
        worker.start()
        print(f"로컬 화자 확인: http://{LOOPBACK}:{server.server_port}/ (외부 터널에 연결하지 마세요)", flush=True)
        try:
            yield
        finally:
            server.shutdown()
            worker.join()
