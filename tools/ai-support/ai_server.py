#!/usr/bin/env python3
"""USB/gamepad worker plus headless BluFi. No new TCP port or motion path."""
import argparse
import asyncio
import grp
import json
import os
from pathlib import Path
import signal
import threading
import time
from gi.repository import GLib
from server import Bluetooth, Handler, Server
from usb_role import USBRole
from usb_prepare import StartupUSB
from blufi import SetupManager
from audio_caps import capture_devices
from provisioning import wifi_device_status


AUDIO_CACHE_TTL_S = 2.0


class HardwareHandler(Handler):
    def do_GET(self):
        if self.path == '/input':
            self.respond(200, {'input': self.server.manager.input_snapshot()})
        elif self.path == '/network':
            self.respond(200, wifi_device_status())
        elif self.path == '/serial-number':
            # The cockpit proxies /status, so keep the serial on a separate
            # route on the local Unix socket.
            self.respond(200, {'serial_number': self.server.manager.setup.peripheral.serial_number})
        else:
            super().do_GET()


class Hardware:
    def __init__(self, identity, app_root=None):
        self.setup = SetupManager(identity, app_root=app_root)
        self.usb = USBRole()
        self.startup_usb = StartupUSB(self.usb)
        self._audio_lock = threading.Lock()
        self._audio_cache_at = 0.0
        self._audio_cache = []
        self.gamepad = None
        self.gamepad_error = ''
        # A failed Bluetooth controller must not take down USB/Wi-Fi recovery.
        try:
            self.gamepad = Bluetooth()
        except Exception as exc:
            self.gamepad_error = type(exc).__name__

    def _cached_audio_inputs(self):
        now = time.monotonic()
        with self._audio_lock:
            if now - self._audio_cache_at < AUDIO_CACHE_TTL_S:
                return [dict(item) for item in self._audio_cache]
        devices = capture_devices()
        with self._audio_lock:
            self._audio_cache = devices
            self._audio_cache_at = time.monotonic()
            return [dict(item) for item in devices]

    def input_snapshot(self):
        if self.gamepad is None:
            return dict(connected=False, devices=[])
        if hasattr(self.gamepad, 'input_snapshot'):
            return self.gamepad.input_snapshot()
        return self.gamepad.snapshot()['input']

    def snapshot(self):
        if self.gamepad is not None:
            data = self.gamepad.snapshot()
        else:
            data = dict(bluetooth=dict(available=False, devices=[], error=self.gamepad_error),
                        input=dict(connected=False, devices=[]), usb=self.usb.status())
        return dict(data, provisioning=self.setup.snapshot(), audio_inputs=self._cached_audio_inputs())

    def dispatch(self, action, body):
        if action == 'provision':
            if set(body) != {'enabled'}:
                raise ValueError('Expected only enabled.')
            self.setup.request(body['enabled'])
        elif action == 'prepare-usb':
            if body:
                raise ValueError('USB startup preparation takes no parameters.')
            self.startup_usb.verify()
        elif action == 'usb':
            self.usb.set_host(body.get('host'))
        elif self.gamepad is not None:
            self.gamepad.dispatch(action, body)
        else:
            raise ValueError('Bluetooth controller unavailable.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--socket', required=True)
    parser.add_argument('--device-id', required=True)
    parser.add_argument('--app-root', required=True)
    args = parser.parse_args()
    path = Path(args.socket)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    hardware = Hardware(args.device_id, args.app_root)
    loop = asyncio.new_event_loop()
    def provision():
        asyncio.set_event_loop(loop)
        loop.run_until_complete(hardware.setup.run())
        loop.close()
    thread = threading.Thread(target=provision, name='blufi', daemon=True)
    thread.start()
    glib = GLib.MainLoop()
    def stop(*_):
        hardware.setup.closing = True
        glib.quit()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, stop)
    try:
        with Server(str(path), HardwareHandler) as server:
            server.manager = hardware
            os.chown(path, 0, grp.getgrnam('arduino').gr_gid)
            os.chmod(path, 0o660)
            http = threading.Thread(target=server.serve_forever, daemon=True)
            http.start()
            try:
                glib.run()
            finally:
                server.shutdown()
                http.join(2)
    finally:
        hardware.setup.closing = True
        thread.join(12)
        path.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
