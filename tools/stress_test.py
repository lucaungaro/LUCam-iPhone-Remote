#!/usr/bin/env python3
"""Load test for one camera's REST API: ramps the request rate from what the
controller normally sends (~11 requests/s) up to flood level, one stage at a
time, and reports per stage the rate actually reached, response times and
errors. Read-only: it only sends the GETs the controller polls, so no camera
setting changes. Temporary tool, not used by the controller.

    python3 tools/stress_test.py 192.168.1.37
    python3 tools/stress_test.py 192.168.1.37 --rates 11,50,200 --stage 10
    python3 tools/stress_test.py 192.168.1.37 --keepalive

The ramp stops at the first stage where the camera degrades (too many errors
or slow answers), then it measures how long the camera takes to answer
normally again. Ctrl-C stops at any point; a CSV of every stage is written
next to where it's run.
"""

import argparse
import csv
import http.client
import queue
import ssl
import statistics
import sys
import threading
import time

ROOT = '/control/api/v1'
# What the controller polls: 3 fast requests every 0.5 s, ~15 more every 3 s.
FAST = ['/transports/0/record', '/transports/0/timecode', '/lens/focus']
FULL = ['/video/iso', '/video/shutter', '/video/whiteBalance', '/video/whiteBalanceTint', '/system/format',
		'/system/dynamicRange', '/monitoring/Device/displayLUT', '/monitoring/HDMI/displayLUT',
		'/monitoring/HDMI/cleanFeed', '/lens/focus/autoFocus', '/lens/iris', '/lens/zoom',
		'/lens/cameras/active', '/slates/nextClip', '/livestreams/0']
# Same proportions as the controller: per 3 s, 6 x FAST and 1 x FULL.
MIX = FAST * 6 + FULL

DEFAULT_RATES = [11, 25, 50, 100, 200, 400, 800, 1600]


def parse_target(address):
	"""'192.168.1.37' -> ('https', host, 4444); 'http://127.0.0.1:8091' works too."""
	a = address.strip().rstrip('/')
	scheme = 'https'
	if '://' in a:
		scheme, a = a.split('://', 1)
	a = a.split('/', 1)[0]
	host, _, port = a.rpartition(':') if a.count(':') == 1 else (a, '', '')
	return scheme, host or a, int(port) if port else (4444 if scheme == 'https' else 80)


class Target:
	def __init__(self, scheme, host, port, timeout, keepalive):
		self.scheme, self.host, self.port = scheme, host, port
		self.timeout, self.keepalive = timeout, keepalive
		self.ctx = ssl._create_unverified_context() if scheme == 'https' else None
		self.local = threading.local()

	def _connect(self):
		if self.scheme == 'https':
			return http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout, context=self.ctx)
		return http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)

	def get(self, path):
		"""Returns (ok, status or error name, seconds)."""
		t0 = time.perf_counter()
		conn = getattr(self.local, 'conn', None) if self.keepalive else None
		try:
			if conn is None:
				conn = self._connect()
			conn.request('GET', ROOT + path, headers={'Accept': 'application/json'})
			resp = conn.getresponse()
			resp.read()
			ok = resp.status < 500   # 404 is a normal answer (e.g. no HDMI LUT on this phone)
			result = (ok, resp.status, time.perf_counter() - t0)
		except Exception as e:   # timeouts, refused, reset: all count as failures
			result = (False, type(e).__name__, time.perf_counter() - t0)
			try:
				conn.close()
			except Exception:
				pass
			conn = None
		if self.keepalive:
			self.local.conn = conn
		elif conn is not None:
			conn.close()
		return result


def run_stage(target, rate, seconds, workers, stop=None):
	"""Open loop: requests are due at `rate` per second whether or not the camera
	keeps up, like a client that doesn't wait. Returns the stage's numbers."""
	due = queue.Queue(maxsize=workers * 4)
	results = []
	lock = threading.Lock()
	stop = stop or threading.Event()

	def worker():
		while True:
			path = due.get()
			if path is None:
				return
			r = target.get(path)
			with lock:
				results.append(r)

	threads = [threading.Thread(target=worker, daemon=True) for _ in range(workers)]
	for t in threads:
		t.start()
	sent = dropped = 0
	start = time.perf_counter()
	interval = 1.0 / rate
	next_at = start
	try:
		while not stop.is_set():
			now = time.perf_counter()
			if now - start >= seconds:
				break
			if now < next_at:
				time.sleep(min(next_at - now, 0.01))
				continue
			try:
				due.put_nowait(MIX[sent % len(MIX)])
				sent += 1
			except queue.Full:
				dropped += 1   # every worker is waiting on the camera: it can't keep up
			next_at += interval
	finally:
		for _ in threads:
			due.put(None)
		for t in threads:
			t.join(timeout=target.timeout + 1)
	elapsed = time.perf_counter() - start
	with lock:
		done = list(results)
	ok = [r for r in done if r[0]]
	lat = sorted(r[2] for r in ok)
	errors = {}
	for r in done:
		if not r[0]:
			errors[r[1]] = errors.get(r[1], 0) + 1

	def pct(p):
		return lat[min(len(lat) - 1, int(p * len(lat)))] * 1000 if lat else None

	return {
		'target_rps': rate,
		'achieved_rps': round(len(ok) / elapsed, 1),
		'sent': sent,
		'not_sent': dropped,
		'answered': len(ok),
		'failed': len(done) - len(ok),
		'error_pct': round(100 * (len(done) - len(ok)) / len(done), 1) if done else 0.0,
		'p50_ms': round(pct(0.50), 1) if lat else None,
		'p95_ms': round(pct(0.95), 1) if lat else None,
		'p99_ms': round(pct(0.99), 1) if lat else None,
		'median_ms': round(statistics.median(lat) * 1000, 1) if lat else None,
		'errors': ' '.join('{}x{}'.format(n, k) for k, n in sorted(errors.items(), key=lambda kv: -kv[1])),
	}


def healthy(target):
	ok, _, secs = target.get('/system/product')
	return ok and secs < 1.0


def ramp(camera, rates=DEFAULT_RATES, stage=15, pause=5, timeout=3, max_workers=256, keepalive=False,
		 max_errors=20, max_p95=2000, no_stop=False, stop=None, on_stage=None, on_recovering=None):
	"""Run the stages against one camera. Returns {'rows', 'broke_at', 'recovery_s'}:
	broke_at is the first rate that degraded it (None if none did), recovery_s how
	long it then took to answer normally (None if it didn't within 2 minutes).
	`stop` (an Event) ends it early; on_stage(row) is called after each stage."""
	stop = stop or threading.Event()
	scheme, host, port = parse_target(camera)
	target = Target(scheme, host, port, timeout, keepalive)
	if not healthy(target):
		raise RuntimeError('{}://{}:{} does not answer'.format(scheme, host, port))
	rows, broke = [], None
	for i, rate in enumerate(rates):
		if stop.is_set():
			break
		workers = max(4, min(max_workers, int(rate * timeout) + 4))
		row = run_stage(target, rate, stage, workers, stop)
		rows.append(row)
		if on_stage:
			on_stage(row)
		degraded = row['error_pct'] > max_errors or (row['p95_ms'] or 1e9) > max_p95
		if degraded and broke is None:
			broke = rate
			if not no_stop:
				break
		if i < len(rates) - 1:
			stop.wait(pause)
	if on_recovering:
		on_recovering()
	t0 = time.perf_counter()
	recovery = None
	while time.perf_counter() - t0 < 120:
		if healthy(target):
			recovery = round(time.perf_counter() - t0, 1)
			break
		time.sleep(1)
	return {'rows': rows, 'broke_at': broke, 'recovery_s': recovery}


def write_csv(path, rows):
	with open(path, 'w', newline='') as f:
		w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ['target_rps'])
		w.writeheader()
		w.writerows(rows)


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('camera', help='phone IP (https on port 4444), or a full address like http://127.0.0.1:8091')
	ap.add_argument('--rates', default=','.join(map(str, DEFAULT_RATES)),
					help='requests per second for each stage (default %(default)s)')
	ap.add_argument('--stage', type=float, default=15, help='seconds per stage (default %(default)s)')
	ap.add_argument('--pause', type=float, default=5, help='rest between stages, in seconds (default %(default)s)')
	ap.add_argument('--timeout', type=float, default=3, help='per-request timeout in seconds (default %(default)s)')
	ap.add_argument('--workers', type=int, default=256, help='most requests in flight at once (default %(default)s)')
	ap.add_argument('--keepalive', action='store_true',
					help='reuse connections (the controller opens a new one per request, the default here)')
	ap.add_argument('--max-errors', type=float, default=20, help='stop the ramp above this error %% (default %(default)s)')
	ap.add_argument('--max-p95', type=float, default=2000, help='stop the ramp above this p95 in ms (default %(default)s)')
	ap.add_argument('--no-stop', action='store_true', help="run every stage even once the camera degrades")
	ap.add_argument('--csv', default='stress-{}.csv'.format(time.strftime('%Y%m%d-%H%M%S')), help='results file')
	args = ap.parse_args()

	rates = [float(r) for r in args.rates.split(',') if r.strip()]
	print('Target {}  ({} connections)  stages: {}  x {:g} s'.format(
		args.camera, 'kept-alive' if args.keepalive else 'new per request',
		', '.join('{:g}'.format(r) for r in rates), args.stage))
	print('Stop the controller on this camera first, or its own ~11 requests/s add to these.\n')
	print('{:>8} {:>9} {:>7} {:>8} {:>8} {:>8} {:>9}  {}'.format(
		'target/s', 'answered/s', 'errors', 'p50 ms', 'p95 ms', 'p99 ms', 'not sent', 'error kinds'))

	def show(s):
		print('{:>8g} {:>10} {:>6}% {:>8} {:>8} {:>8} {:>9}  {}'.format(
			s['target_rps'], s['achieved_rps'], s['error_pct'], s['p50_ms'] or '-', s['p95_ms'] or '-',
			s['p99_ms'] or '-', s['not_sent'], s['errors']), flush=True)

	stop = threading.Event()
	box = {}
	t = threading.Thread(target=lambda: box.update(result=ramp(
		args.camera, rates, args.stage, args.pause, args.timeout, args.workers, args.keepalive,
		args.max_errors, args.max_p95, args.no_stop, stop, show)), daemon=True)
	try:
		t.start()
		while t.is_alive():
			t.join(0.2)
	except KeyboardInterrupt:
		print('\nStopping...')
		stop.set()
		t.join()
	if 'result' not in box:
		sys.exit('{} does not answer: is the app open with HTTP Access on?'.format(args.camera))
	r = box['result']
	if r['broke_at'] is not None:
		print('\nThe camera degraded at {:g} requests/s.'.format(r['broke_at']))
	print('Answering normally again after {} s.'.format(r['recovery_s']) if r['recovery_s'] is not None
		  else 'Still not answering after 2 minutes: check the app on the phone.')
	write_csv(args.csv, r['rows'])
	print('Results: {}'.format(args.csv))
	if r['broke_at'] is None and r['rows']:
		print('No stage degraded the camera. Note: if answered/s stays below target with no errors, '
			  'this Mac is the limit, not the phone (try --keepalive).')


if __name__ == '__main__':
	main()
