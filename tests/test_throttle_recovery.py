#!/usr/bin/env python3
"""End to end: latency pacing opens on a slow host, closes again on recovery,
and a separate always-fast host is never paced. Retry-After keeps working.

tests/test_slow_host.py proves the slow fixture gets paced (and that
auto_throttle=False disables it). This file covers the rest of the acceptance:

  * one multi-threaded crawl against a stateful fixture: 16 pages that each
    take ~2s (the throttle trips and the start intervals widen to the
    observed-gap budget), followed by 14 fast pages whose samples decay the
    smoothed average back under RECOVER_SECONDS -- the gap returns to zero and
    exactly one recovery notice is emitted;
  * a second crawl against an always-fast fixture: no slow notice and request
    starts stay at the user delay floor (0.1s), i.e. a fast host is unaffected;
  * /limited answers 429 with a Retry-After HTTP date once and 200 afterwards:
    the internal retry honours the date and the page ends up crawled.

Everything is on 127.0.0.1; no network. Takes roughly 30-60s.

    python3 tests/test_throttle_recovery.py
"""
import json
import os
import socket
import sys
import threading
import time
import urllib.request
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

PASS = 0
FAILURES = []


def check(name, cond, detail=''):
    global PASS
    if cond:
        PASS += 1
        print(('PASS ' if cond else 'FAIL ') + name + (f' :: {detail}' if not cond else ''))
    else:
        FAILURES.append(f'{name} {detail}'.strip())
        print(f'FAIL {name}: {detail}')


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


def median(xs):
    xs = sorted(xs)
    n = len(xs)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return xs[mid]
    return (xs[mid - 1] + xs[mid]) / 2.0


def intervals(times):
    times = sorted(times)
    return [b - a for a, b in zip(times, times[1:])]


def page(title, links):
    body = ''.join(f'<p><a href="{h}">Page {h}</a></p>' for h in links)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{title}</title>'
            f'<meta name="description" content="Recovery fixture page {title}.">'
            f'</head><body><h1>{title}</h1>{body}</body></html>').encode()


SLOW_PAGES = 20
REC_PAGES = 14
FAST_PAGES = 10
SLOW_SECONDS = 2.0
REC_SECONDS = 0.03
FAST_SECONDS = 0.02
USER_DELAY = 0.1


class RecoveryState:
    lock = threading.Lock()
    slow_starts = []     # monotonic entry times of /slow requests
    slow_inflight = []   # (time, in-flight count at entry)
    rec_starts = []      # monotonic entry times of /rec requests
    hits = {}
    limited_once = False
    slow_inflight_now = 0

    @classmethod
    def reset(cls):
        with cls.lock:
            cls.slow_starts = []
            cls.slow_inflight = []
            cls.rec_starts = []
            cls.hits = {}
            cls.limited_once = False
            cls.slow_inflight_now = 0


class RecoveryHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='text/html; charset=utf-8', extra=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split('?')[0]
        with RecoveryState.lock:
            RecoveryState.hits[path] = RecoveryState.hits.get(path, 0) + 1
        if path == '/robots.txt':
            return self._send(200, b'User-agent: *\nAllow: /\n', ctype='text/plain')
        if path == '/limited':
            with RecoveryState.lock:
                first = not RecoveryState.limited_once
                RecoveryState.limited_once = True
            if first:
                when = formatdate(time.time() + 3, usegmt=True)  # HTTP date, 3s ahead
                return self._send(429, b'slow down', extra={'Retry-After': when})
            return self._send(200, page('Limited', ['/']))
        if path == '/':
            links = ([f'/slow/s{i}' for i in range(SLOW_PAGES)]
                     + [f'/rec/r{i}' for i in range(REC_PAGES)]
                     + ['/limited'])
            return self._send(200, page('Recovery Home', links))
        if path.startswith('/slow/'):
            with RecoveryState.lock:
                RecoveryState.slow_inflight_now += 1
                n = RecoveryState.slow_inflight_now
                RecoveryState.slow_starts.append(time.monotonic())
                RecoveryState.slow_inflight.append((time.monotonic(), n))
            try:
                time.sleep(SLOW_SECONDS)
                return self._send(200, page(f'Slow {path}', ['/']))
            finally:
                with RecoveryState.lock:
                    RecoveryState.slow_inflight_now -= 1
        if path.startswith('/rec/'):
            with RecoveryState.lock:
                RecoveryState.rec_starts.append(time.monotonic())
            time.sleep(REC_SECONDS)
            return self._send(200, page(f'Rec {path}', ['/']))
        return self._send(404, b'not found', ctype='text/plain')


class FastState:
    lock = threading.Lock()
    starts = []
    hits = {}


class FastHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='text/html; charset=utf-8'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split('?')[0]
        with FastState.lock:
            FastState.hits[path] = FastState.hits.get(path, 0) + 1
            if path.startswith('/f'):
                FastState.starts.append(time.monotonic())
        if path == '/robots.txt':
            return self._send(200, b'User-agent: *\nAllow: /\n', ctype='text/plain')
        if path == '/':
            links = [f'/f{i}' for i in range(FAST_PAGES)]
            return self._send(200, page('Fast Home', links))
        if path.startswith('/f'):
            time.sleep(FAST_SECONDS)
            return self._send(200, page(f'Fast {path}', ['/']))
        return self._send(404, b'not found', ctype='text/plain')


SITE_A_PORT = free_port()
BASE_A = f'http://127.0.0.1:{SITE_A_PORT}'
httpd_a = ThreadingHTTPServer(('127.0.0.1', SITE_A_PORT), RecoveryHandler)
httpd_a.daemon_threads = True
threading.Thread(target=httpd_a.serve_forever, daemon=True).start()

SITE_B_PORT = free_port()
BASE_B = f'http://127.0.0.1:{SITE_B_PORT}'
httpd_b = ThreadingHTTPServer(('127.0.0.1', SITE_B_PORT), FastHandler)
httpd_b.daemon_threads = True
threading.Thread(target=httpd_b.serve_forever, daemon=True).start()

import app as crawler  # noqa: E402

CRAWL_PORT = free_port()
CRAWLER = f'http://127.0.0.1:{CRAWL_PORT}'
threading.Thread(
    target=lambda: crawler.app.run(host='127.0.0.1', port=CRAWL_PORT,
                                   debug=False, threaded=True),
    daemon=True).start()
for _ in range(60):
    try:
        urllib.request.urlopen(CRAWLER + '/', timeout=1).read()
        break
    except Exception:
        time.sleep(0.25)


def crawl(base, extra=None):
    payload = {'url': base + '/', 'max_pages': 200, 'crawl_delay': USER_DELAY,
               'max_workers': 5, 'render_js': False, 'solve_challenges': False,
               'auto_throttle': True}
    if extra:
        payload.update(extra)
    req = urllib.request.Request(
        CRAWLER + '/crawl', data=json.dumps(payload).encode(),
        headers={'Content-Type': 'application/json'})
    rows, notes = [], []
    with urllib.request.urlopen(req, timeout=600) as resp:
        for raw in resp:
            line = raw.decode('utf-8', 'replace').strip()
            if not line.startswith('data: '):
                continue
            msg = json.loads(line[6:])
            kind = msg.get('type')
            if kind == 'page':
                rows.append(msg.get('data') or msg)
            elif kind == 'speed_adjusted':
                notes.append(msg.get('reason') or '')
            elif kind == 'complete':
                break
    return rows, notes


# ── crawl 1: slow group trips pacing, fast group recovers ────────────────────
RecoveryState.reset()
rows, notes = crawl(BASE_A)

urls = {r.get('url', '') for r in rows}
slow_rows = [r for r in rows if '/slow/s' in (r.get('url') or '')]
rec_rows = [r for r in rows if '/rec/r' in (r.get('url') or '')]
limited_rows = [r for r in rows if (r.get('url') or '').endswith('/limited')]
slow_notes = [n for n in notes if 'answering slowly' in n]
recovery_notes = [n for n in notes if 'quickly again' in n]

check('recovery: all slow pages crawled', len(slow_rows) == SLOW_PAGES,
      f'got {len(slow_rows)}: {sorted(r.get("url","") for r in slow_rows)[:5]}')
check('recovery: all 14 fast-then-recovery pages crawled', len(rec_rows) == REC_PAGES,
      f'got {len(rec_rows)}')
check('recovery: exactly one slow notice', len(slow_notes) == 1, f'notes={notes}')
check('recovery: exactly one recovery notice', len(recovery_notes) == 1, f'notes={notes}')
check('recovery: slow notice names the host',
      bool(slow_notes) and ('127.0.0.1' in slow_notes[0]), slow_notes[:1])
check('recovery: Retry-After date was honoured (two hits)',
      RecoveryState.hits.get('/limited', 0) >= 2, f'hits={RecoveryState.hits.get("/limited")}')
check('recovery: /limited ends crawled as 200',
      len(limited_rows) == 1 and limited_rows[0].get('status_code') == 200,
      str([(r.get('url'), r.get('status_code')) for r in limited_rows]))

with RecoveryState.lock:
    slow_times = list(RecoveryState.slow_starts)
    slow_inflight = list(RecoveryState.slow_inflight)
    rec_times = list(RecoveryState.rec_starts)
    hits = dict(RecoveryState.hits)

# Early requests run at full width (the throttle needs 3 slow samples to trip).
early_peak = max((n for _t, n in slow_inflight[:5]), default=0)
check('recovery: first slow requests ran at full width (>=4 in flight)',
      early_peak >= 4, f'early inflight={[n for _t, n in slow_inflight[:5]]}')

# Once paced, the late slow starts are spaced at the throttle gap (~1.0s for a
# 2s average). Use the last ten slow starts (steady paced window).
late_slow_iv = intervals(slow_times[-10:])
slow_med = median(late_slow_iv)
check('recovery: late slow-host start intervals are widened (median >= 0.55s)',
      slow_med is not None and slow_med >= 0.55,
      f'late intervals={[round(x, 3) for x in late_slow_iv]} median={slow_med}')
check('recovery: paced intervals are near the gap budget (<= 1.8s median)',
      slow_med is not None and slow_med <= 1.8, f'median={slow_med}')

# The server-side in-flight count settles at about two (the throttle aims for
# TARGET_IN_FLIGHT=2). The first sample of the last third can still catch the
# boundary where the un-paced first wave overlaps the paced tail, so judge the
# steady state by the tail median and the deepest window rather than one peak.
tail = slow_inflight[len(slow_inflight) * 2 // 3:]
tail_counts = [n for _t, n in tail]
tail_median = median(tail_counts)
deep_peak = max(tail_counts[-4:], default=0)
check('recovery: slow host settles at ~2 in flight (tail median 1..3)',
      tail_median is not None and 1 <= tail_median <= 3,
      f'tail inflight={tail_counts} median={tail_median}')
check('recovery: deepest slow window stays paced (last 4 peaks 1..3)',
      1 <= deep_peak <= 3, f'last inflight={tail_counts[-4:]}')

# Recovery: the last eight /rec starts happen after the smoothed average fell
# back under RECOVER_SECONDS, so the gap is zero and only the 0.1s user delay
# spaces them.
late_rec_iv = intervals(rec_times[-8:])
rec_med = median(late_rec_iv)
check('recovery: post-recovery fast starts collapse to the user delay (median <= 0.30s)',
      rec_med is not None and rec_med <= 0.30,
      f'late rec intervals={[round(x, 3) for x in late_rec_iv]} median={rec_med}')
check('recovery: user delay floor is not undercut (median >= 0.06s)',
      rec_med is not None and rec_med >= 0.06, f'median={rec_med}')

# ── crawl 2: an always-fast host is never paced ──────────────────────────────
FastState.starts = []
rows_b, notes_b = crawl(BASE_B)
fast_rows = [r for r in rows_b if '/f' in (r.get('url') or '')]
fast_notes = [n for n in notes_b if 'answering slowly' in n or 'quickly again' in n]
with FastState.lock:
    fast_times = list(FastState.starts)

check('fast-host: all 10 fast pages crawled', len(fast_rows) == FAST_PAGES,
      f'got {len(fast_rows)}')
check('fast-host: no throttle notices on an always-fast host', fast_notes == [],
      f'notes={notes_b}')
fast_iv = intervals(fast_times)
fast_med = median(fast_iv)
check('fast-host: start intervals stay at the user delay (median 0.07..0.40s)',
      fast_med is not None and 0.07 <= fast_med <= 0.40,
      f'intervals={[round(x, 3) for x in fast_iv]} median={fast_med}')

# ── lifecycle: the per-crawl thread pool drained ─────────────────────────────
time.sleep(1.0)
pool_threads = [t.name for t in threading.enumerate()
                if t.name.startswith('ThreadPoolExecutor')]
check('lifecycle: no ThreadPoolExecutor worker threads left after crawls',
      not pool_threads, f'threads={pool_threads}')

httpd_a.shutdown()
httpd_b.shutdown()

if FAILURES:
    for f in FAILURES:
        print('FAIL', f)
    print(f'{PASS} passed, {len(FAILURES)} failed')
    sys.exit(1)
print(f'{PASS}/{PASS} throttle recovery checks passed')
