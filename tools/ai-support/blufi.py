"""BlueZ GATT peripheral for provisioning only; never accepts motion commands."""
import asyncio
import contextlib
import ctypes
import os
import socket
import struct
import threading
import time
from pathlib import Path
from dbus_next import BusType, DBusError
from dbus_next.aio import MessageBus
from dbus_next.service import ServiceInterface, method, dbus_property, PropertyAccess
from provisioning import Session, Wifi, identity_bytes, read_board_serial_number, run_command

BLUEZ = 'org.bluez'
ADAPTER = '/org/bluez/hci0'
ROOT = '/org/luwu/xgoduck/setup'
SERVICE = ROOT + '/service0'
AD = ROOT + '/advertisement0'
UUID = '0000{}-0000-1000-8000-00805f9b34fb'
READ = PropertyAccess.READ
WRITE = PropertyAccess.WRITE

AF_BLUETOOTH = 31
BTPROTO_HCI = 1
HCI_DEV_NONE = 0xFFFF
HCI_CHANNEL_CONTROL = 3
MGMT_EV_CMD_COMPLETE = 0x0001
MGMT_EV_CMD_STATUS = 0x0002
MGMT_OP_READ_ADV_FEATURES = 0x003D
MGMT_OP_REMOVE_ADVERTISING = 0x003F
MGMT_OP_ADD_EXT_ADV_PARAMS = 0x0054
MGMT_OP_ADD_EXT_ADV_DATA = 0x0055
MGMT_ADV_FLAG_CONNECTABLE = 1 << 0
MGMT_ADV_FLAG_DISCOV = 1 << 1
MGMT_ADV_PARAM_INTERVALS = 1 << 14
MGMT_ADV_PREFERRED_INSTANCE = 1


def build_adv_data(name, service_uuid16=0xFFFF):
    """Build legacy ADV_IND payload containing both 16-bit Service UUID and Local Name.

    BlueZ's D-Bus LEAdvertisement1 forces LocalName into SCAN_RSP, which causes
    macOS Web Bluetooth choosers to show 'Unknown or Unsupported Device' whenever
    a new RPA address is uncached. Putting Complete Local Name (0x09) directly in
    ADV_IND matches ESP32 firmware while staying within the 31-byte legacy limit
    (kernel adds 3-byte Flags, leaving 28 bytes).
    """
    encoded = name.encode('utf-8')
    svc = bytes([3, 0x03, service_uuid16 & 0xFF, (service_uuid16 >> 8) & 0xFF])
    max_name = 28 - len(svc) - 2
    if len(encoded) <= max_name:
        name_field = bytes([1 + len(encoded), 0x09]) + encoded
    else:
        short = encoded[:max_name]
        name_field = bytes([1 + len(short), 0x08]) + short
    return svc + name_field


def parse_adv_features(payload):
    if len(payload) < 8:
        raise OSError('Truncated MGMT read_adv_features response.')
    supported_flags, max_adv_len, max_scan_len, max_instances, num_instances = struct.unpack_from('<IBBBB', payload, 0)
    instances = list(payload[8:8 + num_instances])
    return dict(
        supported_flags=supported_flags,
        max_adv_len=max_adv_len,
        max_scan_len=max_scan_len,
        max_instances=max_instances,
        instances=instances,
    )


class MgmtAdvertisement:
    """Register legacy ADV_IND with Complete Local Name via Linux kernel BT MGMT."""
    def __init__(self, name, hci_index=0, preferred_instance=MGMT_ADV_PREFERRED_INSTANCE):
        self.name = name
        self.hci_index = int(hci_index)
        self.preferred_instance = int(preferred_instance)
        self.instance = None
        self._sock = None
        self._lock = threading.Lock()

    def _open_socket(self):
        sock = socket.socket(AF_BLUETOOTH, socket.SOCK_RAW, BTPROTO_HCI)
        try:
            libc = ctypes.CDLL('libc.so.6', use_errno=True)
            addr = struct.pack('<HHH', AF_BLUETOOTH, HCI_DEV_NONE, HCI_CHANNEL_CONTROL)
            if libc.bind(sock.fileno(), addr, len(addr)) != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err))
            sock.settimeout(2.0)
            return sock
        except Exception:
            sock.close()
            raise

    def _cmd(self, opcode, payload=b''):
        if self._sock is None:
            raise OSError('MGMT socket is closed.')
        self._sock.send(struct.pack('<HHH', opcode, self.hci_index, len(payload)) + payload)
        deadline = time.monotonic() + 2.5
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f'MGMT opcode 0x{opcode:04x} timed out.')
            self._sock.settimeout(remaining)
            pkt = self._sock.recv(1024)
            if len(pkt) < 9:
                continue
            ev, idx, plen = struct.unpack_from('<HHH', pkt, 0)
            if idx != self.hci_index or ev not in (MGMT_EV_CMD_COMPLETE, MGMT_EV_CMD_STATUS):
                continue
            cmd_op, status = struct.unpack_from('<HB', pkt, 6)
            if cmd_op == opcode:
                return status, pkt[9:6 + plen]

    def start(self):
        with self._lock:
            self._close_unlocked()
            self._sock = self._open_socket()
            try:
                st, feat_raw = self._cmd(MGMT_OP_READ_ADV_FEATURES)
                if st != 0:
                    raise OSError(f'MGMT read_adv_features failed: status={st}')
                feat = parse_adv_features(feat_raw)
                required = MGMT_ADV_FLAG_CONNECTABLE | MGMT_ADV_FLAG_DISCOV
                if feat['max_instances'] < 1 or (feat['supported_flags'] & required) != required:
                    raise OSError('Controller lacks required MGMT advertising capabilities.')
                instance = min(self.preferred_instance, feat['max_instances'])
                if instance in feat['instances']:
                    self._cmd(MGMT_OP_REMOVE_ADVERTISING, struct.pack('<B', instance))
                flags = required | MGMT_ADV_PARAM_INTERVALS
                # 32 * 0.625ms = 20ms, 64 * 0.625ms = 40ms (matches ESP32 BluFi).
                params = struct.pack('<BIHHIIb', instance, flags, 0, 0, 32, 64, 0x7F)
                st_p, _ = self._cmd(MGMT_OP_ADD_EXT_ADV_PARAMS, params)
                if st_p != 0:
                    raise OSError(f'MGMT add_ext_adv_params failed: status={st_p}')
                adv = build_adv_data(self.name)
                data = struct.pack('<BBB', instance, len(adv), 0) + adv
                st_d, _ = self._cmd(MGMT_OP_ADD_EXT_ADV_DATA, data)
                if st_d != 0:
                    with contextlib.suppress(Exception):
                        self._cmd(MGMT_OP_REMOVE_ADVERTISING, struct.pack('<B', instance))
                    raise OSError(f'MGMT add_ext_adv_data failed: status={st_d}')
                self.instance = instance
            except Exception:
                self._close_unlocked()
                raise

    def is_active(self):
        with self._lock:
            if self._sock is None or self.instance is None:
                return False
            try:
                st, feat_raw = self._cmd(MGMT_OP_READ_ADV_FEATURES)
                if st != 0:
                    return False
                return self.instance in parse_adv_features(feat_raw)['instances']
            except Exception:
                return False

    def stop(self):
        with self._lock:
            if self._sock is not None and self.instance is not None:
                with contextlib.suppress(Exception):
                    self._cmd(MGMT_OP_REMOVE_ADVERTISING, struct.pack('<B', self.instance))
            self.instance = None
            self._close_unlocked()

    def _close_unlocked(self):
        if self._sock is not None:
            with contextlib.suppress(Exception):
                self._sock.close()
            self._sock = None


async def close_bus(bus):
    if bus is None:
        return
    bus.disconnect()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(bus.wait_for_disconnect(), 2)
    # dbus-next 0.2.3 (Debian's version) shuts down but does not close these
    # descriptors. Explicitly release both after the event-loop reader is gone.
    for name in ('_stream', '_sock'):
        resource = getattr(bus, name, None)
        if resource is not None:
            resource.close()


class Advertisement(ServiceInterface):
    def __init__(self, name):
        super().__init__('org.bluez.LEAdvertisement1')
        self.local_name = name
        self.tx_power = None

    @dbus_property(access=READ)
    def Type(self) -> 's':
        return 'peripheral'

    @dbus_property(access=READ)
    def ServiceUUIDs(self) -> 'as':
        return [UUID.format('ffff')]

    @dbus_property(access=READ)
    def LocalName(self) -> 's':
        return self.local_name

    @dbus_property(access=READ)
    def MinInterval(self) -> 'u':
        return 20

    @dbus_property(access=READ)
    def MaxInterval(self) -> 'u':
        return 40

    @dbus_property(access=WRITE)
    def TxPower(self) -> 'n':
        return 0

    @TxPower.setter
    def TxPower(self, value: 'n'):
        self.tx_power = value

    @method()
    def Release(self):
        pass


class Service(ServiceInterface):
    def __init__(self):
        super().__init__('org.bluez.GattService1')

    @dbus_property(access=READ)
    def UUID(self) -> 's':
        return UUID.format('ffff')

    @dbus_property(access=READ)
    def Primary(self) -> 'b':
        return True


class Characteristic(ServiceInterface):
    def __init__(self, uuid, flags):
        super().__init__('org.bluez.GattCharacteristic1')
        self.uuid, self.flags = uuid, flags

    @dbus_property(access=READ)
    def UUID(self) -> 's':
        return self.uuid

    @dbus_property(access=READ)
    def Service(self) -> 'o':
        return SERVICE

    @dbus_property(access=READ)
    def Flags(self) -> 'as':
        return self.flags


class Notify(Characteristic):
    def __init__(self):
        super().__init__(UUID.format('ff02'), ['read', 'notify'])
        self.value = b''
        self.session = None

    @dbus_property(access=READ)
    def Value(self) -> 'ay':
        return self.value

    @method()
    def ReadValue(self, options: 'a{sv}') -> 'ay':
        return self.value

    @method()
    def StartNotify(self):
        # BlueZ invokes this when the first subscriber arrives. Fresh sequence
        # zero is required by the native Android/iOS BluFi libraries.
        if self.session.busy:
            raise DBusError('org.bluez.Error.InProgress', 'Wi-Fi configuration is still finishing.')
        for task in list(self.session.tasks):
            task.cancel()
        self.session.reset()
        self.session.notifying = True

    @method()
    def StopNotify(self):
        self.session.notifying = False
        self.session.phone_done.set()
        self.session.owner = None

    async def send(self, value):
        self.value = value
        self.emit_properties_changed({'Value': value})


class Write(Characteristic):
    def __init__(self, session):
        super().__init__(UUID.format('ff01'), ['write', 'write-without-response'])
        self.session = session

    @method()
    async def WriteValue(self, value: 'ay', options: 'a{sv}'):
        device = options.get('device')
        try:
            await self.session.feed(bytes(value), device.value if device else None)
        except (ValueError, UnicodeError):
            raise DBusError('org.bluez.Error.InvalidValueLength', 'Invalid BluFi packet.')


class DeviceName(Characteristic):
    """Read-only BluFi device name for clients whose OS hides GAP 0x1800 (e.g. macOS CoreBluetooth)."""
    def __init__(self, name):
        # Strictly read-only so iOS BlufiPlugin's property-based write/notify lookup skips it.
        super().__init__(UUID.format('ff03'), ['read'])
        self.value = name.encode('utf-8')

    @dbus_property(access=READ)
    def Value(self) -> 'ay':
        return self.value

    @method()
    def ReadValue(self, options: 'a{sv}') -> 'ay':
        offset_variant = options.get('offset')
        offset = int(offset_variant.value) if offset_variant is not None else 0
        if offset < 0 or offset > len(self.value):
            raise DBusError('org.bluez.Error.InvalidOffset', 'Invalid read offset.')
        return self.value[offset:]


class Peripheral:
    def __init__(self, identity, wifi, emit):
        self.name = 'XGO-Duck' + identity_bytes(identity).hex()[-4:].upper()
        self.identity, self.wifi, self.emit = identity, wifi, emit
        self.serial_number = read_board_serial_number()
        self.bus = self.adapter = self.session = None
        self.owner = None
        self.paths = []
        self.gatt_registered = self.ad_registered = self.mgmt_ad_registered = False
        self.mgmt_ad = None

    @property
    def busy(self):
        return bool(self.session and (self.session.busy or self.session.notifying))

    async def start(self):
        try:
            async with asyncio.timeout(8):
                self.bus = MessageBus(bus_type=BusType.SYSTEM)
                await self.bus.connect()
                dbus_intro = await self.bus.introspect('org.freedesktop.DBus', '/org/freedesktop/DBus')
                dbus = self.bus.get_proxy_object('org.freedesktop.DBus', '/org/freedesktop/DBus', dbus_intro)
                self.owner = await dbus.get_interface('org.freedesktop.DBus').call_get_name_owner(BLUEZ)
                intro = await self.bus.introspect(BLUEZ, ADAPTER)
                self.adapter = self.bus.get_proxy_object(BLUEZ, ADAPTER, intro)
                adapter = self.adapter.get_interface('org.bluez.Adapter1')
                await adapter.set_powered(True)
                await adapter.set_alias(self.name)  # GAP 0x2A00, used by Web Bluetooth.
                notify = Notify()
                self.session = Session(self.identity, self.wifi, notify.send, self.emit,
                                       serial_number=self.serial_number)
                notify.session = self.session
                for path, obj in [(SERVICE, Service()), (SERVICE + '/write', Write(self.session)),
                                  (SERVICE + '/notify', notify), (SERVICE + '/name', DeviceName(self.name))]:
                    self.bus.export(path, obj)
                    self.paths.append(path)
                await self.adapter.get_interface('org.bluez.GattManager1').call_register_application(ROOT, {})
                self.gatt_registered = True
                # Prefer kernel MGMT advertising on real system bus so Complete Local Name (0x09)
                # rides in ADV_IND (first-scan visibility on macOS Chrome even with Privacy=device).
                # Fall back to BlueZ D-Bus LEAdvertisement1 in private test buses or non-root envs.
                if not os.environ.get('DBUS_SYSTEM_BUS_ADDRESS'):
                    mgmt = MgmtAdvertisement(self.name)
                    try:
                        await asyncio.to_thread(mgmt.start)
                        self.mgmt_ad = mgmt
                        self.mgmt_ad_registered = True
                    except Exception:
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(mgmt.stop)
                if not self.mgmt_ad_registered:
                    self.bus.export(AD, Advertisement(self.name))
                    self.paths.append(AD)
                    await self.adapter.get_interface('org.bluez.LEAdvertisingManager1').call_register_advertisement(AD, {})
                    self.ad_registered = True
            return True
        except (Exception, asyncio.CancelledError):
            await self.stop()
            raise

    async def healthy(self):
        try:
            async with asyncio.timeout(3):
                if self.bus is None or not self.bus.connected:
                    return False
                # Detect daemon replacement even when another service is advertising.
                intro = await self.bus.introspect('org.freedesktop.DBus', '/org/freedesktop/DBus')
                dbus = self.bus.get_proxy_object('org.freedesktop.DBus', '/org/freedesktop/DBus', intro)
                owner = await dbus.get_interface('org.freedesktop.DBus').call_get_name_owner(BLUEZ)
                powered = await self.adapter.get_interface('org.bluez.Adapter1').get_powered()
                if self.mgmt_ad_registered:
                    active = self.mgmt_ad is not None and await asyncio.to_thread(self.mgmt_ad.is_active)
                    return owner == self.owner and powered and active
                manager = self.adapter.get_interface('org.bluez.LEAdvertisingManager1')
                return owner == self.owner and powered and await manager.get_active_instances() > 0
        except Exception:
            return False

    async def stop(self):
        if self.session is not None:
            await self.session.close()
        if self.mgmt_ad is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.to_thread(self.mgmt_ad.stop), 2)
            self.mgmt_ad = None
        self.mgmt_ad_registered = False
        if self.adapter is not None:
            for registered, interface, method_name, path in [
                (self.ad_registered, 'org.bluez.LEAdvertisingManager1', 'call_unregister_advertisement', AD),
                (self.gatt_registered, 'org.bluez.GattManager1', 'call_unregister_application', ROOT)]:
                if registered:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(getattr(self.adapter.get_interface(interface), method_name)(path), 2)
        if self.bus is not None:
            for path in self.paths:
                self.bus.unexport(path)
            await close_bus(self.bus)
        self.bus = self.adapter = self.session = None
        self.owner = None
        self.gatt_registered = self.ad_registered = False
        self.paths.clear()


WIFI_POLL_ACTIVE_S = 2.0
WIFI_POLL_IDLE_S = 10.0


class SetupManager:
    """Runs in an asyncio thread of the existing host hardware service."""
    def __init__(self, identity, wifi=None, peripheral=Peripheral, app_root=None,
                 default_file='/var/lib/arduino-app-cli/default.app', run=run_command,
                 poll_sleep_s=1.0, active_poll_s=WIFI_POLL_ACTIVE_S, idle_poll_s=WIFI_POLL_IDLE_S):
        self.wifi = wifi or Wifi()
        self.peripheral = peripheral(identity, self.wifi, self.event)
        self.lock = threading.Lock()
        self.desired, self.closing = True, False
        self.app_root = Path(app_root).resolve() if app_root else None
        self.default_file, self.run_command = Path(default_file), run
        self.poll_sleep_s = float(poll_sleep_s)
        self.active_poll_s = float(active_poll_s)
        self.idle_poll_s = float(idle_poll_s)
        self._network_due = 0.0
        self.app_seen, self.restarted, self.setup_completed = False, False, False
        self.state = dict(advertising=False, requested=True, name=self.peripheral.name,
                          device_id=identity.upper(), event='', event_id=0, error='',
                          network=dict(available=False, connected=False))

    def event(self, event, data):
        with self.lock:
            self.state.update(event=event, event_id=self.state['event_id'] + 1)
            if event == 'provisioned':
                self.setup_completed = True
                self._network_due = 0.0

    def snapshot(self):
        with self.lock:
            return dict(self.state, network=dict(self.state['network']))

    def request(self, enabled):
        if not isinstance(enabled, bool):
            raise ValueError('enabled must be boolean')
        with self.lock:
            self.desired = enabled
            self.app_seen = True
            self._network_due = 0.0
            self.state['requested'] = enabled

    async def recover_default_app(self):
        # The official daemon attempts default startup once. On a fresh/offline
        # boot, missing dependencies can fail before Python ever reaches us.
        # Retry only after successful phone provisioning, only our default App,
        # once, and never after a manual Stop of an App we already saw running.
        with self.lock:
            recover = self.setup_completed and not self.app_seen and not self.restarted
        if not recover or self.app_root is None:
            return
        try:
            default = Path(self.default_file.read_text().strip()).resolve()
        except (OSError, ValueError):
            return
        if default != self.app_root:
            return
        self.restarted = True
        await self.run_command(['systemctl', 'try-restart', 'arduino-app-cli.service'], timeout=8)

    async def run(self):
        retry_at = 0.
        try:
            while not self.closing:
                await self.recover_default_app()
                now = asyncio.get_running_loop().time()
                with self.lock:
                    desired, advertising = self.desired, self.state['advertising']
                    due = self._network_due
                if now >= due:
                    network = await self.wifi.status()
                    now = asyncio.get_running_loop().time()
                    connected = bool(network.get('connected'))
                    with self.lock:
                        self.state['network'] = network
                        desired, advertising = self.desired, self.state['advertising']
                        # Continuous advertising alone should not keep nmcli polling at setup speed.
                        interval = self.active_poll_s if not connected or self.peripheral.busy else self.idle_poll_s
                        if self._network_due == due:
                            self._network_due = now + interval
                if advertising and not await self.peripheral.healthy():
                    await self.peripheral.stop()
                    advertising = False
                    with self.lock:
                        self.state.update(advertising=False, error='Bluetooth controller reset; retrying.')
                if desired and not advertising and now >= retry_at:
                    try:
                        await self.peripheral.start()
                        with self.lock:
                            self.state.update(advertising=True, error='')
                    except Exception as exc:
                        retry_at = now + 5
                        with self.lock:
                            self.state.update(advertising=False, error=type(exc).__name__)
                elif advertising and not desired and not self.peripheral.busy:
                    await self.peripheral.stop()
                    with self.lock:
                        self.state['advertising'] = False
                await asyncio.sleep(self.poll_sleep_s)
        finally:
            await self.peripheral.stop()
