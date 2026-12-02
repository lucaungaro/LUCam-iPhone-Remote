#!/usr/bin/env python3
"""Tests of the GoPro worker against a simulated GoPro (tools/mock_gopro.py).

    python3 tests/test_gopro.py
"""

import json
import os
import sys
import tempfile
import time
import unittest
import urllib.request

ROOT = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
sys.path.insert(0, os.path.join(ROOT, 'python'))
sys.path.insert(0, os.path.join(ROOT, 'tools'))

import mock_gopro  # noqa: E402
from lucam import CameraManager, gopro  # noqa: E402
from lucam.gopro import GoProWorker  # noqa: E402

# Shorter than on set, so the suite runs quickly.
FAST = {'REC_GRACE': 0.3, 'REC_CONFIRM': 1.0, 'LOST_WHILE_RECORDING': 1.0, 'RETRY_OFFLINE': 0.3, 'POLL': 0.2,
		'LIVE_START_GRACE': 1.0, 'LIVE_SETUP_TIMEOUT': 10.0, 'LIVE_READY_WAIT': 2.0}

# Stands in for tools/gopro_live.py: what its Bluetooth setup does, on the simulator.
FAKE_LIVE_HELPER = '''
import json, os, sys, urllib.request
url = sys.argv[sys.argv.index('--url') + 1]
if os.environ.get('MOCK_LIVE_FAIL'):
	print('some SDK noise')
	print(json.dumps({'ok': False, 'error': os.environ['MOCK_LIVE_FAIL']}))
	sys.exit(1)
port = os.environ['MOCK_GOPRO_PORT']
if not os.environ.get('MOCK_LIVE_NO_MODE'):   # else: says ready, but the camera stays in video
	urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:%s/mock/livestream' % port, b'{}', method='POST'))
busy = os.environ.get('MOCK_LIVE_BUSY')
if busy:   # then answers 503 for a while
	urllib.request.urlopen(urllib.request.Request('http://127.0.0.1:%s/mock/set' % port,
		json.dumps({'busy': int(busy)}).encode(), method='POST'))
with open(os.environ['MOCK_LIVE_URL'], 'w') as f:
	f.write(url)
print(json.dumps({'ok': True}))
'''


class FakeLiveServer:
	"""MediaMTX: every path it is asked about is receiving."""

	def __init__(self):
		self.bytes = 0

	def ensure_running(self):
		pass

	def paths(self):
		self.bytes += 100000
		return {'live/' + k: {'ready': True, 'tracks': ['H264'], 'bytes': self.bytes} for k in self.ids}

	def stop(self):
		pass


def wait(cond, timeout=6.0):
	end = time.time() + timeout
	while time.time() < end:
		if cond():
			return True
		time.sleep(0.03)
	return bool(cond())


class Rig:
	"""One simulated GoPro and a controller connected to it."""

	def __init__(self, password='secret', config_path=None, **settings):
		self.saved = {k: getattr(GoProWorker, k) for k in dict(FAST, **settings)}
		for k, v in dict(FAST, **settings).items():
			setattr(GoProWorker, k, v)
		self.server, self.cam = mock_gopro.start(0, 'Mock', 'secret', host='127.0.0.1')
		self.port = self.server.server_address[1]
		self.manager = CameraManager(config_path=config_path, autosave=False)
		self.manager.notify = False
		self.id = self.manager.add_gopro('http://127.0.0.1:{}'.format(self.port), password, letter='g')

	def fake_live(self, fail=None, **env):
		"""The Bluetooth helper and MediaMTX replaced by stand-ins."""
		folder = tempfile.mkdtemp()
		helper = os.path.join(folder, 'live_helper.py')
		with open(helper, 'w') as f:
			f.write(FAKE_LIVE_HELPER)
		saved = (gopro.SDK_PYTHON, gopro.LIVE_HELPER, dict(os.environ))
		gopro.SDK_PYTHON, gopro.LIVE_HELPER = sys.executable, helper
		os.environ.update(MOCK_GOPRO_PORT=str(self.port), MOCK_LIVE_URL=os.path.join(folder, 'url'))
		if fail:
			os.environ['MOCK_LIVE_FAIL'] = fail
		os.environ.update({'MOCK_LIVE_' + k.upper(): str(v) for k, v in env.items()})
		self.manager.live = FakeLiveServer()
		self.manager.live.ids = [self.id]
		self.url_file = os.environ['MOCK_LIVE_URL']

		def restore():
			gopro.SDK_PYTHON, gopro.LIVE_HELPER = saved[0], saved[1]
			os.environ.clear()
			os.environ.update(saved[2])
		return restore

	def close(self):
		self.manager.shutdown()
		self.server.shutdown()
		self.server.server_close()
		for k, v in self.saved.items():
			setattr(GoProWorker, k, v)

	def state(self):
		return self.manager._worker(self.id).snapshot()

	def mock(self, what, body=None):
		req = urllib.request.Request('http://127.0.0.1:{}/mock/{}'.format(self.port, what),
									 json.dumps(body or {}).encode(), method='POST')
		with urllib.request.urlopen(req, timeout=3) as r:
			return json.loads(r.read() or b'{}')

	def log(self):
		return ' | '.join(e['msg'] for e in self.manager.log)


class GoProTest(unittest.TestCase):
	def rig(self, **kw):
		r = Rig(**kw)
		self.addCleanup(r.close)
		return r

	def online(self, r):
		self.assertTrue(wait(lambda: r.state()['online'] and r.state()['fps']), 'not online: ' + r.log())

	def test_connects_and_shows_its_settings(self):
		r = self.rig()
		self.online(r)
		s = r.state()
		self.assertEqual((s['kind'], s['product'], s['letter']), ('gopro', 'HERO13 Black', 'G'))
		self.assertEqual((s['resolution'], s['fps'], s['lens'], s['colorspace']), ('1', '25', 'Linear', 'Standard'))
		self.assertEqual(s['battery'], 85)
		self.assertIn('Protune 5600K 1-50', s['goproPresets'])
		self.assertIn('tint', s['unsupported'])
		self.assertNotIn('iso', s['unsupported'])
		self.assertEqual((s['iso'], s['shutter'], s['wb']), ('Auto', 'Auto', 'Auto'))
		stats = r.mock('stats')
		self.assertEqual(stats['settings']['59'], 0, 'auto power-off should be set to never')
		self.assertIsNotNone(stats['clock'], 'its clock should be set')

	def test_settings_are_sent(self):
		r = self.rig()
		self.online(r)
		for param, value in (('fps', '50'), ('lens', 'Wide'), ('resolution', '100'), ('colorspace', 'Log'), ('codec', '2')):
			r.manager.set_param(r.id, param, value)
		self.assertTrue(wait(lambda: (r.state()['fps'], r.state()['lens'], r.state()['resolution'],
									  r.state()['colorspace'], r.state()['codec']) == ('50', 'Wide', '100', 'Log', '2')),
						r.state())

	def test_a_frame_rate_of_the_other_system_switches_the_anti_flicker(self):
		r = self.rig()
		self.online(r)
		r.manager.set_param(r.id, 'fps', '30')   # the mock starts in PAL at 25
		self.assertTrue(wait(lambda: r.state()['fps'] == '30'), r.state()['error'])
		self.assertEqual(r.mock('stats')['settings']['134'], 0)
		self.assertIn('anti-flicker set to NTSC', r.log())
		r.manager.set_param(r.id, 'fps', '50')
		self.assertTrue(wait(lambda: r.state()['fps'] == '50'), r.state()['error'])
		self.assertEqual(r.mock('stats')['settings']['134'], 1)

	def test_a_refused_value_lists_what_the_camera_offers(self):
		from lucam import api, gopro
		e = api.ApiError(403, '{"error": 3, "available_options": [{"display_name": "120", "id": 1}, {"displ')
		e.body = '{"error": 3, "available_options": [{"display_name": "120", "id": 1}, {"display_name": "24", "id": 10}]}'
		self.assertEqual(gopro._allowed(e), ['120', '24'])
		self.assertEqual(gopro._allowed(api.ApiError(403, 'not json')), [])

	def test_easy_controls_are_shown_and_explained(self):
		r = self.rig()
		self.online(r)
		with r.cam.lock:
			r.cam.settings[175] = 0
		self.assertTrue(wait(lambda: r.state()['goproEasy']))
		r.manager.set_param(r.id, 'fps', '50')
		self.assertTrue(wait(lambda: 'Easy controls' in (r.state()['error'] or '')), r.state()['error'])
		self.assertEqual(r.state()['fps'], '25')

	def test_what_a_gopro_lacks_is_refused_and_skipped_by_the_global_row(self):
		r = self.rig()
		self.online(r)
		r.manager.set_param(r.id, 'tint', '10')
		self.assertTrue(wait(lambda: 'not available on a GoPro' in (r.state()['error'] or '')))
		self.assertEqual(r.manager.set_global('tint', '10'), {})
		self.assertEqual(r.manager.set_global('lens', '24'), {})
		self.assertIn(r.id, r.manager.set_global('fps', '24'))

	def test_iso_shutter_and_white_balance(self):
		r = self.rig()
		self.online(r)
		stats = lambda: r.mock('stats')['settings']
		self.assertEqual(r.manager.set_param(r.id, 'iso', '640'), 800)   # nearest, by stops
		self.assertTrue(wait(lambda: r.state()['iso'] == 800), r.state())
		self.assertEqual((stats()['102'], stats()['13']), (4, 4), 'ISO min and max both 800')
		self.assertEqual(r.manager.set_param(r.id, 'shutter', '180°'), '1/50')   # at 25 fps
		self.assertTrue(wait(lambda: r.state()['shutter'] == '1/50'), r.state())
		self.assertEqual(r.manager.set_param(r.id, 'wb', '5600'), 5500)
		self.assertTrue(wait(lambda: r.state()['wb'] == 5500), r.state())
		r.manager.auto_wb([r.id])
		self.assertTrue(wait(lambda: r.state()['wb'] == 'Auto'), r.state())
		self.assertIsNone(r.state()['error'])

	def test_the_shutter_angle_survives_a_frame_rate_change(self):
		r = self.rig()
		self.online(r)
		r.manager.set_param(r.id, 'shutter', '1/50')   # 180 degrees at 25 fps
		self.assertTrue(wait(lambda: r.state()['shutter'] == '1/50'))
		r.manager.set_param(r.id, 'fps', '30')
		self.assertTrue(wait(lambda: (r.state()['fps'], r.state()['shutter']) == ('30', '1/60')), r.state())
		r.manager.set_param(r.id, 'resolution', '9')
		self.assertTrue(wait(lambda: (r.state()['resolution'], r.state()['shutter']) == ('9', '1/60')), r.state())
		self.assertIsNone(r.state()['error'])

	def test_iso_goes_down_from_a_range(self):
		r = self.rig()
		self.online(r)
		with r.cam.lock:
			r.cam.settings[102], r.cam.settings[13] = 1, 0   # 1600-6400
		self.assertTrue(wait(lambda: r.state()['iso'] == '1600-6400'), r.state()['iso'])
		r.manager.set_param(r.id, 'iso', '400')
		self.assertTrue(wait(lambda: r.state()['iso'] == 400), r.state()['error'])

	def test_the_global_row_snaps_exposure_for_a_gopro(self):
		r = self.rig()
		self.online(r)
		self.assertEqual(r.manager.set_global('wb', '5600'), {r.id: 5500})
		# at 25 fps a GoPro has no 1/48 (only fractions of a frame): 1/50
		self.assertEqual(r.manager.set_global('shutter', '1/48'), {r.id: '1/50'})
		self.assertTrue(wait(lambda: (r.state()['wb'], r.state()['shutter']) == (5500, '1/50')), r.state())
		self.assertIn('1/100', r.state()['shutterOptions'])
		self.assertNotIn('1/60', r.state()['shutterOptions'])

	def test_a_refused_shutter_falls_back_on_what_the_camera_offers(self):
		from lucam import gopro
		r = self.rig()
		self.online(r)
		w = r.manager._worker(r.id)
		# 1/24 at 25 fps: the camera refuses it and offers Auto, 1/25, 1/50...
		w._send_setting(gopro.S_SHUTTER, 3, gopro.SHUTTERS,
						retry=lambda offered: gopro._nearest(gopro.SHUTTERS, '1/24', 25, offered))
		self.assertEqual(gopro.SHUTTERS[r.mock('stats')['settings']['145']], '1/25')

	def test_a_setting_waits_while_the_camera_is_busy(self):
		r = self.rig()
		self.online(r)
		r.mock('set', {'busy': 4})   # as just after an anti-flicker change
		self.assertEqual(r.manager.set_param(r.id, 'shutter', '1/100'), '1/100')
		self.assertTrue(wait(lambda: r.state()['shutter'] == '1/100'), r.log())
		self.assertIsNone(r.state()['error'])

	def test_the_shutter_menu_lists_what_the_camera_offers(self):
		r = self.rig()
		self.online(r)
		# 25 fps on 50 Hz: 1/25, 1/50, 1/100...
		self.assertTrue(wait(lambda: '1/50' in r.state()['shutterOptions']), r.state()['shutterOptions'])
		self.assertNotIn('1/48', r.state()['shutterOptions'])
		# 24 fps on 50 Hz: a HERO13 still offers the 25 fps speeds, not 1/48
		r.manager.set_param(r.id, 'fps', '24')
		self.assertTrue(wait(lambda: r.state()['fps'] == '24'), r.log())
		time.sleep(0.5)
		self.assertIn('1/50', r.state()['shutterOptions'])
		self.assertNotIn('1/48', r.state()['shutterOptions'])
		self.assertEqual(r.manager.set_param(r.id, 'shutter', '180°'), '1/50')
		self.assertTrue(wait(lambda: r.state()['shutter'] == '1/50'), r.log())
		# 24 fps on 60 Hz: 1/24, 1/48...
		r.manager.handle_http('POST', '/api/cameras/{}/antiflicker'.format(r.id), b'{"hz": 60}')
		self.assertTrue(wait(lambda: r.state()['goproAntiFlicker'] == 60), r.log())
		self.assertTrue(wait(lambda: '1/48' in r.state()['shutterOptions']), r.state()['shutterOptions'])
		self.assertNotIn('1/50', r.state()['shutterOptions'])
		# the frame rate stays at 24, but the camera dropped the shutter: 180 degrees kept
		self.assertTrue(wait(lambda: r.state()['shutter'] == '1/48'), r.log())
		# whatever the camera lists is what the menu shows: it's read, not computed
		r.mock('set', {'shutters': ['1/96', '1/192']})
		r.manager.set_param(r.id, 'fps', '30')
		self.assertTrue(wait(lambda: r.state()['shutterOptions'] == ['1/192', '1/96']), r.state()['shutterOptions'])
		# no probe left set on the camera
		self.assertNotIn(r.mock('stats')['settings']['145'], (3, 67))

	def test_a_preset_is_switched(self):
		r = self.rig()
		self.online(r)
		r.manager._worker(r.id).queue('preset', 'Protune 5600K 1-50')
		self.assertTrue(wait(lambda: r.state()['goproPreset'] == 'Protune 5600K 1-50'))

	def test_capture_modes_are_listed_and_switched(self):
		r = self.rig()
		self.online(r)
		modes = r.state()['goproModes']
		self.assertEqual([(m['group'], m['label']) for m in modes], [
			('Video', 'Standard'), ('Video', 'Activity'), ('Video', 'Cinematic'), ('Video', 'Protune 5600K 1-50'),
			('Time lapse', 'TimeWarp'), ('Time lapse', 'Time Lapse'), ('Photo', 'Photo'), ('Photo', 'Night Photo')])
		self.assertEqual(r.state()['goproMode'], '0')
		w = r.manager._worker(r.id)
		w.queue('preset', '131073')   # Time Lapse, by its id (as the format panel sends it)
		self.assertTrue(wait(lambda: r.state()['goproMode'] == '131073'), r.log())
		self.assertEqual(r.state()['goproNotVideo'], 'Time Lapse')
		self.assertIsNone(r.state()['fps'], 'no frame rate in a time lapse mode')
		self.assertIn('mode Time Lapse', r.log())
		w.queue('preset', '0')
		self.assertTrue(wait(lambda: r.state()['goproMode'] == '0' and r.state()['goproNotVideo'] is None))
		self.assertEqual(r.state()['fps'], '25')

	def test_no_mode_change_while_recording(self):
		r = self.rig()
		self.online(r)
		r.manager.record([r.id], True)
		self.assertTrue(wait(lambda: r.state()['recording'] and not r.state()['recordPending']))
		r.manager._worker(r.id).queue('preset', '65536')
		self.assertTrue(wait(lambda: 'not while it records' in (r.state()['error'] or '')), r.log())
		self.assertEqual(r.state()['goproMode'], '0')
		r.manager.record([r.id], False)
		self.assertTrue(wait(lambda: not r.state()['recording'] and not r.state()['recordPending']))

	def test_resolutions_are_those_the_camera_supports_with_their_ratio(self):
		r = self.rig()
		self.online(r)
		opts = {o['value']: o for o in r.state()['resolutionOptions']}
		self.assertEqual(len(opts), 16, sorted(opts))
		self.assertEqual((opts['1']['size'], opts['1']['ratio'], opts['1']['label']), ('4K', '16:9', '4K 16:9'))
		self.assertEqual((opts['112']['size'], opts['112']['ratio']), ('4K', '4:3'))
		self.assertEqual(opts['109']['ratio'], '9:16')
		self.assertNotIn('18', opts, 'a resolution the camera does not list')

	def test_a_resolution_of_another_ratio_sets_the_ratio_and_keeps_the_frame_rate(self):
		r = self.rig()
		self.online(r)
		r.manager.handle_http('POST', '/api/cameras/{}/antiflicker'.format(r.id), b'{"hz": 60}')
		self.assertTrue(wait(lambda: r.state()['fps'] == '30'))
		r.manager.set_param(r.id, 'shutter', '1/60')
		self.assertTrue(wait(lambda: r.state()['shutter'] == '1/60'))
		r.manager.set_param(r.id, 'resolution', '112')   # 4K 4:3
		self.assertTrue(wait(lambda: r.state()['resolution'] == '112'), r.log())
		self.assertTrue(wait(lambda: r.state()['fps'] == '30' and r.state()['shutter'] == '1/60'), r.log())
		self.assertEqual(r.mock('stats')['settings']['108'], 0)
		self.assertIn('4K 4:3, 30 fps', r.log())
		r.manager.set_param(r.id, 'resolution', '1')     # back to 4K 16:9
		self.assertTrue(wait(lambda: r.state()['resolution'] == '1' and r.state()['fps'] == '30'), r.log())
		self.assertEqual(r.mock('stats')['settings']['108'], 1)

	def test_a_ratio_the_camera_refuses_is_reported(self):
		r = self.rig()
		self.online(r)
		r.manager.set_param(r.id, 'resolution', '36')    # 4K 21:9
		self.assertTrue(wait(lambda: 'refuses 21:9' in (r.state()['error'] or '')), r.log())
		self.assertEqual(r.state()['resolution'], '1')

	def test_anti_flicker_moves_the_frame_rate_and_keeps_the_shutter_angle(self):
		r = self.rig()
		self.online(r)
		self.assertEqual(r.state()['goproAntiFlicker'], 50)
		r.manager.set_param(r.id, 'shutter', '1/50')
		self.assertTrue(wait(lambda: r.state()['shutter'] == '1/50'))
		r.manager.handle_http('POST', '/api/cameras/{}/antiflicker'.format(r.id), b'{"hz": 60}')
		self.assertTrue(wait(lambda: r.state()['goproAntiFlicker'] == 60 and r.state()['fps'] == '30'), r.log())
		self.assertTrue(wait(lambda: r.state()['shutter'] == '1/60'), r.log())
		self.assertIn('anti-flicker 60 Hz, frame rate 25 -> 30 fps', r.log())
		r.manager.handle_http('POST', '/api/cameras/{}/antiflicker'.format(r.id), b'{"hz": 50}')
		self.assertTrue(wait(lambda: r.state()['goproAntiFlicker'] == 50 and r.state()['fps'] == '25'), r.log())

	def test_rec_and_stop(self):
		r = self.rig()
		self.online(r)
		r.manager.record([r.id], True)
		self.assertTrue(wait(lambda: r.state()['recording'] and not r.state()['recordPending']))
		self.assertTrue(wait(lambda: r.state()['timecode']), 'the clip duration should show')
		r.manager.record([r.id], False)
		self.assertTrue(wait(lambda: not r.state()['recording'] and not r.state()['recordPending']))
		time.sleep(0.5)
		self.assertIsNone(r.state()['stopAlert'])
		self.assertNotIn('ALERT', r.log())

	def test_a_take_of_ours_that_the_camera_stops_raises_the_alarm(self):
		r = self.rig()
		self.online(r)
		r.manager.record([r.id], True)
		self.assertTrue(wait(lambda: r.state()['recording'] and not r.state()['recordPending']))
		time.sleep(0.5)
		r.mock('stop')
		self.assertTrue(wait(lambda: r.state()['stopAlert'] is not None))
		self.assertEqual(r.state()['stopAlert']['kind'], 'stopped')
		self.assertIn('ALERT', r.log())

	def test_a_take_started_and_stopped_on_the_camera_is_not_an_alarm(self):
		r = self.rig()
		self.online(r)
		r.mock('start')
		self.assertTrue(wait(lambda: r.state()['recording']))
		time.sleep(0.5)
		r.mock('stop')
		self.assertTrue(wait(lambda: not r.state()['recording']))
		time.sleep(0.4)
		self.assertIsNone(r.state()['stopAlert'])
		self.assertIn('recording stopped on the camera', r.log())

	def test_a_new_take_clears_the_last_stop_alarm(self):
		r = self.rig()
		self.online(r)
		r.manager.record([r.id], True)
		self.assertTrue(wait(lambda: r.state()['recording'] and not r.state()['recordPending']))
		time.sleep(0.5)
		r.mock('stop')
		self.assertTrue(wait(lambda: 'RECORDING STOPPED' in (r.state()['error'] or '')))
		r.manager.record([r.id], True)
		self.assertTrue(wait(lambda: r.state()['recording'] and not r.state()['recordPending']))
		self.assertIsNone(r.state()['error'])
		self.assertIsNone(r.state()['stopAlert'])

	def test_a_time_lapse_mode_is_named(self):
		r = self.rig()
		self.online(r)
		self.assertIsNone(r.state()['goproNotVideo'])
		self.assertNotIn('TimeWarp', r.state()['goproPresets'])
		with r.cam.lock:
			r.cam.status[97] = 851968
		self.assertTrue(wait(lambda: r.state()['goproNotVideo'] == 'TimeWarp'), r.state()['goproNotVideo'])
		self.assertIsNone(r.state()['goproPreset'])
		r.manager._worker(r.id).queue('preset', 'Standard')
		self.assertTrue(wait(lambda: r.state()['goproNotVideo'] is None and r.state()['goproPreset'] == 'Standard'))

	def test_a_recording_camera_that_goes_away_raises_the_alarm(self):
		r = self.rig()
		self.online(r)
		r.manager.record([r.id], True)
		self.assertTrue(wait(lambda: r.state()['recording'] and not r.state()['recordPending']))
		r.mock('set', {'deaf': True})
		self.assertTrue(wait(lambda: (r.state()['stopAlert'] or {}).get('kind') == 'lost', 15), r.log())

	def test_overheating_and_low_battery_raise_the_alarm(self):
		r = self.rig()
		self.online(r)
		r.mock('set', {'overheating': 1, 'battery': 5})
		self.assertTrue(wait(lambda: 'OVERHEATING' in r.log() and 'BATTERY LOW' in r.log()), r.log())

	def test_a_wrong_password_is_reported(self):
		r = self.rig(password='wrong')
		self.assertTrue(wait(lambda: r.state()['error'] and '401' in r.state()['error'] or 'unauthorized' in (r.state()['error'] or '')),
						r.state()['error'])
		self.assertFalse(r.state()['online'])

	def live_rig(self, fail=None, **env):
		r = self.rig()
		self.addCleanup(r.fake_live(fail, **env))
		self.online(r)
		return r

	def test_live_view_streams_without_recording_and_stops(self):
		r = self.live_rig()
		r.manager.stream([r.id], True)
		self.assertTrue(wait(lambda: r.state()['streaming'] == 'Streaming'), r.log())
		s = r.state()
		self.assertTrue(s['liveOurs'])
		self.assertEqual(s['livePath'], 'live/' + r.id)
		with open(r.url_file) as f:
			self.assertTrue(f.read().endswith(':1935/live/' + r.id))
		self.assertTrue(wait(lambda: r.state()['streamBitrate'] > 0))
		time.sleep(0.5)
		self.assertFalse(r.state()['recording'], 'a livestream is not a take')
		self.assertIsNone(r.state()['goproNotVideo'])
		stats = r.mock('stats')
		self.assertEqual((stats['streams'], stats['takes'], stats['status']['96'], stats['status']['8']), (1, 0, 1006, 1))
		time.sleep(GoProWorker.LIVE_START_GRACE + 0.3)
		self.assertTrue(r.state()['liveOurs'], 'still live past the start: ' + r.log())
		r.manager.stream([r.id], False)
		self.assertTrue(wait(lambda: r.state()['streaming'] == 'Idle' and not r.state()['liveOurs']))
		stats = r.mock('stats')
		self.assertEqual((stats['status']['10'], stats['status']['96']), (0, 1000))
		self.assertIn('live view stopped', r.log())

	def test_rec_ends_the_live_view_and_records_a_real_take(self):
		r = self.live_rig()
		r.manager.stream([r.id], True)
		self.assertTrue(wait(lambda: r.state()['streaming'] == 'Streaming'), r.log())
		r.manager.record([r.id], True)
		self.assertTrue(wait(lambda: r.state()['recording'] and not r.state()['recordPending']), r.log())
		stats = r.mock('stats')
		self.assertEqual((stats['takes'], stats['status']['96'], stats['status']['10']), (1, 1000, 1))
		self.assertFalse(r.state()['liveOurs'])
		time.sleep(0.5)
		self.assertTrue(r.state()['recording'])
		self.assertNotIn('ALERT', r.log())
		r.manager.record([r.id], False)
		self.assertTrue(wait(lambda: not r.state()['recording'] and not r.state()['recordPending']))

	def test_a_live_view_ended_on_the_camera_is_noticed(self):
		r = self.live_rig()
		r.manager.stream([r.id], True)
		self.assertTrue(wait(lambda: r.state()['streaming'] == 'Streaming'), r.log())
		r.mock('stop')
		self.assertTrue(wait(lambda: not r.state()['liveOurs']), r.log())
		self.assertIn('live view ended on the camera', r.log())
		self.assertFalse(r.manager._worker(r.id).live_mode)

	def test_a_live_view_stopped_before_it_streams_leaves_the_livestream_mode(self):
		r = self.live_rig()
		w = r.manager._worker(r.id)
		r.mock('livestream')   # set up over Bluetooth, not started
		w.live_mode = True
		w.exit_live()
		stats = r.mock('stats')
		self.assertEqual((stats['status']['96'], stats['takes']), (1000, 0))

	def test_a_busy_camera_after_the_setup_still_starts(self):
		r = self.live_rig(busy=4)
		r.manager.stream([r.id], True)
		self.assertTrue(wait(lambda: r.state()['streaming'] == 'Streaming'), r.log())
		self.assertEqual(r.mock('stats')['streams'], 1)
		self.assertNotIn('offline', r.log())

	def test_no_start_when_the_camera_stays_in_video(self):
		r = self.live_rig(no_mode=1)
		r.manager.stream([r.id], True)
		self.assertTrue(wait(lambda: 'did not switch to its livestream mode' in (r.state()['error'] or '')), r.log())
		time.sleep(0.5)
		stats = r.mock('stats')
		self.assertEqual((stats['takes'], stats['streams'], stats['status']['10']), (0, 0, 0), 'nothing recorded')
		s = r.state()
		self.assertFalse(s['liveOurs'] or s['recording'])
		self.assertFalse(r.manager._worker(r.id).live_mode)

	def test_a_failed_bluetooth_setup_is_reported(self):
		r = self.live_rig(fail='GoPro 0000 not found over Bluetooth')
		r.manager.stream([r.id], True)
		self.assertTrue(wait(lambda: 'not found over Bluetooth' in (r.state()['error'] or '')), r.log())
		s = r.state()
		self.assertFalse(s['liveOurs'])
		self.assertEqual(s['streaming'], 'Idle')
		self.assertFalse(r.manager._worker(r.id).live_mode)

	def test_it_is_saved_and_loaded_back(self):
		path = os.path.join(tempfile.mkdtemp(), 'cameras.json')
		r = self.rig(config_path=path)
		self.online(r)
		r.manager.save()
		with open(path) as f:
			saved = json.load(f)['cameras'][0]
		self.assertEqual((saved['type'], saved['username'], saved['password'], saved['letter']), ('gopro', 'gopro', 'secret', 'G'))
		again = CameraManager(config_path=path, autosave=False)
		self.addCleanup(again.shutdown)
		w = again._worker(saved['id'])
		self.assertEqual(w.kind, 'gopro')
		self.assertTrue(wait(lambda: w.snapshot()['online']))


if __name__ == '__main__':
	unittest.main(verbosity=2)
