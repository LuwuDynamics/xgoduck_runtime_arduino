"""Universal Linux gamepad input: SDL2 (GameController + HIDAPI) with evdev fallback."""
import ctypes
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

    def __init__(self, sdl, db_path=None):
        self.sdl = sdl
        for key, value in SDL_HINTS:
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

    def _close_device(self, entry):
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
        if self.sdl.SDL_IsGameController(index):
            gc = self.sdl.SDL_GameControllerOpen(index)
            if not gc:
                return
            joy = self.sdl.SDL_GameControllerGetJoystick(gc)
            if not joy:
                self.sdl.SDL_GameControllerClose(gc)
                return
            name = _decode_sdl_name(self.sdl.SDL_GameControllerName(gc),
                                    _decode_sdl_name(self.sdl.SDL_JoystickName(joy)))
            if _is_non_gamepad_name(name) or not self.sdl.SDL_JoystickGetAttached(joy):
                self.sdl.SDL_GameControllerClose(gc)
                if _is_non_gamepad_name(name):
                    self.ignored.add(inst_id)
                return
        else:
            joy = self.sdl.SDL_JoystickOpen(index)
            if not joy:
                return
            name = _decode_sdl_name(self.sdl.SDL_JoystickName(joy))
            if (not self.sdl.SDL_JoystickGetAttached(joy)
                    or int(self.sdl.SDL_JoystickNumAxes(joy)) < 4
                    or int(self.sdl.SDL_JoystickNumButtons(joy)) < 4
                    or _is_non_gamepad_name(name)):
                self.sdl.SDL_JoystickClose(joy)
                if self.sdl.SDL_JoystickGetAttached(joy):
                    self.ignored.add(inst_id)
                return
        self.devices[path] = dict(
            path=path,
            instance_id=inst_id,
            identity=str(time.monotonic_ns()),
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
                self._close_device(entry)
        for path in list(self.devices):
            entry = self.devices[path]
            if not self.sdl.SDL_JoystickGetAttached(entry['joy']):
                self._close_device(self.devices.pop(path))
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
                        axes=axes, buttons=buttons)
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
                except OSError:
                    continue
            for path in list(self.inputs):
                if path not in paths:
                    self.inputs.pop(path)[0].close()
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
            except OSError:
                self.inputs.pop(selected)[0].close()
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
    def __init__(self):
        self.lock = threading.RLock()
        self.selected = None
        self._available_paths = set()
        self.backend_name = ''
        self.state = {'connected': False, 'devices': [], 'error': ''}
        threading.Thread(target=self.run, daemon=True, name='gamepad-input').start()

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def select(self, path):
        with self.lock:
            if path not in self._available_paths:
                raise ValueError('Gamepad input is not available.')
            self.selected = path

    def _open_backend(self):
        sdl = _load_sdl_lib()
        if sdl is not None:
            try:
                return SDLBackend(sdl)
            except Exception:
                pass
        return EvdevBackend()

    def run(self):
        backend = self._open_backend()
        self.backend_name = backend.name
        previous_id, previous_buttons, press_counts = None, {}, {}
        try:
            while True:
                now = time.monotonic()
                with self.lock:
                    selected, data, previous_id, previous_buttons, press_counts = backend.step(
                        self.selected, previous_id, previous_buttons, press_counts, now)
                    self.selected = selected
                    self._available_paths = backend.paths()
                    self.state = data
                time.sleep(.025)
        finally:
            backend.close()
