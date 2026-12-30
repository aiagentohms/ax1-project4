"""원문 비전송·관측 장애 격리·중복 비용 방지와 실제 SDK 형식을 검사한다."""

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from members.myeongseok.src.extraction_worker import extract_one
from members.myeongseok.src.observability import Telemetry, TraceSettings
from members.myeongseok.src.workflow import Reply
from members.myeongseok.tests.test_drive_archive import archive  # noqa: F401
from members.myeongseok.tests.test_live_extraction import live  # noqa: F401


class FakeSpan:
    def __init__(self, fields):
        self.id = uuid4().hex[:16]
        self.fields = fields
        self.updates = []
        self.ended = False

    def update(self, **fields):
        self.updates.append(fields)

    def end(self):
        self.ended = True


class FakeClient:
    def __init__(self):
        self.spans = []

    def start_observation(self, **fields):
        span = FakeSpan(fields)
        self.spans.append(span)
        return span


def test_disabled_does_not_initialize_sdk_or_read_process_keys(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("LANGFUSE_ENABLED=false\n", encoding="utf-8")
    monkeypatch.setenv("LANGFUSE_ENABLED", "true")
    monkeypatch.setattr("members.myeongseok.src.observability.make_client", lambda _: pytest.fail())
    telemetry = Telemetry.load(path)
    with telemetry.span("disabled"):
        pass
    assert telemetry.client is None and telemetry.state == "disabled"


@pytest.mark.parametrize("base", ["https://cloud.langfuse.com", "http://localhost:3000"])
def test_settings_load_only_dotenv_and_hide_keys(tmp_path, base):
    path = tmp_path / ".env"
    path.write_text(
        f"LANGFUSE_ENABLED=true\nLANGFUSE_PUBLIC_KEY=pk-lf-test\n"
        f"LANGFUSE_SECRET_KEY=sk-lf-test\nLANGFUSE_BASE_URL={base}\n",
        encoding="utf-8",
    )
    settings = TraceSettings.load(path)
    assert settings.base_url == base
    assert "sk-lf-test" not in repr(settings) and "pk-lf-test" not in repr(settings)


def test_project_id_supported_in_public_key_field(tmp_path):
    path = tmp_path / ".env"
    path.write_text(
        "LANGFUSE_ENABLED=true\nLANGFUSE_PUBLIC_KEY=c012345678901234567890123\n"
        "LANGFUSE_SECRET_KEY=sk-lf-test\nLANGFUSE_BASE_URL=https://cloud.langfuse.com\n",
        encoding="utf-8",
    )
    assert TraceSettings.load(path).public_key == "c012345678901234567890123"


def test_verify_delayed_ingestion_is_bounded_and_does_not_send(monkeypatch):
    from members.myeongseok.tools import langfuse_check as tool

    reads, sleeps = [], []

    def get_many(**kwargs):
        reads.append(kwargs)
        return SimpleNamespace(data=[])

    client = SimpleNamespace(api=SimpleNamespace(observations=SimpleNamespace(get_many=get_many)))
    monkeypatch.setattr(tool.time, "sleep", sleeps.append)
    assert not tool.verify(client, "a" * 32, datetime.now(timezone.utc))
    assert len(reads) == 3 and sleeps == [5, 5]
    assert all(r["trace_id"] == "a" * 32 and r["limit"] == 10 for r in reads)
    assert all(r["request_options"]["max_retries"] == 0 for r in reads)


def test_verify_cli_reuses_previous_trace_without_new_observation(tmp_path, monkeypatch, capsys):
    from members.myeongseok.tools import langfuse_check as tool

    record = tmp_path / "smoke.json"
    record.write_text(
        json.dumps({"trace_id": "b" * 32, "created_at": datetime.now(timezone.utc).isoformat()}),
        encoding="utf-8",
    )
    client = SimpleNamespace(auth_check=lambda: True, shutdown=lambda: None)
    seen = []
    monkeypatch.setattr(tool, "RECORD", record)
    monkeypatch.setattr(tool.TraceSettings, "load", lambda: object())
    monkeypatch.setattr(tool, "make_client", lambda _: client)
    monkeypatch.setattr(tool, "verify", lambda c, trace, before: seen.append(trace) or True)
    monkeypatch.setattr("sys.argv", ["langfuse_check", "--verify"])
    tool.main()
    assert seen == ["b" * 32]
    assert "저장·재조회 성공" in capsys.readouterr().out


@pytest.mark.parametrize(
    "base",
    ["http://example.com", "https://user:secret@example.com", "https://example.com?key=secret"],
)
def test_rejects_unsafe_key_destination(tmp_path, base):
    path = tmp_path / ".env"
    path.write_text(
        f"LANGFUSE_ENABLED=true\nLANGFUSE_PUBLIC_KEY=pk-lf-test\n"
        f"LANGFUSE_SECRET_KEY=sk-lf-test\nLANGFUSE_BASE_URL={base}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        TraceSettings.load(path)
    assert Telemetry.load(path).state == "unavailable"


def test_live_metrics_have_no_transcript_names_or_response_and_no_double_call(live):
    jobs, intake, _, _, pipeline, calls = live
    client = FakeClient()
    pipeline.telemetry = Telemetry(client)
    assert asyncio.run(extract_one(jobs, pipeline))
    generations = [s for s in client.spans if s.fields["as_type"] == "generation"]
    assert len(generations) == 1 and len(calls) == 1
    generation = generations[0]
    update = next(u for u in generation.updates if "usage_details" in u)
    assert update["usage_details"] == {"input": 100, "output": 50}
    assert update["cost_details"]["total"] > 0
    payload = json.dumps([(s.fields, s.updates) for s in client.spans], ensure_ascii=False)
    for private in (intake, "명석", "동료", "테스트 자료 정리", "내일까지", "가상 회의"):
        assert private not in payload
    assert all(s.ended for s in client.spans)
    trace_ids = {s.fields["trace_context"]["trace_id"] for s in client.spans}
    assert len(trace_ids) == 1
    pipeline.run(intake)
    assert len(calls) == 1
    assert sum(s.fields["as_type"] == "generation" for s in client.spans) == 1


def test_model_error_has_only_class_not_exception_text(live):
    jobs, intake, _, _, pipeline, calls = live
    client = FakeClient()
    pipeline.telemetry = Telemetry(client)

    def fail(*args):
        calls.append("called")
        raise ValueError("sensitive-transcript-and-secret")

    pipeline.extractor = fail
    assert asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "MANUAL_REQUIRED" and len(calls) == 1
    payload = json.dumps([(s.fields, s.updates) for s in client.spans])
    assert "sensitive-transcript-and-secret" not in payload
    assert "ValueError" in payload and '"ERROR"' in payload


def test_observability_failure_never_repeats_business_body(live):
    jobs, intake, _, _, pipeline, calls = live

    class Broken:
        def start_observation(self, **kwargs):
            raise RuntimeError("private-key")

    pipeline.telemetry = Telemetry(Broken())
    assert asyncio.run(extract_one(jobs, pipeline))
    assert jobs.get(intake)["status"] == "WAITING_REVIEW" and len(calls) == 1
    assert pipeline.telemetry.failures > 0


def test_update_end_shutdown_failures_do_not_escape():
    class BrokenSpan(FakeSpan):
        def update(self, **kwargs):
            raise RuntimeError()

        def end(self):
            raise RuntimeError()

    client = FakeClient()
    client.start_observation = lambda **fields: BrokenSpan(fields)
    client.shutdown = lambda: (_ for _ in ()).throw(RuntimeError())
    telemetry = Telemetry(client)
    ran = []
    with telemetry.span("test") as span:
        ran.append(True)
        span.reply(Reply(text="private", input_tokens=10, output_tokens=5))
    telemetry.shutdown()
    assert ran == [True] and telemetry.failures >= 3


def test_real_sdk_exports_only_manual_metrics_without_network():
    from langfuse import Langfuse
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    client = Langfuse(
        public_key="pk-lf-" + uuid4().hex,
        secret_key="sk-lf-offline-test",
        base_url="https://example.invalid",
        tracer_provider=TracerProvider(),
        span_exporter=exporter,
        flush_at=1,
    )
    telemetry = Telemetry(client)
    with telemetry.extraction("private-intake", "original"):
        with telemetry.span("openai.extract", generation=True) as span:
            span.reply(
                Reply(
                    text="private-transcript", input_tokens=100, output_tokens=50, cached_tokens=20
                )
            )
    client.flush()
    spans = exporter.get_finished_spans()
    generation = next(s for s in spans if s.name == "openai.extract")
    attrs = dict(generation.attributes)
    payload = json.dumps(attrs)
    assert "100" in payload and "50" in payload
    assert "cost" in payload and "usage" in payload
    assert "private-transcript" not in payload and "private-intake" not in payload
    assert not generation.events
    telemetry.shutdown()
