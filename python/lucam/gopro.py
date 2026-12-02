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

Live view: a GoPro takes its livestream settings only over Bluetooth. The worker
runs tools/gopro_live.py (in the SDK's environment) to point the camera's
livestream at LUCam's MediaMTX, which puts the camera in its livestream mode,
then starts it over Wi-Fi (shutter start), like the iPhones' RTMP live view. The
stream records nothing (the camera shows "busy", not "encoding"); a REC first ends the live view (the camera goes back to
video by itself), so the take records at its real format.

A GoPro pushes nothing over Wi-Fi, so it is polled, at the pace it asks for. The
API has no ISO, shutter, white balance or exposure: those live in the camera's
Protune settings, saved in its presets, which can be listed and switched from here.

The worker shows a GoPro in the same row as an iPhone: the fields a GoPro lacks
are listed as unsupported; the format panel's codec and colour space are its bit
rate and profile.
"""

import base64
import json
import os
import queue
import subprocess
import threading
import time
import urllib.parse

from . import api, livestream

# Setting and status numbers (Open GoPro, HERO12/13 Black).
S_RESOLUTION, S_FPS, S_AUTO_OFF, S_LENS, S_BITRATE, S_PROFILE = 2, 3, 59, 121, 182, 184
S_CONTROLS = 175   # 0 Easy (settings locked), 1 Pro
# Protune exposure, not in GoPro's published API: what a HERO13 accepts (found by
# asking each setting for a value it doesn't have; it answers with its options).
S_ISO_MIN, S_ISO_MAX, S_SHUTTER, S_WB = 102, 13, 145, 115
ISOS = {9: 'Auto', 8: '100', 7: '200', 2: '400', 4: '800', 1: '1600', 3: '3200', 0: '6400'}
SHUTTERS = {0: 'Auto', 57: 'Auto Cinematic', 67: '1/8640', 56: '1/7680', 66: '1/7200', 51: '1/6400', 43: '1/6144',
			55: '1/5760', 50: '1/4800', 42: '1/4608', 65: '1/4320', 31: '1/3840', 64: '1/3600', 30: '1/3200',
			34: '1/3072', 54: '1/2880', 49: '1/2400', 41: '1/2304', 63: '1/2160', 24: '1/1920', 62: '1/1800',
			29: '1/1600', 33: '1/1536', 53: '1/1440', 48: '1/1200', 40: '1/1152', 61: '1/1080', 23: '1/960',
			60: '1/900', 28: '1/800', 32: '1/768', 27: '1/720', 47: '1/600', 39: '1/576', 59: '1/540', 22: '1/480',
			58: '1/450', 21: '1/400', 25: '1/384', 20: '1/360', 46: '1/300', 38: '1/288', 18: '1/240', 17: '1/200',
			16: '1/192', 15: '1/180', 45: '1/150', 37: '1/144', 13: '1/120', 12: '1/100', 11: '1/96', 10: '1/90',
			44: '1/75', 36: '1/72', 8: '1/60', 7: '1/50', 6: '1/48', 52: '1/45', 35: '1/36', 5: '1/30', 4: '1/25',
			3: '1/24'}
# At a given frame rate the camera offers only these fractions of a frame
# (360°, 240°, 180°, 120°...): at 30 fps 1/30, 1/45, 1/60 ... 1/7680, never 1/50.
SHUTTER_FACTORS = (1, 1.5, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 192, 256)


def shutters_for(fps, pal=False):
	"""The shutter speeds a HERO13 offers at fps, fastest first (all of them if fps
	is unknown). At 24 fps with the anti-flicker on 50 Hz it offers the 25 fps
	ones (1/25, 1/50...). What the camera itself lists is read when it can be."""
	speeds = [v for v in SHUTTERS.values() if v.startswith('1/')]
	if not fps:
		return speeds
	if pal and abs(fps - 24) < 0.01:
		fps = 25
	wanted = [fps * f for f in SHUTTER_FACTORS]
	return [v for v in speeds if any(abs(float(v[2:]) - w) < 0.01 for w in wanted)] or speeds


WBS = {0: 'Auto', 4: 'Native', 8: '2300', 9: '2800', 10: '3200', 5: '4000', 11: '4500', 12: '5000', 2: '5500',
	   7: '6000', 3: '6500'}
# A HERO13 keeps the aspect ratio as a setting of its own: a resolution of another
# ratio is refused until it changes, and changing it makes the camera pick a
# resolution and frame rate of its own.
S_RATIO = 108
RATIO_IDS = {'4:3': 0, '16:9': 1, '8:7': 3, '9:16': 4, '21:9': 5, '1:1': 6}
S_ANTI_FLICKER = 134   # 0 NTSC (60 Hz), 1 PAL (50 Hz): which frame rates exist
PAL_FPS, NTSC_FPS = {'25', '50', '100', '200'}, {'30', '60', '120', '240'}   # 24 exists in both
ST_OVERHEATING, ST_BUSY, ST_ENCODING, ST_DURATION = 6, 8, 10, 13
ST_REMAINING_VIDEO, ST_MIN_POLL, ST_BATTERY, ST_READY, ST_COLD, ST_PRESET = 35, 60, 70, 82, 85, 97

RESOLUTIONS = {1: '4K', 4: '2.7K', 6: '2.7K 4:3', 7: '1440', 9: '1080', 12: '720', 18: '4K 4:3', 21: '5.6K',
			   24: '5K', 25: '5K 4:3', 26: '5.3K 8:7', 27: '5.3K 4:3', 28: '4K 8:7', 31: '8K', 35: '5.3K 21:9',
			   36: '4K 21:9', 37: '4K 1:1', 38: '900', 100: '5.3K', 107: '5.3K 8:7', 108: '4K 8:7', 109: '4K 9:16',
			   110: '1080 9:16', 111: '2.7K 4:3', 112: '4K 4:3', 113: '5.3K 4:3'}


def resolution_parts(label):
	"""'4K 4:3' -> ('4K', '4:3'); a label without a ratio is 16:9 (900 and 1440 excepted)."""
	size, _, ratio = label.partition(' ')
	if not ratio:
		ratio = {'900': '', '1440': '4:3'}.get(size, '16:9')
	return size, ratio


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
# Capture modes: the camera's presets, in its groups (numbers or, on a HERO13, enum names).
MODE_GROUPS = ((1000, 'PRESET_GROUP_ID_VIDEO', 'Video'), (1002, 'PRESET_GROUP_ID_TIMELAPSE', 'Time lapse'),
			   (1001, 'PRESET_GROUP_ID_PHOTO', 'Photo'))
# As the camera's own menus name them (a HERO13 sends enum names).
MODE_NAMES = {'BURST_SLOMO': 'Burst Slo-Mo', 'TIME_WARP': 'TimeWarp', 'STAR_TRAIL': 'Star Trails',
			  'LIGHT_TRAIL': 'Vehicle Lights', 'NIGHT': 'Night Photo', 'SIMPLE_TIME_WARP': 'TimeWarp'}
LIVE_GROUP = 1006         # its livestream mode (preset group)
ST_PRESET_GROUP = 96
LIVE_HELPER = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'tools', 'gopro_live.py')
SDK_PYTHON = os.path.expanduser('~/.lucam/gopro-venv/bin/python')

# What a GoPro row cannot show or set (keys as in the panel's 'unsupported' list).
UNSUPPORTED = ['tint', 'iris', 'focus', 'reel', 'autofocus', 'displaylut', 'cleanfeed']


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


def _numbers(table):
	"""The numeric labels of a table, sorted: the panel's options."""
	return sorted((v for v in table.values() if v.replace('1/', '', 1).isdigit()),
				  key=lambda v: 1 / float(v[2:]) if v.startswith('1/') else float(v))


def _nearest(table, value, fps=None, allowed=None):
	"""The option of table nearest to value: '800', 'auto', '1/50', 1/50 as
	'50', or a shutter angle ('180°', with the frame rate). Log scale: ISO and
	shutter speeds go by stops."""
	import math
	text = str(value).strip().lower().replace(' ', '')
	if table is SHUTTERS and allowed is None:
		allowed = shutters_for(fps)
	for k, v in table.items():   # as named: 'Auto', or a value this frame rate allows
		if v.lower().replace(' ', '') == text and (allowed is None or v in allowed or not v.startswith('1/')):
			return k
	if table is SHUTTERS:
		if text.endswith('°') or text.endswith('deg'):
			angle = float(text.rstrip('°').replace('deg', ''))
			if not fps or angle <= 0:
				raise ValueError('a shutter angle needs the frame rate')
			target = fps * 360.0 / angle
		else:
			target = float(text[2:] if text.startswith('1/') else text)
	else:
		target = float(text.rstrip('k'))
	choices = {k: float(v[2:] if v.startswith('1/') else v) for k, v in table.items()
			   if v.replace('1/', '', 1).isdigit() and (allowed is None or v in allowed)}
	if target <= 0:
		raise ValueError('unknown value {!r}'.format(value))
	if table is WBS:
		return min(choices, key=lambda k: abs(choices[k] - target))
	return min(choices, key=lambda k: abs(math.log(choices[k] / target)))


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
		key = title.replace('PRESET_TITLE_', '')
		title = MODE_NAMES.get(key) or key.replace('_', ' ').title()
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
	LIVE_SETUP_TIMEOUT = 160.0  # s for the Bluetooth part (the helper tries 3 times, 40-50 s each)
	LIVE_START_GRACE = 10.0     # s after the start during which "not streaming" is not the end
	LIVE_READY_WAIT = 10.0      # s for the camera to show its livestream mode and take the start

	# An iPhone worker's attributes the manager reads. live_mode is True while a
	# GoPro's live view runs (or starts): REC then ends it first.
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
		self._modes = []          # every capture mode: [{'value': id, 'label': name, 'group': 'Video'...}]
		self._resolutions = None  # the resolution ids this camera supports (asked on connecting)
		self._ratio = None        # its aspect ratio setting, on a camera that has one
		self._shutters = None     # the shutter speeds the camera lists for its current format
		self._shutter_key = None  # (resolution, fps, anti-flicker, mode) they were read for
		self._shutter_recheck = 0.0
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
		self._serial = None
		self._live_proc = None      # the Bluetooth helper while a live view starts
		self._live_lock = threading.Lock()
		self._live_started = 0.0
		self._live_bytes = None     # (time, bytes received by MediaMTX), for the bit rate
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
			'iso': None, 'isoOptions': [int(v) for v in _numbers(ISOS)], 'shutter': None, 'shutterOptions': _numbers(SHUTTERS),
			'wb': None, 'wbOptions': [int(v) for v in _numbers(WBS)],
			'battery': None, 'remaining': None, 'overheating': False, 'cold': False,
			'goproPresets': [], 'goproPreset': None, 'goproModes': [], 'goproMode': None, 'goproAntiFlicker': None, 'goproNotVideo': None, 'goproEasy': False,
			'displayLuts': {}, 'cleanFeeds': {}, 'focusControllable': False, 'irisControllable': False,
			'streaming': None, 'streamBitrate': 0, 'liveOurs': False, 'livePath': None, 'liveWarning': None,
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
		table = {'iso': ISOS, 'shutter': SHUTTERS, 'wb': WBS}.get(param)
		if table is not None:
			try:
				fps = float(self.state['fps']) if self.state.get('fps') else None
				allowed = self._shutter_choices(fps) if table is SHUTTERS else None
				label = table[_nearest(table, value, fps, allowed)]
			except (TypeError, ValueError):
				return value
			return int(label) if param in ('iso', 'wb') and label.isdigit() else label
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
		"""End the live view (also called by the manager before a REC, from its own
		thread): stop the stream; the camera goes back to video by itself."""
		with self._live_lock:
			proc, self._live_proc = self._live_proc, None
			was_live = self.live_mode
			self.live_mode = False
		if proc and proc.poll() is None:
			proc.kill()   # still setting up over Bluetooth
		if not was_live:
			return
		self._update(streaming='Idle', liveOurs=False, liveWarning=None, streamBitrate=0)
		try:
			status = (self.client.get('/gopro/camera/state') or {}).get('status') or {}
			if status.get(str(ST_PRESET_GROUP)) == LIVE_GROUP and status.get(str(ST_BUSY)):
				self.client.get('/gopro/camera/shutter/stop')   # streaming: a stop goes back to video
			for i in range(20):
				status = (self.client.get('/gopro/camera/state') or {}).get('status') or {}
				if status.get(str(ST_PRESET_GROUP)) != LIVE_GROUP:
					break
				if i % 4 == 3 or not status.get(str(ST_BUSY)):   # set up but not streaming (or no stop yet)
					self.client.get('/gopro/camera/presets/set_group', id=VIDEO_GROUP)
				time.sleep(0.25)
			else:
				raise api.ApiError(0, 'the camera stayed in its livestream mode')
		finally:
			self._next_poll = 0.0
		self.manager._log('{}: live view stopped'.format(self._label()))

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
		self._serial = info.get('serial_number') or info.get('serialNumber') or self._serial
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
		self._resolutions = self._supported(S_RESOLUTION) or self._resolutions
		self.manager._log('{}: connected ({}{})'.format(self._label(), model,
														 ', firmware ' + upd['software'] if upd['software'] else ''))

	def _supported(self, setting):
		"""The options a camera has for a setting: asked with one it can't have (a
		HERO13 answers 403 with its "supported_options"). None if it doesn't say."""
		try:
			self.client.get('/gopro/camera/setting', setting=setting, option=250)
		except api.ApiError as e:
			if e.status == 0:
				raise
			try:
				body = json.loads(getattr(e, 'body', '') or '{}')
			except ValueError:
				return None
			ids = [o.get('id') for o in body.get('supported_options') or [] if isinstance(o, dict)]
			return [i for i in ids if isinstance(i, int)] or None
		return None

	def _check_shutters(self, st):
		"""Read the shutter speeds the camera offers whenever its format changes
		(frame rate, anti-flicker, resolution, mode), and again a few seconds later:
		just after a change a HERO13 can still list the old ones."""
		settings, status = st.get('settings') or {}, st.get('status') or {}
		key = tuple(settings.get(str(k)) for k in (S_RESOLUTION, S_FPS, S_ANTI_FLICKER)) + (status.get(str(ST_PRESET)),)
		now = time.monotonic()
		if key == self._shutter_key and not (self._shutter_recheck and now >= self._shutter_recheck):
			return
		first = key != self._shutter_key
		self._shutter_key = key
		self._shutter_recheck = now + 3.0 if first else 0.0
		if self.state['recording'] or self.live_mode or self.state.get('goproNotVideo') \
				or settings.get(str(S_SHUTTER)) is None or settings.get(str(S_FPS)) is None:
			self._shutters = None
			return
		fps = float(_label(FPS, settings[str(S_FPS)]))
		self._shutters = self._offered_shutters(fps, settings[str(S_SHUTTER)])
		self._update(shutterOptions=sorted(self._shutter_choices(fps), key=lambda v: -float(v[2:])))

	def _offered_shutters(self, fps, current):
		"""Ask for a speed the camera can't have now (slower than a frame, or at
		24 fps one far too fast): its refusal lists what it offers."""
		probe = 67 if fps < 25 else 3   # 1/8640, or 1/24
		try:
			self.client.get('/gopro/camera/setting', setting=S_SHUTTER, option=probe)
		except api.ApiError as e:
			if e.status != 403:
				return None
			try:
				body = json.loads(getattr(e, 'body', '') or '{}')
			except ValueError:
				return None
			names = [o.get('display_name') for o in body.get('available_options') or [] if isinstance(o, dict)]
			speeds = [n for n in names if isinstance(n, str) and n.startswith('1/') and n in SHUTTERS.values()]
			return speeds or None
		# taken after all: put the shutter back as it was
		try:
			self.client.get('/gopro/camera/setting', setting=S_SHUTTER, option=current)
		except api.ApiError:
			pass
		return None

	def _shutter_choices(self, fps):
		"""The speeds the camera offers now: as it listed them, else as computed."""
		if self._shutters:
			return self._shutters
		return shutters_for(fps, self._anti_flicker == 1)

	def _resolution_options(self):
		ids = [i for i in (self._resolutions or []) if i in RESOLUTIONS] or list(RESOLUTIONS)
		opts = []
		for i in ids:
			size, ratio = resolution_parts(RESOLUTIONS[i])
			opts.append({'value': str(i), 'label': '{} {}'.format(size, ratio).strip(), 'size': size, 'ratio': ratio})
		return opts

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
		presets, modes = [], []
		for g in video:
			for p in g.get('presetArray') or g.get('preset_array') or []:
				if p.get('isVisible', p.get('is_visible', True)) is False:
					continue
				presets.append({'id': p.get('id'), 'label': preset_name(p)})
		self._other_presets = {p.get('id'): preset_name(p) for g in groups if g not in video
							   for p in g.get('presetArray') or g.get('preset_array') or []}
		order = {k: i for i, m in enumerate(MODE_GROUPS) for k in m[:2]}
		for g in sorted(groups, key=lambda g: order.get(g.get('id'), len(MODE_GROUPS))):
			name = next((m[2] for m in MODE_GROUPS if g.get('id') in m[:2]), 'Other')
			for p in g.get('presetArray') or g.get('preset_array') or []:
				if p.get('isVisible', p.get('is_visible', True)) is not False:
					modes.append({'value': str(p.get('id')), 'label': preset_name(p), 'group': name})
		self._presets, self._modes = presets, modes
		self._update(goproPresets=[p['label'] for p in presets], goproModes=modes)

	def _poll(self):
		now = time.monotonic()
		try:
			if not self.state['online']:
				self._connect()
			st = self.client.get('/gopro/camera/state') or {}
		except api.ApiError as e:
			if e.status == 503 and self.state['online']:
				self._next_poll = now + 0.5   # there, but busy (just after a Bluetooth command)
				return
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
		self._check_shutters(st)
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
			upd['resolutionOptions'] = self._resolution_options()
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
		lo, hi = g(settings, S_ISO_MIN), g(settings, S_ISO_MAX)
		if lo is not None and hi is not None:   # one value, or the range it floats in
			lo, hi = _label(ISOS, lo), _label(ISOS, hi)
			upd['iso'] = (int(lo) if lo.isdigit() else lo) if lo == hi else '{}-{}'.format(lo, hi)
		if g(settings, S_SHUTTER) is not None:
			upd['shutter'] = _label(SHUTTERS, g(settings, S_SHUTTER))
		if fps is not None:
			speeds = self._shutters or shutters_for(float(_label(FPS, fps)), g(settings, S_ANTI_FLICKER) == 1)
			upd['shutterOptions'] = sorted(speeds, key=lambda v: -float(v[2:]))
		if g(settings, S_WB) is not None:
			wb = _label(WBS, g(settings, S_WB))
			upd['wb'] = int(wb) if wb.isdigit() else wb
		self._anti_flicker = g(settings, S_ANTI_FLICKER)
		self._ratio = g(settings, S_RATIO)
		upd['goproAntiFlicker'] = {0: 60, 1: 50}.get(self._anti_flicker)
		battery, remaining = g(status, ST_BATTERY), g(status, ST_REMAINING_VIDEO)
		upd.update(battery=battery, remaining=remaining, overheating=bool(g(status, ST_OVERHEATING)),
				   cold=bool(g(status, ST_COLD)))
		active = g(status, ST_PRESET)
		upd['goproMode'] = str(active) if active is not None else None
		upd['goproPreset'] = next((p['label'] for p in self._presets if p['id'] == active), None)
		# On a photo or time lapse preset, REC takes no video: the panel says so.
		upd['goproNotVideo'] = self._other_presets.get(active) if upd['goproPreset'] is None else None
		if upd['goproNotVideo'] is not None and 'fps' in upd:
			upd['fps'] = None   # a time lapse or photo mode has no frame rate (the setting keeps a stale value)
		rec = bool(g(status, ST_ENCODING))
		if self.live_mode:   # the camera "records" its livestream: not a take
			upd.update(self._live_status(g(status, ST_PRESET_GROUP)))
			upd['goproNotVideo'] = None
			rec = False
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
			elif kind == 'autowb':
				self._set_exposure('wb', 'Auto')
				self._next_poll = 0.0
			elif kind == 'stream':
				if args and args[0]:
					self._start_live()
				else:
					self.exit_live()
			elif kind == 'antiflicker':
				self._set_anti_flicker(args[0])
				self._next_poll = 0.0
			elif kind == 'live_ready':
				self._live_ready(*args)
			# the others: nothing to do on a GoPro
		except api.ApiError as e:
			self._error('{} failed ({})'.format(self._what(kind, args), e))
		except (ValueError, TypeError) as e:
			self._error('{}: {}'.format(self._what(kind, args), e))

	@staticmethod
	def _what(kind, args):
		if kind == 'set':
			return 'set ' + args[0]
		return {'stream': 'live view', 'live_ready': 'live view', 'antiflicker': 'anti-flicker'}.get(kind, kind)

	# --- live view ------------------------------------------------------------------

	def _start_live(self):
		"""Set the livestream up over Bluetooth (in a helper process, as it takes a
		while); _live_ready starts it once that is done."""
		if self.live_mode:
			return
		if self.state['recording']:
			raise ValueError('not while it records')
		if not self.state['online']:
			raise ValueError('the camera is offline')
		if not self._serial:
			raise ValueError('its serial number is unknown (reconnect it)')
		if not os.path.exists(SDK_PYTHON):
			raise ValueError('GoPro tools not installed: run tools/gopro_setup.py once')
		try:
			self.manager.live.ensure_running()
		except RuntimeError as e:
			raise api.ApiError(0, str(e))
		cam_id = self.state['id']
		url = 'rtmp://{}:{}/live/{}'.format(self.manager.live_address_for(self.client.host), livestream.RTMP_PORT, cam_id)
		proc = subprocess.Popen([SDK_PYTHON, os.path.normpath(LIVE_HELPER), '--identifier', str(self._serial)[-4:],
								 '--url', url], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
								stderr=subprocess.STDOUT, universal_newlines=True)
		with self._live_lock:
			self._live_proc, self.live_mode = proc, True
		self._update(liveOurs=True, livePath='live/' + cam_id, streaming='Bluetooth setup', liveWarning=None,
					 streamBitrate=0)
		self.manager._log('{}: live view: setting up its stream over Bluetooth'.format(self._label()))

		def wait():
			try:
				out = proc.communicate(timeout=self.LIVE_SETUP_TIMEOUT)[0] or ''
			except subprocess.TimeoutExpired:
				proc.kill()
				out = json.dumps({'ok': False, 'error': 'no answer over Bluetooth in {:.0f}s'.format(
					self.LIVE_SETUP_TIMEOUT)})
			result = None
			for line in reversed(out.strip().splitlines()):
				try:
					result = json.loads(line)
					break
				except ValueError:
					continue
			if not isinstance(result, dict):
				result = {'ok': False, 'error': (out.strip().splitlines() or ['the Bluetooth helper failed'])[-1]}
			self.commands.put(('live_ready', proc, result))

		threading.Thread(target=wait, name='lucam-gopro-live', daemon=True).start()

	def _live_ready(self, proc, result):
		with self._live_lock:
			if self._live_proc is not proc:
				return   # stopped meanwhile (or REC)
			self._live_proc = None
		if not result.get('ok'):
			with self._live_lock:
				self.live_mode = False
			self._update(liveOurs=False, livePath=None, streaming='Idle')
			raise ValueError(result.get('error') or 'Bluetooth setup failed')
		try:
			# Right after the Bluetooth setup the camera answers 503 for a few seconds
			# ("Unable to establish communication with settings controller").
			end = time.monotonic() + self.LIVE_READY_WAIT
			while True:   # its livestream mode, ready
				status = (self._busy_retry(end, '/gopro/camera/state') or {}).get('status') or {}
				if status.get(str(ST_PRESET_GROUP)) == LIVE_GROUP:
					break
				if time.monotonic() > end:
					# Never a start outside the livestream mode: it would record a take.
					raise ValueError('the camera did not switch to its livestream mode (Bluetooth said: {})'.format(
						', '.join(result.get('statuses') or []) or 'ready'))
				time.sleep(0.25)
			self._busy_retry(time.monotonic() + self.LIVE_READY_WAIT, '/gopro/camera/shutter/start')
		except (api.ApiError, ValueError):
			try:
				self.exit_live()   # back to video, live view off
			except api.ApiError:
				pass
			self._update(livePath=None)
			raise
		self._live_started = time.monotonic()
		self._live_bytes = None
		self._update(streaming='Connecting')
		self._next_poll = 0.0
		self.manager._log('{}: live view started (Bluetooth: {}, attempt {})'.format(
			self._label(), ', '.join(result.get('statuses') or []) or 'ready', result.get('attempt', 1)))

	def _busy_retry(self, until, path):
		"""GET path, again while the camera answers 503 (busy), until `until`."""
		while True:
			try:
				return self.client.get(path)
			except api.ApiError as e:
				if e.status != 503 or time.monotonic() > until:
					raise
			time.sleep(0.5)

	def _live_status(self, group):
		"""While live: the stream's state from MediaMTX, or the end of it (the
		camera leaves its livestream mode when the stream stops)."""
		if self._live_proc is not None:
			return {}   # still setting up
		now = time.monotonic()
		if group != LIVE_GROUP:
			if now - self._live_started < self.LIVE_START_GRACE:
				return {}
			with self._live_lock:
				self.live_mode = False
			self.manager._log('{}: live view ended on the camera'.format(self._label()))
			return {'streaming': 'Idle', 'liveOurs': False, 'streamBitrate': 0}
		path = self.manager.live.paths().get('live/' + self.state['id']) or {}
		upd = {'streaming': 'Streaming' if path.get('ready') else 'Connecting'}
		received = path.get('bytes') or 0
		if self._live_bytes and received >= self._live_bytes[1] and now > self._live_bytes[0]:
			upd['streamBitrate'] = int((received - self._live_bytes[1]) * 8 / (now - self._live_bytes[0]))
		self._live_bytes = (now, received)
		return upd

	def _set(self, param, value):
		c = self.client
		if param == 'letter':
			self._update(letter=str(value).strip().upper() or None)
			self.manager._save_later()
			return
		if param in ('iso', 'shutter', 'wb'):
			return self._set_exposure(param, value)
		table = {'fps': (S_FPS, FPS), 'resolution': (S_RESOLUTION, RESOLUTIONS), 'lens': (S_LENS, LENSES),
				 'codec': (S_BITRATE, BITRATES), 'colorspace': (S_PROFILE, PROFILES)}.get(param)
		if table is None:
			raise ValueError('not available on a GoPro')
		if self.state['recording']:
			raise ValueError('not while it records')
		setting, options = table
		if self.state.get('goproEasy'):
			raise ValueError(EASY)
		fps = None
		if param == 'fps':
			# 25/50 fps exist only with the anti-flicker on PAL (50 Hz), 30/60 only on NTSC.
			fps = _label(FPS, _option(FPS, value))
			want = 1 if fps in PAL_FPS else 0 if fps in NTSC_FPS else None
			if want is not None and self._anti_flicker is not None and self._anti_flicker != want:
				c.get('/gopro/camera/setting', setting=S_ANTI_FLICKER, option=want)
				self._anti_flicker = want
				self.manager._log('{}: anti-flicker set to {} for {} fps'.format(
					self._label(), 'PAL (50 Hz)' if want else 'NTSC (60 Hz)', fps))
		shutter, fps_before = self.state.get('shutter'), self.state.get('fps')
		if param == 'resolution' and self._ratio is not None:
			target = _option(RESOLUTIONS, value)
			rid = RATIO_IDS.get(resolution_parts(RESOLUTIONS[target])[1])
			if rid is not None and rid != self._ratio:
				return self._set_resolution_and_ratio(target, rid, shutter, fps_before)
		try:
			c.get('/gopro/camera/setting', setting=setting, option=_option(options, value))
			if param in ('fps', 'resolution'):
				self._keep_shutter_angle(shutter, fps_before, fps if param == 'fps' else fps_before)
		except api.ApiError as e:
			if e.status == 403:   # the camera lists what this mode and format allow
				allowed = _allowed(e)
				raise ValueError('the camera refuses {} here{}'.format(
					value, ' (it offers: {})'.format(', '.join(allowed)) if allowed else ''))
			raise

	def _set_resolution_and_ratio(self, target, rid, shutter, fps_before):
		"""A resolution of another aspect ratio: the ratio first (the camera then
		picks a resolution and frame rate of its own), the resolution, then the frame
		rate back as it was, and the shutter angle."""
		c = self.client
		ratio = next(k for k, v in RATIO_IDS.items() if v == rid)

		def send(setting, option, what):
			try:
				c.get('/gopro/camera/setting', setting=setting, option=option)
			except api.ApiError as e:
				if e.status == 403:
					allowed = _allowed(e)
					raise ValueError('the camera refuses {} here{}'.format(
						what, ' (it offers: {})'.format(', '.join(allowed)) if allowed else ''))
				raise

		def fps_now():
			settings = (c.get('/gopro/camera/state') or {}).get('settings') or {}
			return _label(FPS, settings.get(str(S_FPS))) if settings.get(str(S_FPS)) is not None else None

		send(S_RATIO, rid, ratio)
		self._ratio = rid
		try:
			send(S_RESOLUTION, target, RESOLUTIONS[target])
		except ValueError:
			# The frame rate the camera picked can rule the resolution out (4K 4:3 at
			# 120 fps): the frame rate back first, then the resolution again.
			if not fps_before or fps_now() == fps_before:
				raise
			try:
				self._set('fps', fps_before)
			except (api.ApiError, ValueError):
				pass
			send(S_RESOLUTION, target, RESOLUTIONS[target])
		fps_now = fps_now()
		note = ''
		if fps_before and fps_now and fps_now != fps_before:
			try:
				self._set('fps', fps_before)
				fps_now = fps_before
			except (api.ApiError, ValueError) as e:
				note = ' ({} fps not available: {})'.format(fps_before, e)
		self.manager._log('{}: {} {}, {} fps{}'.format(self._label(), resolution_parts(RESOLUTIONS[target])[0],
															ratio, fps_now, note))
		self._keep_shutter_angle(shutter, fps_before, fps_now)

	def _set_anti_flicker(self, hz):
		"""50 Hz (PAL) or 60 Hz (NTSC). It decides which frame rates exist: if the
		camera moves the frame rate with it, the shutter angle is kept."""
		hz = int(hz)
		if hz not in (50, 60):
			raise ValueError('50 or 60 Hz')
		if self.state.get('goproEasy'):
			raise ValueError(EASY)
		if self.state['recording']:
			raise ValueError('not while it records')
		if self.live_mode:
			raise ValueError('not during the live view (stop it first)')
		c = self.client
		before = (c.get('/gopro/camera/state') or {}).get('settings') or {}
		shutter = _label(SHUTTERS, before.get(str(S_SHUTTER))) if before.get(str(S_SHUTTER)) is not None else None
		fps_before = _label(FPS, before.get(str(S_FPS))) if before.get(str(S_FPS)) is not None else None
		try:
			c.get('/gopro/camera/setting', setting=S_ANTI_FLICKER, option=1 if hz == 50 else 0)
		except api.ApiError as e:
			if e.status == 403:
				raise ValueError('the camera refuses {} Hz in this mode'.format(hz))
			raise
		self._anti_flicker = 1 if hz == 50 else 0
		after = (c.get('/gopro/camera/state') or {}).get('settings') or {}
		fps_after = _label(FPS, after.get(str(S_FPS))) if after.get(str(S_FPS)) is not None else None
		msg = '{}: anti-flicker {} Hz'.format(self._label(), hz)
		if fps_before and fps_after and fps_after != fps_before:
			msg += ', frame rate {} -> {} fps'.format(fps_before, fps_after)
		self.manager._log(msg)
		# the frame rate moved, or (at 24 fps, which both have) the speeds offered
		# changed: either way the camera drops the shutter, so keep its angle
		if fps_before and fps_after and (fps_after != fps_before or after.get(str(S_SHUTTER)) != before.get(str(S_SHUTTER))):
			self._keep_shutter_angle(shutter, fps_before, fps_after)

	def _set_exposure(self, param, value):
		"""ISO, shutter, white balance: Protune settings, nearest value. ISO is a
		range on a GoPro (min, max): both set to one value fix it."""
		if self.state.get('goproEasy'):
			raise ValueError(EASY)
		if self.state['recording']:
			raise ValueError('not while it records')
		table = {'iso': ISOS, 'shutter': SHUTTERS, 'wb': WBS}[param]
		fps = float(self.state['fps']) if self.state.get('fps') else None
		option = _nearest(table, value, fps, self._shutter_choices(fps) if table is SHUTTERS else None)
		if param == 'iso':
			# min must stay at or below max: max first when raising, min first when
			# lowering. The current range may be 'Auto' or '100-1600': try one
			# order, then the other.
			try:
				for setting in (S_ISO_MAX, S_ISO_MIN):
					self._send_setting(setting, option, ISOS)
			except ValueError:
				for setting in (S_ISO_MIN, S_ISO_MAX):
					self._send_setting(setting, option, ISOS)
		else:
			self._send_setting({'shutter': S_SHUTTER, 'wb': S_WB}[param], option, table,
							   retry=lambda offered: _nearest(table, value, fps, offered))

	def _keep_shutter_angle(self, shutter, fps_before, fps_after):
		"""A frame rate or resolution change puts the camera's shutter back to
		Auto: set the same angle again (1/60 at 30 fps, 180 degrees, gives 1/50 at 25)."""
		if not (isinstance(shutter, str) and shutter.startswith('1/') and fps_before and fps_after):
			return
		angle = 360.0 * float(fps_before) / float(shutter[2:])
		text = '{:g}°'.format(angle)
		# what the camera listed is for the old frame rate: computed for the new one,
		# and if refused, the nearest of what the camera offers
		option = _nearest(SHUTTERS, text, float(fps_after), shutters_for(float(fps_after), self._anti_flicker == 1))
		try:
			self._send_setting(S_SHUTTER, option, SHUTTERS,
							   retry=lambda offered: _nearest(SHUTTERS, text, float(fps_after), offered))
		except (api.ApiError, ValueError) as e:
			self._error('shutter back to Auto after the change: could not set {} again ({})'.format(SHUTTERS[option], e))
			return
		if (self.state.get('error') or '').startswith('shutter back to Auto'):
			self._update(error=None)   # from an earlier change: set again now
		if SHUTTERS[option] != shutter:
			self.manager._log('{}: shutter {} at {} fps ({:g}°)'.format(self._label(), SHUTTERS[option], fps_after, angle))

	SETTING_BUSY_WAIT = 4.0   # s: just after a change a HERO13 can answer 500 or 503 for a moment

	def _send_setting(self, setting, option, table, retry=None):
		"""retry(offered labels) -> another option, when the camera refuses this one."""
		until = time.monotonic() + self.SETTING_BUSY_WAIT
		try:
			while True:
				try:
					self.client.get('/gopro/camera/setting', setting=setting, option=option)
					break
				except api.ApiError as e:
					if e.status not in (500, 503) or time.monotonic() > until:
						raise
				time.sleep(0.5)
		except api.ApiError as e:
			if e.status == 403:
				offered = [a for a in _allowed(e) if a in table.values()]
				if retry and offered:
					try:
						other = retry(offered)
					except ValueError:
						other = None
					if other is not None and other != option:
						return self._send_setting(setting, other, table)
				allowed = _allowed(e)
				raise ValueError('the camera refuses {} here{}'.format(
					table.get(option, option), ' (it offers: {})'.format(', '.join(allowed)) if allowed else ''))
			raise

	def _load_preset(self, name):
		"""A preset (capture mode) by name or id: video presets first, then the
		time lapse and photo ones."""
		name = str(name)
		pool = [{'id': p['id'], 'label': p['label']} for p in self._presets] + \
			[{'id': m['value'], 'label': m['label']} for m in self._modes]
		p = next((p for p in pool if str(p['id']) == name), None) or next((p for p in pool if p['label'] == name), None)
		if p is None:
			raise ValueError('no preset {!r} on this camera'.format(name))
		if self.state['recording']:
			raise ValueError('not while it records')
		if self.live_mode:
			raise ValueError('not during the live view (stop it first)')
		self.client.get('/gopro/camera/presets/load', id=p['id'])
		self.manager._log('{}: mode {}'.format(self._label(), p['label']))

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
