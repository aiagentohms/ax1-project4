"""시험용 DB와 가짜 서비스를 준비한다.

hyeongu를 import하면 설정을 읽으므로, 그 전에 환경 변수를 채운다.
"""

import logging
import os
import socket
import time
import uuid
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from pydantic import SecretStr

os.environ["OPENAI_API_KEY"] = "sk-test"  # 저장해 둔 LLM 결과를 쓰므로 진짜 키는 쓰지 않는다

from fakes import CALENDAR_ID, MEETING_DB, TASK_DB, FakeServices  # noqa: E402
from support import SCRIPT, FakeLLM, SlackUser  # noqa: E402

from hyeongu.core import http  # noqa: E402
from hyeongu.core.config import settings  # noqa: E402
from hyeongu.integrations import calendar, notion  # noqa: E402
from hyeongu.server import app  # noqa: E402
from hyeongu.workflow import nodes  # noqa: E402

LOCAL = ("127.0.0.1", "::1", "localhost")


def pytest_addoption(parser: pytest.Parser) -> None:
    help_text = "실제 테스트 계정의 Notion, Calendar, Slack에 쓰는 시험도 돌린다"
    parser.addoption("--real", action="store_true", help=help_text)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "real: 실제 외부 서비스에 쓴다. --real일 때만 돈다")


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if config.getoption("--real"):
        return

    for item in items:
        if item.get_closest_marker("real"):
            item.add_marker(pytest.mark.skip(reason="--real을 붙이면 돈다"))


@pytest.fixture(scope="session", autouse=True)
def database() -> Generator[None]:
    """빈 DB를 만들어 쓰고 지운다. DATABASE_URL이 가리키는 DB는 건드리지 않는다."""
    if settings.database_url is None:
        pytest.exit("DATABASE_URL이 없습니다. .env나 환경 변수로 넣어 주세요.", returncode=2)

    url = settings.database_url.get_secret_value()
    name = f"hyeongu_test_{uuid.uuid4().hex[:8]}"

    try:
        admin = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError:
        pytest.exit("PostgreSQL에 연결하지 못했습니다. 켜져 있는지 확인해 주세요.", returncode=2)

    with admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        settings.database_url = SecretStr(urlunsplit(urlsplit(url)._replace(path=f"/{name}")))
        try:
            yield
        finally:
            drop = sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            admin.execute(drop)


@pytest.fixture(autouse=True)
def quiet() -> Generator[None]:
    """일부러 낸 오류의 긴 기록을 숨긴다."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


@pytest.fixture(autouse=True)
def no_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """`real` 시험이 아니면 이 컴퓨터 밖으로 연결하지 못하게 한다."""
    if request.node.get_closest_marker("real"):
        return

    connect, lookup = socket.socket.connect, socket.getaddrinfo

    def local_connect(self: socket.socket, address: Any) -> None:
        if isinstance(address, tuple) and address[0] not in LOCAL:
            raise AssertionError(f"외부로 연결하려 했습니다: {address[0]}")
        connect(self, address)

    def local_lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
        if host not in LOCAL:
            raise AssertionError(f"외부 주소를 찾으려 했습니다: {host}")
        return lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(socket, "getaddrinfo", local_lookup)


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLM:
    fake = FakeLLM()
    monkeypatch.setattr(nodes, "extract_with_llm", fake)

    return fake


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch, llm: FakeLLM) -> FakeServices:
    """가짜 외부 서비스. 설정도 가짜 값으로 바꾸고, 재시도 전에 기다리지 않는다."""
    fake = FakeServices()
    fake.file = SCRIPT.encode()
    monkeypatch.setattr(http, "client", fake.client)
    monkeypatch.setattr(calendar, "access_token", lambda: "fake-google-token")

    values = {
        "notion_token": SecretStr("fake-notion-token"),
        "notion_db_id": TASK_DB,
        "notion_meeting_db_id": MEETING_DB,
        "google_service_account_file": "none.json",
        "google_calendar_id": CALENDAR_ID,
        "google_drive_token_file": None,  # test_drive.py에서만 연결한다
        "slack_bot_token": SecretStr("fake-slack-token"),
        "slack_signing_secret": SecretStr("fake-signing-secret"),
        "slack_channel_id": "C0TEST",
        "speech_url": "http://speech.test",
        "speech_token": SecretStr("fake-speech-token"),
    }
    for name, value in values.items():
        monkeypatch.setattr(settings, name, value)

    no_wait = SimpleNamespace(sleep=lambda _: None, perf_counter=time.perf_counter)
    for module in (http, notion, calendar, nodes):
        monkeypatch.setattr(module, "time", no_wait)

    return fake


@pytest.fixture
def boss(services: FakeServices) -> Generator[SlackUser]:
    """회의를 올리고 승인하는 사용자."""
    with TestClient(app) as web:
        yield SlackUser(web, "U0BOSS")
