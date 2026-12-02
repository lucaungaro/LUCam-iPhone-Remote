#!/usr/bin/env python3
"""Put a GoPro (HERO13 Black, HERO12 Black...) on the set's Wi-Fi and add it to LUCam.

Once per camera, over Bluetooth, with GoPro's own SDK (open_gopro): the camera
joins the Wi-Fi network, creates the certificate of its HTTPS API and gives back
its address, username and password ("Camera on the Home Network"). The camera
keeps this across power cycles. The script then adds it to a running controller.

    python3 tools/gopro_setup.py --ssid SetWiFi --letter G

The Wi-Fi password is asked for (or --wifi-password). With several GoPros
around, --identifier picks one: the last 4 digits of its serial number. Run it
again with --force after a factory reset, or to move a camera to another network.

GoPro's SDK needs Python 3.11-3.13 and Bluetooth; it is installed, on first use
and after asking, in its own environment (~/.lucam/gopro-venv), so the controller
itself keeps needing nothing but Python. On a Mac, allow Bluetooth access for the
Terminal when asked, and wake the camera (it must be on, not in a menu).
"""

import argparse
import asyncio
import getpass
import json
import os
import shutil
import subprocess
import sys
import urllib.request

VENV = os.path.expanduser('~/.lucam/gopro-venv')
CERTS = os.path.expanduser('~/.lucam/gopro-certs')
SDK = 'open-gopro'


def find_python():
	"""A Python the SDK supports (3.11 to 3.13)."""
	for name in ('python3.13', 'python3.12', 'python3.11'):
		for d in ('/opt/homebrew/bin', '/usr/local/bin', ''):
			path = os.path.join(d, name) if d else shutil.which(name)
			if path and os.path.exists(path):
				return path
	return None


def ensure_sdk():
	"""Run inside the SDK's environment, creating it first if needed."""
	try:
		import open_gopro  # noqa: F401
		return
	except ImportError:
		pass
	venv_python = os.path.join(VENV, 'bin', 'python')
	if os.path.realpath(sys.executable) == os.path.realpath(venv_python):
		sys.exit('GoPro\'s SDK is missing from {}: delete that folder and run this again.'.format(VENV))
	if not os.path.exists(venv_python):
		py = find_python()
		if not py:
			sys.exit('GoPro\'s SDK needs Python 3.11, 3.12 or 3.13. Install one: brew install python@3.13')
		answer = input('Install GoPro\'s SDK ({}, from PyPI) into {}? [y/N] '.format(SDK, VENV)).strip().lower()
		if not answer.startswith('y'):
			sys.exit('Not installed.')
		subprocess.check_call([py, '-m', 'venv', VENV])
		subprocess.check_call([venv_python, '-m', 'pip', 'install', '--quiet', '--upgrade', 'pip', SDK])
	os.execv(venv_python, [venv_python] + sys.argv)


def describe(error):
	"""An error the SDK returns, readable even when its message is empty (timeouts)."""
	text = str(error).strip()
	if isinstance(error, TimeoutError) or type(error).__name__ == 'ResponseTimeout':
		return 'no answer in time' + (' ({})'.format(text) if text else '')
	return '{}{}'.format(type(error).__name__, ': ' + text if text else '')


FLAGS = (('OPEN', 'open'), ('AUTHENTICATED', 'needs a password'), ('CONFIGURED', 'known to the camera'),
		 ('BEST_SSID', 'best'), ('ASSOCIATED', 'connected'), ('UNSUPPORTED_TYPE', 'UNSUPPORTED by the camera'))


def _flags(value):
	from open_gopro.models import proto
	return ', '.join(text for name, text in FLAGS if value & getattr(proto.EnumScanEntryFlags, 'SCAN_FLAG_' + name))


async def _watch(gopro, action, command, label, done, timeout):
	"""Send command, then print each state the camera notifies until done or failed."""
	from open_gopro.domain.gopro_observable import GoproObserverDistinctInitial
	from open_gopro.models.constants import ActionId
	from open_gopro.models.constants.constants import FeatureId
	from open_gopro.models.proto import EnumResultGeneric
	from open_gopro.models.types import ProtobufId
	async with GoproObserverDistinctInitial(gopro=gopro, update=ProtobufId(FeatureId.NETWORK_MANAGEMENT, action),
											register_command=command) as obs:
		if obs.initial_response.result != EnumResultGeneric.RESULT_SUCCESS:
			raise RuntimeError('the camera refused to start {}'.format(label))
		try:
			async with asyncio.timeout(timeout):
				async for update in obs.observe():
					state = done(update)
					if state is not None:
						return update, state
		except TimeoutError:
			raise RuntimeError('{}: no answer from the camera in {} s'.format(label, timeout))


async def join_wifi(gopro, ssid, password):
	"""The SDK's access_point.connect, step by step and saying what goes wrong:
	it waits silently for one success state and misses every failure."""
	from open_gopro.models import proto
	from open_gopro.models.constants import ActionId, Toggle
	E = proto.EnumProvisioning
	# A camera already set up for a network keeps trying to reach it, which can
	# stall a scan: stop that while setting it up (configure turns it back on).
	try:
		await gopro.ble_command.cohn_set_setting(mode=Toggle.DISABLE)
		await gopro.ble_command.release_network()
	except Exception as e:
		print('  (could not pause its network connection: {})'.format(describe(e)), flush=True)

	entries = None
	for attempt in range(1, 4):
		print('Scanning for Wi-Fi networks (attempt {})...'.format(attempt), flush=True)

		def scanned(n):
			print('  scan: {}'.format(proto.EnumScanning.Name(n.scanning_state)), flush=True)
			if n.scanning_state == proto.EnumScanning.SCANNING_SUCCESS:
				return 'ok'
			if n.scanning_state in (proto.EnumScanning.SCANNING_ABORTED_BY_SYSTEM,
									proto.EnumScanning.SCANNING_CANCELLED_BY_USER):
				return 'aborted'
			return None
		try:
			update, state = await _watch(gopro, ActionId.NOTIF_START_SCAN, gopro.ble_command.scan_wifi_networks(),
										 'the Wi-Fi scan', scanned, 30)
		except RuntimeError as e:
			print('  {}'.format(e), flush=True)
			continue
		if state == 'ok':
			entries = (await gopro.ble_command.get_ap_entries(scan_id=update.scan_id)).data.entries
			break
	if entries is None:
		raise RuntimeError('the camera could not scan for Wi-Fi networks')

	match = [e for e in entries if e.ssid == ssid]
	if not match:
		raise RuntimeError('the camera does not see {}. It sees: {}'.format(
			ssid, ', '.join(sorted({e.ssid for e in entries if e.ssid})) or 'nothing'))
	for e in match:
		print('  {}: {} MHz, {} bar(s), {}'.format(e.ssid, e.signal_frequency_mhz, e.signal_strength_bars,
												   _flags(e.scan_entry_flags)), flush=True)
	if all(e.scan_entry_flags & proto.EnumScanEntryFlags.SCAN_FLAG_UNSUPPORTED_TYPE for e in match):
		raise RuntimeError('the camera does not support the security type of {} (WPA3 only?)'.format(ssid))

	print('Joining {} (up to a minute)...'.format(ssid), flush=True)
	errors = {E.PROVISIONING_ERROR_PASSWORD_AUTH: 'wrong Wi-Fi password',
			  E.PROVISIONING_ERROR_FAILED_TO_ASSOCIATE: 'could not associate with the access point',
			  E.PROVISIONING_ERROR_EULA_BLOCKING: 'the network has a sign-in page',
			  E.PROVISIONING_ERROR_NO_INTERNET: 'the network has no internet access',
			  E.PROVISIONING_ERROR_UNSUPPORTED_TYPE: 'unsupported network type',
			  E.PROVISIONING_ABORTED_BY_SYSTEM: 'aborted by the camera',
			  E.PROVISIONING_CANCELLED_BY_USER: 'cancelled on the camera'}

	def provisioned(n):
		print('  join: {}'.format(E.Name(n.provisioning_state)), flush=True)
		if n.provisioning_state in (E.PROVISIONING_SUCCESS_NEW_AP, E.PROVISIONING_SUCCESS_OLD_AP):
			return 'ok'
		if n.provisioning_state in errors:
			raise RuntimeError('the camera could not join {}: {}'.format(ssid, errors[n.provisioning_state]))
		return None
	# Always with the password, so a wrong one saved earlier is replaced.
	await _watch(gopro, ActionId.NOTIF_PROVIS_STATE,
				 gopro.ble_command.request_wifi_connect_new(ssid=ssid, password=password),
				 'joining {}'.format(ssid), provisioned, 60)
	print('  joined {}.'.format(ssid), flush=True)
	try:
		await gopro.ble_command.cohn_set_setting(mode=Toggle.ENABLE)
	except Exception as e:
		print('  (could not turn its network connection back on: {})'.format(describe(e)), flush=True)


async def provision(args, wifi_password, progress):
	from open_gopro import WirelessGoPro
	from returns.pipeline import is_successful
	os.makedirs(CERTS, exist_ok=True)
	db = os.path.join(CERTS, 'cohn_db.json')
	print('Looking for the GoPro over Bluetooth (wake it up)...', flush=True)
	async with WirelessGoPro(target=args.identifier, interfaces={WirelessGoPro.Interface.BLE}, cohn_db=db) as gopro:
		progress['opened'] = True
		if args.force or not await gopro.cohn.is_configured:
			if not args.ssid:
				raise RuntimeError('this GoPro is not set up from this Mac yet: give --ssid (the Wi-Fi network)')
			await join_wifi(gopro, args.ssid, wifi_password)
			print('Creating its certificate and waiting for its address (up to a minute)...', flush=True)
			result = await gopro.cohn.configure(force_reprovision=True)
			if not is_successful(result):
				raise RuntimeError('the camera did not come up on {}: {}. Check the Wi-Fi password, that the '
								   'network has no sign-in page, and that the camera shows it is connected.'.format(
									   args.ssid, describe(result.failure())))
		else:
			print('Already on a network; reading its address and password (--force to set it up again).')
		creds = gopro.cohn.credentials
		if not creds or not creds.ip_address or not creds.password:
			raise RuntimeError('the camera gave no address or password; try again with --force')
		cert = os.path.join(CERTS, 'gopro-{}.crt'.format(gopro.identifier))
		with open(cert, 'w') as f:
			f.write(creds.certificate or '')
		return {'identifier': gopro.identifier, 'ip': creds.ip_address, 'username': creds.username or 'gopro',
				'password': creds.password, 'certificate': cert}


def add_to_controller(url, cam, args):
	body = {'address': 'https://' + cam['ip'], 'username': cam['username'], 'password': cam['password'],
			'name': args.name or 'GoPro {}'.format(cam['identifier']), 'letter': args.letter or ''}
	req = urllib.request.Request(url.rstrip('/') + '/api/cameras/addgopro', json.dumps(body).encode(),
								 {'Content-Type': 'application/json'}, method='POST')
	try:
		with urllib.request.urlopen(req, timeout=5) as r:
			json.load(r)
		print('Added to the controller at {}.'.format(url))
		return True
	except Exception as e:   # not running, or already in the list
		detail = getattr(e, 'read', lambda: b'')()
		print('Could not add it to the controller at {} ({}{}).'.format(
			url, e, ': ' + detail.decode('utf-8', 'replace') if detail else ''))
		print('Add it in the panel (Add GoPro), with:\n  address  {}\n  password {}'.format(cam['ip'], cam['password']))
		return False


def main():
	ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
	ap.add_argument('--ssid', help='the Wi-Fi network the GoPro joins (the iPhones\' network)')
	ap.add_argument('--wifi-password', help='its password (asked for if not given)')
	ap.add_argument('--identifier', help='last 4 digits of the GoPro\'s serial number, with several around')
	ap.add_argument('--name', help='name in the panel (default: GoPro <identifier>)')
	ap.add_argument('--letter', help='camera letter in the panel (e.g. G)')
	ap.add_argument('--controller', default='http://localhost:9980', help='running LUCam (default %(default)s)')
	ap.add_argument('--force', action='store_true', help='set it up again even if it is already on a network')
	ap.add_argument('--debug', action='store_true', help='show what GoPro\'s SDK does, step by step')
	args = ap.parse_args()
	if args.debug:
		import logging
		logging.basicConfig(level=logging.INFO, format='  %(name)s: %(message)s')
	# The SDK refuses to start unless LANG is US English (its Mac Wi-Fi driver parses
	# command output). Setup goes over Bluetooth only, so an English LANG is harmless.
	os.environ['LANG'] = os.environ['LC_ALL'] = 'en_US.UTF-8'
	ensure_sdk()
	if not args.ssid and args.force:
		ap.error('--force needs --ssid')
	wifi_password = ''
	if args.ssid:
		wifi_password = args.wifi_password or getpass.getpass('Password of {}: '.format(args.ssid))
	attempts, cam, failed = 3, None, None
	for attempt in range(1, attempts + 1):
		progress = {'opened': False}
		try:
			cam = asyncio.run(provision(args, wifi_password, progress))
			break
		except Exception as e:
			# GoPro's SDK sometimes mixes up two answers while opening the Bluetooth
			# link, then stays confused: start again from scratch, after a pause.
			if progress['opened'] or attempt == attempts:
				failed = e
				break
			print('  the Bluetooth link did not open ({}); trying again in 10 s ({}/{})...'.format(
				describe(e), attempt + 1, attempts), flush=True)
			import time
			time.sleep(10)
	if cam is None:
		e = failed
		if args.debug:
			import traceback
			traceback.print_exception(e)
		e = describe(e) if not str(e).strip() else e
		hint = ''
		if 'turned off' in str(e) or 'not authorized' in str(e):
			hint = ('\nmacOS keeps Bluetooth from this terminal app (or Bluetooth is off): System Settings > '
					'Privacy & Security > Bluetooth, allow the terminal app you run this from, quit it and open it again.')
		sys.exit('GoPro setup failed: {}{}'.format(e, hint))
	print('GoPro {} is on the network at {} (user {}, certificate {}).'.format(
		cam['identifier'], cam['ip'], cam['username'], cam['certificate']))
	add_to_controller(args.controller, cam, args)


if __name__ == '__main__':
	main()
