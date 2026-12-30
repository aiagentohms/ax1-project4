"""장치 출력과 권한 오류를 오프라인에서 재현한다."""
from types import SimpleNamespace as NS
import subprocess
import unittest
from unittest.mock import Mock, patch

from jeonggi_workflow import hardware as hw


class HardwareTests(unittest.TestCase):
    def test_keys(self) -> None:
        for key in ('gpu0.power_mw', 'core127.cpu_bp', 'tree.read_bytes_total'):
            self.assertTrue(hw.allowed(key), key)
        for key in ('gpu00.power_mw', 'core99999.cpu_bp', 'host.secret', 'docker.name',
                    'gpu0.uuid', 'gpu0.power_mw\n', 'tree.pid', 'host.C:'):
            self.assertFalse(hw.allowed(key), key)

    def test_gpu(self) -> None:
        row = 'NVIDIA GeForce RTX 5090,26,5,100,32607,1815,1815,810,40.57,N/A,41.56,600,0x400'
        with patch.object(hw, '_run', return_value='private,1,2\n'+row+'\n'+row):
            out = hw._gpu()
        self.assertEqual(out['gpu.count'], 2)
        self.assertEqual(out['gpu1.power_mw'], 41560)
        self.assertEqual(out['gpu0.temp_mc'], 40570)
        self.assertEqual(out['gpu0.throttle_mask'], 1024)
        self.assertEqual(out['gpu0.vram_bytes'], 100*2**20)
        self.assertNotIn('gpu0.fan_bp', out)
        self.assertTrue(all(map(hw.allowed, out)))

    def test_project_only_and_cache(self) -> None:
        row = '1.25%|2MiB / 8GiB|3kB / 4B|0B / 1GB|5'
        with patch.object(hw, '_run', side_effect=['abcdef012345\n123456abcdef', row+'\n'+row]) as call:
            sampler = hw.Sampler()
            out = sampler._docker()
            self.assertEqual(sampler._docker(), out)
        self.assertEqual(call.call_count, 2)
        self.assertIn('label=com.docker.compose.project=jeonggi-langfuse', call.call_args_list[0].args)
        self.assertEqual(call.call_args.args[-2:], ('abcdef012345','123456abcdef'))
        self.assertEqual(out['docker.cpu_bp'], 250)
        self.assertEqual(out['docker.ram_bytes'], 4*2**20)
        self.assertEqual(out['docker.rx_bytes_total'], 6000)
        self.assertEqual(out['docker.write_bytes_total'], 2*10**9)
        self.assertTrue(all(map(hw.allowed, out)))

    def test_empty_project_never_queries_all(self) -> None:
        with patch.object(hw, '_run', return_value='') as call:
            self.assertEqual(hw.Sampler()._docker()['docker.ok'], 0)
            call.assert_called_once()

    def test_missing_sensors_and_timeout(self) -> None:
        with patch.object(hw.subprocess, 'run', side_effect=subprocess.TimeoutExpired('private', 1)) as call, \
             patch.object(hw.psutil, 'sensors_temperatures', create=True, return_value={}), \
             patch.object(hw.psutil, 'disk_io_counters', return_value=None):
            out = hw.Sampler().sample()
        self.assertTrue(all(hw.allowed(k) and type(v) is int for k,v in out.items()))
        for group in ('gpu', 'docker', 'host.temp', 'host.disk', 'tree.net'):
            self.assertEqual(out[group+'.ok'], 0)
        self.assertGreater(out['host.ram_bytes'], 0)
        self.assertIn('core0.cpu_bp', out)
        self.assertTrue(all(0 < c.kwargs['timeout'] <= 5 for c in call.call_args_list))

    def test_tree(self) -> None:
        parent, child = Mock(), Mock()
        parent.children.return_value = [child]
        for i, proc in enumerate((parent, child)):
            proc.pid = i
            proc.create_time.return_value = 1
            proc.memory_info.return_value = NS(rss=123)
            proc.cpu_times.return_value = NS(user=1, system=0)
            proc.io_counters.return_value = NS(read_bytes=45, write_bytes=6)
        with patch.object(hw.psutil, 'Process', return_value=parent):
            out = hw.Sampler()._tree()
        self.assertEqual(out['tree.ram_bytes'], 246)
        self.assertEqual(out['tree.read_bytes_total'], 90)
        self.assertEqual(out['tree.cpu_ms_total'], 2000)
