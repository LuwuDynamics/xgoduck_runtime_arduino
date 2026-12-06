"""Linux standard gamepad input; evdev is imported only by the board worker."""
import threading
import time

from dualsense_hidraw import DualSenseHIDRaw


SONY_VENDOR_ID = 0x054C
PLAYSTATION_CONTROLLER_NAMES = {
    0x0CE6: 'PlayStation DualSense',
    0x0DF2: 'PlayStation DualSense Edge',
    0x05C4: 'PlayStation DualShock 4',
    0x09CC: 'PlayStation DualShock 4',
    0x0BA0: 'PlayStation DualShock 4',
}

# Linux evdev button positions. Sony controllers report Cross/Circle/Square/
# Triangle as BTN_SOUTH/BTN_EAST/BTN_WEST/BTN_NORTH, so the existing Xbox-style
# bindings keep their physical meaning on DualSense.
KEY_BUTTONS = (
    ('south', 304), ('east', 305), ('north', 307), ('west', 308),
    ('lb', 310), ('rb', 311), ('lt', 312), ('rt', 313),
    ('back', 314), ('start', 315), ('guide', 316), ('ls', 317), ('rs', 318),
)

# DualSense exposes L2/R2 as ABS_Z/ABS_RZ in addition to BTN_TL2/BTN_TR2.
TRIGGER_AXES = (('lt', 2), ('rt', 5))
HAT_AXES = ((16, {'left': -1, 'right': 1}), (17, {'up': -1, 'down': 1}))


def normalize(value, low, high, deadzone=.14):
    if high <= low:
        return 0.
    x = max(-1., min(1., 2. * (value - low) / (high - low) - 1.))
    return 0. if abs(x) <= deadzone else round((abs(x) - deadzone) / (1 - deadzone) * (1 if x > 0 else -1), 4)


def is_gamepad(caps):
    # Require two sticks and face buttons; never read keyboards or microphones.
    return {0, 1, 3, 4}.issubset(set(caps.get(3, []))) and 304 in caps.get(1, [])


def gamepad_name(dev):
    """Report a stable, recognisable name for Sony controllers."""
    name = str(getattr(dev, 'name', '') or '')
    try:
        info = getattr(dev, 'info', None)
        if info is not None and getattr(info, 'vendor', None) == SONY_VENDOR_ID:
            label = PLAYSTATION_CONTROLLER_NAMES.get(getattr(info, 'product', None))
            if label:
                return label
    except (OSError, ValueError, AttributeError):
        pass
    lowered = name.lower()
    if 'dualsense' in lowered:
        return 'PlayStation DualSense'
    if 'dualshock' in lowered:
        return 'PlayStation DualShock 4'
    return name


def _optional_absinfo(dev, code):
    try:
        return dev.absinfo(code)
    except (OSError, ValueError, AttributeError):
        return None


def button_state(dev, keys=None):
    """Map active keys and optional axes to the unified gamepad button names."""
    active = set(keys if keys is not None else dev.active_keys())
    buttons = {name: code in active for name, code in KEY_BUTTONS}
    for name, code in TRIGGER_AXES:
        if buttons[name]:
            continue
        axis = _optional_absinfo(dev, code)
        if axis is None or axis.max <= axis.min:
            continue
        value = 2. * (axis.value - axis.min) / (axis.max - axis.min) - 1.
        buttons[name] = value > .5
    for code, directions in HAT_AXES:
        axis = _optional_absinfo(dev, code)
        if axis is None:
            continue
        for name, direction in directions.items():
            buttons[name] = axis.value == direction
    return buttons


class InputReader:
    def __init__(self):
        self.lock = threading.RLock()
        self.inputs = {}
        self.selected = None
        self.hidraw = DualSenseHIDRaw()
        self.hidraw_selected = False
        self.explicit_evdev = False
        self.state = {'connected': False, 'devices': [], 'error': ''}
        threading.Thread(target=self.run, daemon=True, name='gamepad-input').start()

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def select(self, path):
        with self.lock:
            if self.hidraw.path and path == self.hidraw.path:
                self.hidraw_selected = True
                self.explicit_evdev = False
                self.selected = path
                return
            if path not in self.inputs:
                raise ValueError('Gamepad input is not available.')
            self.hidraw_selected = False
            self.explicit_evdev = True
            self.selected = path

    def run(self):
        import evdev
        last_scan = 0
        previous_id, previous_buttons, press_counts = None, {}, {}
        while True:
            now = time.monotonic()
            with self.lock:
                hid = self.hidraw.poll()
                use_hid = hid is not None and not self.explicit_evdev
                if hid is None and self.hidraw_selected:
                    self.hidraw_selected = False
                    self.explicit_evdev = False
                    self.selected = None
                if use_hid:
                    hid['devices'] = [{'path': hid['path'], 'name': hid['name'], 'selected': True}]
                    self.selected = hid['path']
                    self.state = hid
                else:
                    if now - last_scan > 1:
                        last_scan = now
                        paths = set(evdev.list_devices())
                        for path in paths - self.inputs.keys():
                            try:
                                dev = evdev.InputDevice(path)
                                if not is_gamepad(dev.capabilities(absinfo=False)):
                                    dev.close()
                                    continue
                                self.inputs[path] = (dev, str(time.monotonic_ns()))
                            except OSError:
                                continue
                        for path in list(self.inputs):
                            if path not in paths:
                                self.inputs.pop(path)[0].close()
                    if self.selected not in self.inputs:
                        self.selected = next(iter(self.inputs), None)
                    data = {'connected': False, 'devices': [], 'error': '', 'stamp': now}
                    if self.selected:
                        dev, identity = self.inputs[self.selected]
                        try:
                            # State ioctls resync even after SYN_DROPPED and detect unplug.
                            try:
                                events = list(dev.read())
                            except BlockingIOError:
                                events = []
                            axes = {}
                            for name, code in [('lx', 0), ('ly', 1), ('rx', 3), ('ry', 4)]:
                                a = dev.absinfo(code)
                                axes[name] = normalize(a.value, a.min, a.max)
                            keys = set(dev.active_keys())
                            buttons = button_state(dev, keys)
                            if identity != previous_id:
                                previous_id, previous_buttons, press_counts = identity, {}, {}
                            codes = {code: name for name, code in KEY_BUTTONS}
                            event_buttons = set()
                            for event in events:
                                if event.type == 1 and event.value == 1 and event.code in codes:
                                    name = codes[event.code]
                                    press_counts[name] = press_counts.get(name, 0) + 1
                                    event_buttons.add(name)
                            for name, down in buttons.items():
                                if down and not previous_buttons.get(name) and name not in event_buttons:
                                    press_counts[name] = press_counts.get(name, 0) + 1
                            previous_buttons = buttons
                            data.update(button_presses=dict(press_counts))
                            data.update(connected=True, id=identity, path=dev.path, name=gamepad_name(dev),
                                        axes=axes, buttons=buttons)
                        except OSError:
                            self.inputs.pop(self.selected)[0].close()
                            self.selected = None
                    data['devices'] = [{'path': p, 'name': gamepad_name(d), 'selected': p == self.selected}
                                       for p, (d, _) in self.inputs.items()]
                    self.state = data
            time.sleep(.025)
