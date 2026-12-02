#!/usr/bin/env python3
"""Point a GoPro's livestream at an RTMP address, over Bluetooth.

The controller runs this when a GoPro's live view starts: a GoPro takes its
livestream settings only over Bluetooth, and they put it in its livestream mode,
ready. The controller then starts and stops the stream over Wi-Fi (REC / STOP).
It runs in the Python environment gopro_setup.py made (~/.lucam/gopro-venv),
and prints one JSON line at the end: {"ok": true} or {"ok": false, "error": ...}.

    ~/.lucam/gopro-venv/bin/python tools/gopro_live.py --identifier 4118 --url rtmp://192.168.1.10:1935/live/abc
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time

ATTEMPTS = 3
ATTEMPT_TIMEOUT = 40   # s: the SDK's Bluetooth link sometimes hangs


def describe(error):
	text = str(error) or type(error).__name__
	if 'turned off' in text or 'not authorized' in text.lower() or 'unauthorized' in text.lower():
		return ('Bluetooth is off, or not allowed for the app the controller runs in (System Settings > '
				'Privacy & Security > Bluetooth)')
	if isinstance(error, asyncio.TimeoutError):
		return 'no answer over Bluetooth (GoPro {} on, and near this Mac?)'.format(ARGS.identifier)
	if 'Timeout' in type(error).__name__ or 'timed out' in text.lower() or 'not found' in text.lower():
		return 'GoPro {} not found over Bluetooth (on, and near this Mac?)'.format(ARGS.identifier)
	return text


async def status_of(gopro, proto):
	"""The livestream state, or None when the camera doesn't answer in time."""
	try:
		r = await asyncio.wait_for(gopro.ble_command.register_livestream_status(
			register=[proto.EnumRegisterLiveStreamStatus.REGISTER_LIVE_STREAM_STATUS_STATUS]), 3)
		return getattr(r.data, 'live_stream_status', None)
	except asyncio.TimeoutError:
		return None


async def configure(args):
	from open_gopro import WirelessGoPro
	from open_gopro.models import proto
	from open_gopro.models.constants import Toggle
	window = {'480': proto.EnumWindowSize.WINDOW_SIZE_480, '720': proto.EnumWindowSize.WINDOW_SIZE_720,
			  '1080': proto.EnumWindowSize.WINDOW_SIZE_1080}[args.size]
	db = os.path.expanduser('~/.lucam/gopro-certs/cohn_db.json')
	async with WirelessGoPro(target=args.identifier, interfaces={WirelessGoPro.Interface.BLE}, cohn_db=db) as gopro:
		rates = dict(minimum_bitrate=args.min_kbps, maximum_bitrate=args.max_kbps,
					 starting_bitrate=args.max_kbps * 3 // 4)
		# As GoPro's SDK does: shutter off first (the controller starts a live view only
		# when the camera is not recording). Then cancel any setup left from before: it
		# can stay "ready" after the camera went back to video, and the same settings
		# again would then change nothing.
		await gopro.ble_command.set_shutter(shutter=Toggle.DISABLE)
		await gopro.ble_command.set_livestream_mode(url='', encode=False, **rates)
		for _ in range(10):
			state = await status_of(gopro, proto)
			if state is not None and state != proto.EnumLiveStreamStatus.LIVE_STREAM_STATE_READY:
				break
			await asyncio.sleep(0.5)
		r = await gopro.ble_command.set_livestream_mode(url=args.url, encode=False, window_size=window, **rates)
		if not r.ok:
			raise RuntimeError('the camera refused the livestream settings ({})'.format(r.status))
		# Wait for "ready". The SDK sometimes mixes up Bluetooth answers, so each read
		# is short; the controller checks the camera's mode over Wi-Fi in any case.
		seen = []
		end = time.monotonic() + 20
		while time.monotonic() < end:
			try:
				s = await asyncio.wait_for(gopro.ble_command.register_livestream_status(
					register=[proto.EnumRegisterLiveStreamStatus.REGISTER_LIVE_STREAM_STATUS_STATUS]), 3)
				status = getattr(s.data, 'live_stream_status', None)
				name = proto.EnumLiveStreamStatus.Name(status) if status is not None else repr(s.data)[:60]
				if not seen or seen[-1] != name:
					seen.append(name)
				if status == proto.EnumLiveStreamStatus.LIVE_STREAM_STATE_READY:
					return seen
				if status == proto.EnumLiveStreamStatus.LIVE_STREAM_STATE_UNAVAILABLE:
					raise RuntimeError('livestream unavailable on the camera (is it on the network?)')
			except asyncio.TimeoutError:
				seen.append('no answer')
			await asyncio.sleep(0.5)
		raise RuntimeError('the camera did not get ready to stream (it said: {})'.format(', '.join(seen) or 'nothing'))


def last_json(text):
	for line in reversed((text or '').strip().splitlines()):
		try:
			result = json.loads(line)
		except ValueError:
			continue
		if isinstance(result, dict):
			return result
	return None


def main():
	global ARGS
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--identifier', required=True, help='last 4 digits of the GoPro\'s serial number')
	ap.add_argument('--url', required=True, help='rtmp://... address to stream to')
	ap.add_argument('--size', default='1080', choices=('480', '720', '1080'))
	ap.add_argument('--min-kbps', type=int, default=2000)
	ap.add_argument('--max-kbps', type=int, default=6000)
	ap.add_argument('--debug', action='store_true')
	ap.add_argument('--once', action='store_true', help=argparse.SUPPRESS)   # one attempt, in this process
	ARGS = args = ap.parse_args()
	os.environ['LANG'] = os.environ['LC_ALL'] = 'en_US.UTF-8'   # the SDK insists (see gopro_setup.py)
	if args.once:
		if args.debug:
			import logging
			logging.basicConfig(level=logging.INFO, format='  %(name)s: %(message)s')
		try:
			seen = asyncio.run(asyncio.wait_for(configure(args), ATTEMPT_TIMEOUT))
			print(json.dumps({'ok': True, 'statuses': seen}), flush=True)
			return 0
		except Exception as e:
			print(json.dumps({'ok': False, 'error': describe(e), 'final': 'turned off' in str(e)
							  or 'not authorized' in str(e).lower()}), flush=True)
			return 1
	# Each attempt in a process of its own: after a failed one, the Bluetooth
	# library's callbacks into the finished attempt can bring the whole process down.
	result = None
	for attempt in range(ATTEMPTS):
		try:
			proc = subprocess.run([sys.executable, os.path.abspath(__file__), '--once'] + sys.argv[1:],
								  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
								  universal_newlines=True, timeout=ATTEMPT_TIMEOUT + 10)
			out = proc.stdout
		except subprocess.TimeoutExpired as e:
			out = (e.stdout or '') if isinstance(e.stdout, str) else ''
			out += '\n' + json.dumps({'ok': False, 'error': 'no answer over Bluetooth (GoPro {} on, and near '
															 'this Mac?)'.format(args.identifier)})
		if args.debug:
			sys.stderr.write(out)
		result = last_json(out) or {'ok': False, 'error': (out.strip().splitlines() or ['no output'])[-1][:200]}
		if result.get('ok') or result.get('final'):
			break
		if attempt + 1 < ATTEMPTS:
			time.sleep(2)
	result['attempt'] = attempt + 1
	result.pop('final', None)
	print(json.dumps(result), flush=True)
	return 0 if result.get('ok') else 1


if __name__ == '__main__':
	sys.exit(main())
