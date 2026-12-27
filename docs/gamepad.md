# Bluetooth gamepad control

Open **Settings → Gamepad** in Duck Cockpit. The panel follows the cockpit language. The standalone page at `http://<duck-host>:9527/gamepad.html` starts in Chinese for Chinese browser locales and in English otherwise, with a language button in the header.

1. Put an Xbox Bluetooth controller or Switch Pro controller into pairing mode.
2. Select **Scan for controllers**. The scan stops after 30 seconds.
3. Select **Pair & connect** beside the intended controller. Existing pairings offer **Connect**, **Disconnect**, and **Forget**.
4. Release both sticks and all buttons. A single paired and trusted Bluetooth gamepad automatically takes control after 350 ms of neutral input while Duck is idle and disarmed. No browser is required. Use **Cancel auto-enable** to keep web control or **Disable & torque off** to stop. To resume on the same connection, select **Enable gamepad control**.

At startup Duck allows the controller to reconnect first. If there is exactly one paired and trusted gamepad, Duck also tries to reconnect it during the first 45 seconds. No new device is paired automatically. USB controllers, multiple inputs and controllers whose Bluetooth identity cannot be verified still require manual selection and enablement.

Pairing and enabling the input source do not arm motors. Default buttons are Menu/Start for walk, the bottom face button (Xbox A) for default pose, and the right face button (Xbox B) for torque off. Move sticks directly; no LB modifier is required. Centering the sticks zeros movement. In ordinary walking, left Y maps to forward 0.2 / backward 0.18 m/s, left X to strafe ±0.3 m/s, and right X to yaw ±1.0 rad/s. In Roller mode the ranges are forward/backward ±0.4 m/s, strafe 0 and yaw ±0.25 rad/s. The input deadzone is 14% and remaining travel is rescaled to full range.

While gamepad control is enabled, periodic browser movement messages are ignored. Explicit browser mode controls and Torque off remain available. A disconnected/replaced gamepad, stale input snapshot, or failed worker connection disarms and releases the input source. A new trusted Bluetooth connection must pass the same neutral check again. Calibration and servo setup release gamepad ownership.

## Button binding

Disable gamepad control, choose **Bind** beside an action, release any held buttons, then press one controller button within 15 seconds. Learning consumes input without executing robot actions. A disconnect, timeout, multiple presses, or duplicate assignment leaves existing bindings unchanged. Use **Clear**, **Cancel binding**, or **Restore defaults** as needed. Keep a button assigned to **Torque off**.

- **Walk / get up** also stands Duck up from its seated posture.
- **Sit**, **Roller mode**, **Left kick**, and **Right kick** start unassigned. Existing custom bindings carry forward.
- **Roller mode** switches between normal walking and roller skating. Centre the sticks after switching to resume movement.
- **Duck calls** offers all seven sounds from the cockpit, each unassigned by default. Press its bound button once to play a call through Duck's speaker.

Mappings are saved atomically in `data/gamepad-bindings.json` and survive app and board restarts. Learning runs on the board. Press counters from evdev retain short presses between web polls.

## Architecture and installation

- `tools/gamepad/server.py`: system service using BlueZ D-Bus for scanning/pairing, with a pairing agent authorized only for the controller explicitly selected in the page. It is not the system default agent.
- `tools/gamepad/input_reader.py`: SDL2 (GameController + HIDAPI) with Linux evdev fallback, requiring both sticks and face buttons. Keyboard, mouse, and IMU sensor nodes are excluded. `backend.step()` runs outside the snapshot lock so slow Bluetooth/HIDAPI handshakes never stall status/input queries; when the kernel `hid-nintendo` module is loaded, SDL2 Switch HIDAPI is disabled automatically so the kernel driver owns Switch controllers. For Switch Pro devices that report centre in the raw Bluetooth packets while the kernel maps the right stick to approximately half travel left and down, the reader uses the same device’s read-only HID reports for the right stick. It keeps the 14% deadzone and drops the input if the corrected stream stalls.
- `python/gamepad.py`: firmware API and 20 Hz input worker. This does not change the 100 Hz servo loop, 50 Hz policy loop, or 2 Mbps Bridge link.
- The privileged worker exposes only `data/gamepad.sock` (root:arduino, 0660), not a network port. Browser mutations require same-origin requests with `X-Duck-Gamepad: 1`.

On this board:

```sh
sudo apt-get install python3-evdev python3-dbus python3-gi
sudo install -m 0644 tools/gamepad/duck-gamepad.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now duck-gamepad
```

The systemd unit uses the existing deployment path `/home/arduino/ArduinoApps/xgoduck_runtime_arduino`. Override `DUCK_GAMEPAD_SOCKET` in other firmware layouts. Restart the Linux app after installing the firmware API; do so with the robot supported and torque disabled.

## Unitree BLE remote

Remotes named `Unitree-*` offer **Connect BLE**. `Unitree-35630A` was verified with FFE0, notification characteristic FFE1 and write characteristic FFE2. The service forces LE/public address through the installed `/usr/bin/gatttool`, discovers handles and the CCCD, subscribes, and writes the eight ASCII bytes `59532b32`. No PIN or OS pairing is needed for this verified device. The BLE protocol reference is https://github.com/legion1581/unitree_ui/blob/main/docs/remote-control.md .

`unitree_remote.py` decodes finite, bounded 20-byte samples into the same input schema as evdev. It preserves button press counters for binding, supports shoulders, triggers, function keys and D-pad, and reports battery level. The app's existing explicit enable, neutral check, identity check and stale-input/disconnect protection apply. Connection selects the remote input but never arms motors. There is no automatic reconnection or silent fallback to another controller after link loss. Select **Connect BLE**, then explicitly enable control again. On other R3 firmware versions, protocol compatibility still needs checking.

## Compatibility

Xbox support requires a Bluetooth-capable controller; older proprietary Xbox Wireless models require a suitable receiver and driver. Input mappings follow Linux gamepad button positions, not Nintendo's printed A/B labels. Switch Pro requires `hid-nintendo`; the stock UNO Q Linux 7.0 kernel disables `CONFIG_HID_NINTENDO`. `tools/install-ai-support.sh` now installs `libsdl2-2.0-0` and automatically builds/loads `hid-nintendo` on Linux `7.0.*` using the checksum-verified vendored sources in `tools/gamepad/nintendo/` (no GitHub download required) whenever matching `linux-headers-$(uname -r)`, `make`, and `gcc` are available. To install or rebuild it manually on a matching Linux 7.0 system, run `sudo apt-get install -y "linux-headers-$(uname -r)" make gcc` followed by `sudo sh tools/gamepad/install-nintendo-driver.sh`. Separate Joy-Cons are not combined into a two-stick controller by this service. Third-party controllers work if Linux exposes the standard two-stick gamepad input capabilities.

Driver source: Linux v7.0 `drivers/hid/hid-nintendo.c` and `hid-ids.h` from https://github.com/torvalds/linux/tree/v7.0/drivers/hid . Compile against the exact running kernel headers; a kernel upgrade requires rebuilding the module. Do not force-load a mismatched module.

## Tests

```sh
python3 tools/test-gamepad.py
python3 tools/test-web-control.py
node tools/test-web-events.js
```

Unit tests cover normalization, deadzone, device filtering, deliberate enable, button edge detection, stop priority, connection loss, input-source handoff, and retained sensor protection. Real Bluetooth pairing and physical button mapping still require a controller in pairing mode.
