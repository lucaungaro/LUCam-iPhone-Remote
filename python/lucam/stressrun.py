"""Temporary: the control panel's "Stress test" button. Records on the armed
cameras, runs tools/stress_test.py against all of them at once, then stops
recording, so a take shows what the load did to the recording.

    REC  ->  15 s  ->  stress ramp (every camera at once)  ->  recovery  ->  15 s  ->  STOP

Remove this file, its two hooks in manager.py and the button in index.html
when the test is no longer needed.
"""

import importlib.util
import os
import threading
import time

TOOL = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', '..', 'tools', 'stress_test.py'))
RESULTS_DIR = os.path.normpath(os.path.join(os.path.dirname(__file__), '..', '..', 'stress-results'))
WAIT = float(os.environ.get('LUCAM_STRESS_WAIT', 15))   # seconds of recording before and after the ramp
# For a quick trial run: LUCAM_STRESS_RATES=11,100 LUCAM_STRESS_STAGE=3
RATES = os.environ.get('LUCAM_STRESS_RATES')
STAGE = float(os.environ.get('LUCAM_STRESS_STAGE', 15))


def _load_tool():
	spec = importlib.util.spec_from_file_location('lucam_stress_test', TOOL)
	mod = importlib.util.module_from_spec(spec)
	spec.loader.exec_module(mod)
	return mod


class StressRun:
	def __init__(self, manager):
		self.manager = manager
		self.lock = threading.Lock()
		self.stop = threading.Event()
		self.thread = None
		self.status = {'running': False, 'phase': None, 'until': None, 'cameras': {}, 'csv': None, 'message': None}

	def snapshot(self):
		with self.lock:
			s = dict(self.status)
			s['cameras'] = {k: dict(v) for k, v in s['cameras'].items()}
		return s

	def _set(self, **kw):
		with self.lock:
			self.status.update(kw)

	def _cam(self, cam_id, **kw):
		with self.lock:
			self.status['cameras'].setdefault(cam_id, {}).update(kw)

	def start(self):
		with self.lock:
			if self.status['running']:
				raise ValueError('a stress test is already running')
		m = self.manager
		with m.lock:
			workers = [w for w in m.workers.values() if w.state['active'] and w.state['online']
					   and getattr(w, 'kind', '') != 'gopro']   # GoPros: not this API
		if not workers:
			raise ValueError('no armed camera is online')
		self.stop.clear()
		self.status = {'running': True, 'phase': 'starting', 'until': None, 'csv': None, 'message': None,
					   'cameras': {w.state['id']: {'name': w.state['name'] or w.state['address']} for w in workers}}
		self.thread = threading.Thread(target=self._run, args=(workers,), name='lucam-stress', daemon=True)
		self.thread.start()

	def cancel(self):
		self.stop.set()

	def _wait(self, phase, seconds):
		self._set(phase=phase, until=time.time() + seconds)
		self.stop.wait(seconds)
		self._set(until=None)

	def _run(self, workers):
		m = self.manager
		ids = [w.state['id'] for w in workers]
		log = lambda msg: m._log('stress test: ' + msg)
		try:
			tool = _load_tool()
			self._set(phase='recording')
			m.record(ids, True)
			log('REC on {}'.format(', '.join(self.status['cameras'][i]['name'] for i in ids)))
			self._wait('recording before the test', WAIT)
			if not self.stop.is_set():
				self._set(phase='stress test')
				threads = [threading.Thread(target=self._stress, args=(tool, w), daemon=True) for w in workers]
				for t in threads:
					t.start()
				for t in threads:
					t.join()
			if not self.stop.is_set():
				self._wait('recording after the test', WAIT)
		except Exception as e:
			self._set(message='error: {}'.format(e))
			log('error: {}'.format(e))
		finally:
			self._stop_recording(ids, log)
			self._write_csv(tool if 'tool' in locals() else None)
			cams = self.snapshot()['cameras']
			summary = '; '.join('{}: {}'.format(
				c['name'], 'degraded at {:g}/s'.format(c['brokeAt']) if c.get('brokeAt') is not None
				else c.get('error') or 'held every stage') for c in cams.values())
			msg = ('stopped early. ' if self.stop.is_set() else 'done. ') + summary
			self._set(running=False, phase='done', until=None,
					  message=(self.status.get('message') + ' / ' if self.status.get('message') else '') + msg)
			log(msg)

	def _stress(self, tool, worker):
		cam_id = worker.state['id']
		c = worker.client
		address = '{}://{}:{}'.format(c.scheme, '[{}]'.format(c.host) if ':' in c.host else c.host, c.port)
		self._cam(cam_id, rows=[], state='running')

		def on_stage(row):
			with self.lock:
				self.status['cameras'][cam_id]['rows'].append(row)

		try:
			rates = [float(x) for x in RATES.split(',')] if RATES else tool.DEFAULT_RATES
			r = tool.ramp(address, rates=rates, stage=STAGE, pause=min(5, STAGE), stop=self.stop, on_stage=on_stage,
						  on_recovering=lambda: self._cam(cam_id, state='waiting to answer normally again'))
			self._cam(cam_id, state='done', brokeAt=r['broke_at'], recovery=r['recovery_s'])
		except Exception as e:
			self._cam(cam_id, state='error', error=str(e))

	def _stop_recording(self, ids, log):
		"""The phones may still be sluggish: retry STOP a few times."""
		m = self.manager
		self._set(phase='stopping recording', until=None)
		for attempt in range(4):
			m.record(ids, False)
			time.sleep(5)
			with m.lock:
				still = [i for i in ids if i in m.workers and m.workers[i].state['recording']]
			if not still:
				log('STOP done')
				return
			ids = still
		log('STOP may have failed on {}: check the phones'.format(', '.join(ids)))
		self._set(message='STOP may have failed: check the phones')

	def _write_csv(self, tool):
		cams = self.snapshot()['cameras']
		rows = [dict(camera=c['name'], **r) for c in cams.values() for r in c.get('rows', [])]
		if not rows or tool is None:
			return
		os.makedirs(RESULTS_DIR, exist_ok=True)
		path = os.path.join(RESULTS_DIR, 'stress-{}.csv'.format(time.strftime('%Y%m%d-%H%M%S')))
		tool.write_csv(path, rows)
		self._set(csv=path)
