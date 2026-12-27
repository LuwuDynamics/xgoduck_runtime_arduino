"""Universal Linux gamepad input: SDL2 (GameController + HIDAPI) with evdev fallback."""
import ctypes
import os
from pathlib import Path
import threading
import time


STANDARD_BUTTONS = (
    ('south', 304), ('east', 305), ('north', 307), ('west', 308),
    ('lb', 310), ('rb', 311), ('lt', 312), ('rt', 313),
    ('back', 314), ('start', 315), ('guide', 316), ('ls', 317), ('rs', 318),
    ('up', 544), ('down', 545), ('left', 546), ('right', 547),
)
JOYSTICK_BUTTONS = (
    ('south', 288), ('east', 289), ('west', 290), ('north', 291),
    ('lb', 292), ('rb', 293), ('lt', 294), ('rt', 295),
    ('back', 296), ('start', 297), ('ls', 298), ('rs', 299), ('guide', 300),
    ('up', 544), ('down', 545), ('left', 546), ('right', 547),
)
BUTTON_NAMES = tuple(name for name, _ in STANDARD_BUTTONS)

NON_GAMEPAD_NAME_TOKENS = (
    'keyboard', 'mouse', 'trackpad', 'touchpad', 'touchscreen',
    'accelerometer', 'gyro', 'imu', 'sensor', 'motion sensors',
    'headset', 'jack', 'pwrkey', 'gpio-keys', 'stylus', 'pencil',
)

# SDL2 C ABI constants (stable across SDL 2.0.x -> 2.32.x)
SDL_INIT_JOYSTICK = 0x00000200
SDL_INIT_GAMECONTROLLER = 0x00002000

SDL_JOYAXISMOTION = 0x600
SDL_JOYHATMOTION = 0x602
SDL_JOYBUTTONDOWN = 0x603
SDL_JOYBUTTONUP = 0x604
SDL_JOYDEVICEADDED = 0x605
SDL_JOYDEVICEREMOVED = 0x606

SDL_CONTROLLERAXISMOTION = 0x650
SDL_CONTROLLERBUTTONDOWN = 0x651
SDL_CONTROLLERBUTTONUP = 0x652
SDL_CONTROLLERDEVICEADDED = 0x653
SDL_CONTROLLERDEVICEREMOVED = 0x654
SDL_CONTROLLERDEVICEREMAPPED = 0x655

SDL_HAT_UP = 0x01
SDL_HAT_RIGHT = 0x02
SDL_HAT_DOWN = 0x04
SDL_HAT_LEFT = 0x08

SDL_CONTROLLER_STICKS = (('lx', 0), ('ly', 1), ('rx', 2), ('ry', 3))
SDL_CONTROLLER_TRIGGERS = (('lt', 4), ('rt', 5))
SDL_CONTROLLER_BUTTONS = (
    ('south', 0), ('east', 1), ('west', 2), ('north', 3),
    ('back', 4), ('guide', 5), ('start', 6),
    ('ls', 7), ('rs', 8), ('lb', 9), ('rb', 10),
    ('up', 11), ('down', 12), ('left', 13), ('right', 14),
)
RAW_JOY_BUTTON_NAMES = (
    'south', 'east', 'west', 'north',
    'lb', 'rb', 'lt', 'rt',
    'back', 'start', 'guide', 'ls', 'rs',
)

SDL_HINTS = (
    (b'SDL_NO_SIGNAL_HANDLERS', b'1'),
    (b'SDL_JOYSTICK_ALLOW_BACKGROUND_EVENTS', b'1'),
    (b'SDL_GAMECONTROLLER_USE_BUTTON_LABELS', b'0'),
    (b'SDL_JOYSTICK_HIDAPI', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_PS3', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_PS4', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_PS5', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_SWITCH', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_JOY_CONS', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_COMBINE_JOY_CONS', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_XBOX', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_XBOX_360', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_XBOX_ONE', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_STADIA', b'1'),
    (b'SDL_JOYSTICK_HIDAPI_LUNA', b'1'),
)
SWITCH_HIDAPI_HINTS = {b'SDL_JOYSTICK_HIDAPI_SWITCH', b'SDL_JOYSTICK_HIDAPI_JOY_CONS'}
ACTIVE_POLL_S = 0.025
IDLE_POLL_S = 0.2
SLOW_OPEN_MS = 200.0


def _log(message):
    print(f'[gamepad-input] {message}', flush=True)


def kernel_hid_nintendo_loaded(module_dir=Path('/sys/module/hid_nintendo')):
    return Path(module_dir).is_dir()


def build_sdl_hints(hid_nintendo_loaded=None):
    if hid_nintendo_loaded is None:
        hid_nintendo_loaded = kernel_hid_nintendo_loaded()
    # When the kernel hid-nintendo module is active, let it own Switch
    # controllers instead of fighting over /dev/hidraw* as root.
    if not hid_nintendo_loaded:
        return SDL_HINTS
    return tuple((k, b'0' if k in SWITCH_HIDAPI_HINTS else v) for k, v in SDL_HINTS)


class _SDLCommonEvent(ctypes.Structure):
    _fields_ = [('type', ctypes.c_uint32), ('timestamp', ctypes.c_uint32)]


class _SDLDeviceEvent(ctypes.Structure):
    _fields_ = [('type', ctypes.c_uint32), ('timestamp', ctypes.c_uint32), ('which', ctypes.c_int32)]


class _SDLAxisEvent(ctypes.Structure):
    _fields_ = [
        ('type', ctypes.c_uint32), ('timestamp', ctypes.c_uint32), ('which', ctypes.c_int32),
        ('axis', ctypes.c_uint8), ('pad1', ctypes.c_uint8), ('pad2', ctypes.c_uint8), ('pad3', ctypes.c_uint8),
        ('value', ctypes.c_int16), ('pad4', ctypes.c_uint16),
    ]


class _SDLButtonEvent(ctypes.Structure):
    _fields_ = [
        ('type', ctypes.c_uint32), ('timestamp', ctypes.c_uint32), ('which', ctypes.c_int32),
        ('button', ctypes.c_uint8), ('state', ctypes.c_uint8),
    ]


class _SDLHatEvent(ctypes.Structure):
    _fields_ = [
        ('type', ctypes.c_uint32), ('timestamp', ctypes.c_uint32), ('which', ctypes.c_int32),
        ('hat', ctypes.c_uint8), ('value', ctypes.c_uint8),
    ]


class _SDLEvent(ctypes.Union):
    _fields_ = [
        ('type', ctypes.c_uint32),
        ('common', _SDLCommonEvent),
        ('device', _SDLDeviceEvent),
        ('axis', _SDLAxisEvent),
        ('button', _SDLButtonEvent),
        ('hat', _SDLHatEvent),
        ('padding', ctypes.c_uint8 * 56),
        ('align', ctypes.c_uint64 * 7),
    ]


def normalize(value, low, high, deadzone=.14):
    if high <= low:
        return 0.0
    x = max(-1., min(1., 2. * (value - low) / (high - low) - 1.))
    return 0. if abs(x) <= deadzone else round((abs(x) - deadzone) / (1 - deadzone) * (1 if x > 0 else -1), 4)


class BluetoothInput:
    """Match the selected Linux input node to BlueZ, never by display name."""

    def __init__(self, path):
        self.address = ''
        self.fd = None
        self.raw_right = None
        self.raw_at = 0.
        self.use_raw = False
        self.mismatches = 0
        try:
            name = Path(path).name
            if name.startswith('hidraw') and name[6:].isdigit():
                # SDL HIDAPI already performs its own stick calibration.
                hid = Path('/sys/class/hidraw', name, 'device').resolve()
                if hid.name.startswith('0005:'):
                    props = dict(line.split('=', 1) for line in (hid/'uevent').read_text().splitlines() if '=' in line)
                    self.address = props.get('HID_UNIQ', '').upper()
                return
            if not name.startswith('event') or not name[5:].isdigit():
                return
            event = Path('/sys/class/input', name, 'device')
            if (event/'id/bustype').read_text().strip() != '0005':
                return
            self.address = (event/'uniq').read_text().strip().upper()
            hid = (event/'device').resolve()
            if (hid.name.startswith('0005:057E:2009.') and (hid/'driver').resolve().name == 'nintendo'):
                nodes = list((hid/'hidraw').glob('hidraw*'))
                if len(nodes) == 1:
                    self.fd = os.open('/dev/' + nodes[0].name, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            # Other devices and systems without hidraw retain their normal input path.
            pass

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def update(self, data, now):
        if self.address:
            data['_bt_address'] = self.address
        if self.fd is None:
            return
        # Read-only mirror of the same Switch Pro's full 0x30 input reports.
        # Never send a subcommand or change the kernel driver's report mode.
        latest = None
        try:
            for _ in range(64):
                report = os.read(self.fd, 128)
                if not report:
                    data['connected'] = False
                    return
                if len(report) >= 12 and report[0] == 0x30:
                    latest = (report[9] | (report[10] & 15) << 8,
                              (report[10] >> 4) | report[11] << 4)
        except BlockingIOError:
            pass
        except OSError:
            data['connected'] = False
            return
        axes = data['axes']
        if latest is not None:
            self.raw_right, self.raw_at = latest, now
            # Some Pro-compatible pads report physical centre at 2048/2032
            # while hid-nintendo's factory calibration gives -0.42/+0.42.
            # Confirm that precise mismatch on multiple fresh reports. Never
            # infer centre from a steady deflection or widen the deadzone.
            mismatch = (all(abs(v - 2048) <= 64 for v in latest)
                        and -.48 <= axes['rx'] <= -.36 and .36 <= axes['ry'] <= .48)
            self.mismatches = self.mismatches + 1 if mismatch else 0
            if self.mismatches >= 3 and not self.use_raw:
                self.use_raw = True
                _log('Switch Pro right-stick calibration mismatch, using raw right stick')
        if self.use_raw:
            if now - self.raw_at > .25:
                data['connected'] = False
                return
            x, y = self.raw_right
            axes.update(rx=normalize(x, 0, 4095), ry=-normalize(y, 0, 4095))


def trigger_pressed(value, low, high, threshold=.55):
    return high > low and (value - low) / (high - low) >= threshold


def empty_buttons():
    return {name: False for name in BUTTON_NAMES}


def gamepad_layout(caps):
    # Require two sticks and face buttons; never read keyboards, mice or IMU nodes.
    key_caps = {c[0] if isinstance(c, tuple) else c for c in caps.get(1, [])}
    abs_caps = {c[0] if isinstance(c, tuple) else c for c in caps.get(3, [])}
    if 30 in key_caps or 272 in key_caps or not {0, 1}.issubset(abs_caps):
        return None
    if {3, 4}.issubset(abs_caps):
        sticks = (('lx', 0), ('ly', 1), ('rx', 3), ('ry', 4))
        trigger_candidates = (('lt', 2), ('lt', 10), ('rt', 5), ('rt', 9))
    elif {2, 5}.issubset(abs_caps):
        sticks = (('lx', 0), ('ly', 1), ('rx', 2), ('ry', 5))
        trigger_candidates = (('lt', 10), ('rt', 9))
    else:
        return None
    if 304 in key_caps:
        buttons = STANDARD_BUTTONS
    elif {288, 289, 290, 291}.issubset(key_caps):
        buttons = JOYSTICK_BUTTONS
    else:
        return None
    triggers = tuple((name, code) for name, code in trigger_candidates if code in abs_caps)
    return dict(sticks=sticks, buttons=buttons, triggers=triggers,
                hat_x=16 in abs_caps, hat_y=17 in abs_caps)


def is_gamepad(caps):
    return gamepad_layout(caps) is not None


def _is_non_gamepad_name(name):
    low = (name or '').lower()
    return any(token in low for token in NON_GAMEPAD_NAME_TOKENS)


def read_gamepad_state(dev, layout, events, previous_buttons, press_counts, *, seen_axes=None):
    if seen_axes is not None:
        for event in events:
            if event.type == 3:
                seen_axes.add(event.code)
    axes = {}
    for name, code in layout['sticks']:
        a = dev.absinfo(code)
        # Linux initializes unsigned HID axes (e.g. 0..65535 on Xbox BLE) to 0 before
        # the first input report, which would otherwise normalize to -1.0 (top-left).
        if seen_axes is not None and a.min >= 0 and a.value == a.min and code not in seen_axes:
            axes[name] = 0.0
        else:
            if seen_axes is not None and a.value != a.min:
                seen_axes.add(code)
            axes[name] = normalize(a.value, a.min, a.max)
    keys = set(dev.active_keys())
    buttons = empty_buttons()
    for name, code in layout['buttons']:
        if code in keys:
            buttons[name] = True
    trigger_info = {}
    for name, code in layout['triggers']:
        info = dev.absinfo(code)
        trigger_info[code] = (name, info.min, info.max)
        if trigger_pressed(info.value, info.min, info.max):
            buttons[name] = True
    hat_info = {}
    if layout['hat_x']:
        hx = dev.absinfo(16)
        hat_info[16] = (hx.min, hx.max)
        val = normalize(hx.value, hx.min, hx.max, deadzone=.3)
        if val < 0:
            buttons['left'] = True
        elif val > 0:
            buttons['right'] = True
    if layout['hat_y']:
        hy = dev.absinfo(17)
        hat_info[17] = (hy.min, hy.max)
        val = normalize(hy.value, hy.min, hy.max, deadzone=.3)
        if val < 0:
            buttons['up'] = True
        elif val > 0:
            buttons['down'] = True
    codes = {code: name for name, code in layout['buttons']}
    event_buttons = set()
    sim_down = dict(previous_buttons)
    for event in events:
        if event.type == 1 and event.code in codes:
            name = codes[event.code]
            if event.value == 1:
                press_counts[name] = press_counts.get(name, 0) + 1
                event_buttons.add(name)
                sim_down[name] = True
            elif event.value == 0:
                sim_down[name] = False
        elif event.type == 3:
            if event.code in trigger_info:
                name, low, high = trigger_info[event.code]
                down = trigger_pressed(event.value, low, high)
                if down and not sim_down.get(name):
                    press_counts[name] = press_counts.get(name, 0) + 1
                    event_buttons.add(name)
                sim_down[name] = down
            elif event.code == 16 and 16 in hat_info:
                low, high = hat_info[16]
                val = normalize(event.value, low, high, deadzone=.3)
                for name, active in (('left', val < 0), ('right', val > 0)):
                    if active and not sim_down.get(name):
                        press_counts[name] = press_counts.get(name, 0) + 1
                        event_buttons.add(name)
                    sim_down[name] = active
            elif event.code == 17 and 17 in hat_info:
                low, high = hat_info[17]
                val = normalize(event.value, low, high, deadzone=.3)
                for name, active in (('up', val < 0), ('down', val > 0)):
                    if active and not sim_down.get(name):
                        press_counts[name] = press_counts.get(name, 0) + 1
                        event_buttons.add(name)
                    sim_down[name] = active
    for name, down in buttons.items():
        if down and not previous_buttons.get(name) and name not in event_buttons:
            press_counts[name] = press_counts.get(name, 0) + 1
    return axes, buttons


def _configure_sdl_lib(lib):
    lib.SDL_SetHint.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    lib.SDL_SetHint.restype = ctypes.c_int
    lib.SDL_Init.argtypes = [ctypes.c_uint32]
    lib.SDL_Init.restype = ctypes.c_int
    lib.SDL_Quit.argtypes = []
    lib.SDL_Quit.restype = None
    lib.SDL_PumpEvents.argtypes = []
    lib.SDL_PumpEvents.restype = None
    lib.SDL_PollEvent.argtypes = [ctypes.c_void_p]
    lib.SDL_PollEvent.restype = ctypes.c_int
    lib.SDL_NumJoysticks.argtypes = []
    lib.SDL_NumJoysticks.restype = ctypes.c_int
    lib.SDL_IsGameController.argtypes = [ctypes.c_int]
    lib.SDL_IsGameController.restype = ctypes.c_int
    lib.SDL_GameControllerOpen.argtypes = [ctypes.c_int]
    lib.SDL_GameControllerOpen.restype = ctypes.c_void_p
    lib.SDL_GameControllerClose.argtypes = [ctypes.c_void_p]
    lib.SDL_GameControllerClose.restype = None
    lib.SDL_GameControllerName.argtypes = [ctypes.c_void_p]
    lib.SDL_GameControllerName.restype = ctypes.c_char_p
    lib.SDL_GameControllerGetJoystick.argtypes = [ctypes.c_void_p]
    lib.SDL_GameControllerGetJoystick.restype = ctypes.c_void_p
    lib.SDL_GameControllerGetAxis.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.SDL_GameControllerGetAxis.restype = ctypes.c_int16
    lib.SDL_GameControllerGetButton.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.SDL_GameControllerGetButton.restype = ctypes.c_uint8
    lib.SDL_RWFromFile.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    lib.SDL_RWFromFile.restype = ctypes.c_void_p
    lib.SDL_GameControllerAddMappingsFromRW.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.SDL_GameControllerAddMappingsFromRW.restype = ctypes.c_int
    lib.SDL_JoystickOpen.argtypes = [ctypes.c_int]
    lib.SDL_JoystickOpen.restype = ctypes.c_void_p
    lib.SDL_JoystickClose.argtypes = [ctypes.c_void_p]
    lib.SDL_JoystickClose.restype = None
    lib.SDL_JoystickInstanceID.argtypes = [ctypes.c_void_p]
    lib.SDL_JoystickInstanceID.restype = ctypes.c_int32
    lib.SDL_JoystickGetDeviceInstanceID.argtypes = [ctypes.c_int]
    lib.SDL_JoystickGetDeviceInstanceID.restype = ctypes.c_int32
    lib.SDL_JoystickName.argtypes = [ctypes.c_void_p]
    lib.SDL_JoystickName.restype = ctypes.c_char_p
    if hasattr(lib, 'SDL_JoystickPath'):
        lib.SDL_JoystickPath.argtypes = [ctypes.c_void_p]
        lib.SDL_JoystickPath.restype = ctypes.c_char_p
    lib.SDL_JoystickNumAxes.argtypes = [ctypes.c_void_p]
    lib.SDL_JoystickNumAxes.restype = ctypes.c_int
    lib.SDL_JoystickNumButtons.argtypes = [ctypes.c_void_p]
    lib.SDL_JoystickNumButtons.restype = ctypes.c_int
    lib.SDL_JoystickNumHats.argtypes = [ctypes.c_void_p]
    lib.SDL_JoystickNumHats.restype = ctypes.c_int
    lib.SDL_JoystickGetAxis.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.SDL_JoystickGetAxis.restype = ctypes.c_int16
    lib.SDL_JoystickGetButton.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.SDL_JoystickGetButton.restype = ctypes.c_uint8
    lib.SDL_JoystickGetHat.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.SDL_JoystickGetHat.restype = ctypes.c_uint8
    lib.SDL_JoystickGetAttached.argtypes = [ctypes.c_void_p]
    lib.SDL_JoystickGetAttached.restype = ctypes.c_int


def _load_sdl_lib():
    for name in ('libSDL2-2.0.so.0', 'libSDL2.so'):
        try:
            lib = ctypes.CDLL(name)
            _configure_sdl_lib(lib)
            return lib
        except OSError:
            continue
    return None


def _decode_sdl_name(raw, fallback='Gamepad'):
    if isinstance(raw, bytes):
        text = raw.decode('utf-8', 'replace').strip()
        return text or fallback
    if isinstance(raw, str):
        return raw.strip() or fallback
    return fallback


def _hat_buttons(hat_value):
    return (
        ('up', bool(hat_value & SDL_HAT_UP)),
        ('down', bool(hat_value & SDL_HAT_DOWN)),
        ('left', bool(hat_value & SDL_HAT_LEFT)),
        ('right', bool(hat_value & SDL_HAT_RIGHT)),
    )


def read_sdl_controller_state(sdl, gc, events, seen_axes, previous_buttons, press_counts):
    btn_by_code = {code: name for name, code in SDL_CONTROLLER_BUTTONS}
    trigger_by_code = {code: name for name, code in SDL_CONTROLLER_TRIGGERS}
    event_buttons = set()
    sim_down = dict(previous_buttons)
    for ev_type, code, value in events:
        if ev_type == SDL_CONTROLLERAXISMOTION:
            seen_axes.add(code)
            if code in trigger_by_code:
                name = trigger_by_code[code]
                down = trigger_pressed(value, 0, 32767)
                if down and not sim_down.get(name):
                    press_counts[name] = press_counts.get(name, 0) + 1
                    event_buttons.add(name)
                sim_down[name] = down
        elif ev_type == SDL_CONTROLLERBUTTONDOWN and code in btn_by_code:
            name = btn_by_code[code]
            press_counts[name] = press_counts.get(name, 0) + 1
            event_buttons.add(name)
            sim_down[name] = True
        elif ev_type == SDL_CONTROLLERBUTTONUP and code in btn_by_code:
            sim_down[btn_by_code[code]] = False

    axes = {}
    for name, axis_id in SDL_CONTROLLER_STICKS:
        raw = int(sdl.SDL_GameControllerGetAxis(gc, axis_id))
        if axis_id not in seen_axes and raw <= -32767:
            axes[name] = 0.0
        else:
            if raw > -32767:
                seen_axes.add(axis_id)
            axes[name] = normalize(raw, -32768, 32767)

    buttons = empty_buttons()
    for name, btn_id in SDL_CONTROLLER_BUTTONS:
        if sdl.SDL_GameControllerGetButton(gc, btn_id):
            buttons[name] = True
    for name, axis_id in SDL_CONTROLLER_TRIGGERS:
        if trigger_pressed(int(sdl.SDL_GameControllerGetAxis(gc, axis_id)), 0, 32767):
            buttons[name] = True

    for name, down in buttons.items():
        if down and not previous_buttons.get(name) and name not in event_buttons:
            press_counts[name] = press_counts.get(name, 0) + 1
    return axes, buttons


def read_sdl_joystick_state(sdl, joy, events, seen_axes, previous_buttons, press_counts):
    num_axes = int(sdl.SDL_JoystickNumAxes(joy))
    num_buttons = int(sdl.SDL_JoystickNumButtons(joy))
    num_hats = int(sdl.SDL_JoystickNumHats(joy))
    stick_axes = (('lx', 0), ('ly', 1), ('rx', 2), ('ry', 3))
    event_buttons = set()
    sim_down = dict(previous_buttons)
    for ev_type, code, value in events:
        if ev_type == SDL_JOYAXISMOTION:
            seen_axes.add(code)
        elif ev_type == SDL_JOYBUTTONDOWN and 0 <= code < len(RAW_JOY_BUTTON_NAMES):
            name = RAW_JOY_BUTTON_NAMES[code]
            press_counts[name] = press_counts.get(name, 0) + 1
            event_buttons.add(name)
            sim_down[name] = True
        elif ev_type == SDL_JOYBUTTONUP and 0 <= code < len(RAW_JOY_BUTTON_NAMES):
            sim_down[RAW_JOY_BUTTON_NAMES[code]] = False
        elif ev_type == SDL_JOYHATMOTION and code == 0:
            for name, active in _hat_buttons(value):
                if active and not sim_down.get(name):
                    press_counts[name] = press_counts.get(name, 0) + 1
                    event_buttons.add(name)
                sim_down[name] = active

    axes = {}
    for name, axis_id in stick_axes:
        if axis_id >= num_axes:
            axes[name] = 0.0
            continue
        raw = int(sdl.SDL_JoystickGetAxis(joy, axis_id))
        if axis_id not in seen_axes and raw <= -32767:
            axes[name] = 0.0
        else:
            if raw > -32767:
                seen_axes.add(axis_id)
            axes[name] = normalize(raw, -32768, 32767)

    buttons = empty_buttons()
    for idx in range(min(num_buttons, len(RAW_JOY_BUTTON_NAMES))):
        if sdl.SDL_JoystickGetButton(joy, idx):
            buttons[RAW_JOY_BUTTON_NAMES[idx]] = True
    if num_hats > 0:
        for name, active in _hat_buttons(int(sdl.SDL_JoystickGetHat(joy, 0))):
            if active:
                buttons[name] = True

    for name, down in buttons.items():
        if down and not previous_buttons.get(name) and name not in event_buttons:
            press_counts[name] = press_counts.get(name, 0) + 1
    return axes, buttons


class SDLBackend:
    """Single-thread SDL2 backend (GameController + HIDAPI + raw Joystick fallback)."""
    name = 'sdl2'

    def __init__(self, sdl, db_path=None, *, hid_nintendo_loaded=None):
        self.sdl = sdl
        self.hid_nintendo_loaded = (kernel_hid_nintendo_loaded()
                                    if hid_nintendo_loaded is None else bool(hid_nintendo_loaded))
        for key, value in build_sdl_hints(self.hid_nintendo_loaded):
            self.sdl.SDL_SetHint(key, value)
        if self.sdl.SDL_Init(SDL_INIT_JOYSTICK | SDL_INIT_GAMECONTROLLER) != 0:
            raise RuntimeError('SDL_Init failed.')
        db = Path(db_path) if db_path is not None else Path(__file__).with_name('gamecontrollerdb.txt')
        if db.is_file():
            rw = self.sdl.SDL_RWFromFile(str(db).encode('utf-8'), b'rb')
            if rw:
                self.sdl.SDL_GameControllerAddMappingsFromRW(rw, 1)
        self.devices = {}  # path -> dict(instance_id, identity, name, gc, joy, seen_axes)
        self.ignored = set()  # instance_ids skipped as non-gamepads
        self._rescan()

    def _close_device(self, entry, reason=None):
        if reason:
            _log(f'closed {entry["path"]} name={entry["name"]!r} reason={reason}')
        if entry['gc']:
            self.sdl.SDL_GameControllerClose(entry['gc'])
        elif entry['joy']:
            self.sdl.SDL_JoystickClose(entry['joy'])

    def _open_index(self, index):
        inst_id = int(self.sdl.SDL_JoystickGetDeviceInstanceID(index))
        if inst_id < 0 or inst_id in self.ignored:
            return
        path = f'sdl:{inst_id}'
        if path in self.devices:
            return
        gc = None
        joy = None
        t0 = time.monotonic()
        if self.sdl.SDL_IsGameController(index):
            mode = 'gamecontroller'
            gc = self.sdl.SDL_GameControllerOpen(index)
            dt_ms = (time.monotonic() - t0) * 1000.0
            if not gc:
                _log(f'open failed {path} mode={mode} dt_ms={dt_ms:.0f}')
                return
            joy = self.sdl.SDL_GameControllerGetJoystick(gc)
            if not joy:
                self.sdl.SDL_GameControllerClose(gc)
                _log(f'open failed {path} mode={mode} reason=no-joystick dt_ms={dt_ms:.0f}')
                return
            name = _decode_sdl_name(self.sdl.SDL_GameControllerName(gc),
                                    _decode_sdl_name(self.sdl.SDL_JoystickName(joy)))
            if _is_non_gamepad_name(name) or not self.sdl.SDL_JoystickGetAttached(joy):
                self.sdl.SDL_GameControllerClose(gc)
                if _is_non_gamepad_name(name):
                    self.ignored.add(inst_id)
                    _log(f'ignored {path} name={name!r}')
                return
        else:
            mode = 'joystick'
            joy = self.sdl.SDL_JoystickOpen(index)
            dt_ms = (time.monotonic() - t0) * 1000.0
            if not joy:
                _log(f'open failed {path} mode={mode} dt_ms={dt_ms:.0f}')
                return
            name = _decode_sdl_name(self.sdl.SDL_JoystickName(joy))
            if (not self.sdl.SDL_JoystickGetAttached(joy)
                    or int(self.sdl.SDL_JoystickNumAxes(joy)) < 4
                    or int(self.sdl.SDL_JoystickNumButtons(joy)) < 4
                    or _is_non_gamepad_name(name)):
                self.sdl.SDL_JoystickClose(joy)
                if self.sdl.SDL_JoystickGetAttached(joy):
                    self.ignored.add(inst_id)
                    _log(f'ignored {path} name={name!r}')
                return
        slow = ' (slow)' if dt_ms >= SLOW_OPEN_MS else ''
        _log(f'opened {path} name={name!r} mode={mode} dt_ms={dt_ms:.0f}{slow}')
        self.devices[path] = dict(
            path=path,
            instance_id=inst_id,
            identity=str(time.monotonic_ns()),
            event_path=os.fsdecode(self.sdl.SDL_JoystickPath(joy) or b'') if hasattr(self.sdl, 'SDL_JoystickPath') else '',
            name=name,
            gc=gc,
            joy=joy,
            seen_axes=set(),
        )

    def _rescan(self, skip_ids=()):
        count = int(self.sdl.SDL_NumJoysticks())
        for index in range(max(0, count)):
            inst_id = int(self.sdl.SDL_JoystickGetDeviceInstanceID(index))
            if inst_id in skip_ids:
                continue
            self._open_index(index)

    def _drain_events(self):
        self.sdl.SDL_PumpEvents()
        per_instance = {}
        rescan = False
        removed = set()
        ev = _SDLEvent()
        while self.sdl.SDL_PollEvent(ctypes.byref(ev)):
            et = ev.type
            if et in (SDL_JOYDEVICEADDED, SDL_CONTROLLERDEVICEADDED, SDL_CONTROLLERDEVICEREMAPPED):
                rescan = True
            elif et in (SDL_JOYDEVICEREMOVED, SDL_CONTROLLERDEVICEREMOVED):
                removed.add(int(ev.device.which))
            elif et in (SDL_CONTROLLERAXISMOTION, SDL_JOYAXISMOTION):
                per_instance.setdefault(int(ev.axis.which), []).append((et, int(ev.axis.axis), int(ev.axis.value)))
            elif et in (SDL_CONTROLLERBUTTONDOWN, SDL_CONTROLLERBUTTONUP, SDL_JOYBUTTONDOWN, SDL_JOYBUTTONUP):
                per_instance.setdefault(int(ev.button.which), []).append((et, int(ev.button.button), int(ev.button.state)))
            elif et == SDL_JOYHATMOTION:
                per_instance.setdefault(int(ev.hat.which), []).append((et, int(ev.hat.hat), int(ev.hat.value)))
        return per_instance, rescan, removed

    def step(self, selected, previous_id, previous_buttons, press_counts, now):
        per_instance, rescan, removed = self._drain_events()
        for inst_id in removed:
            self.ignored.discard(inst_id)
            entry = self.devices.pop(f'sdl:{inst_id}', None)
            if entry is not None:
                self._close_device(entry, reason='removed')
        for path in list(self.devices):
            entry = self.devices[path]
            if not self.sdl.SDL_JoystickGetAttached(entry['joy']):
                self._close_device(self.devices.pop(path), reason='detached')
        if rescan or int(self.sdl.SDL_NumJoysticks()) > len(self.devices) + len(self.ignored):
            self._rescan(skip_ids=removed)

        if selected not in self.devices:
            selected = next(iter(self.devices), None)
        data = {'connected': False, 'devices': [], 'error': '', 'stamp': now, 'backend': self.name}
        if selected:
            entry = self.devices[selected]
            identity = entry['identity']
            if identity != previous_id:
                previous_id, previous_buttons, press_counts = identity, {}, {}
            events = per_instance.get(entry['instance_id'], ())
            if entry['gc']:
                axes, buttons = read_sdl_controller_state(
                    self.sdl, entry['gc'], events, entry['seen_axes'], previous_buttons, press_counts)
            else:
                axes, buttons = read_sdl_joystick_state(
                    self.sdl, entry['joy'], events, entry['seen_axes'], previous_buttons, press_counts)
            previous_buttons = buttons
            data.update(button_presses=dict(press_counts))
            data.update(connected=True, id=identity, path=selected, name=entry['name'],
                        axes=axes, buttons=buttons, event_path=entry['event_path'])
        data['devices'] = [{'path': p, 'name': e['name'], 'selected': p == selected}
                           for p, e in self.devices.items()]
        return selected, data, previous_id, previous_buttons, press_counts

    def paths(self):
        return set(self.devices)

    def close(self):
        for entry in list(self.devices.values()):
            self._close_device(entry)
        self.devices.clear()
        self.sdl.SDL_Quit()


class EvdevBackend:
    """Fallback Linux evdev backend used when libSDL2 is unavailable."""
    name = 'evdev'

    def __init__(self):
        import evdev
        self.evdev = evdev
        self.inputs = {}  # path -> (dev, identity, layout, seen_axes)
        self.last_scan = 0

    def step(self, selected, previous_id, previous_buttons, press_counts, now):
        if now - self.last_scan > 1:
            self.last_scan = now
            paths = set(self.evdev.list_devices())
            for path in paths - self.inputs.keys():
                try:
                    dev = self.evdev.InputDevice(path)
                    layout = gamepad_layout(dev.capabilities(absinfo=False))
                    if layout is None:
                        dev.close()
                        continue
                    self.inputs[path] = (dev, str(time.monotonic_ns()), layout, set())
                    _log(f'opened {path} name={dev.name!r} mode=evdev')
                except OSError:
                    continue
            for path in list(self.inputs):
                if path not in paths:
                    dev = self.inputs.pop(path)[0]
                    _log(f'closed {path} name={dev.name!r} reason=unplugged')
                    dev.close()
        if selected not in self.inputs:
            selected = next(iter(self.inputs), None)
        data = {'connected': False, 'devices': [], 'error': '', 'stamp': now, 'backend': self.name}
        if selected:
            dev, identity, layout, seen_axes = self.inputs[selected]
            try:
                # State ioctls resync even after SYN_DROPPED and detect unplug.
                try:
                    events = list(dev.read())
                except BlockingIOError:
                    events = []
                if identity != previous_id:
                    previous_id, previous_buttons, press_counts = identity, {}, {}
                axes, buttons = read_gamepad_state(
                    dev, layout, events, previous_buttons, press_counts, seen_axes=seen_axes)
                previous_buttons = buttons
                data.update(button_presses=dict(press_counts))
                data.update(connected=True, id=identity, path=dev.path, name=dev.name,
                            axes=axes, buttons=buttons)
            except OSError as exc:
                dev = self.inputs.pop(selected)[0]
                _log(f'closed {selected} name={dev.name!r} reason={type(exc).__name__}')
                dev.close()
                selected = None
        data['devices'] = [{'path': p, 'name': d.name, 'selected': p == selected}
                           for p, (d, _, _, _) in self.inputs.items()]
        return selected, data, previous_id, previous_buttons, press_counts

    def paths(self):
        return set(self.inputs)

    def close(self):
        for dev, _, _, _ in list(self.inputs.values()):
            try:
                dev.close()
            except OSError:
                pass
        self.inputs.clear()


class InputReader:
    def __init__(self, *, start=True, backend_factory=None,
                 active_poll_s=ACTIVE_POLL_S, idle_poll_s=IDLE_POLL_S):
        self.lock = threading.RLock()
        self.selected = None
        self._select_gen = 0
        self._available_paths = set()
        self.backend_name = ''
        self.state = {'connected': False, 'devices': [], 'error': ''}
        self._stop = threading.Event()
        self._backend_factory = backend_factory or self._open_backend
        self._active_poll_s = active_poll_s
        self._idle_poll_s = idle_poll_s
        self._thread = None
        if start:
            self._thread = threading.Thread(target=self.run, daemon=True, name='gamepad-input')
            self._thread.start()

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def select(self, path):
        with self.lock:
            if path not in self._available_paths:
                raise ValueError('Gamepad input is not available.')
            self.selected = path
            self._select_gen += 1

    def close(self):
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2)

    def _open_backend(self):
        sdl = _load_sdl_lib()
        if sdl is not None:
            try:
                backend = SDLBackend(sdl)
                _log(f'backend=sdl2 hid_nintendo={"yes" if backend.hid_nintendo_loaded else "no"}')
                return backend
            except Exception as exc:
                _log(f'sdl2 init failed ({type(exc).__name__}: {exc}); falling back to evdev')
        else:
            _log('libSDL2 unavailable; falling back to evdev')
        backend = EvdevBackend()
        _log('backend=evdev')
        return backend

    def run(self):
        backend = self._backend_factory()
        self.backend_name = backend.name
        previous_id, previous_buttons, press_counts = None, {}, {}
        input_id, bluetooth_input = None, None
        try:
            while not self._stop.is_set():
                with self.lock:
                    requested = self.selected
                    gen = self._select_gen
                now = time.monotonic()
                # Never hold self.lock across backend.step(): Bluetooth/HIDAPI
                # device open and handshake can block for 1-2 s, which would
                # otherwise stall /status and /input beyond the 0.5 s UDS timeout.
                selected, data, previous_id, previous_buttons, press_counts = backend.step(
                    requested, previous_id, previous_buttons, press_counts, now)
                event_path = data.pop('event_path', data.get('path', ''))
                if data.get('id') != input_id:
                    if bluetooth_input:
                        bluetooth_input.close()
                    input_id = data.get('id')
                    bluetooth_input = BluetoothInput(event_path) if input_id else None
                if bluetooth_input and data.get('connected'):
                    bluetooth_input.update(data, time.monotonic())
                paths = backend.paths()
                if 'stamp' in data:
                    data['stamp'] = time.monotonic()
                with self.lock:
                    self._available_paths = paths
                    if self._select_gen == gen or self.selected not in paths:
                        self.selected = selected
                    self.state = data
                self._stop.wait(self._active_poll_s if (data.get('connected') or paths) else self._idle_poll_s)
        finally:
            if bluetooth_input:
                bluetooth_input.close()
            backend.close()
