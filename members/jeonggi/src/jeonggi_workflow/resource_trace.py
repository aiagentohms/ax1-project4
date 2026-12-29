"""작업 중에만 호스트 지표를 수집한다. 원시 표본은 디스크에 남기지 않는다."""
from contextlib import suppress
from threading import Event, Lock, Thread
from time import monotonic


class Summary:
    def __init__(self) -> None:
        self.count = 0
        self.first = self.last = 0.0
        self.total: dict[str, int] = {}
        self.peak: dict[str, int] = {}
        self.number: dict[str, int] = {}
        self.previous: dict[str, int] = {}
        self.delta: dict[str, int] = {}
        self.reset: set[str] = set()
        self.energy: dict[str, float] = {}
        self.coverage: dict[str, float] = {}

    def add(self, at: float, values: dict[str, int], counters: set[str], power: set[str]) -> None:
        if not self.count:
            self.first = at
        elapsed = at - self.last
        for k, v in values.items():
            old = self.previous.get(k)
            if k in counters:
                if old is not None:
                    if v < old:
                        self.reset.add(k)
                    self.delta[k] = self.delta.get(k, 0) + v - old
                continue
            self.total[k] = self.total.get(k, 0) + v
            self.number[k] = self.number.get(k, 0) + 1
            self.peak[k] = max(self.peak.get(k, v), v)
            # 장시간 수집 공백을 전력 사용량으로 외삽하지 않는다.
            if k in power and old is not None and 0 < elapsed <= 3:
                self.energy[k] = self.energy.get(k, 0.) + (v + old) * elapsed / 2
                self.coverage[k] = self.coverage.get(k, 0.) + elapsed
        self.previous = values
        self.last = at
        self.count += 1

    def result(self) -> dict[str, int]:
        out = {'sample_count': self.count, 'sample_window_ms': round((self.last-self.first)*1000),
               'counter_resets': len(self.reset)}
        for key, value in self.total.items():
            out[key+'_avg'] = round(value/self.number[key])
            out[key+'_max'] = self.peak[key]
        out.update({k+'_delta': v for k, v in self.delta.items() if k not in self.reset})
        for key, value in self.energy.items():
            out[key+'_mj'] = round(value)
            out[key+'_coverage_ms'] = round(self.coverage[key]*1000)
        return out


class Monitor:
    def __init__(self) -> None:
        self.lock = Lock()
        self.active: set[Summary] = set()
        self.wake = Event()
        self.stop = Event()
        self.thread = Thread(target=self._run, daemon=True, name='resource-sampler')

    def begin(self) -> Summary:
        item = Summary()
        with self.lock:
            self.active.add(item)
            self.wake.set()
        return item

    def finish(self, item: Summary) -> dict[str, int]:
        with self.lock:
            self.active.discard(item)
            if not self.active:
                self.wake.clear()
        return item.result()

    def close(self) -> None:
        self.stop.set()
        self.wake.set()

    def _run(self) -> None:
        try:
            from .hardware import Sampler, allowed
            sensor = Sampler()
        except Exception:
            return
        while not self.stop.is_set():
            self.wake.wait()
            if self.stop.is_set():
                return
            start = monotonic()
            with self.lock:
                current = self.active.copy()
            with suppress(Exception):
                data = {k: v for k, v in sensor.sample().items() if allowed(k) and type(v) is int and v >= 0}
                if data:
                    stamp = monotonic()
                    counters = {k for k in data if k.endswith('_total')}
                    power = {k for k in data if k.endswith('.power_mw')}
                    with self.lock:
                        for item in current & self.active:
                            item.add(stamp, data, counters, power)
            self.stop.wait(max(.1, 1 - (monotonic()-start)))


if __name__ == '__main__':
    # 관측 서버나 회의 원장에 연결하지 않는 로컬 센서 진단.
    from time import sleep

    monitor = Monitor()
    summary = monitor.begin()
    monitor.thread.start()
    try:
        sleep(8)
    finally:
        result = monitor.finish(summary)
        monitor.close()
    for key in ('sample_count', 'sample_window_ms', 'host.ok_max', 'tree.ok_max',
                'host.temp.ok_max', 'gpu.count_max', 'gpu0.power_mw_mj', 'docker.count_max'):
        print(key, result.get(key))
    raise SystemExit(0 if result['sample_count'] else 1)
