#!/usr/bin/env python3
"""End-to-end wiring for the ChallengeBrowser <-> LatencyThrottle integration.

The queue-level contract is in tests/test_challenge_throttle.py. This file
drives the REAL /crawl SSE route with ChallengeBrowser patched to a recording
fake that simulates slow browser loads on a local 403-challenge fixture (no
Chrome, no Playwright, no network beyond 127.0.0.1).

It verifies, through the actual crawl generator:
  * exactly ONE LatencyThrottle is constructed per crawl and injected into the
    ChallengeBrowser (the same instance the worker host gate reads);
  * browser load durations feed that throttle and the app does not double
    sample the fast 403 probe;
  * the slow transition reaches the SSE speed_adjusted channel exactly once
    (and is logged by the app);
  * solved rows carry the real browser load time and status 200;
  * the browser instance is closed on crawl completion and the pool drains
    (no leftover threads).

    python3 tests/test_challenge_crawl_wiring.py

Takes roughly 20-40s.
"""
import json
import os
import socket
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, REPO)

import challenge_browser  # noqa: E402
from challenge_browser import ChallengeFetchResult  # noqa: E402

PASS = 0
FAIL = []


def check(name, cond, detail=''):
    global PASS
    if cond:
        PASS += 1
        print('PASS', name)
    else:
        FAIL.append(f'{name} {detail}')
        print('FAIL', name, detail)


def free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


PAGES = 24
LOAD_SECONDS = 2.0  # above LatencyThrottle.SLOW_SECONDS (1.5)


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.0'

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='text/html; charset=utf-8', extra=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split('?')[0]
        if path == '/robots.txt':
            return self._send(200, 'User-agent: *\nAllow: /\n', ctype='text/plain')
        # Every page answers the requests probe with a Cloudflare-style
        # managed challenge (a fast 403). The crawler must divert these to the
        # (patched) ChallengeBrowser path.
        challenge = ('<!doctype html><html><head><title>Just a moment...</title>'
                     '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/x.js"></script>'
                     '</head><body><div id="challenge-stage">Checking your browser</div>'
                     '<script>window.__cf_chl_opt = {};</script></body></html>')
        self._send(403, challenge, extra={'Server': 'cloudflare',
                                           'Cf-Mitigated': 'challenge'})


SITE_PORT = free_port()
BASE = f'http://127.0.0.1:{SITE_PORT}'
httpd = ThreadingHTTPServer(('127.0.0.1', SITE_PORT), Handler)
httpd.daemon_threads = True
threading.Thread(target=httpd.serve_forever, daemon=True).start()


class FakeChallengeBrowser:
    """Stand-in for the real browser: scripts slow/fast loads and mimics the
    real owner thread's latency recording into the injected throttle."""

    instances = []

    def __init__(self, user_agent=None, delay=3.0, launch_timeout=90,
                 settle_timeout=30, throttle=None, delay_provider=None, **_kw):
        self.user_agent = user_agent
        self.delay = delay
        self.throttle = throttle
        self.delay_provider = delay_provider
        self.closed = False
        self.fetch_times = []
        FakeChallengeBrowser.instances.append(self)

    def fetch(self, url, timeout=45000):
        path = urlparse(url).path
        slow = path.startswith('/bp')
        time.sleep(LOAD_SECONDS if slow else 0.05)
        dt = LOAD_SECONDS + 0.02 if slow else 0.05
        self.fetch_times.append((url, dt))
        # The real ChallengeBrowser records load duration on its owner thread
        # (challenge_browser._record_load); mirror that here.
        if self.throttle is not None:
            self.throttle.record(urlparse(url).netloc, dt)
        if path in ('/', ''):
            links = ''.join(f'<p><a href="/bp{i}">Page {i}</a></p>' for i in range(PAGES))
            html = (f'<html><head><title>Challenge Home</title>'
                    f'<meta name="description" content="challenge home fixture"></head>'
                    f'<body><h1>Home</h1>{links}</body></html>')
        else:
            html = (f'<html><head><title>Browser Slow {path}</title>'
                    f'<meta name="description" content="slow browser page"></head>'
                    f'<body><h1>BP</h1><p><a href="/">home</a></p></body></html>')
        return ChallengeFetchResult(html, 200, None, dt)

    def close(self):
        self.closed = True


# Patch BEFORE importing app: the route imports ChallengeBrowser lazily inside
# crawl_site(), so the module attribute lookup picks up the fake.
challenge_browser.ChallengeBrowser = FakeChallengeBrowser

import app as crawler  # noqa: E402

CRAWL_PORT = free_port()
CRAWLER = f'http://127.0.0.1:{CRAWL_PORT}'
threading.Thread(target=lambda: crawler.app.run(host='127.0.0.1', port=CRAWL_PORT,
                                                 debug=False, threaded=True),
                 daemon=True).start()
for _ in range(60):
    try:
        urllib.request.urlopen(CRAWLER + '/', timeout=1).read()
        break
    except Exception:
        time.sleep(0.25)

payload = {'url': BASE + '/', 'max_pages': 60, 'crawl_delay': 0.05,
           'max_workers': 5, 'render_js': False, 'solve_challenges': True}
req = urllib.request.Request(CRAWLER + '/crawl', data=json.dumps(payload).encode(),
                             headers={'Content-Type': 'application/json'})
rows, notes = [], []
t0 = time.monotonic()
with urllib.request.urlopen(req, timeout=600) as resp:
    for raw in resp:
        line = raw.decode('utf-8', 'replace').strip()
        if not line.startswith('data: '):
            continue
        msg = json.loads(line[6:])
        if msg.get('type') == 'page':
            rows.append(msg.get('data') or msg)
        elif msg.get('type') == 'speed_adjusted':
            notes.append(msg.get('reason') or '')
        elif msg.get('type') == 'complete':
            break
elapsed = time.monotonic() - t0
print(f'crawl stream done in {elapsed:.1f}s: {len(rows)} rows, {len(notes)} notes')

check('exactly one browser instance created', len(FakeChallengeBrowser.instances) == 1,
      f'instances={len(FakeChallengeBrowser.instances)}')
fb = FakeChallengeBrowser.instances[0]
check('shared throttle is a real LatencyThrottle',
      isinstance(fb.throttle, crawler.crawl_throttle.LatencyThrottle),
      f'throttle={fb.throttle!r}')
check('delay provider injected (live slider path)', callable(fb.delay_provider))
check('browser floor keeps the conservative 2s challenge delay',
      abs(fb.delay - max(0.05, 2.0)) < 1e-9, f'delay={fb.delay}')
bp_rows = [r for r in rows if '/bp' in (r.get('url') or '')]
check('all 24 browser-solved slow pages returned rows', len(bp_rows) == PAGES,
      f'bp_rows={len(bp_rows)} urls={[r.get("url") for r in rows][:5]}')
check('browser rows report status 200', all(r.get('status_code') == 200 for r in bp_rows),
      str([(r.get('url'), r.get('status_code')) for r in bp_rows[:5]]))
timed = [r for r in bp_rows
         if LOAD_SECONDS - 0.3 <= float(r.get('response_time') or 0) <= LOAD_SECONDS + 0.4]
check('rows carry the real browser load time (~2.0s, not the fast probe)',
      len(timed) >= PAGES - 2,
      f'times={sorted(r.get("response_time") for r in bp_rows)[:8]}')
check('rows are marked latency-recorded by the browser path',
      all(r.get('_latency_recorded') for r in bp_rows[:5]),
      str([r.get('_latency_recorded') for r in bp_rows[:5]]))
slow_notes = [n for n in notes if 'answering slowly' in n]
check('exactly one slow-host notice via SSE', len(slow_notes) == 1, f'notes={notes}')
host = urlparse(BASE).netloc
avg = fb.throttle.average(host)
gap = fb.throttle.gap(host)
check('shared throttle average tracks browser load (~2.0s, no probe double-sample)',
      avg is not None and abs(avg - LOAD_SECONDS) < 0.25, f'avg={avg} gap={gap}')
check('throttle gap opened for the challenge host', gap > 0, f'gap={gap}')
check('no throttle notices left unconsumed', fb.throttle.pop_notices() == [])
check('browser close() invoked by crawl cleanup', fb.closed)
time.sleep(1.0)
pool_threads = [t.name for t in threading.enumerate() if t.name.startswith('ThreadPoolExecutor')]
check('no ThreadPoolExecutor workers left alive', not pool_threads, str(pool_threads))
browser_threads = [t.name for t in threading.enumerate() if t.name == 'challenge-browser']
check('no real challenge-browser owner thread left (fake path never starts one)',
      not browser_threads, str(browser_threads))

httpd.shutdown()
if FAIL:
    for f in FAIL:
        print('FAIL', f)
    print(f'{PASS} passed, {len(FAIL)} failed')
    sys.exit(1)
print(f'{PASS}/{PASS} challenge-crawl wiring checks passed')
