"""실제 모델 없이 요청별 계측과 기존 응답 검증을 확인한다."""
import unittest
from unittest.mock import patch

from jeonggi_workflow import observation
from jeonggi_workflow.integrations.llm.basalt import BasaltBackend
from jeonggi_workflow.integrations.llm.inference_metrics import basalt_metrics
from jeonggi_workflow.workflow.extract_contract import ExtractionError, ModelIdentity, ModelProfile

_MODEL = "google/gemma-4-31B-it"


class InferenceMetricsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = BasaltBackend(ModelProfile(alias="test", runtime="basalt", model_id=_MODEL,
            base_url="http://127.0.0.1:8000", context_tokens=32768, output_tokens=8192, think=False, temperature=0.0))
        self.identity = ModelIdentity("basalt-local", _MODEL)
        self.reply = {
            "model": _MODEL, "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": "가상 응답"}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 4, "prompt_tokens_details": {"cached_tokens": 12}},
            "timings": {"prompt_ms": 40.5, "prompt_per_second": 197.5, "read_per_second": 800.0,
                        "predicted_ms": 80.0, "predicted_per_second": 50, "cache_n": 12, "ttft_s": 5},
        }

    def test_reports_only_request_numbers(self) -> None:
        with patch.object(self.backend, "resolve", return_value=self.identity), \
                patch.object(self.backend, "_read", return_value=self.reply) as read, \
                patch.object(observation, "report_metrics", create=True) as report:
            self.backend.complete(self.identity, [{"role": "user", "content": "가상 입력"}], {})
        read.assert_called_once()
        report.assert_called_once()
        metrics = report.call_args.args[0]
        self.assertTrue(all(type(value) is int for value in metrics.values()))
        self.assertEqual(metrics, {
            "llm_requested_gemma4_31b": 1, "llm_actual_gemma4_31b": 1,
            "llm_prompt_tokens": 20, "llm_completion_tokens": 4, "llm_cached_tokens": 12,
            "llm_prefill_us": 40500, "llm_decode_us": 80000,
            "llm_prefill_milli_tps": 197500, "llm_decode_milli_tps": 50000, "llm_read_milli_tps": 800000,
        })

    def test_no_inferred_rates_or_approximate_identity(self) -> None:
        for bad in (True, -1, "8", None, float("nan"), float("inf"), 10**400):
            reply = {"model": _MODEL.lower(), "usage": {"prompt_tokens": 4, "prompt_tokens_details": {"cached_tokens": 5}},
                     "timings": {"prompt_ms": bad, "predicted_per_second": bad, "read_per_second": None},
                     "last_timings": {"prompt_per_second": 1000}}
            self.assertEqual(basalt_metrics(_MODEL + "-copy", reply), {
                "llm_requested_gemma4_31b": 0, "llm_actual_gemma4_31b": 0, "llm_prompt_tokens": 4})

    def test_cache_without_clock_and_clock_without_details(self) -> None:
        self.reply.pop("timings")
        self.assertEqual(basalt_metrics(_MODEL, self.reply)["llm_cached_tokens"], 12)
        self.assertNotIn("llm_decode_milli_tps", basalt_metrics(_MODEL, self.reply))
        self.reply.update(usage={"prompt_tokens": 20}, timings={"cache_n": 0})
        self.assertEqual(basalt_metrics(_MODEL, self.reply)["llm_cached_tokens"], 0)

    def test_observer_failure_does_not_change_result_or_validation(self) -> None:
        with patch.object(self.backend, "resolve", return_value=self.identity), \
                patch.object(self.backend, "_read", return_value=self.reply), \
                patch.object(observation, "report_metrics", create=True, side_effect=RuntimeError):
            self.assertEqual(self.backend.complete(self.identity, [], {}).content, "가상 응답")
            self.reply["model"] = _MODEL + "-other"
            with self.assertRaisesRegex(ExtractionError, "basalt_model_changed"):
                self.backend.complete(self.identity, [], {})
