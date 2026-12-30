"""로컬 전용 계측. _total은 누적값, bp는 0.01%, mc는 0.001°C, mw는 mW.

GPU 전력은 실측 간격(초)을 곱하면 mJ. 컨테이너 교체 등으로 감소한 누적값은
차분에서 제외한다. ok=0은 미지원·실패, 선택 필드는 미지원 시 생략한다.
"""
from contextlib import suppress
import re
import subprocess
from time import monotonic

import psutil
from pathlib import Path


_IO = 'read_bytes_total write_bytes_total'
_NET = 'rx_bytes_total tx_bytes_total'
_GROUPS = {
    'host': f'ok cpu_bp ram_bytes ram_capacity_bytes swap_bytes swap_capacity_bytes '
            f'disk.ok disk_free_bytes disk_capacity_bytes net.ok temp.ok temp_mc freq.ok freq_mhz {_IO} {_NET}',
    'tree': f'ok count cpu_bp cpu_ms_total ram_bytes commit_bytes swap.ok net.ok io.ok {_IO}',
    'docker': f'ok count cpu_bp ram_bytes pids {_IO} {_NET}',
    'gpu': 'ok count',
}
_FIXED = frozenset(f'{group}.{key}' for group, keys in _GROUPS.items() for key in keys.split())
# https://docs.nvidia.com/deploy/nvidia-smi/index.html （필드명: nvidia-smi --help-query-gpu）
_GPU = {
    'utilization.gpu': ('util_bp', 100), 'utilization.memory': ('memory_util_bp', 100),
    'memory.used': ('vram_bytes', 2**20), 'memory.total': ('vram_capacity_bytes', 2**20),
    'clocks.gr': ('graphics_mhz', 1), 'clocks.sm': ('sm_mhz', 1),
    'clocks.mem': ('memory_mhz', 1), 'temperature.gpu': ('temp_mc', 1000),
    'fan.speed': ('fan_bp', 100), 'power.draw': ('power_mw', 1000),
    'power.limit': ('power_limit_mw', 1000), 'clocks_event_reasons.active': ('throttle_mask', 1),
}
_GPU_KEYS = frozenset(key for key, _ in _GPU.values())
_ERRORS = (OSError, psutil.Error, subprocess.SubprocessError, ValueError, OverflowError,
           AttributeError, NotImplementedError, TypeError)


def allowed(key: str) -> bool:
    if key in _FIXED:
        return True
    match = re.fullmatch(r'(gpu|core)(0|[1-9][0-9]{0,2})[.]([a-z_]+)', key)
    if not match:
        return False
    kind, index, field = match.groups()
    if kind == 'gpu':
        return int(index) < 32 and field in _GPU_KEYS
    return field in ('cpu_bp', 'freq_mhz')


def _run(*args: str, timeout: float = 1.5) -> str:
    return subprocess.run(args, check=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).stdout.decode('ascii')


def _gpu() -> dict[str, int]:
    text = _run('nvidia-smi', '--query-gpu=name,' + ','.join(_GPU), '--format=csv,noheader,nounits')
    out: dict[str, int] = {}
    count = 0
    for row in text.splitlines():
        name, *values = map(str.strip, row.split(','))
        if len(values) != len(_GPU) or not re.search(r'\bRTX 5090\b', name):
            continue
        for (key, scale), raw in zip(_GPU.values(), values):
            with suppress(ValueError, OverflowError):
                value = int(raw, 16) if key == 'throttle_mask' else round(float(raw)*scale)
                if 0 <= value < 2**63:
                    out[f'gpu{count}.{key}'] = value
        count += 1
    return {'gpu.ok': int(bool(out)), 'gpu.count': count, **out}


# https://psutil.readthedocs.io/en/latest/api.html

def _host() -> dict[str, int]:
    out = {'host.ok': 0, 'host.disk.ok': 0, 'host.net.ok': 0, 'host.temp.ok': 0, 'host.freq.ok': 0}
    with suppress(*_ERRORS):
        cores = psutil.cpu_percent(percpu=True)
        for i, pct in enumerate(cores):
            out[f'core{i}.cpu_bp'] = round(pct*100)
        if cores:
            out['host.cpu_bp'] = round(sum(cores)*100/len(cores))
    with suppress(*_ERRORS):
        ram = psutil.virtual_memory()
        out['host.ram_bytes'] = ram.total - ram.available
        out['host.ram_capacity_bytes'] = ram.total
    with suppress(*_ERRORS):
        swap = psutil.swap_memory()
        out['host.swap_bytes'] = swap.used
        out['host.swap_capacity_bytes'] = swap.total
    out['host.ok'] = int(all('host.'+k in out for k in ('cpu_bp', 'ram_bytes', 'swap_bytes')))
    with suppress(*_ERRORS):
        volume = psutil.disk_usage(str(Path.home()))
        out.update({'host.disk_free_bytes': volume.free, 'host.disk_capacity_bytes': volume.total})
    with suppress(*_ERRORS):
        disk = psutil.disk_io_counters()
        out.update({'host.read_bytes_total': disk.read_bytes, 'host.write_bytes_total': disk.write_bytes,
                    'host.disk.ok': 1})
    with suppress(*_ERRORS):
        net = psutil.net_io_counters()
        out.update({'host.rx_bytes_total': net.bytes_recv, 'host.tx_bytes_total': net.bytes_sent,
                    'host.net.ok': 1})
    with suppress(*_ERRORS):
        temps = getattr(psutil, 'sensors_temperatures')()
        hottest = max(t.current for values in temps.values() for t in values if t.current is not None)
        out['host.temp_mc'] = round(hottest*1000)
        out['host.temp.ok'] = 1
    with suppress(*_ERRORS):
        freqs = psutil.cpu_freq(percpu=True)
        if freqs:
            out['host.freq_mhz'] = round(sum(f.current for f in freqs)/len(freqs))
            out['host.freq.ok'] = 1
            if len(freqs) > 1:
                for i, freq in enumerate(freqs):
                    out[f'core{i}.freq_mhz'] = round(freq.current)
    return out


# https://docs.docker.com/reference/cli/docker/container/ls/
# https://docs.docker.com/reference/cli/docker/container/stats/
# 원격 컨텍스트 대신 로컬 Windows 파이프만 사용한다.
_DOCKER = ('docker', '--host', 'npipe:////./pipe/docker_engine')


def _bytes(raw: str) -> int:
    m = re.fullmatch(r'([0-9.]+) *([kmgtp]?)(i?)b', raw.strip().lower())
    if not m:
        raise ValueError
    number, unit, binary = m.groups()
    return round(float(number)*(1024 if binary else 1000)**' kmgtp'.index(unit))


def _stats() -> dict[str, int]:
    ids = _run(*_DOCKER, 'ps', '--filter', 'label=com.docker.compose.project=jeonggi-langfuse',
               '--format', '{{.ID}}').split()
    if not 1 <= len(ids) <= 16 or not all(re.fullmatch('[0-9a-f]{12}', i) for i in ids):
        return {'docker.ok': 0}
    fmt = '{{.CPUPerc}}|{{.MemUsage}}|{{.NetIO}}|{{.BlockIO}}|{{.PIDs}}'
    rows = _run(*_DOCKER, 'stats', '--no-stream', '--format', fmt, *ids, timeout=4).splitlines()
    if len(rows) != len(ids):
        return {'docker.ok': 0}
    out = {'docker.ok': 1, 'docker.count': len(ids)}
    for row in rows:
        cpu, ram, net, disk, pids = row.split('|')
        rx, tx = net.split('/')
        read, write = disk.split('/')
        for key, value in zip(('cpu_bp', 'ram_bytes', 'rx_bytes_total', 'tx_bytes_total',
                               'read_bytes_total', 'write_bytes_total', 'pids'),
                              (round(float(cpu.rstrip('%'))*100), _bytes(ram.split('/')[0]),
                               _bytes(rx), _bytes(tx), _bytes(read), _bytes(write), int(pids))):
            out['docker.'+key] = out.get('docker.'+key, 0) + value
    return out


class Sampler:
    def __init__(self) -> None:
        self._next = 0.0
        self._cache: dict[str, int] = {}
        self._previous: dict[tuple[int, float], tuple[int, int, int]] = {}
        self._totals = [0, 0, 0]
        self._at: float | None = None
        with suppress(*_ERRORS):
            psutil.cpu_percent(percpu=True)

    def _docker(self) -> dict[str, int]:
        if monotonic() >= self._next:
            self._cache = {'docker.ok': 0}
            with suppress(*_ERRORS):
                self._cache = _stats()
            self._next = monotonic() + 15
        return self._cache.copy()

    def _tree(self) -> dict[str, int]:
        # Windows pagefile은 실제 스왑이 아니라 커밋이다. 프로세스 I/O는 파일 외 장치도 포함한다.
        out = {'tree.ok': 0, 'tree.net.ok': 0, 'tree.swap.ok': 0, 'tree.io.ok': 0}
        root = psutil.Process()
        current = {}
        rss = commit = 0
        now = monotonic()
        start = self._totals[0]
        complete = io_ok = has_commit = True
        for proc in [root, *root.children(recursive=True)]:
            try:
                identity = (proc.pid, proc.create_time())
                cpu = proc.cpu_times()
                mem = proc.memory_info()
            except _ERRORS:
                complete = False
                continue
            rss += mem.rss
            has_commit &= hasattr(mem, 'pagefile')
            commit += getattr(mem, 'pagefile', 0)
            prev = self._previous.get(identity, (0, 0, 0))
            try:
                io = proc.io_counters()
                read, write = io.read_bytes, io.write_bytes
            except _ERRORS:
                io_ok = False
                read, write = prev[1:]
            # 종료된 자식의 누적분은 유지하고 PID 재사용은 생성 시간으로 구별한다.
            current[identity] = (round((cpu.user+cpu.system)*1000), read, write)
            for i, value in enumerate(current[identity]):
                self._totals[i] += max(0, value-prev[i])
        self._previous = current
        if not current:
            return out
        out.update({'tree.ok': int(complete), 'tree.count': len(current), 'tree.ram_bytes': rss,
                    'tree.cpu_ms_total': self._totals[0]})
        if has_commit:
            out['tree.commit_bytes'] = commit
        if io_ok:
            out.update({'tree.io.ok': 1, 'tree.read_bytes_total': self._totals[1],
                        'tree.write_bytes_total': self._totals[2]})
        if self._at is not None and now > self._at:
            out['tree.cpu_bp'] = round((self._totals[0]-start)*10/(now-self._at))
        self._at = now
        return out

    def sample(self) -> dict[str, int]:
        out = _host()
        for group, collect in (('tree', self._tree), ('gpu', _gpu), ('docker', self._docker)):
            out[group+'.ok'] = 0
            with suppress(*_ERRORS):
                out.update(collect())
        return {k: v for k, v in out.items() if allowed(k) and type(v) is int and 0 <= v < 2**63}
