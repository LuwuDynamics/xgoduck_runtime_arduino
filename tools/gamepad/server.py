#!/usr/bin/env python3
"""Board Bluetooth/gamepad worker. Local Unix socket, no TCP listener."""
import argparse
import grp
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import socketserver
import threading
import time
import dbus
import dbus.service
from dbus.mainloop.glib import DBusGMainLoop
from gi.repository import GLib
from input_reader import InputReader
from unitree_remote import UnitreeRemote
from usb_role import USBRole

BLUEZ = 'org.bluez'
PROPS = 'org.freedesktop.DBus.Properties'
DEVICE = 'org.bluez.Device1'
ADAPTER = 'org.bluez.Adapter1'
AGENT = 'org.bluez.Agent1'


HID_UUIDS = {
    '00001124-0000-1000-8000-00805f9b34fb',
    '00001812-0000-1000-8000-00805f9b34fb',
}
CONTROLLER_NAMES = (
    'xbox', 'gamepad', 'controller', 'joy-con', 'joycon', '8bitdo',
    'dualsense', 'dualshock', 'gamesir', 'flydigi', 'gulikit',
    'beitong', 'sn30', 'sf30', 'wireless pad',
)
NON_GAMEPAD_NAMES = ('keyboard', 'mouse', 'trackpad', 'touchpad', 'stylus', 'pencil')
MAC_RE = re.compile(r'^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$')


def _log(message):
    print(f'[gamepad-bt] {message}', flush=True)


def clear_bluez_cache(adapter_addr, device_addr, root=Path('/var/lib/bluetooth')):
    if not adapter_addr or not device_addr:
        return False
    adapter = str(adapter_addr).upper()
    device = str(device_addr).upper()
    if not (MAC_RE.fullmatch(adapter) and MAC_RE.fullmatch(device)):
        return False
    cache_file = Path(root) / adapter / 'cache' / device
    try:
        cache_file.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def is_unitree_remote(p):
    return str(p.get('Name', p.get('Alias', ''))).lower().startswith('unitree-')


def candidate(p):
    if is_unitree_remote(p):
        return True
    name = str(p.get('Name', p.get('Alias', ''))).lower()
    icon = str(p.get('Icon', '')).lower()
    appearance = int(p.get('Appearance', 0))
    cls = int(p.get('Class', 0))
    if (icon in ('input-keyboard', 'input-mouse', 'input-tablet')
            or appearance in (0x3c1, 0x3c2)
            or (cls & 0x1f00 == 0x500 and (cls & 0xc0) != 0 and (cls & 0x3c) not in (4, 8))
            or any(bad in name for bad in NON_GAMEPAD_NAMES)):
        return False
    uuids = {str(u).lower() for u in p.get('UUIDs', ())}
    return (icon == 'input-gaming'
            or appearance in (0x3c0, 0x3c3, 0x3c4)
            or (cls & 0x1f00 == 0x500 and (cls & 0x3c) in (4, 8, 12))
            or bool(uuids & HID_UUIDS)
            or any(s in name for s in CONTROLLER_NAMES))


class Rejected(dbus.DBusException):
    _dbus_error_name = 'org.bluez.Error.Rejected'


class Agent(dbus.service.Object):
    def __init__(self, manager):
        super().__init__(manager.bus, '/duck/gamepad/agent')
        self.manager = manager

    def check(self, device):
        if str(device) != self.manager.pending:
            raise Rejected('Select this controller in the Duck page first.')

    @dbus.service.method(AGENT, in_signature='ou', out_signature='')
    def RequestConfirmation(self, device, passkey):
        self.check(device)

    @dbus.service.method(AGENT, in_signature='o', out_signature='')
    def RequestAuthorization(self, device):
        self.check(device)

    @dbus.service.method(AGENT, in_signature='os', out_signature='')
    def AuthorizeService(self, device, uuid):
        self.check(device)
        if str(uuid).lower() not in HID_UUIDS:
            raise Rejected('Only gamepad HID services are allowed.')

    @dbus.service.method(AGENT, in_signature='o', out_signature='s')
    def RequestPinCode(self, device):
        raise Rejected('PIN-based controllers are not supported.')

    @dbus.service.method(AGENT, in_signature='o', out_signature='u')
    def RequestPasskey(self, device):
        raise Rejected('Passkey-based controllers are not supported.')

    @dbus.service.method(AGENT, in_signature='', out_signature='')
    def Cancel(self):
        pass

    @dbus.service.method(AGENT, in_signature='', out_signature='')
    def Release(self):
        pass


class Bluetooth:
    def __init__(self):
        self.lock = threading.RLock()
        self.state = {'available': False, 'devices': [], 'error': '', 'busy': False}
        self.pending = None
        self.adapter = None
        self.adapter_address = ''
        self.paths = {}
        self._seen_connected = {}
        self._boot_connect_at = time.monotonic() + 5.
        self._boot_connect_until = time.monotonic() + 45.
        self.scan_until = 0
        self.reader = InputReader()
        self.unitree = UnitreeRemote()
        self.remote_selected = False
        self.usb = USBRole()
        DBusGMainLoop(set_as_default=True)
        self.bus = dbus.SystemBus()
        self.agent = Agent(self)
        dbus.Interface(self.bus.get_object(BLUEZ, '/org/bluez'), 'org.bluez.AgentManager1').RegisterAgent(
            '/duck/gamepad/agent', 'NoInputNoOutput')
        self.refresh()
        GLib.timeout_add(750, self.refresh)

    def input_snapshot(self):
        with self.lock:
            hid, remote = self.reader.snapshot(), self.unitree.snapshot()
            devices = [dict(d, selected=d['selected'] and not self.remote_selected) for d in hid['devices']]
            if remote.get('connected'):
                devices.append(dict(path=remote['path'], name=remote['name'], selected=self.remote_selected))
            data = dict(remote if self.remote_selected else hid)
            data['devices'] = devices
            address = data.pop('_bt_address', '')
            data['auto_enable'] = bool(
                address and data.get('connected') and len(devices) == 1
                and self.state.get('available') and not self.state.get('busy')
                and any(d['kind'] == 'gamepad' and d['connected'] and d['paired'] and d['trusted']
                        and d['address'].upper() == address for d in self.state['devices']))
            return data

    def snapshot(self):
        with self.lock:
            return dict(bluetooth=dict(self.state), input=self.input_snapshot(), usb=self.usb.status())

    def refresh(self):
        try:
            objects = dbus.Interface(self.bus.get_object(BLUEZ, '/'),
                'org.freedesktop.DBus.ObjectManager').GetManagedObjects(timeout=3)
            adapters = [(str(p), v[ADAPTER]) for p, v in objects.items() if ADAPTER in v]
            self.adapter = adapters[0][0] if adapters else None
            devices, paths = [], {}
            remote = self.unitree.snapshot()
            for path, interfaces in objects.items():
                p = interfaces.get(DEVICE)
                if not p or not candidate(p):
                    continue
                addr = str(p['Address'])
                name = str(p.get('Name', p.get('Alias', addr)))
                connected = (bool(remote.get('connected')) if is_unitree_remote(p) and addr == remote.get('address')
                             else bool(p.get('Connected')) and not is_unitree_remote(p))
                prev = self._seen_connected.get(addr)
                if prev is None:
                    if connected:
                        _log(f'connected {addr} ({name})')
                elif prev != connected:
                    _log(f'{"connected" if connected else "disconnected"} {addr} ({name})')
                self._seen_connected[addr] = connected
                paths[addr] = str(path)
                devices.append(dict(address=addr, name=name,
                    paired=bool(p.get('Paired')), connected=connected,
                    kind='unitree_ble' if is_unitree_remote(p) else 'gamepad',
                    connect_supported=True,
                    trusted=bool(p.get('Trusted')), rssi=int(p['RSSI']) if 'RSSI' in p else None))
            for stale in set(self._seen_connected) - set(paths):
                if self._seen_connected.pop(stale, False):
                    _log(f'disconnected {stale} (removed)')
            self.paths = paths
            a = adapters[0][1] if adapters else {}
            self.adapter_address = str(a.get('Address', '')).upper()
            with self.lock:
                self.state.update(available=bool(adapters), powered=bool(a.get('Powered')),
                    discovering=bool(a.get('Discovering')), devices=devices,
                    scan_remaining=max(0, round(self.scan_until-time.monotonic())))
                if self.remote_selected and remote.get('error'):
                    self.state['error'] = remote['error']
            if self.scan_until and time.monotonic() >= self.scan_until:
                self.stop_scan()
            self._boot_reconnect(devices)
        except Exception as e:
            with self.lock:
                self.state.update(available=False, error=str(e))
        return True

    def _boot_reconnect(self, devices):
        # Give controller-initiated reconnects priority. Never pair, trust,
        # scan, or guess between several remembered controllers at startup.
        now = time.monotonic()
        if now >= self._boot_connect_until:
            return
        if any(d['connected'] for d in devices) or self.reader.snapshot().get('connected'):
            self._boot_connect_until = 0
            return
        if (now < self._boot_connect_at or self.state['busy'] or self.state['discovering']
                or not self.state['powered']):
            return
        pads = [d for d in devices if d['kind'] == 'gamepad' and d['paired'] and d['trusted']]
        if len(pads) != 1:
            return
        self._boot_connect_at = now + 15.
        path = self.paths[pads[0]['address']]
        # Asynchronous BlueZ call on the GLib owner thread. An offline pad
        # is normal and must not block the manual controls or raise a UI error.
        try:
            dbus.Interface(self.bus.get_object(BLUEZ, path), DEVICE).Connect(
                reply_handler=lambda: None, error_handler=lambda error: None, timeout=8)
        except dbus.DBusException:
            pass

    def stop_scan(self):
        if self.scan_until and self.adapter:
            self.scan_until = 0
            try:
                dbus.Interface(self.bus.get_object(BLUEZ, self.adapter), ADAPTER).StopDiscovery(timeout=3)
            except dbus.DBusException:
                pass

    def finish(self, error=None):
        with self.lock:
            op = self.state.get('operation', '')
            self.state.update(busy=False, operation='', error=str(error) if error else '')
        if error:
            _log(f'{op or "op"} failed: {error}')
        elif op:
            _log(f'{op} ok')
        self.pending = None
        self.refresh()

    def dispatch(self, action, body):
        # All D-Bus calls run on GLib's owner thread, including async pairing replies.
        result, done = {}, threading.Event()
        def call():
            if self.state['busy'] and action != 'select':
                result['error'] = 'A Bluetooth operation is already in progress.'
                done.set()
                return False
            try:
                self.action(action, body)
                result['ok'] = True
            except Exception as e:
                result['error'] = str(e)
                self.finish(e)
            finally:
                done.set()
            return False
        GLib.idle_add(call)
        if not done.wait(8):
            raise ValueError('Bluetooth is busy. Check status before retrying.')
        if 'error' in result:
            raise ValueError(result['error'])

    def action(self, action, body):
        if action == 'usb':
            self.usb.set_host(body.get('host'))
            return
        self._boot_connect_until = 0
        if action == 'select':
            path = body.get('path')
            remote = self.unitree.snapshot()
            if remote.get('connected') and path == remote.get('path'):
                self.remote_selected = True
            else:
                self.reader.select(path)
                self.remote_selected = False
            self.state['error'] = ''
            return
        if self.state['busy']:
            raise ValueError('A Bluetooth operation is already in progress.')
        if not self.adapter:
            raise ValueError('No Bluetooth adapter found.')
        obj = self.bus.get_object(BLUEZ, self.adapter)
        if action == 'scan':
            dbus.Interface(obj, PROPS).Set(ADAPTER, 'Powered', dbus.Boolean(True), timeout=3)
            self.state['error'] = ''
            if not self.scan_until:
                iface = dbus.Interface(obj, ADAPTER)
                iface.SetDiscoveryFilter({'Transport': dbus.String('auto')}, timeout=3)
                iface.StartDiscovery(timeout=3)
            self.scan_until = time.monotonic() + 30
            self.refresh()
            return
        if action == 'stop-scan':
            self.stop_scan()
            self.refresh()
            return
        if action not in ('connect', 'disconnect', 'forget'):
            raise ValueError('Unknown operation.')
        address = body.get('address', '')
        if not isinstance(address, str) or not re.fullmatch(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}', address):
            raise ValueError('Invalid Bluetooth address.')
        path = self.paths.get(address.upper())
        if not path:
            raise ValueError('Controller not found. Scan again.')
        dev = self.bus.get_object(BLUEZ, path)
        iface, props = dbus.Interface(dev, DEVICE), dbus.Interface(dev, PROPS)
        properties = props.GetAll(DEVICE, timeout=3)
        if is_unitree_remote(properties) and action in ('connect', 'disconnect', 'forget'):
            if action == 'connect':
                self.stop_scan()
                self.state.update(busy=True, operation=action, error='')
                _log(f'connect_ble {address.upper()}')
                def ready(error):
                    def finish_remote():
                        if not error:
                            self.remote_selected = True
                        self.finish(error)
                        return False
                    GLib.idle_add(finish_remote)
                self.unitree.connect(address.upper(), str(properties.get('Name', address)),
                                     self.adapter.rsplit('/',1)[-1], ready)
                return
            self.unitree.disconnect()
            if action == 'disconnect':
                self.finish()
                return
        self.state.update(busy=True, operation=action, error='')
        _log(f'{action} {address.upper()}')
        if action == 'disconnect':
            iface.Disconnect(reply_handler=lambda: self.finish(), error_handler=self.finish, timeout=15)
        elif action == 'forget':
            target_addr = address.upper()
            def forgotten():
                clear_bluez_cache(self.adapter_address, target_addr)
                self.finish()
            dbus.Interface(obj, ADAPTER).RemoveDevice(path, reply_handler=forgotten,
                                                       error_handler=self.finish, timeout=15)
        else:
            self.stop_scan()
            self.pending = path
            def connected():
                # An explicit HID connection leaves the old BLE source.
                self.remote_selected = False
                self.finish()
            def connect():
                try:
                    props.Set(DEVICE, 'Trusted', dbus.Boolean(True), timeout=3)
                    iface.Connect(reply_handler=connected, error_handler=self.finish, timeout=20)
                except Exception as e:
                    self.finish(e)
            if bool(props.Get(DEVICE, 'Paired', timeout=3)):
                connect()
            else:
                clear_bluez_cache(self.adapter_address, address.upper())
                iface.Pair(reply_handler=connect, error_handler=self.finish, timeout=50)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, code, body):
        raw = json.dumps(body).encode()
        try:
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == '/status':
            self.respond(200, self.server.manager.snapshot())
        elif self.path == '/input':
            self.respond(200, {'input': self.server.manager.input_snapshot()})
        else:
            self.respond(404, {'error': 'Not found'})

    def do_POST(self):
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if not 0 <= length <= 4096:
                raise ValueError('Request too large.')
            body = json.loads(self.rfile.read(length) or b'{}')
            if not isinstance(body, dict):
                raise ValueError('Expected an object.')
            self.server.manager.dispatch(self.path.lstrip('/'), body)
            self.respond(200, self.server.manager.snapshot())
        except (BrokenPipeError, ConnectionResetError):
            pass
        except (ValueError, TypeError) as e:
            self.respond(400, {'error': str(e)})


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--socket', required=True)
    args = p.parse_args()
    path = Path(args.socket)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    manager = Bluetooth()
    with Server(str(path), Handler) as server:
        server.manager = manager
        os.chown(path, 0, grp.getgrnam('arduino').gr_gid)
        os.chmod(path, 0o660)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        GLib.MainLoop().run()


if __name__ == '__main__':
    main()
