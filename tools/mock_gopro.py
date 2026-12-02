#!/usr/bin/env python3
"""Simulated GoPro (HERO13 Black) on the network, for testing without one: the
Open GoPro HTTP calls the controller uses, with Basic auth (user "gopro"). Plain
http, where a real camera uses https on port 443.

    python3 tools/mock_gopro.py --count 2 --base-port 8181 --password secret

Add it to a running controller:

    curl -X POST localhost:9980/api/cameras/addgopro \\
         -d '{"address": "http://127.0.0.1:8181", "password": "secret"}'

For tests it can be made to misbehave: POST /mock/stop (stops recording by
itself), /mock/start (REC on the camera), /mock/set {"battery": 5, "overheating": 1, "deaf": true,
"shutters": ["1/50", "1/100"]}.
/mock/livestream does what a livestream setup over Bluetooth does: livestream mode,
ready; a REC then streams instead of recording, and a STOP goes back to video.
"""

import argparse
import base64
import json
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'python'))
from lucam.gopro import FPS, SHUTTERS, shutters_for  # noqa: E402  (the HERO13's tables)

# The resolutions a HERO13 Black supports, as it lists them for an option it doesn't have.
RESOLUTIONS = [(35, '5.3K'), (100, '5.3K'), (113, '5.3K'), (107, '5.3K'), (1, '4K'), (112, '4K'), (108, '4K'),
			   (36, '4K'), (37, '4K 1:1'), (4, '2.7K'), (111, '2.7K'), (9, '1080'), (109, '4K'), (110, '1080'),
			   (38, '900'), (12, '720')]

# Aspect ratio (setting 108) of each resolution, and what a ratio change makes the
# camera pick by itself (resolution, frame rate), as a HERO13 did from 4K 30 fps.
RATIOS = {35: 5, 100: 1, 113: 0, 107: 3, 1: 1, 112: 0, 108: 3, 36: 5, 37: 6, 4: 1, 111: 0, 9: 1, 109: 4, 110: 4,
		  38: None, 12: 1}
RATIO_PICKS = {0: (111, 1), 1: (1, 5), 3: (108, 5), 4: (109, 8), 6: (37, 8)}

PRESETS = [
	{'id': 0, 'titleId': 1, 'isVisible': True},                                   # Standard
	{'id': 1, 'titleId': 0, 'isVisible': True},                                   # Activity
	{'id': 2, 'titleId': 2, 'isVisible': True},                                   # Cinematic
	{'id': 3, 'titleId': 94, 'customName': 'Protune 5600K 1-50', 'userDefined': True, 'isVisible': True},
]


class GoPro:
	def __init__(self, name, password):
		self.name, self.password = name, password
		self.lock = threading.Lock()
		self.settings = {2: 1, 3: 9, 59: 4, 121: 4, 182: 1, 184: 0, 175: 1, 134: 1, 108: 1,
						 102: 9, 13: 9, 145: 0, 115: 0}   # ISO min/max Auto, shutter Auto, WB Auto   # 4K, 25, auto-off 5 min, Linear, High, Standard, Pro controls
		self.status = {6: 0, 8: 0, 10: 0, 13: 0, 35: 7200, 60: 1000, 70: 85, 82: 1, 85: 0, 96: 1000, 97: 0}
		self.takes = self.streams = 0
		self.busy = 0   # the next requests answered 503 (as just after a Bluetooth command)
		self.rec_start = 0.0
		self.deaf = False
		self.clock = None
		self.requests = 0
		self.shutters = None   # names of the shutter speeds offered, instead of a HERO13's

	def state(self):
		with self.lock:
			if self.status[10]:
				self.status[13] = int(time.time() - self.rec_start)
			return {'status': {str(k): v for k, v in self.status.items()},
					'settings': {str(k): v for k, v in self.settings.items()}}


def make_handler(cam, verbose):
	class Handler(BaseHTTPRequestHandler):
		protocol_version = 'HTTP/1.1'

		def log_message(self, fmt, *args):
			if verbose:
				super().log_message(fmt, *args)

		def _send(self, code, payload=None):
			body = json.dumps(payload if payload is not None else {}).encode()
			self.send_response(code)
			self.send_header('Content-Type', 'application/json')
			self.send_header('Content-Length', str(len(body)))
			self.end_headers()
			self.wfile.write(body)

		def do_POST(self):
			if not self.path.startswith('/mock/'):
				return self._send(404, {'error': 'not found'})
			n = int(self.headers.get('Content-Length') or 0)
			body = json.loads(self.rfile.read(n) or b'{}')
			what = self.path[len('/mock/'):]
			with cam.lock:
				if what == 'stop':   # stops by itself (a take, or a livestream)
					cam.status[10] = 0
					if cam.status[96] == 1006 and cam.status[8]:
						cam.status[8], cam.status[96] = 0, 1000
				elif what == 'livestream':
					cam.status[96], cam.status[10] = 1006, 0
				elif what == 'start':   # REC on the camera itself
					cam.status[10], cam.rec_start = 1, time.time()
				elif what == 'set':
					for k, v in body.items():
						if k == 'deaf':
							cam.deaf = bool(v)
						elif k == 'battery':
							cam.status[70] = int(v)
						elif k == 'busy':
							cam.busy = int(v)
						elif k == 'overheating':
							cam.status[6] = int(v)
						elif k == 'shutters':
							cam.shutters = v
				elif what == 'stats':
					return self._send(200, {'requests': cam.requests, 'clock': cam.clock, 'takes': cam.takes,
											'streams': cam.streams,
											'settings': cam.settings, 'status': cam.status})
			self._send(200, {})

		def do_GET(self):
			if cam.deaf:
				time.sleep(5)
				self.close_connection = True
				return
			expected = 'Basic ' + base64.b64encode('gopro:{}'.format(cam.password).encode()).decode()
			if self.headers.get('Authorization') != expected:
				return self._send(401, {'error': 'unauthorized'})
			url = urllib.parse.urlparse(self.path)
			q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
			p = url.path
			with cam.lock:
				cam.requests += 1
				if cam.busy > 0:
					cam.busy -= 1
					busy = True
				else:
					busy = False
			if busy:
				return self._send(503, {'err_msg': 'Unable to establish comminucation with settings controller'})
			if p == '/gopro/camera/state':
				return self._send(200, cam.state())
			if p == '/gopro/camera/info':
				return self._send(200, {'model_name': 'HERO13 Black', 'firmware_version': 'H24.01.02.00.00',
										'serial_number': 'C3501325000000', 'ap_ssid': cam.name})
			if p == '/gopro/camera/keep_alive':
				return self._send(200, {})
			if p in ('/gopro/camera/shutter/start', '/gopro/camera/shutter/stop'):
				with cam.lock:
					if p.endswith('start') and not cam.status[10]:
						cam.rec_start = time.time()
						if cam.status[96] == 1006:
							cam.streams += 1
						else:
							cam.takes += 1
					elif p.endswith('stop') and cam.status[96] == 1006 and cam.status[8]:
						cam.status[8], cam.status[96] = 0, 1000   # as a HERO13: the end of a livestream -> video
						return self._send(200, {})
					if cam.status[96] == 1006:   # as a HERO13: streaming shows busy, not encoding
						cam.status[8] = 1 if p.endswith('start') else 0
						return self._send(200, {})
					cam.status[10] = 1 if p.endswith('start') else 0
					cam.status[13] = 0
				return self._send(200, {})
			if p == '/gopro/camera/setting':
				with cam.lock:
					if cam.status[10]:
						return self._send(409, {'error': 'busy: encoding'})
					if cam.settings[175] == 0 and int(q['setting']) != 175:   # Easy controls: as a HERO13 answers
						return self._send(403, {'error': 1, 'option_id': int(q['option']),
												'setting_id': int(q['setting']), 'available_options': []})
					# as a HERO13: ISO min never above ISO max (9 = Auto)
					iso = {8: 100, 7: 200, 2: 400, 4: 800, 1: 1600, 3: 3200, 0: 6400}
					sid, opt = int(q['setting']), int(q['option'])
					if sid == 2 and opt not in dict(RESOLUTIONS):   # as a HERO13: what it supports
						return self._send(403, {'error': 4, 'option_id': opt, 'setting_id': 2, 'supported_options': [
							{'display_name': n, 'id': i} for i, n in RESOLUTIONS]})
					lo, hi = (opt, cam.settings[13]) if sid == 102 else (cam.settings[102], opt) if sid == 13 else (None, None)
					if lo in iso and hi in iso and iso[lo] > iso[hi]:
						return self._send(403, {'error': 3, 'option_id': opt, 'setting_id': sid, 'available_options': []})
					# as a HERO13: the speeds offered depend on the frame rate and anti-flicker
					# (1/24, 1/48... at 24 fps; 1/25, 1/50... at 24 fps on 50 Hz), never slower than a frame
					if sid == 145 and opt not in (0, 57):
						offered = cam.shutters or shutters_for(float(FPS[cam.settings[3]]), cam.settings[134] == 1)
						if SHUTTERS.get(opt) not in offered:
							ids = {n: i for i, n in SHUTTERS.items()}
							return self._send(403, {'error': 3, 'option_id': opt, 'setting_id': 145, 'available_options': [
								{'display_name': n, 'id': ids[n]} for n in ['Auto'] + list(offered) if n in ids]})
					# as a HERO13: 25/50 fps need anti-flicker PAL (1), 30/60 NTSC (0)
					pal, ntsc = {9: '25', 6: '50', 2: '100'}, {8: '30', 5: '60', 1: '120'}
					if int(q['setting']) == 3 and int(q['option']) in (ntsc if cam.settings[134] else pal):
						offer = dict(pal if cam.settings[134] else ntsc, **{10: '24'})
						return self._send(403, {'error': 3, 'option_id': int(q['option']), 'setting_id': 3,
												'available_options': [{'display_name': v, 'id': k} for k, v in offer.items()]})
					if sid == 2 and opt == 112 and cam.settings[3] == 1:   # as a HERO13: no 4K 4:3 at 120 fps
						return self._send(403, {'error': 3, 'option_id': opt, 'setting_id': 2, 'available_options': [
							{'display_name': '2.7K', 'id': 111}]})
					if sid == 2 and RATIOS.get(opt) not in (None, cam.settings[108]):   # as a HERO13: ratio first
						return self._send(403, {'error': 3, 'option_id': opt, 'setting_id': 2, 'available_options': [
							{'display_name': n, 'id': i} for i, n in RESOLUTIONS if RATIOS.get(i) == cam.settings[108]]})
					if sid == 108:
						if opt not in RATIO_PICKS:   # 21:9 is not offered at this frame rate
							return self._send(403, {'error': 3, 'option_id': opt, 'setting_id': 108, 'available_options': [
								{'display_name': str(k), 'id': k} for k in RATIO_PICKS]})
						if opt != cam.settings[108]:
							cam.settings[2], cam.settings[3] = RATIO_PICKS[opt]
							cam.settings[145] = 0
					if sid == 134 and opt != cam.settings[134]:   # the frame rate moves to the other system's
						swap = {8: 9, 5: 6, 1: 2} if opt == 1 else {9: 8, 6: 5, 2: 1}
						if cam.settings[3] in swap:
							cam.settings[3] = swap[cam.settings[3]]
						cam.settings[145] = 0   # the speeds offered change too (even at 24 fps)
					cam.settings[int(q['setting'])] = int(q['option'])
					if int(q['setting']) in (2, 3):   # as a HERO13: frame rate or resolution -> shutter Auto
						cam.settings[145] = 0
				return self._send(200, {})
			if p == '/gopro/camera/presets/get':
				# as a HERO13 sends them: names for the groups and titles of other modes
				return self._send(200, {'presetGroupArray': [
					{'id': 1000, 'presetArray': PRESETS},
					{'id': 'PRESET_GROUP_ID_TIMELAPSE', 'presetArray': [
						{'id': 851968, 'titleId': 'PRESET_TITLE_SIMPLE_TIME_WARP', 'userDefined': False},
						{'id': 131073, 'titleId': 'PRESET_TITLE_TIME_LAPSE', 'userDefined': False}]},
					{'id': 'PRESET_GROUP_ID_PHOTO', 'presetArray': [
						{'id': 65536, 'titleId': 'PRESET_TITLE_PHOTO', 'userDefined': False},
						{'id': 65539, 'titleId': 'PRESET_TITLE_NIGHT', 'userDefined': False}]}]})
			if p == '/gopro/camera/presets/load':
				with cam.lock:
					cam.status[97] = int(q['id'])
				return self._send(200, {})
			if p == '/gopro/camera/presets/set_group':
				with cam.lock:
					if int(q['id']) != 1006:   # as a HERO13: livestream mode only through Bluetooth
						cam.status[96] = int(q['id'])
				return self._send(200, {})
			if p == '/gopro/camera/set_date_time':
				with cam.lock:
					cam.clock = q
				return self._send(200, {})
			self._send(404, {'error': 'not found'})

	return Handler


def start(port, name='Mock GoPro', password='secret', verbose=False, host='0.0.0.0'):
	cam = GoPro(name, password)
	server = ThreadingHTTPServer((host, port), make_handler(cam, verbose))
	threading.Thread(target=server.serve_forever, daemon=True).start()
	return server, cam


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--count', type=int, default=1)
	ap.add_argument('--base-port', type=int, default=8181)
	ap.add_argument('--password', default='secret')
	ap.add_argument('-v', '--verbose', action='store_true')
	args = ap.parse_args()
	for i in range(args.count):
		start(args.base_port + i, 'Mock GoPro {}'.format(chr(ord('A') + i)), args.password, args.verbose)
		print('Mock GoPro {} on http://127.0.0.1:{} (password {})'.format(chr(ord('A') + i), args.base_port + i,
																		   args.password), flush=True)
	try:
		while True:
			time.sleep(1)
	except KeyboardInterrupt:
		pass


if __name__ == '__main__':
	main()
