"""GoPro cameras (HERO13 Black, HERO12 Black...) on the set's Wi-Fi.

A GoPro joins the network once, through `tools/gopro_setup.py` (Bluetooth: it
gives the camera the Wi-Fi network, then reads back its address and the
username/password of its HTTPS API: "Camera on the Home Network", COHN). From
then on it is reached at https://<its address> with HTTP Basic auth, using GoPro's
Open GoPro HTTP API:

    GET /gopro/camera/state                         {"status": {"10": 0, ...}, "settings": {"2": 1, ...}}
    GET /gopro/camera/shutter/start | /stop         REC / STOP
    GET /gopro/camera/setting?setting=S&option=O    change a setting
    GET /gopro/camera/presets/get | /load?id=N      presets
    GET /gopro/camera/keep_alive                    keep it from going to sleep
    GET /gopro/camera/set_date_time?date=..&time=.. its clock (its clips' timecode)

A GoPro pushes nothing over Wi-Fi, so it is polled, at the pace it asks for. The
API has no ISO, shutter, white balance or exposure: those live in the camera's
Protune settings, saved in its presets, which can be listed and switched from here.

The worker shows a GoPro in the same row as an iPhone: the fields a GoPro lacks
are listed as unsupported; the format panel's codec and colour space are its bit
rate and profile.
"""

import base64
import queue
import threading
import time
import urllib.parse

from . import api

# Setting and status numbers (Open GoPro, HERO12/13 Black).
S_RESOLUTION, S_FPS, S_AUTO_OFF, S_LENS, S_BITRATE, S_PROFILE = 2, 3, 59, 121, 182, 184
S_CONTROLS = 175   # 0 Easy (settings locked), 1 Pro
S_ANTI_FLICKER = 134   # 0 NTSC (60 Hz), 1 PAL (50 Hz): which frame rates exist
PAL_FPS, NTSC_FPS = {'25', '50', '100', '200'}, {'30', '60', '120', '240'}   # 24 exists in both
ST_OVERHEATING, ST_BUSY, ST_ENCODING, ST_DURATION = 6, 8, 10, 13
ST_REMAINING_VIDEO, ST_MIN_POLL, ST_BATTERY, ST_READY, ST_COLD, ST_PRESET = 35, 60, 70, 82, 85, 97

RESOLUTIONS = {1: '4K', 4: '2.7K', 6: '2.7K 4:3', 7: '1440', 9: '1080', 12: '720', 18: '4K 4:3', 21: '5.6K',
			   24: '5K', 25: '5K 4:3', 26: '5.3K 8:7', 27: '5.3K 4:3', 28: '4K 8:7', 31: '8K', 35: '5.3K 21:9',
			   36: '4K 21:9', 37: '4K 1:1', 38: '900', 100: '5.3K', 107: '5.3K 8:7', 108: '4K 8:7', 109: '4K 9:16',
			   110: '1080 9:16', 111: '2.7K 4:3', 112: '4K 4:3', 113: '5.3K 4:3'}
FPS = {0: '240', 1: '120', 2: '100', 3: '90', 5: '60', 6: '50', 8: '30', 9: '25', 10: '24', 13: '200', 15: '400',
	   16: '360', 17: '300'}
LENSES = {0: 'Wide', 2: 'Narrow', 3: 'SuperView', 4: 'Linear', 7: 'Max SuperView', 8: 'Linear + Horizon Leveling',
		  9: 'HyperView', 10: 'Linear + Horizon Lock', 11: 'Max HyperView', 12: 'Ultra SuperView', 13: 'Ultra Wide',
		  14: 'Ultra Linear', 104: 'Ultra HyperView'}
BITRATES = {0: 'Standard bit rate', 1: 'High bit rate', 2: 'Max bit rate'}
PROFILES = {0: 'Standard', 1: 'HDR', 2: 'Log', 101: 'HLG HDR'}
PRESET_TITLES = {0: 'Activity', 1: 'Standard', 2: 'Cinematic', 3: 'Photo', 4: 'Live Burst', 5: 'Burst', 6: 'Night',
				 7: 'TimeWarp', 8: 'Time Lapse', 9: 'Night Lapse', 10: 'Video', 11: 'Slo-Mo', 18: 'Custom',
				 43: 'Custom Cinematic', 48: 'Log', 49: 'Custom Slo-Mo', 50: 'Tripod', 73: 'Highest Quality',
				 74: 'Extended Battery', 75: 'Longest Battery', 79: 'Full Frame', 82: 'Standard Quality',
				 83: 'Basic Quality', 93: 'Highest Quality'}
VIDEO_GROUP = 1000

# What a GoPro row cannot show or set (keys as in the panel's 'unsupported' list).
UNSUPPORTED = ['iso', 'shutter', 'wb', 'tint', 'iris', 'focus', 'reel', 'autofocus', 'displaylut', 'cleanfeed']


class GoProClient(api.CameraClient):
	"""HTTPS (or http, for the simulator) with Basic auth, at the root of the camera."""

	def __init__(self, address, username, password, timeout=3.0):
		super().__init__(address, timeout=timeout)
		token = base64.b64encode('{}:{}'.format(username, password).encode()).decode()
		self._auth = {'Authorization': 'Basic ' + token}

	@property
	def base_url(self):
		h = '[{}]'.format(self.host) if ':' in self.host else self.host
		return '{}://{}:{}'.format(self.scheme, h, self.port)

	def get(self, path, timeout=None, **params):
		if params:
			path += '?' + urllib.parse.urlencode(params)
		return self.request('GET', path, timeout=timeout, extra_headers=self._auth)


def _label(table, value):
	return table.get(value, str(value))


def _option(table, label):
	"""The option number for a label (or a number given as such)."""
	label = str(label).strip()
	for k, v in table.items():
		if v.lower() == label.lower():
			return k
	try:
		n = int(label)
	except ValueError:
		raise ValueError('unknown value {!r}'.format(label))
	if n in table:
		return n
	raise ValueError('unknown value {!r}'.format(label))


def _allowed(error):
	"""The display names of available_options in a refused setting's answer."""
	import json
	text = getattr(error, 'body', '') or str(error)
	try:
		body = json.loads(text[text.index('{'):text.rindex('}') + 1])
	except ValueError:
		return []
	return [o.get('display_name') or str(o.get('id')) for o in body.get('available_options') or []]


EASY = 'the GoPro is in Easy controls, which lock its settings: switch it to Pro controls on the camera'


def preset_name(p):
	if p.get('customName'):
		return p['customName']
	title = p.get('titleId')
	if isinstance(title, str):   # some firmware sends enum names
		title = title.replace('PRESET_TITLE_', '').replace('_', ' ').title()
	else:
		title = PRESET_TITLES.get(title, 'Preset {}'.format(p.get('id')))
	n = p.get('titleNumber')
	return '{} {}'.format(title, n) if n and p.get('userDefined') else title


class GoProWorker(threading.Thread):
	"""One GoPro: polled for its state, sent REC/STOP and settings. Offers the
	attributes and methods the manager uses on an iPhone's CameraWorker."""

	kind = 'gopro'
	POLL = 1.0             # s between state reads (or what the camera asks for, if slower)
	KEEP_ALIVE = 3.0       # s between keep-alives
	RETRY_OFFLINE = 2.0
	REC_CONFIRM = 3.0      # s for the camera to show a REC/STOP in its state
	REC_GRACE = 3.0        # s after REC during which 'not recording' is not an alarm
	LOST_WHILE_RECORDING = 10.0
	LOW_BATTERY = 10       # % for the low-battery alarm

	# An iPhone worker's attributes the manager reads; a GoPro has none of these features.
	live_mode = False
	saved_format = None
	focus_locked = False
	focus_hold = None
	resolved = True

	def __init__(self, manager, cam_id, address, username, password, name='', active=True, letter=''):
		super().__init__(name='lucam-gopro-' + cam_id, daemon=True)
		self.manager = manager
		self.typed_address = address
		self.username, self.password = username, password
		self.client = GoProClient(address, username, password)
		self.wb_hold = {}
		self.commands = queue.Queue()
		self._halt = threading.Event()
		self._presets = []        # [{'id': n, 'label': name}] of the video group
		self._anti_flicker = None
		self._other_presets = {}  # id -> name, photo and time lapse presets: a REC there is no video
		self._rec_ours = False
		self._rec_started = 0.0
		self._expect = None       # True/False while a REC/STOP of ours waits for the state
		self._offline_since = None
		self._retried = False
		self._alarmed = set()
		self._next_poll = self._next_alive = 0.0
		self._timings = []
		self.state = {
			'id': cam_id, 'kind': 'gopro', 'name': name, 'address': self.client.address, 'active': bool(active),
			'online': False, 'connecting': True, 'error': None, 'errorTime': 0,
			'product': 'GoPro', 'deviceName': '', 'software': '', 'recording': False, 'recordPending': False,
			'stopAlert': None, 'events': 'gopro', 'polled': False, 'pollAlert': None, 'health': 'ok',
			'answerMs': None, 'requests': 0, 'timecode': None, 'clipName': None,
			'letter': letter or None, 'reel': None, 'lens': None, 'lensOptions': list(LENSES.values()),
			'lensNative': True, 'fps': None, 'fpsOptions': [], 'resolution': None, 'resolutionOptions': [],
			'codec': None, 'codecOptions': [{'value': str(k), 'label': v} for k, v in BITRATES.items()],
			'colorspace': None, 'colorspaceOptions': list(PROFILES.values()), 'liveMode': False,
			'battery': None, 'remaining': None, 'overheating': False, 'cold': False,
			'goproPresets': [], 'goproPreset': None, 'goproNotVideo': None, 'goproEasy': False,
			'displayLuts': {}, 'cleanFeeds': {}, 'focusControllable': False, 'irisControllable': False,
			'streaming': None, 'liveOurs': False, 'livePath': None, 'liveWarning': None,
			'unsupported': list(UNSUPPORTED), 'lastSeen': 0,
		}
		self.client.on_request = self._timing

	# --- the manager's interface ----------------------------------------------------

	def snapshot(self):
		with self.manager.lock:
			return dict(self.state)

	def _update(self, **kw):
		with self.manager.lock:
			self.state.update(kw)

	def _label(self):
		return self.state['name'] or self.state['address']

	def _error(self, msg):
		self._update(error=msg, errorTime=time.time())
		self.manager._log('{}: {}'.format(self._label(), msg))

	def stop(self):
		self._halt.set()
		self.commands.put(None)

	def queue(self, *cmd):
		self.commands.put(cmd)

	def snap(self, param, value):
		if param == 'fps':
			opts = [float(f) for f in self.state['fpsOptions']] or [float(f) for f in FPS.values()]
			try:
				v = float(value)
			except (TypeError, ValueError):
				return value
			return '{:g}'.format(min(opts, key=lambda o: abs(o - v)))
		return value

	def queue_set(self, param, value):
		value = self.snap(param, value)
		self.commands.put(('set', param, value))
		return value

	def release_wb_hold(self):
		pass

	def exit_live(self):
		pass

	def config(self):
		"""What cameras.json keeps for this camera."""
		return {'type': 'gopro', 'username': self.username, 'password': self.password,
				**({'letter': self.state['letter']} if self.state.get('letter') else {})}

	# --- main loop ------------------------------------------------------------------

	def run(self):
		while not self._halt.is_set():
			now = time.monotonic()
			wait = max(0.02, min(self._next_poll, self._next_alive if self.state['online'] else self._next_poll) - now)
			try:
				cmd = self.commands.get(timeout=wait)
			except queue.Empty:
				cmd = False
			if self._halt.is_set():
				break
			if cmd:
				self._execute(*cmd)
			now = time.monotonic()
			if now >= self._next_poll:
				self._poll()
			elif self.state['online'] and now >= self._next_alive:
				self._next_alive = now + self.KEEP_ALIVE
				try:
					self.client.get('/gopro/camera/keep_alive')
				except api.ApiError:
					pass   # the next poll finds out

	def _connect(self):
		"""First contact: who it is, never sleep, the Mac's time, its presets."""
		c = self.client
		info = {}
		try:
			info = c.get('/gopro/camera/info') or {}
		except api.ApiError as e:
			if e.status == 0:
				raise
		model = info.get('model_name') or info.get('modelName') or 'GoPro'
		upd = {'product': model, 'software': info.get('firmware_version') or info.get('firmwareVersion') or '',
			   'deviceName': info.get('ap_ssid') or info.get('serial_number') or ''}
		if not self.state['name']:
			upd['name'] = model
			self.manager._save_later()
		self._update(**upd)
		st = c.get('/gopro/camera/state') or {}
		if (st.get('settings') or {}).get(str(S_AUTO_OFF)) not in (0, None):
			try:
				c.get('/gopro/camera/setting', setting=S_AUTO_OFF, option=0)   # auto power-off: never
			except api.ApiError as e:
				if e.status == 0:
					raise
				self.manager._log('{}: could not turn its auto power-off off ({}): it may switch itself off'.format(
					self._label(), e))
		self._set_clock()
		self._load_presets()
		self.manager._log('{}: connected ({}{})'.format(self._label(), model,
														 ', firmware ' + upd['software'] if upd['software'] else ''))

	def _set_clock(self):
		"""The camera's clock to the Mac's: its clips' timecode comes from it."""
		t = time.localtime()
		dst = t.tm_isdst > 0
		try:
			# as GoPro's SDK sends it: no zero padding; tzone is the UTC offset in minutes, without DST
			self.client.get('/gopro/camera/set_date_time', date='{}_{}_{}'.format(t.tm_year, t.tm_mon, t.tm_mday),
							time='{}_{}_{}'.format(t.tm_hour, t.tm_min, t.tm_sec), tzone=-time.timezone // 60,
							dst=int(dst))
		except api.ApiError as e:
			if e.status == 0:
				raise
			self.manager._log('{}: could not set its clock ({})'.format(self._label(), e))

	def _load_presets(self):
		try:
			data = self.client.get('/gopro/camera/presets/get') or {}
		except api.ApiError as e:
			if e.status == 0:
				raise
			return
		groups = data.get('presetGroupArray') or data.get('preset_group_array') or []
		video = [g for g in groups if g.get('id') in (VIDEO_GROUP, 'PRESET_GROUP_ID_VIDEO')] or groups[:1]
		presets = []
		for g in video:
			for p in g.get('presetArray') or g.get('preset_array') or []:
				if p.get('isVisible', p.get('is_visible', True)) is False:
					continue
				presets.append({'id': p.get('id'), 'label': preset_name(p)})
		self._other_presets = {p.get('id'): preset_name(p) for g in groups if g not in video
							   for p in g.get('presetArray') or g.get('preset_array') or []}
		self._presets = presets
		self._update(goproPresets=[p['label'] for p in presets])

	def _poll(self):
		now = time.monotonic()
		try:
			if not self.state['online']:
				self._connect()
			st = self.client.get('/gopro/camera/state') or {}
		except api.ApiError as e:
			# The camera now and then drops a kept-alive connection: one failed read
			# is retried at once before calling it offline.
			if self.state['online'] and not self._retried:
				self._retried = True
				self._next_poll = now + 0.2
				return
			if self.state['online'] or self.state['connecting']:
				self._error('offline ({})'.format(e))
				self._offline_since = now
			self._update(online=False, connecting=False)
			self._next_poll = now + self.RETRY_OFFLINE
			self._check_lost(now)
			return
		self._offline_since = None
		self._retried = False
		if (self.state.get('error') or '').startswith('offline'):
			self._update(error=None)
		self._apply(st)
		status = st.get('status') or {}
		pace = (status.get(str(ST_MIN_POLL)) or 0) / 1000.0
		self._next_poll = time.monotonic() + max(self.POLL, pace)
		self._next_alive = max(self._next_alive, time.monotonic() + self.KEEP_ALIVE)

	def _apply(self, st):
		settings, status = st.get('settings') or {}, st.get('status') or {}
		g = lambda d, k: d.get(str(k), d.get(k))
		upd = {'online': True, 'connecting': False, 'lastSeen': time.time()}
		res, fps, lens = g(settings, S_RESOLUTION), g(settings, S_FPS), g(settings, S_LENS)
		if res is not None:
			upd['resolution'] = str(res)
			upd['resolutionOptions'] = [{'value': str(k), 'label': v} for k, v in RESOLUTIONS.items()]
		if fps is not None:
			upd['fps'] = _label(FPS, fps)
			upd['fpsOptions'] = sorted(set(FPS.values()), key=float)
		if lens is not None:
			upd['lens'] = _label(LENSES, lens)
		if g(settings, S_BITRATE) is not None:
			upd['codec'] = str(g(settings, S_BITRATE))
		if g(settings, S_PROFILE) is not None:
			upd['colorspace'] = _label(PROFILES, g(settings, S_PROFILE))
		upd['goproEasy'] = g(settings, S_CONTROLS) == 0
		self._anti_flicker = g(settings, S_ANTI_FLICKER)
		battery, remaining = g(status, ST_BATTERY), g(status, ST_REMAINING_VIDEO)
		upd.update(battery=battery, remaining=remaining, overheating=bool(g(status, ST_OVERHEATING)),
				   cold=bool(g(status, ST_COLD)))
		active = g(status, ST_PRESET)
		upd['goproPreset'] = next((p['label'] for p in self._presets if p['id'] == active), None)
		# On a photo or time lapse preset, REC takes no video: the panel says so.
		upd['goproNotVideo'] = self._other_presets.get(active) if upd['goproPreset'] is None else None
		rec = bool(g(status, ST_ENCODING))
		dur = g(status, ST_DURATION)
		upd['timecode'] = '{:02d}:{:02d}:{:02d}'.format(dur // 3600, dur // 60 % 60, dur % 60) if rec and dur else None
		if remaining is not None:
			upd['clipName'] = '{}h{:02d} left'.format(remaining // 3600, remaining // 60 % 60)
		self._update(**upd)
		self._on_record(rec)
		self._alarms(upd)

	def _on_record(self, rec):
		with self.manager.lock:
			prev = self.state['recording']
			if self._expect is not None and rec == self._expect:
				self._expect = None
			if rec == prev or self.state['recordPending']:
				return
			if rec:
				if not self._rec_ours or time.time() - self._rec_started > self.REC_CONFIRM:
					self._rec_ours = False   # started on the camera
					self._rec_started = time.time()
				self.state['recording'] = True
				return
			if time.time() - self._rec_started < self.REC_GRACE and self._rec_ours:
				return   # still starting
			self.state['recording'] = False
			ours, tc = self._rec_ours, self.state.get('timecode')
			self._rec_ours = False
		if ours:
			msg = 'RECORDING STOPPED BY THE CAMERA after {:.0f}s - LUCam sent no STOP (card full, battery, ' \
				  'overheating, or a stop on the camera)'.format(time.time() - self._rec_started)
			self._update(stopAlert={'t': time.time(), 'after': time.time() - self._rec_started, 'timecode': tc,
									'kind': 'stopped'})
			self._error(msg)
			self.manager.alert('{}: {}'.format(self._label(), msg))
		else:
			self.manager._log('{}: recording stopped on the camera'.format(self._label()))

	def _alarms(self, upd):
		for key, on, msg in (
				('overheating', upd.get('overheating'), 'OVERHEATING - it will stop recording and shut down'),
				('cold', upd.get('cold'), 'TOO COLD - it may stop recording'),
				('battery', upd.get('battery') is not None and upd['battery'] <= self.LOW_BATTERY,
				 'BATTERY LOW ({}%)'.format(upd.get('battery')))):
			if on and key not in self._alarmed:
				self._alarmed.add(key)
				self.manager.alert('{}: {}'.format(self._label(), msg))
			elif not on:
				self._alarmed.discard(key)

	def _check_lost(self, now):
		since = self._offline_since
		if self.state['recording'] and since is not None and now - since > self.LOST_WHILE_RECORDING \
				and 'lost' not in self._alarmed:
			self._alarmed.add('lost')
			self._update(stopAlert={'t': time.time(), 'after': None, 'timecode': self.state.get('timecode'),
									'kind': 'lost'})
			self.manager.alert('{}: RECORDING CAMERA LOST for {:.0f}s (battery, out of Wi-Fi range?)'.format(
				self._label(), now - since))
		if not self.state['recording']:
			self._alarmed.discard('lost')

	def _timing(self, method, path, status, took):
		if path.startswith('/gopro/camera/state') and status:
			self._timings = (self._timings + [took])[-5:]
			self._update(answerMs=round(sorted(self._timings)[len(self._timings) // 2] * 1000))
		with self.manager.lock:
			self.state['requests'] += 1

	# --- commands -------------------------------------------------------------------

	def _execute(self, kind, *args):
		try:
			if kind == 'set':
				self._set(*args)
				self._next_poll = 0.0   # show the result at once
			elif kind == 'preset':
				self._load_preset(args[0])
				self._next_poll = 0.0
			elif kind == 'refresh':
				self._update(online=False, connecting=True, error=None, errorTime=0)
				self.manager._log('{}: reconnecting'.format(self._label()))
				self._next_poll = 0.0
			elif kind == 'stream':
				if args and args[0]:
					raise ValueError('no live view for GoPros yet')
			# 'autowb' and the others: nothing to do on a GoPro
		except api.ApiError as e:
			self._error('{} failed ({})'.format(kind if kind != 'set' else 'set ' + args[0], e))
		except (ValueError, TypeError) as e:
			self._error('{}: {}'.format(kind if kind != 'set' else 'set ' + args[0], e))

	def _set(self, param, value):
		c = self.client
		if param == 'letter':
			self._update(letter=str(value).strip().upper() or None)
			self.manager._save_later()
			return
		table = {'fps': (S_FPS, FPS), 'resolution': (S_RESOLUTION, RESOLUTIONS), 'lens': (S_LENS, LENSES),
				 'codec': (S_BITRATE, BITRATES), 'colorspace': (S_PROFILE, PROFILES)}.get(param)
		if table is None:
			raise ValueError('not available on a GoPro')
		if self.state['recording']:
			raise ValueError('not while it records')
		setting, options = table
		if self.state.get('goproEasy'):
			raise ValueError(EASY)
		if param == 'fps':
			# 25/50 fps exist only with the anti-flicker on PAL (50 Hz), 30/60 only on NTSC.
			fps = _label(FPS, _option(FPS, value))
			want = 1 if fps in PAL_FPS else 0 if fps in NTSC_FPS else None
			if want is not None and self._anti_flicker is not None and self._anti_flicker != want:
				c.get('/gopro/camera/setting', setting=S_ANTI_FLICKER, option=want)
				self._anti_flicker = want
				self.manager._log('{}: anti-flicker set to {} for {} fps'.format(
					self._label(), 'PAL (50 Hz)' if want else 'NTSC (60 Hz)', fps))
		try:
			c.get('/gopro/camera/setting', setting=setting, option=_option(options, value))
		except api.ApiError as e:
			if e.status == 403:   # the camera lists what this mode and format allow
				allowed = _allowed(e)
				raise ValueError('the camera refuses {} here{}'.format(
					value, ' (it offers: {})'.format(', '.join(allowed)) if allowed else ''))
			raise

	def _load_preset(self, name):
		p = next((p for p in self._presets if p['label'] == name or str(p['id']) == str(name)), None)
		if p is None:
			raise ValueError('no preset {!r} on this camera'.format(name))
		if self.state['recording']:
			raise ValueError('not while it records')
		self.client.get('/gopro/camera/presets/load', id=p['id'])
		self.manager._log('{}: preset {}'.format(self._label(), p['label']))

	def presets(self):
		"""For the panel's preset list: names, and the active one."""
		return [p['label'] for p in self._presets], self.state.get('goproPreset') or ''

	def do_record(self, recording, go, skip_reason=None):
		"""Like CameraWorker.do_record: fired with the other cameras on `go`."""
		self._update(recordPending=True)
		go.wait(2.0)
		what = 'REC' if recording else 'STOP'
		try:
			if skip_reason:
				raise api.ApiError(0, skip_reason)
			with self.manager.lock:
				self._expect = bool(recording)
				if recording:
					self._rec_ours, self._rec_started = True, time.time()
					self.state['stopAlert'] = None
					if (self.state.get('error') or '').startswith('RECORDING STOPPED'):
						self.state['error'] = None
			self.client.get('/gopro/camera/shutter/' + ('start' if recording else 'stop'))
			self._update(recording=bool(recording))
			end = time.time() + self.REC_CONFIRM
			while time.time() < end and self._expect is not None:
				st = self.client.get('/gopro/camera/state') or {}
				if bool((st.get('status') or {}).get(str(ST_ENCODING))) == bool(recording):
					self._expect = None
					break
				time.sleep(0.3)
			if self._expect is not None:
				msg = '{} ACKNOWLEDGED BUT NOT CARRIED OUT'.format(what)
				self._error(msg)
				self.manager.alert('{}: {}'.format(self._label(), msg))
		except api.ApiError as e:
			self._error('{} failed ({})'.format(what, e))
		finally:
			self._expect = None
			self._update(recordPending=False)
			self._next_poll = 0.0
			self.commands.put(('wake',))
