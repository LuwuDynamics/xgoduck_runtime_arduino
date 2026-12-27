"""Gamepad source arbitration and local-socket API for the firmware UI."""
from contextlib import asynccontextmanager
import os
import json
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit
import httpx
from fastapi import Request
from fastapi.responses import JSONResponse
from duck_sound import KINDS


SOUND_BINDINGS = {f'duck_{kind}': kind for kind in KINDS}
DEFAULT_BINDINGS = dict(walk='start', hold='south', off='east', pick=None, roulade=None,
                        sit=None, roller=None, left_kick=None, right_kick=None) | dict.fromkeys(SOUND_BINDINGS)
BUTTON_NAMES = ('south', 'east', 'north', 'west', 'lb', 'rb', 'back', 'start', 'guide', 'ls', 'rs',
                'lt', 'rt', 'f1', 'f3', 'up', 'down', 'left', 'right')
ROLLER_YAW_LIMIT = .45
TWIST_KEEP = .75
TWIST_ZERO_EPS = .02
AUTO_NEUTRAL_S = .35


def motion_from_input(data, roller=False):
    a = data['axes']
    forward = -a['ly']
    vx = forward * (.4 if roller else .2)
    return [vx, 0. if roller else -a['lx'] * .3, -a['rx'] * (ROLLER_YAW_LIMIT if roller else 1.)]


class GamepadControl:
    on_action = None
    _smoothed_twist = (0., 0., 0.)
    _roller_releasing = False

    def __init__(self, controller, client, bindings_path=None, *, play_sound=None, on_action=None):
        self.controller, self.client = controller, client
        self.enabled = False
        self.auto_pending = False
        self._neutral_since = None
        self._pending_id = None
        self._manual_stop_id = None
        self.wait_for_neutral = False
        self.identity = None
        self.buttons = {}
        self.error = ''
        self.play_sound = play_sound
        self.on_action = on_action
        self._smoothed_twist = [0., 0., 0.]
        self._roller_releasing = False
        self.sound_error = ''
        self._sound_worker = None
        self._poll_path = '/input'
        self.bindings_path = Path(bindings_path) if bindings_path else Path(__file__).resolve().parents[1] / 'data/gamepad-bindings.json'
        self.bindings = dict(DEFAULT_BINDINGS)
        self.learning = None
        self.binding_message = ''
        try:
            bindings = DEFAULT_BINDINGS | json.loads(self.bindings_path.read_text())
            self.validate_bindings(bindings)
            self.bindings = bindings
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError):
            self.binding_message = 'Saved bindings could not be loaded. Defaults are in use.'
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, name='gamepad20', daemon=True)
        self.thread.start()

    def status(self):
        with self.controller.lock:
            return dict(enabled=self.enabled, auto_pending=self.auto_pending,
                        error=self.error, source=self.controller.input_source,
                        bindings=dict(self.bindings), learning=self.learning['action'] if self.learning else None,
                        binding_message=self.binding_message, roller_mode=self.controller.roller_mode,
                        sound_error=self.sound_error)

    @staticmethod
    def validate_bindings(bindings):
        if not isinstance(bindings, dict) or set(bindings) != set(DEFAULT_BINDINGS):
            raise ValueError('Unknown binding action.')
        assigned = [v for v in bindings.values() if v is not None]
        if any(v not in BUTTON_NAMES for v in assigned) or len(set(assigned)) != len(assigned):
            raise ValueError('Each button can be assigned to only one action.')
        if bindings['off'] is None:
            raise ValueError('Torque off must have a button assigned.')

    def save_bindings(self, bindings):
        self.validate_bindings(bindings)
        self.bindings_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.bindings_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(bindings, indent=2) + '\n')
        temporary.replace(self.bindings_path)
        self.bindings = bindings

    def configure(self, body):
        with self.controller.lock:
            if self.enabled:
                raise ValueError('Disable gamepad control before changing bindings.')
            operation = body.get('operation')
            if operation == 'cancel':
                self.learning = None
                self.binding_message = 'Binding cancelled.'
                return
            if operation == 'reset':
                self.save_bindings(dict(DEFAULT_BINDINGS))
                self.learning = None
                self.binding_message = 'Default bindings restored.'
                return
            action = body.get('action')
            if action not in DEFAULT_BINDINGS:
                raise ValueError('Unknown binding action.')
            if operation == 'clear':
                self.save_bindings(dict(self.bindings, **{action: None}))
                self.learning = None
                self.binding_message = 'Binding cleared.'
                return
            if operation != 'learn':
                raise ValueError('Unknown binding operation.')
            response = self.client.get('/status')
            response.raise_for_status()
            data = response.json()['input']
            if not self.ready(data):
                raise ValueError('Connect a supported gamepad first.')
            self._manual_stop_id = data['id']
            self._clear_pending()
            self.learning = dict(action=action, id=data['id'], until=time.monotonic()+15,
                                 released=not any(data['buttons'].values()),
                                 counts=dict(data.get('button_presses', {})))
            self.binding_message = 'Release held buttons, then press one button (15 seconds).'

    def capture(self, data):
        learn = self.learning
        if not self.ready(data) or data.get('id') != learn['id']:
            self.learning = None
            self.binding_message = 'Controller disconnected. Select Bind to try again.'
            return
        if time.monotonic() > learn['until']:
            self.learning = None
            self.binding_message = 'Binding timed out. Select Bind to try again.'
            return
        down = {k for k, value in data['buttons'].items() if value}
        counts = data.get('button_presses', {})
        if not learn['released']:
            learn['released'] = not down
            learn['counts'] = dict(counts)
            return
        pressed = down | {k for k, value in counts.items() if value > learn['counts'].get(k, 0)}
        if not pressed:
            return
        self.learning = None
        if len(pressed) != 1 or not pressed.issubset(BUTTON_NAMES):
            self.binding_message = 'Press only one supported button. Select Bind to try again.'
            return
        button = pressed.pop()
        other = next((a for a, b in self.bindings.items() if b == button and a != learn['action']), None)
        if other:
            self.binding_message = f'Button already assigned to {other}. Clear or rebind that action first.'
            return
        try:
            self.save_bindings(dict(self.bindings, **{learn['action']: button}))
            self.binding_message = 'Binding saved.'
        except (OSError, ValueError) as e:
            self.binding_message = f'Could not save binding: {e}'

    @staticmethod
    def ready(data):
        return (data.get('connected') and 0 <= time.monotonic() - data.get('stamp', 0) < .5
                and isinstance(data.get('id'), str))

    def reset_motion(self):
        self._smoothed_twist = [0., 0., 0.]
        self._roller_releasing = False

    @staticmethod
    def _smooth_twist(previous, target):
        smoothed = []
        for old, goal in zip(previous, target):
            value = TWIST_KEEP * old + (1. - TWIST_KEEP) * goal
            smoothed.append(0. if goal == 0. and abs(value) < TWIST_ZERO_EPS else value)
        return smoothed

    def _clear_pending(self):
        self.auto_pending = False
        self._neutral_since = self._pending_id = None

    def release(self, reason='', stop=True, *, manual=False):
        with self.controller.lock:
            active = self.enabled
            if manual and (active or self.auto_pending):
                self._manual_stop_id = self.identity if active else self._pending_id
            self._clear_pending()
            self.enabled = False
            self.reset_motion()
            self.error = reason
            if self.controller.input_source == 'gamepad':
                self.controller.input_source = 'web'
                if active and stop:
                    self.controller.set_mode('off')

    def enable(self, enabled):
        if not isinstance(enabled, bool):
            raise ValueError('enabled must be true or false.')
        if not enabled:
            self.release(manual=True)
            return
        response = self.client.get('/status')
        response.raise_for_status()
        data = response.json()['input']
        if not self.ready(data):
            raise ValueError('Connect a supported gamepad first.')
        if any(abs(x) > .05 for x in data['axes'].values()) or any(data['buttons'].values()):
            raise ValueError('Center the sticks and release all buttons before enabling control.')
        with self.controller.lock:
            if self.learning:
                raise ValueError('Finish or cancel button binding first.')
            if self.controller.mode in ('calibrate', 'servo_debug'):
                raise ValueError('Exit calibration or servo setup first.')
            self._take_control(data)

    def _take_control(self, data):
        # Select the input source only. Arming requires a later button edge.
        if self.controller.input_source == 'web':
            self.controller.twist = [0.] * 3
            self.controller.generation += 1
            self.controller.input_source = 'gamepad'
        self._clear_pending()
        self._manual_stop_id = None
        self.wait_for_neutral = False
        self.reset_motion()
        self.identity, self.buttons = data['id'], dict(data['buttons'])
        self.enabled, self.error = True, ''

    def _auto_enable(self, data):
        c = self.controller
        if (not self.ready(data) or not data.get('auto_enable')
                or data['id'] == self._manual_stop_id or c.input_source != 'web'
                or c.mode not in ('off', 'shadow') or c.arm_pending
                or (c.feedback and c.feedback.enabled)):
            self._clear_pending()
            return
        if self._pending_id != data['id']:
            self._clear_pending()
            self._pending_id = data['id']
        self.auto_pending = True
        self.error = ''
        # Require fresh, consecutive zero samples after the reader's deadzone.
        # A stick held at power-on is never used as a calibration reference.
        axes = data.get('axes', {})
        if (any(axes.get(k) != 0 for k in ('lx', 'ly', 'rx', 'ry'))
                or 'buttons' not in data or any(data['buttons'].values())):
            self._neutral_since = None
            return
        if self._neutral_since is None:
            self._neutral_since = data['stamp']
        elif data['stamp'] - self._neutral_since >= AUTO_NEUTRAL_S:
            self._take_control(data)

    def _run_binding(self, action):
        controller = self.controller
        match action:
            case 'walk':
                if controller.sitstand_phase == 'sit':
                    controller.set_sitstand('stand')
                    return 'stand'
                controller.set_mode('policy')
                return 'walk_mode'
            case 'hold':
                controller.set_mode('hold')
                return 'hold'
            case 'pick':
                controller.start_pick()
                return 'pick'
            case 'roulade':
                controller.start_roulade()
                return 'roulade'
            case 'sit' | 'left_kick' | 'right_kick':
                if (controller.mode not in ('hold', 'policy') or not controller.feedback
                        or not controller.feedback.enabled):
                    raise ValueError('Stand Duck up before using this action.')
                if action == 'sit':
                    controller.set_sitstand('sit')
                else:
                    controller.start_kick(action.removesuffix('_kick'))
                return action
            case 'roller':
                controller.set_roller_mode(not controller.roller_mode)
                self.wait_for_neutral = True
                return 'roller'

    def _start_sound(self, kind):
        if self.play_sound is None:
            self.sound_error = 'Duck sound playback is unavailable.'
            return
        if self._sound_worker is not None and self._sound_worker.is_alive():
            return
        self.sound_error = ''

        def play():
            try:
                self.play_sound(kind)
            except (OSError, ValueError) as error:
                with self.controller.lock:
                    self.sound_error = str(error)

        self._sound_worker = threading.Thread(target=play, name='gamepad-sound', daemon=True)
        self._sound_worker.start()

    def consume(self, data):
        with self.controller.lock:
            if self.learning:
                self.capture(data)
                return
            if not self.enabled:
                self._auto_enable(data)
                return
            if not self.ready(data) or data.get('id') != self.identity:
                self.release('Controller disconnected.')
                return
            if self.controller.mode in ('calibrate', 'servo_debug'):
                self.release('Gamepad control paused for calibration or servo setup.', stop=False)
                return
            buttons = data['buttons']
            pressed = {name for name, down in buttons.items() if down and not self.buttons.get(name)}
            self.buttons = dict(buttons)
            try:
                stopped = bool(buttons.get(self.bindings['off']))
                action_taken = False
                if stopped:
                    self.reset_motion()
                    self.controller.set_mode('off')
                    self.controller.input_source = 'gamepad'
                    if self.on_action is not None:
                        self.on_action('off')
                    self.error = ''
                    action_taken = True
                else:
                    for action, button in self.bindings.items():
                        if button not in pressed:
                            continue
                        if action in SOUND_BINDINGS:
                            self._start_sound(SOUND_BINDINGS[action])
                            break
                        kind = self._run_binding(action)
                        self.reset_motion()
                        if self.on_action is not None:
                            self.on_action(kind)
                        self.error = ''
                        action_taken = True
                        if self.controller.input_source != 'gamepad':
                            self.controller.twist = [0.] * 3
                            self.controller.generation += 1
                            self.controller.input_source = 'gamepad'
                        break
                target = [0., 0., 0.] if stopped else motion_from_input(data, roller=self.controller.roller_mode)
                if self.wait_for_neutral:
                    self.reset_motion()
                    if any(target):
                        return
                    self.wait_for_neutral = False
                if any(target):
                    self._roller_releasing = False
                roller_release = (not action_taken and bool(self.controller.roller_mode)
                                  and not any(target)
                                  and (bool(self._smoothed_twist[0]) or self._roller_releasing))
                if roller_release:
                    self._smoothed_twist = [0., 0., 0.]
                    self._roller_releasing = True
                    twist = [0., 0., 0.]
                else:
                    self._roller_releasing = False
                    twist = self._smoothed_twist = self._smooth_twist(self._smoothed_twist, target)
                if self.controller.input_source == 'web' and any(twist):
                    self.controller.input_source = 'gamepad'
                result = self.controller.command(
                    twist=twist, source='gamepad',
                    **({'roller_release': True} if roller_release else {}),
                )
                if roller_release:
                    gliding = (result.get('roller_gliding') if isinstance(result, dict)
                               else bool(vars(self.controller).get('_roller_pose')))
                    if not gliding:
                        self._roller_releasing = False
            except ValueError as e:
                self.error = str(e)

    def _poll_input(self):
        poll_path = getattr(self, '_poll_path', '/input')
        r = self.client.get(poll_path)
        if getattr(r, 'status_code', 200) == 404 and poll_path == '/input':
            self._poll_path = '/status'
            r = self.client.get('/status')
        r.raise_for_status()
        return r.json()['input']

    def run(self):
        while not self.stop_event.wait(.05 if self.enabled or self.learning or self.auto_pending else .25):
            try:
                self.consume(self._poll_input())
            except Exception:
                with self.controller.lock:
                    self._clear_pending()
                    if not self.enabled and not self.learning:
                        continue
                    self.learning = None
                    self.binding_message = 'Gamepad service disconnected.'
                    self.release('Gamepad service disconnected. Control stopped.')

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=2)
        self.release()
        self.client.close()


def register_gamepad(ui, controller, *, play_sound=None, on_action=None):
    path = os.environ.get('DUCK_GAMEPAD_SOCKET', str(Path(__file__).resolve().parents[1] / 'data/gamepad.sock'))
    client = httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url='http://gamepad',
                          timeout=httpx.Timeout(.5, connect=.3), trust_env=False)
    control = GamepadControl(controller, client, play_sound=play_sound, on_action=on_action)
    original = ui.app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app):
        async with original(app) as state:
            try:
                yield state
            finally:
                control.close()
    ui.app.router.lifespan_context = lifespan

    def status():
        try:
            r = client.get('/status')
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError):
            data = dict(bluetooth=dict(available=False, devices=[], error='Gamepad service unavailable.'),
                        input=dict(connected=False, devices=[]))
        data['control'] = control.status()
        return data

    async def action(path: str, request: Request):
        origin = request.headers.get('origin')
        if request.headers.get('x-duck-gamepad') != '1' or (origin and urlsplit(origin).netloc != request.headers.get('host')):
            return JSONResponse({'error': 'Request origin mismatch.'}, status_code=403)
        if path not in ('scan', 'stop-scan', 'connect', 'disconnect', 'forget', 'select', 'control', 'bindings', 'usb'):
            return JSONResponse({'error': 'Not found'}, status_code=404)
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > 4096:
                return JSONResponse({'error': 'Request too large.'}, status_code=413)
        import asyncio
        import json
        def apply():
            try:
                body = json.loads(data or b'{}')
                if not isinstance(body, dict):
                    raise ValueError('Expected an object.')
                if path == 'control':
                    control.enable(body.get('enabled'))
                elif path == 'bindings':
                    control.configure(body)
                else:
                    if path in ('connect', 'disconnect', 'forget', 'select'):
                        control.release(manual=True)
                    r = client.post('/' + path, json=body, timeout=10)
                    if r.status_code != 200:
                        raise ValueError(r.json().get('error', 'Bluetooth operation failed.'))
                return status()
            except (ValueError, OSError, httpx.HTTPError) as e:
                return JSONResponse({'error': str(e)}, status_code=400)
        return await asyncio.to_thread(apply)

    ui.expose_api('GET', '/api/gamepad/status', status)
    ui.expose_api('POST', '/api/gamepad/{path:path}', action)
    return control
