"""로컬 HTTP 진입점과 런타임 경로를 검증한다."""

import json
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from jeonggi_workflow.config import LOOPBACK, Settings
from jeonggi_workflow.server import create_server


@contextmanager
def running_server() -> Iterator[str]:
    with create_server(Settings(project_dir=Path.cwd(), port=0)) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        worker.start()
        try:
            yield f"http://{LOOPBACK}:{server.server_port}"
        finally:
            server.shutdown()
            worker.join(timeout=2)


class LocalServerTests(unittest.TestCase):
    def test_health_returns_ok_over_http(self) -> None:
        opener = build_opener(ProxyHandler({}))
        with running_server() as base_url, opener.open(f"{base_url}/health", timeout=2) as response:
            self.assertEqual(response.status, HTTPStatus.OK)
            self.assertEqual(response.headers.get_content_type(), "application/json")
            self.assertEqual(json.load(response), {"status": "ok"})

    def test_unknown_route_is_not_exposed(self) -> None:
        opener = build_opener(ProxyHandler({}))
        with running_server() as base_url:
            with self.assertRaises(HTTPError) as raised:
                opener.open(f"{base_url}/slack/interactions", timeout=2)
            with raised.exception as response:
                self.assertEqual(response.code, HTTPStatus.NOT_FOUND)

    def test_callback_is_disabled_without_slack_intake_mode(self) -> None:
        opener = build_opener(ProxyHandler({}))
        with running_server() as base_url:
            request = Request(f"{base_url}/slack/interactions", data=b"payload=unused")
            with self.assertRaises(HTTPError) as raised:
                opener.open(request, timeout=2)
            with raised.exception as response:
                self.assertEqual(response.code, HTTPStatus.NOT_FOUND)

    def test_runtime_paths_stay_in_member_project(self) -> None:
        project_dir = Path("members") / "jeonggi"
        settings = Settings(project_dir=project_dir)
        self.assertEqual(settings.sqlite_path, project_dir / ".runtime" / "state.sqlite3")
        self.assertEqual(settings.logs_dir, project_dir / ".runtime" / "logs")
