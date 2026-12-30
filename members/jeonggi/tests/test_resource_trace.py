import unittest
from unittest.mock import patch
from queue import Queue

from jeonggi_workflow.resource_trace import Summary, Monitor
from jeonggi_workflow import observation as obs


class ResourceTests(unittest.TestCase):
    def test_delta_gauge_and_energy(self) -> None:
        s = Summary()
        s.add(1., {'load': 10, 'counter': 120, 'power': 1000}, {'counter'}, {'power'})
        s.add(3., {'load': 30, 'counter': 160, 'power': 3000}, {'counter'}, {'power'})
        out = s.result()
        self.assertEqual(out['load_avg'], 20)
        self.assertEqual(out['load_max'], 30)
        self.assertEqual(out['counter_delta'], 40)
        self.assertEqual(out['power_mj'], 4000)
        self.assertEqual(out['sample_window_ms'], 2000)
        s.add(4., {'counter': 0}, {'counter'}, set())
        self.assertNotIn('counter_delta', s.result())

    def test_short_and_nested(self) -> None:
        q = Queue()
        with patch.object(obs, '_ACTIVE', q), patch.object(obs, '_MONITOR', Monitor()):
            with obs.measured('run', 'llm.inference'):
                obs.report_metrics({'llm_private': 5, 'private': 42, 'llm_prefill_milli_tps': 1234, 'llm_decode_milli_tps': 567})
                with obs.measured('run', 'llm.validate'):
                    pass
        self.assertEqual(q.get_nowait()[1], 'llm.validate')
        row = q.get_nowait()
        self.assertEqual(row[1], 'llm.inference')
        self.assertEqual(row[-1]['sample_count'], 0)
        self.assertEqual(row[-1]['llm_prefill_milli_tps'], 1234)
        self.assertEqual(row[-1]['llm_decode_milli_tps'], 567)
        self.assertNotIn('private', str(row))

    def test_sensor_error_isolated(self) -> None:
        monitor = Monitor()
        with patch.object(monitor, 'begin', side_effect=RuntimeError), patch.object(obs, '_MONITOR', monitor), patch.object(obs, '_ACTIVE', Queue()):
            with obs.measured('run', 'llm.inference'):
                pass
