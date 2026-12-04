#!/usr/bin/env python3
"""ChallengeBrowser <-> LatencyThrottle wiring tests. No network, no Chrome.

tests/test_slow_host.py exercises the requests worker path over a real local
slow fixture. This file covers the SECOND fetch path -- the serial
ChallengeBrowser queue -- using injectable delay samples:

  * a browser load's real duration is recorded into the SAME shared
    LatencyThrottle (keyed by host);
  * queue pacing uses max(user delay floor, throttle gap) -- one combined
    budget, never ``delay + gap`` stacked into a doubled interval;
  * the user delay floor is never undercut and hosts stay independent;
  * sustained fast browser loads release the gap and emit a recovery notice;
  * a cancelled caller future cannot kill the owner loop;
  * close() stops the owner thread and is idempotent; fetch after close fails.

The Playwright launch is bypassed by driving the real queue loop
(``ChallengeBrowser._serve_queue``) on a test thread with an injected ``_load``.

    python3 tests/test_challenge_throttle.py
"""
import os
import sys
import threading
import time
from concurrent.futures import Future

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

from challenge_browser import ChallengeBrowser  # noqa: E402
from crawl_throttle import LatencyThrottle  # noqa: E402

PASS = 0
FAILURES = []


def check(name, cond, detail=''):
    global PASS
    if cond:
        PASS += 1
    else:
        FAILURES.append(f'{name} {detail}'.strip())
        print(f'FAIL {name}: {detail}')


def intervals(starts):
    return [b - a for a, b in zip(starts, starts[1:])]


def all_near(values, lo, hi):
    return all(lo <= v <= hi for v in values)


class ScriptedThrottle:
    """Duck-typed throttle: one fixed gap and a record log."""

    def __init__(self, gap=0.0, enabled=True):
        self._gap = gap
        self.enabled = enabled
        self.records = []

    def gap(self, host):
        return self._gap

    def record(self, host, seconds):
        self.records.append((host, float(seconds)))

    def pop_notices(self):
        return []


class FakeLoad:
    """Stand-in for ChallengeBrowser._load: timestamps starts and sleeps."""

    def __init__(self, duration=0.02, slow_calls=0, slow_duration=1.6):
        self.duration = duration
        self.slow_calls = slow_calls
        self.slow_duration = slow_duration
        self.starts = []
        self.calls = 0
        self._lock = threading.Lock()

    def __call__(self, ctx, url, timeout):
        with self._lock:
            self.starts.append(time.monotonic())
            self.calls += 1
            call = self.calls
        delay = self.slow_duration if call <= self.slow_calls else self.duration
        time.sleep(delay)
        host = url.split('/')[2]
        return (f'<html><head><title>Real page {call} ({host})</title></head>'
                f'<body><h1>ok</h1></body></html>', 200, None)


def launch_queue(cb, loader):
    """Run the real _serve_queue loop on a test thread, skipping Playwright."""
    cb._load = loader
    cb._started = True
    cb._thread = threading.Thread(target=cb._serve_queue, args=(None,),
                                 name='challenge-browser-queue-test', daemon=True)
    cb._thread.start()
    return cb


def fetch_all(cb, host, n, path='p', timeout=5000):
    results = []
    for i in range(n):
        results.append(cb.fetch(f'http://{host}/{path}{i}', timeout=timeout))
    return results


# ── 1. combined pacing is max(floor, gap), never a sum; latency is recorded ──
th = ScriptedThrottle(gap=1.0)
loader = FakeLoad(duration=0.02)
cb = launch_queue(ChallengeBrowser(delay=0.5, throttle=th), loader)
results = fetch_all(cb, 'slow.example', 3)
cb.close()

check('max-pace: all fetches succeeded',
      all(r[0] and not r[2] and r[1] == 200 for r in results),
      str([tuple(r) for r in results]))
iv = intervals(loader.starts)
check('max-pace: three load starts recorded', len(loader.starts) == 3, f'starts={loader.starts}')
check('max-pace: intervals settle at ~max(0.5 floor, 1.0 gap)=1.0s',
      len(iv) == 2 and all_near(iv, 0.90, 1.35), f'intervals={[round(x, 3) for x in iv]}')
check('max-pace: interval is NOT delay+gap=1.5s (no double stacking)',
      all(i < 1.45 for i in iv), f'intervals={[round(x, 3) for x in iv]}')
check('max-pace: each browser load duration was recorded into the shared throttle',
      len(th.records) == 3 and all(abs(s - 0.02) < 0.5 for _h, s in th.records),
      f'records={th.records}')
check('max-pace: records are keyed by the URL host',
      all(h == 'slow.example' for h, _s in th.records), str(th.records))
check('max-pace: owner thread stopped by close()', not cb._thread.is_alive())

# ── 2. the user delay floor wins when the throttle gap is smaller ────────────
th2 = ScriptedThrottle(gap=0.1)
loader2 = FakeLoad(duration=0.01)
cb2 = launch_queue(ChallengeBrowser(delay=0.5, throttle=th2), loader2)
fetch_all(cb2, 'floor.example', 3)
cb2.close()
iv2 = intervals(loader2.starts)
check('floor: user delay 0.5s is not undercut by a smaller throttle gap',
      len(iv2) == 2 and all_near(iv2, 0.42, 0.80), f'intervals={[round(x, 3) for x in iv2]}')
check('floor: owner thread stopped', not cb2._thread.is_alive())

# ── 3. no throttle injected: standalone fixed-delay behaviour is preserved ──
loader3 = FakeLoad(duration=0.01)
cb3 = launch_queue(ChallengeBrowser(delay=0.3), loader3)
fetch_all(cb3, 'legacy.example', 3)
cb3.close()
iv3 = intervals(loader3.starts)
check('standalone: fixed delay 0.3s still paces',
      len(iv3) == 2 and all_near(iv3, 0.24, 0.55), f'intervals={[round(x, 3) for x in iv3]}')
check('standalone: owner thread stopped', not cb3._thread.is_alive())

# ── 4. real LatencyThrottle: slow browser loads trip, fast ones recover ─────
t = LatencyThrottle()
loader4 = FakeLoad(duration=0.02, slow_calls=3, slow_duration=1.6)
cb4 = launch_queue(ChallengeBrowser(delay=0.0, throttle=t), loader4)
host4 = 'real-slow.test'
slow_results = fetch_all(cb4, host4, 3, path='s', timeout=10000)
check('real-throttle: slow browser loads succeeded',
      all(r[0] and not r[2] for r in slow_results), str([r[2] for r in slow_results]))
notes = t.pop_notices()
check('real-throttle: exactly one slow notice from browser load times',
      len(notes) == 1 and 'answering slowly' in notes[0] and host4 in notes[0],
      f'notes={notes}')
check('real-throttle: gap opened for the slow browser host', t.gap(host4) > 0,
      f'gap={t.gap(host4)} avg={t.average(host4)}')
check('real-throttle: notices are consumed once', t.pop_notices() == [])

recovered = False
fast_gaps = []
for i in range(12):
    r = cb4.fetch(f'http://{host4}/f{i}', timeout=10000)
    check('real-throttle: fast load succeeded', bool(r[0]) and not r[2], str(r[2]))
    fast_gaps.append(t.gap(host4))
    if t.gap(host4) == 0.0:
        recovered = True
        break
check('real-throttle: sustained fast browser loads return the gap to zero',
      recovered, f'gaps={[round(g, 3) for g in fast_gaps]} avg={t.average(host4)}')
rnotes = t.pop_notices()
check('real-throttle: exactly one recovery notice',
      len(rnotes) == 1 and 'quickly again' in rnotes[0], f'notes={rnotes}')
check('real-throttle: no notices left unconsumed', t.pop_notices() == [])
cb4.close()
check('real-throttle: owner thread stopped after close', not cb4._thread.is_alive())

# ── 5. per-host gap selection is independent (shared object, per-host state) ─
t5 = LatencyThrottle()
for _ in range(5):
    t5.record('slow-box.test', 4.0)
for _ in range(20):
    t5.record('fast-box.test', 0.1)
cb5 = ChallengeBrowser(delay=0.0, throttle=t5)
check('host-indep: slow host has a positive browser gap', cb5._pace_gap('slow-box.test') > 0)
check('host-indep: fast host gap is zero', cb5._pace_gap('fast-box.test') == 0.0)
check('host-indep: unknown host gap is zero', cb5._pace_gap('unknown.test') == 0.0)
cb6 = ChallengeBrowser(delay=0.7, throttle=t5)
check('host-indep: delay floor applies to a fast host',
      abs(cb6._pace_gap('fast-box.test') - 0.7) < 1e-9, str(cb6._pace_gap('fast-box.test')))
check('host-indep: combined gap is max(floor, throttle gap)',
      cb6._pace_gap('slow-box.test') == max(0.7, t5.gap('slow-box.test')),
      f"{cb6._pace_gap('slow-box.test')} vs {max(0.7, t5.gap('slow-box.test'))}")

# ── 6. lifecycle: close before start is safe/idempotent; fetch after close ────
cb7 = ChallengeBrowser()
cb7.close()
cb7.close()
check('lifecycle: close before any start leaves no thread', cb7._thread is None)
closed_res = cb7.fetch('http://x.example/')
check('lifecycle: fetch after close returns a closed error',
      closed_res[0] == '' and closed_res[2] and 'closed' in closed_res[2], str(closed_res))

# ── 7. a cancelled queued future must not kill the owner loop ─────────────────
loader8 = FakeLoad(duration=0.01)
cb8 = launch_queue(ChallengeBrowser(delay=0.0), loader8)
cancelled_f = Future()
cancelled_f.cancel()
cb8._queue.put(('http://cancel.example/x', 1000, cancelled_f))
time.sleep(0.15)  # let the loop drain the cancelled item
after = cb8.fetch('http://after.example/y', timeout=5000)
check('cancelled-future: queue loop still serves later fetches',
      bool(after[0]) and not after[2], str(after))
cb8.close()
check('cancelled-future: owner thread stopped', not cb8._thread.is_alive())

# ── summary ───────────────────────────────────────────────────────────────────
if FAILURES:
    for f in FAILURES:
        print('FAIL', f)
    print(f'{PASS} passed, {len(FAILURES)} failed')
    sys.exit(1)
print(f'{PASS}/{PASS} challenge browser throttle checks passed')
