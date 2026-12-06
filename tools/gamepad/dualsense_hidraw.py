"""Userspace DualSense Bluetooth HID parser for boards without hid-playstation.

The XGO Duck kernel currently binds DualSense to hid-generic, which misreports
the right stick. This module reads the raw Sony report from hidraw and produces
the same unified input schema as the evdev reader.
"""
import glob
import os
import time
import zlib


SONY_VENDOR_ID = 0x054C
DUALSENSE_PRODUCTS = {0x0CE6: 'PlayStation DualSense', 0x0DF2: 'PlayStation DualSense Edge'}
MIN_REPORT_ID = 1
MIN_REPORT_SIZE = 10
BT_REPORT_ID = 49
BT_REPORT_SIZE = 78
INPUT_CRC32_SEED = 0xA1
TRIGGER_ON = 32
HAT_MAP = ((0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, 0))


def normalize(value, low=0, high=255, deadzone=.14):
    if high <= low:
        return 0.
    x = max(-1., min(1., 2. * (value - low) / (high - low) - 1.))
    return 0. if abs(x) <= deadzone else round((abs(x) - deadzone) / (1 - deadzone) * (1 if x > 0 else -1), 4)


def crc32_ok(data):
    crc = zlib.crc32(bytes((INPUT_CRC32_SEED,)), 0xFFFFFFFF)
    crc = ~zlib.crc32(data[:-4], crc) & 0xFFFFFFFF
    expected = int.from_bytes(data[-4:], 'little')
    return crc == expected


def _decode(x, y, rx, ry, b0, b1, b2, z=0, rz=0):
    hat = b0 & 0x0F
    hx, hy = HAT_MAP[hat] if hat < len(HAT_MAP) else (0, 0)
    axes = dict(lx=normalize(x), ly=normalize(y), rx=normalize(rx), ry=normalize(ry))
    buttons = {
        'south': bool(b0 & 0x20), 'east': bool(b0 & 0x40),
        'north': bool(b0 & 0x80), 'west': bool(b0 & 0x10),
        'lb': bool(b1 & 0x01), 'rb': bool(b1 & 0x02),
        'lt': bool(b1 & 0x04) or z > TRIGGER_ON, 'rt': bool(b1 & 0x08) or rz > TRIGGER_ON,
        'back': bool(b1 & 0x10), 'start': bool(b1 & 0x20),
        'guide': bool(b2 & 0x01), 'ls': bool(b1 & 0x40), 'rs': bool(b1 & 0x80),
        'left': hx < 0, 'right': hx > 0, 'up': hy < 0, 'down': hy > 0,
    }
    return axes, buttons


def parse_report(data):
    """Return (axes, buttons) from a DualSense Bluetooth hidraw report."""
    if len(data) == MIN_REPORT_SIZE and data[0] == MIN_REPORT_ID:
        # Short 0x01 report: id, x, y, rx, ry, face, buttons, PS, L2, R2.
        r = data[1:]
        return _decode(r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8])
    if len(data) == BT_REPORT_SIZE and data[0] == BT_REPORT_ID and crc32_ok(data):
        # Full 0x31 report: id, seq, Sony input report, crc32.
        # r[4]/r[5] are the L2/R2 analog values; r[7:10] are the button bytes.
        r = data[2:]
        return _decode(r[0], r[1], r[2], r[3], r[7], r[8], r[9], r[4], r[5])
    return None


class DualSenseHIDRaw:
    """Detect and poll a Sony DualSense directly from hidraw."""

    def __init__(self):
        self.path = None
        self.fd = None
        self.name = ''
        self.identity = None
        self.press_counts = {}
        self.previous = {}
        self.last = None

    def find(self):
        for entry in glob.glob('/sys/class/hidraw/hidraw*'):
            try:
                raw = open(f'{entry}/device/uevent').read()
            except OSError:
                continue
            props = dict(line.split('=', 1) for line in raw.splitlines() if '=' in line)
            parts = props.get('HID_ID', '').split(':')
            try:
                vendor = int(parts[1], 16)
                product = int(parts[2], 16)
            except (IndexError, ValueError):
                continue
            if vendor != SONY_VENDOR_ID:
                continue
            name = DUALSENSE_PRODUCTS.get(product)
            if not name or 'dualsense' not in props.get('HID_NAME', '').lower():
                continue
            path = '/dev/' + os.path.basename(entry)
            return path, name
        return None, ''

    def close(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
        self.fd = None
        self.path = None
        self.identity = None
        self.press_counts = {}
        self.previous = {}
        self.last = None

    def poll(self):
        path, name = self.find()
        if path != self.path:
            self.close()
            if not path:
                return None
            try:
                self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            except OSError:
                return None
            self.path, self.name = path, name
            self.identity = str(time.monotonic_ns())
        if self.fd is None:
            return None
        axes = buttons = None
        while True:
            try:
                data = os.read(self.fd, BT_REPORT_SIZE + 8)
            except BlockingIOError:
                break
            except OSError:
                self.close()
                return None
            if not data:
                break
            parsed = parse_report(data)
            if parsed is None:
                continue
            axes, buttons = parsed
            for key, down in buttons.items():
                if down and not self.previous.get(key):
                    self.press_counts[key] = self.press_counts.get(key, 0) + 1
            self.previous = buttons
        if axes is None:
            if self.last is None:
                return None
            axes, buttons = self.last
        else:
            self.last = (axes, buttons)
        return dict(connected=True, stamp=time.monotonic(), id=self.identity, path=self.path,
                    name=self.name, axes=dict(axes), buttons=dict(buttons),
                    button_presses=dict(self.press_counts), error='', kind='dualsense_hidraw')
