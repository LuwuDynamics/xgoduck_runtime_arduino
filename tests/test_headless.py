import asyncio
import contextlib
from email.utils import formatdate
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch
import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'python'), str(ROOT / 'tools/ai-support'),
               str(ROOT / 'python/vendor/luwu_os/apps/voice_chat')]
from onboarding import Onboarding, CloudProbe, HardwareClient, ota_url
from voice_config import VoiceConfig
from provisioning import (Session, Wifi, frame, crc, wifi_frames, split_nmcli, run_command, wifi_device_status,
    CTRL, DATA, SSID, PASSWORD, CONNECT, STATUS, SCAN, WIFI_STATE, WIFI_LIST, CUSTOM,
    FRAGMENT, CHECKSUM, REQUIRE_ACK, read_board_serial_number)
from blufi import (SetupManager, Peripheral, Advertisement, Notify, Write, DeviceName,
                   MgmtAdvertisement, build_adv_data, parse_adv_features, UUID)
from install_config import write_units
from startup_ip_display import display_startup_ip

IDENTITY = '02:12:34:56:AB:CD'
BOARD_SERIAL = '001234'
MQTT = {'endpoint': 'mock:1883', 'client_id': 'fixture', 'password': 'test-only-secret'}


class FakeHardware:
    def __init__(self):
        self.connected, self.advertising = False, True
        self.ipv4 = None
        self.device_id = IDENTITY
        self.calls = []

    async def snapshot(self):
        return dict(network=dict(connected=self.connected, ipv4=self.ipv4), advertising=self.advertising, device_id=self.device_id,
                    name='XGO-DuckABCD', error='')

    async def advertise(self, enabled):
        self.advertising = enabled
        self.calls.append(enabled)

    async def close(self):
        pass


class LifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.config = VoiceConfig(self.folder / 'voice.json')
        self.config.update({'cloud_region': 'cn'})
        self.hardware = FakeHardware()
        self.probe = AsyncMock(return_value=dict(bound=False, mqtt={}))
        self.now = 1.
        self.onboard = Onboarding(self.config, self.hardware, self.probe, self.folder, clock=lambda: self.now)
        self.env = patch.dict(os.environ, DUCK_DEVICE_ID=IDENTITY)
        self.env.start()
        self.addCleanup(self.env.stop)

    async def asyncTearDown(self):
        await self.onboard.cancel_probe()

    async def tick(self, seconds=4):
        self.now += seconds
        await self.onboard.step()
        await asyncio.sleep(0)
        await self.onboard.step()

    async def test_first_boot_without_audio_keeps_advertising_after_binding(self):
        await self.tick()
        self.assertEqual(self.onboard.snapshot()['state'], 'awaiting_network')
        self.probe.assert_not_called()
        self.hardware.connected = True
        await self.tick()
        self.assertFalse(self.onboard.ready)
        self.assertFalse(self.onboard.bound)
        self.assertTrue(self.hardware.advertising)
        # Already online but unbound must never shut down the phone's setup session.
        await self.tick(20)
        self.assertTrue(self.hardware.advertising)
        self.probe.return_value = dict(bound=True, mqtt=MQTT)
        await self.tick()
        self.assertTrue(self.onboard.ready)
        await self.tick(31)  # Periodic binding confirmation must leave BluFi available.
        self.assertEqual(self.onboard.snapshot()['state'], 'ready')
        self.assertTrue(self.onboard.snapshot()['advertising'])
        self.assertNotIn(False, self.hardware.calls)
        self.assertNotIn('test-only-secret', json.dumps(self.onboard.snapshot()))
        self.assertEqual((self.folder / 'binding.json').stat().st_mode & 0o777, 0o600)

    async def test_bound_restart_reenables_blufi_and_keeps_it_on_across_rebinding(self):
        self.hardware.connected = True
        self.probe.return_value = dict(bound=True, mqtt=MQTT)
        await self.tick()
        self.hardware.advertising = False  # A previous App may have stopped advertising.
        self.hardware.calls.clear()
        self.onboard = Onboarding(self.config, self.hardware, self.probe, self.folder, clock=lambda: self.now)
        await self.tick()
        self.assertTrue(self.onboard.ready)
        self.assertEqual(self.hardware.calls, [True])
        self.probe.return_value = dict(bound=False, mqtt={})
        await self.tick(31)
        self.assertFalse(self.onboard.ready)
        self.assertEqual(self.onboard.mqtt, {})
        self.probe.return_value = dict(bound=True, mqtt=dict(MQTT, client_id='new-client'))
        await self.tick()
        self.assertTrue(self.onboard.ready)
        self.assertEqual(self.onboard.mqtt['client_id'], 'new-client')
        self.assertTrue(self.hardware.advertising)
        self.assertNotIn(False, self.hardware.calls)

    async def test_ipv4_is_current_and_clears_on_disconnect(self):
        self.hardware.connected = True
        self.hardware.ipv4 = '192.168.31.20'
        await self.tick()
        self.assertEqual(self.onboard.snapshot()['ipv4'], '192.168.31.20')
        self.hardware.ipv4 = '192.168.31.244'
        await self.tick()
        self.assertEqual(self.onboard.snapshot()['ipv4'], '192.168.31.244')
        self.hardware.connected = False
        await self.tick()
        self.assertIsNone(self.onboard.snapshot()['ipv4'])

    async def test_ip_display_retries_an_unready_router(self):
        with patch('startup_ip_display.send_address', side_effect=[TimeoutError(), True]) as send, \
             patch('startup_ip_display.asyncio.sleep', new_callable=AsyncMock):
            await display_startup_ip(lambda: '192.168.31.244')
        self.assertEqual([tuple(call.args[0].packed) for call in send.call_args_list], [(192, 168, 31, 244)] * 2)

    async def test_cached_binding_offline_recovery_and_unknown_cloud_are_separate(self):
        self.hardware.connected = True
        self.probe.return_value = dict(bound=True, mqtt=MQTT)
        await self.tick()
        restored = Onboarding(self.config, self.hardware, self.probe, self.folder, clock=lambda: self.now)
        self.onboard = restored
        self.hardware.connected = False
        await self.tick()
        self.assertTrue(restored.bound)
        self.assertFalse(restored.ready)
        self.assertTrue(self.hardware.advertising)
        self.hardware.connected = True
        self.probe.side_effect = httpx.ConnectError('fixture unavailable')
        await self.tick()
        self.assertTrue(restored.ready)
        self.assertTrue(restored.snapshot()['cached'])
        self.assertEqual(restored.snapshot()['cloud_error'], 'ConnectError')

    async def test_server_unbind_overrides_cache_and_region_does_not_reuse_other_cloud(self):
        self.hardware.connected = True
        self.probe.return_value = dict(bound=True, mqtt=MQTT)
        await self.tick()
        self.probe.return_value = dict(bound=False, mqtt={})
        await self.tick(31)
        self.assertFalse(self.onboard.ready)
        self.assertEqual(self.onboard.mqtt, {})
        self.assertTrue(self.hardware.advertising)
        self.config.update({'cloud_region': 'global'})
        self.probe.side_effect = httpx.ConnectError('fixture')
        await self.tick()
        self.assertIsNone(self.onboard.bound)
        self.assertFalse(self.onboard.ready)

    async def test_restored_unbound_state_is_cached_until_the_cloud_confirms_it(self):
        self.hardware.connected = True
        await self.tick()
        self.assertFalse(self.onboard.snapshot()['cached'])
        self.onboard = Onboarding(self.config, self.hardware, self.probe, self.folder, clock=lambda: self.now)
        self.probe.side_effect = httpx.ConnectError('fixture unavailable')
        await self.tick()
        self.assertEqual(self.onboard.snapshot()['state'], 'awaiting_binding')
        self.assertTrue(self.onboard.snapshot()['cached'])
        self.probe.side_effect = None
        await self.tick()
        self.assertFalse(self.onboard.snapshot()['cached'])

    async def test_unbound_discovery_does_not_choose_from_language_or_phone_files(self):
        self.hardware.connected = True
        self.config.update({'cloud_region': None, 'language': 'en'})
        # An obsolete phone-written file must never select a cloud.
        (self.folder / 'cloud-region').write_text('global')
        await self.tick()
        self.assertEqual(self.onboard.snapshot()['state'], 'awaiting_binding')
        self.assertFalse(self.onboard.ready)
        self.probe.assert_awaited_once()
        self.assertIsNone(self.config.get()['cloud_region'])
        self.assertTrue(self.hardware.advertising)
        self.config.update({'cloud_region': 'cn'})
        self.probe.return_value = dict(bound=True, mqtt=MQTT)
        await self.tick()
        self.assertTrue(self.onboard.ready)
        self.assertIn('xl-api.xgorobot.com', ota_url(self.config.get()))
        generation = self.onboard.generation
        self.config.update({'language': 'cn'})
        await self.tick()
        self.assertEqual(self.onboard.generation, generation)
        self.assertTrue(self.onboard.ready)
        self.config.update({'cloud_region': 'global'})
        self.probe.side_effect = httpx.ConnectError('fixture')
        await self.tick()
        self.assertIsNone(self.onboard.bound)
        self.assertEqual(self.onboard.mqtt, {})
        self.assertFalse(self.onboard.ready)
        self.assertIn('xl-api.luwudynamics.ai', ota_url(self.config.get()))

    async def test_discovered_region_is_saved_after_wifi_and_uses_the_matching_cache(self):
        self.config.update({'cloud_region': None, 'language': 'en'})
        self.probe.return_value = dict(bound=True, mqtt=MQTT, auto_region='cn')
        await self.tick()
        self.probe.assert_not_called()
        self.assertEqual(self.onboard.snapshot()['state'], 'awaiting_network')
        self.hardware.connected = True
        await self.tick()
        self.assertEqual(self.config.region_status()['cloud_region'], 'cn')
        self.assertEqual(self.config.get()['language'], 'en')
        self.assertTrue(self.onboard.ready)
        self.assertTrue(self.onboard.ready_for(ota_url({'cloud_region': 'cn'})))
        self.assertFalse(self.onboard.ready_for(ota_url({'cloud_region': 'global'})))
        self.assertEqual(self.onboard.snapshot()['cloud_region'], 'cn')
        self.assertEqual(self.onboard.mqtt, MQTT)
        restored = Onboarding(self.config, self.hardware, self.probe, self.folder, clock=lambda: self.now)
        restored.load(restored._binding_key(ota_url(self.config.get())))
        self.assertEqual(restored.mqtt, MQTT)
        await self.tick()
        self.probe.assert_awaited_once()

    async def test_unselected_region_retries_quickly_then_slows_and_recovers_after_wifi_loss(self):
        self.config.update({'cloud_region': None})
        self.hardware.connected = True
        await self.tick(0)
        self.assertEqual(self.onboard.snapshot()['state'], 'awaiting_binding')
        self.assertFalse(self.onboard.bound)
        await self.tick(4)
        self.probe.assert_awaited_once()
        await self.tick(1)
        self.assertEqual(self.probe.await_count, 2)

        self.probe.side_effect = httpx.ReadTimeout('fixture')
        await self.tick(55)
        self.assertIsNone(self.onboard.bound)
        self.assertEqual(self.onboard.snapshot()['state'], 'checking_binding')
        self.assertEqual(self.onboard.snapshot()['cloud_error'], 'ReadTimeout')
        await self.tick(29)
        self.assertEqual(self.probe.await_count, 3)
        await self.tick(1)
        self.assertEqual(self.probe.await_count, 4)

        self.hardware.connected = False
        await self.tick(0)
        self.assertEqual(self.onboard.snapshot()['state'], 'awaiting_network')
        self.hardware.connected = True
        self.probe.side_effect = None
        await self.tick(0)
        self.assertEqual(self.probe.await_count, 5)
        self.assertEqual(self.onboard.next_probe, self.now + 5)
        self.assertTrue(self.hardware.advertising)
        self.assertFalse((self.folder / 'binding.json').exists())
        self.probe.return_value = dict(bound=True, mqtt=MQTT, auto_region='global')
        await self.tick(5)
        self.assertEqual(self.config.region_status()['cloud_region'], 'global')
        self.assertTrue(self.onboard.ready)

    async def test_manual_region_wins_if_it_is_set_while_discovery_completes(self):
        self.config.update({'cloud_region': None})
        self.hardware.connected = True
        self.probe.return_value = dict(bound=True, mqtt=MQTT, auto_region='cn')
        await self.onboard.step()
        await asyncio.sleep(0)
        snapshot = self.hardware.snapshot

        async def select_manually():
            self.config.select_region('global')
            return await snapshot()

        with patch.object(self.hardware, 'snapshot', side_effect=select_manually):
            await self.onboard.step()
        await asyncio.sleep(0)
        self.assertEqual(self.probe.await_args.args[0]['cloud_region'], 'global')
        self.assertEqual(self.config.region_status()['cloud_region'], 'global')
        self.assertFalse(self.onboard.ready)
        self.assertEqual(self.onboard.mqtt, {})
        self.assertFalse((self.folder / 'binding.json').exists())

    async def test_mqtt_refresh_uses_selected_cloud_and_honors_revocation(self):
        self.hardware.connected = True
        self.probe.return_value = dict(bound=True, mqtt=MQTT)
        await self.tick()
        url = ota_url(self.config.get())
        self.probe.return_value = dict(bound=True, mqtt=dict(MQTT, password='new-fixture'))
        refreshed = await self.onboard.refresh_credentials(url)
        self.assertEqual(refreshed['password'], 'new-fixture')
        self.probe.return_value = dict(bound=False, mqtt={})
        self.assertIsNone(await self.onboard.refresh_credentials(url))
        self.assertFalse(self.onboard.ready)
        self.assertEqual(self.onboard.mqtt, {})
        self.config.update({'cloud_region': 'global'})
        self.probe.reset_mock()
        self.assertIsNone(await self.onboard.refresh_credentials(url))
        self.probe.assert_not_called()

    async def test_unknown_or_invalid_cloud_never_marks_device_bound(self):
        self.hardware.connected = True
        self.probe.return_value = dict(bound=True, mqtt={})
        await self.tick()
        self.assertIsNone(self.onboard.bound)
        self.assertFalse(self.onboard.ready)
        self.assertTrue(self.hardware.advertising)
        self.probe.side_effect = asyncio.TimeoutError()
        await self.tick()
        self.assertIsNone(self.onboard.bound)
        self.assertFalse(self.onboard.ready)

    async def test_root_and_chat_identity_mismatch_disables_misleading_bluetooth_binding(self):
        self.hardware.connected = True
        self.hardware.device_id = '02:12:34:56:00:01'
        self.probe.return_value = dict(bound=True, mqtt=MQTT)
        await self.tick()
        self.assertFalse(self.onboard.ready)
        self.assertTrue(self.onboard.snapshot()['identity_mismatch'])
        self.assertEqual(self.onboard.snapshot()['state'], 'hardware_error')
        self.assertFalse(self.hardware.advertising)
        self.hardware.device_id = IDENTITY
        await self.tick()
        self.assertTrue(self.onboard.ready)
        self.assertTrue(self.hardware.advertising)

    async def test_network_loss_cancels_an_inflight_probe_and_runtime_stop_cleans_up(self):
        self.hardware.connected = True
        entered, cancelled = asyncio.Event(), asyncio.Event()
        async def slow(_):
            entered.set()
            try:
                await asyncio.sleep(30)
            finally:
                cancelled.set()
        self.probe.side_effect = slow
        await self.onboard.step()
        await entered.wait()
        self.hardware.connected = False
        await self.onboard.step()
        self.assertTrue(cancelled.is_set())
        self.assertIsNone(self.onboard.probe_task)

    async def test_rotating_credentials_do_not_interrupt_an_active_chat_session(self):
        self.hardware.connected = True
        self.probe.return_value = dict(bound=True, mqtt=MQTT)
        await self.tick()
        generation = self.onboard.generation
        self.probe.return_value = dict(bound=True, mqtt=dict(MQTT, password='rotated-fixture'))
        await self.tick(31)
        self.assertTrue(self.onboard.ready)
        self.assertEqual(self.onboard.generation, generation)
        self.assertEqual(self.onboard.mqtt['password'], 'rotated-fixture')


class PacketTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.notifications, self.events = [], []
        self.wifi = type('Network', (), dict(scan=AsyncMock(return_value=[('办公室:A', -40)]),
            status=AsyncMock(return_value={'connected': True}), connect=AsyncMock(return_value=True)))()
        async def send(raw):
            self.notifications.append(raw)
        self.session = Session(IDENTITY, self.wifi, send, lambda event, data: self.events.append(event))
        self.session.notifying = True

    async def test_phone_custom_frames_cannot_select_cloud_or_trigger_motion(self):
        for seq, payload in enumerate((b'cloud:cn', b'cloud:global', b'Duck.RemoteMove')):
            await self.session.feed(frame(DATA, CUSTOM, seq, payload))
        self.assertEqual(self.events, [])
        self.wifi.connect.assert_not_called()
        self.assertEqual(self.notifications, [])

    async def asyncTearDown(self):
        await self.session.close()

    async def test_serial_extends_mac_in_status_and_successful_connect(self):
        self.session = Session(IDENTITY, self.wifi, self.session.send, serial_number=BOARD_SERIAL)
        self.session.notifying = True
        await self.session.status()
        self.session.phone_done.set()
        await self.session.connect('office', 'fixture-password')
        reports = [packet for packet in self.notifications if packet[0] >> 2 == CUSTOM]
        self.assertEqual(len(reports), 3)
        for packet in reports:
            self.assertEqual(packet[3], 13)
            self.assertEqual(packet[4:10].hex(':').upper(), IDENTITY)
            self.assertEqual(packet[10:], b'\x02001234')
            self.assertLessEqual(len(packet), 20)

    async def test_ios_checksum_fragmented_password_ack_and_stable_binding_id(self):
        self.assertEqual(crc(b'123456789'), bytes.fromhex('4ed6'))
        await self.session.feed(frame(DATA, SSID, 0, '办公室:A'.encode(), CHECKSUM))
        password = b'fixture-password'
        await self.session.feed(frame(DATA, PASSWORD, 1, len(password).to_bytes(2, 'little') + password[:8],
                                      CHECKSUM | FRAGMENT | REQUIRE_ACK))
        await self.session.feed(frame(DATA, PASSWORD, 2, password[8:], CHECKSUM))
        await self.session.feed(frame(CTRL, CONNECT, 3, flags=CHECKSUM))
        # Repeated connect commands must not open a second nmcli connection.
        await self.session.feed(frame(CTRL, CONNECT, 4))
        for _ in range(60):
            if any(raw[0] >> 2 == CUSTOM for raw in self.notifications):
                break
            await asyncio.sleep(.01)
        self.session.phone_done.set()
        await self.session.connect_task
        self.wifi.connect.assert_awaited_once_with('办公室:A', 'fixture-password')
        raw_id = bytes.fromhex(IDENTITY.replace(':', ''))
        self.assertEqual([raw[4:] for raw in self.notifications if raw[0] >> 2 == CUSTOM], [raw_id, raw_id])
        self.assertEqual([raw[2] for raw in self.notifications], list(range(len(self.notifications))))
        self.assertEqual(self.session.password, '')
        self.assertEqual(self.events[-1], 'provisioned')

    async def test_malformed_crc_encrypted_and_mismatched_fragments_never_reach_wifi(self):
        valid = frame(DATA, PASSWORD, 0, b'fixture-password', CHECKSUM)
        for raw in (b'\x01', valid[:-1], valid[:-1] + bytes([valid[-1] ^ 1]), frame(DATA, PASSWORD, 0, b'x', 1)):
            with self.assertRaises(ValueError):
                await self.session.feed(raw)
        await self.session.feed(frame(DATA, SSID, 1, b'\x04\x00test', FRAGMENT))
        with self.assertRaises(ValueError):
            await self.session.feed(frame(DATA, PASSWORD, 2, b'no'))
        self.wifi.connect.assert_not_called()
        self.assertEqual(self.session.password, '')

    async def test_wifi_scan_empty_response_and_reconnect_clear_old_credentials(self):
        self.wifi.scan.return_value = []
        await self.session.feed(frame(CTRL, SCAN, 0))
        await self.session.scan_task
        self.assertEqual(self.notifications[0][0] >> 2, WIFI_LIST)
        self.assertEqual(self.notifications[0][3], 0)
        self.session.password, self.session.ssid = 'fixture-password', 'old'
        self.session.reset()
        self.assertEqual((self.session.password, self.session.ssid, self.session.seq), ('', '', -1))

    async def test_list_fragments_fit_mtu_and_keep_unicode_ssids(self):
        aps = [('办公室:A', -38), ('B' * 32, -80), ('guest', -50)]
        chunks = wifi_frames(aps)
        blob = b''.join(payload[2:] if flags & FRAGMENT else payload for payload, flags in chunks)
        recovered = []
        while blob:
            length, rssi = blob[0], blob[1] - 256
            recovered.append((blob[2:1 + length].decode(), rssi))
            blob = blob[1 + length:]
        self.assertEqual(recovered, aps)
        for seq, (payload, flags) in enumerate(chunks):
            self.assertLessEqual(len(frame(DATA, WIFI_LIST, seq, payload, flags)), 20)

    async def test_status_does_not_interleave_a_fragmented_wifi_list(self):
        self.wifi.scan.return_value = [('long-network-name-' + str(i), -40) for i in range(5)]
        await self.session.feed(frame(CTRL, SCAN, 0))
        while not self.notifications:
            await asyncio.sleep(.005)
        status = asyncio.create_task(self.session.status())
        await self.session.scan_task
        await status
        types = [raw[0] >> 2 for raw in self.notifications]
        last_list = max(i for i, kind in enumerate(types) if kind == WIFI_LIST)
        self.assertTrue(all(kind == WIFI_LIST for kind in types[:last_list + 1]))
        self.assertEqual(types[last_list + 1:], [WIFI_STATE, CUSTOM])

    async def test_connect_timeout_notifies_failure_before_slow_rollback_finishes(self):
        restoring, release = asyncio.Event(), asyncio.Event()
        async def slow(*_):
            try:
                await asyncio.sleep(30)
            finally:
                restoring.set()
                await release.wait()
        self.wifi.connect.side_effect = slow
        self.session.connect_timeout = .03
        await self.session.feed(frame(CTRL, CONNECT, 0))
        for _ in range(100):
            if self.notifications:
                break
            await asyncio.sleep(.005)
        self.assertEqual(self.notifications[0][4:7], bytes([1, 1, 0]))
        self.assertTrue(self.session.busy)
        await asyncio.wait_for(restoring.wait(), 1)
        release.set()
        await self.session.connect_task
        self.assertEqual(self.events[-1], 'connect_failed')


class WifiTest(unittest.IsolatedAsyncioTestCase):
    async def test_status_reads_the_wifi_ipv4_and_ignores_link_local(self):
        async def run(args, **kwargs):
            if 'GENERAL.STATE,IP4.ADDRESS' in args:
                return 0, ('GENERAL.STATE:100 (connected)\nIP4.ADDRESS[1]:169.254.0.123/16\n'
                           'IP4.ADDRESS[2]:192.168.31.20/24\nIP4.ADDRESS[3]:192.168.2.20/24\n')
            return 0, 'profile-uuid:wlan0\n'
        result = await Wifi(run).status()
        self.assertTrue(result['connected'])
        self.assertEqual(result['ipv4'], '192.168.31.20')
        self.assertEqual(result['connection_uuid'], 'profile-uuid')

    async def test_scan_handles_escaped_ssid_colons_backslashes_and_duplicates(self):
        async def run(args, **kwargs):
            if 'SSID,SIGNAL' in args:
                self.assertEqual(kwargs['locale'], 'C.UTF-8')
                return 0, 'Office\\:A:65\nOffice\\:A:85\nSlash\\\\Name:50\n办公室:70\n:99\n'
            return 0, ''
        aps = await Wifi(run).scan()
        self.assertEqual(aps, [('Office:A', -15), ('办公室', -30), ('Slash\\Name', -50)])

    def test_current_wifi_status_preserves_chinese_ssid(self):
        with patch('provisioning.subprocess.run', return_value=Mock(stdout='*:小鸭实验:85\n')) as run:
            self.assertEqual(wifi_device_status(), {'type': 'wifi', 'ssid': '小鸭实验', 'signal': 'strong'})
        self.assertEqual(run.call_args.kwargs['env']['LC_ALL'], 'C.UTF-8')
        self.assertEqual(run.call_args.kwargs['env']['LANG'], 'C.UTF-8')

    def test_current_wifi_status_includes_valid_ipv4_and_ignores_link_local(self):
        def fake_run(args, **kwargs):
            if 'wifi' in args:
                return Mock(stdout='*:小鸭实验:85\n')
            if 'GENERAL.STATE,IP4.ADDRESS' in args:
                return Mock(stdout='GENERAL.STATE:100 (connected)\nIP4.ADDRESS[1]:169.254.0.123/16\n'
                                   'IP4.ADDRESS[2]:192.168.31.87/24\n')
            return Mock(stdout='')

        with patch('provisioning.subprocess.run', side_effect=fake_run):
            self.assertEqual(
                wifi_device_status(),
                {'type': 'wifi', 'ssid': '小鸭实验', 'signal': 'strong', 'ip': '192.168.31.87'},
            )

    def test_current_wifi_status_returns_ip_even_when_wifi_list_fails(self):
        def fake_run(args, **kwargs):
            if 'wifi' in args:
                raise OSError('nmcli wifi list failed')
            return Mock(stdout='GENERAL.STATE:100 (connected)\nIP4.ADDRESS[1]:192.168.31.118/24\n')

        with patch('provisioning.subprocess.run', side_effect=fake_run):
            self.assertEqual(wifi_device_status(), {'type': 'wifi', 'ip': '192.168.31.118'})

    async def exercise_connection(self, success):
        active, candidate, calls = 'old-id', None, []
        async def run(args, **kwargs):
            nonlocal active, candidate
            calls.append(args)
            if 'GENERAL.STATE,IP4.ADDRESS' in args:
                return 0, 'GENERAL.STATE:' + ('100 (connected)' if active else '30 (disconnected)') + '\n'
            if 'UUID,DEVICE' in args:
                return 0, active + ':wlan0\n' if active else ''
            if 'UUID,NAME' in args:
                return 0, 'old-id:ExistingUserNetwork\n'
            if 'add' in args:
                candidate = args[args.index('connection.uuid') + 1]
            if 'up' in args:
                requested = args[args.index('uuid') + 1]
                if requested == candidate:
                    active = candidate if success else None
                    return (0 if success else 1), ''
                active = requested
            return 0, ''
        result = await Wifi(run).connect('Office:A', 'fixture-password')
        self.assertEqual(result, success)
        self.assertEqual(active, candidate if success else 'old-id')
        deletes = [args[args.index('uuid') + 1] for args in calls if 'delete' in args]
        self.assertNotIn('old-id', deletes)
        if not success:
            self.assertEqual(deletes, [candidate])

    async def test_failed_new_network_preserves_and_restores_existing_profile(self):
        await self.exercise_connection(False)

    async def test_success_keeps_other_user_profiles_and_uses_permanent_mac(self):
        await self.exercise_connection(True)

    async def test_nmcli_timeout_and_cancellation_reap_children(self):
        processes = []
        real = asyncio.create_subprocess_exec
        async def tracked(*args, **kwargs):
            proc = await real(*args, **kwargs)
            processes.append(proc)
            return proc
        with patch('provisioning.asyncio.create_subprocess_exec', side_effect=tracked):
            rc, _ = await run_command([sys.executable, '-c', 'import time;time.sleep(30)'], timeout=.05)
            self.assertEqual(rc, -1)
            task = asyncio.create_task(run_command([sys.executable, '-c', 'import time;time.sleep(30)']))
            while len(processes) < 2:
                await asyncio.sleep(.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        for proc in processes:
            self.assertIsNotNone(proc.returncode)
            with self.assertRaises(ProcessLookupError):
                os.kill(proc.pid, 0)


class HostConfigurationTest(unittest.IsolatedAsyncioTestCase):
    async def test_boot_units_quote_paths_and_order_official_daemon_after_hardware(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            write_units('/home/arduino/Duck 100% App', IDENTITY, target)
            unit = (target / 'xgoduck-ai-hardware.service').read_text()
            self.assertIn('Duck 100%% App/data/gamepad.sock', unit)
            self.assertIn('--device-id ' + IDENTITY, unit)
            self.assertIn('CPUAffinity=2 3', unit)
            self.assertIn('Nice=10', unit)
            self.assertIn('WantedBy=multi-user.target', unit)
            self.assertIn('CPUAffinity=1', (target / 'arduino-router.service.d/xgoduck-ai.conf').read_text())
            self.assertIn('After=xgoduck-ai-hardware.service', (target / 'arduino-app-cli.service.d/xgoduck-ai.conf').read_text())
            self.assertIn('ExecStartPre=/usr/bin/python3 /usr/local/lib/xgoduck-ai-support/sketch_cache.py "/home/arduino/Duck 100%% App"',
                          (target / 'arduino-app-cli.service.d/xgoduck-ai.conf').read_text())
            usb = (target / 'xgoduck-ai-usb-startup.service').read_text()
            self.assertIn('Type=oneshot', usb)
            self.assertIn('RemainAfterExit=yes', usb)
            self.assertIn('Before=xgoduck-ai-hardware.service arduino-app-cli.service', usb)
            self.assertIn('xgoduck-ai-usb-startup.service', unit)

    async def test_installed_release_checks_firmware_before_default_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'xgoduck-release'
            root.mkdir()
            (root / 'release.yaml').write_text('target: unoq\n')
            system = Path(directory) / 'system'
            write_units(root, IDENTITY, system)
            dropin = (system / 'arduino-app-cli.service.d/xgoduck-ai.conf').read_text()
            self.assertIn(f'release_firmware.py --if-default "{root}"', dropin)
            self.assertIn('TimeoutStartSec=10min', dropin)
            self.assertNotIn('sketch_cache.py', dropin)
            hardware = (system / 'xgoduck-ai-hardware.service').read_text()
            self.assertIn(f'--socket "{root}/data/gamepad.sock"', hardware)

    async def test_first_boot_retry_is_only_for_our_default_and_never_after_manual_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            root, default = Path(directory), Path(directory) / 'default.app'
            default.write_text(str(root))
            run = AsyncMock(return_value=(0, ''))
            manager = SetupManager(IDENTITY, app_root=root, default_file=default, run=run)
            manager.event('provisioned', {})
            await manager.recover_default_app()
            await manager.recover_default_app()
            run.assert_awaited_once_with(['systemctl', 'try-restart', 'arduino-app-cli.service'], timeout=8)
            run.reset_mock()
            manager.restarted = False
            manager.request(False)  # Python already ran; a later manual Stop must stay stopped.
            await manager.recover_default_app()
            run.assert_not_called()
            manager.app_seen = False
            default.write_text(str(root / 'another-app'))
            await manager.recover_default_app()
            run.assert_not_called()

    async def test_setup_manager_throttles_idle_wifi_status_polls_and_refreshes_on_request(self):
        class FakePeripheral:
            name = 'XGO-Duck'
            busy = False
            def __init__(self, *args):
                self.started = 0
                self.stopped = 0
            async def start(self):
                self.started += 1
            async def stop(self):
                self.stopped += 1
            async def healthy(self):
                return True

        wifi = Mock()
        wifi.status = AsyncMock(return_value={'available': True, 'connected': True, 'ipv4': '192.168.31.115', 'connection_uuid': 'u'})
        manager = SetupManager(IDENTITY, wifi=wifi, peripheral=FakePeripheral,
                               poll_sleep_s=.01, active_poll_s=.05, idle_poll_s=10.0)
        manager.request(False)
        task = asyncio.create_task(manager.run())
        try:
            await asyncio.sleep(.06)
            self.assertEqual(wifi.status.await_count, 1)
            manager.request(True)
            await asyncio.sleep(.03)
            self.assertGreaterEqual(wifi.status.await_count, 2)
            self.assertTrue(manager.snapshot()['advertising'])
            polls = wifi.status.await_count
            await asyncio.sleep(.08)
            self.assertEqual(wifi.status.await_count, polls)
            manager.peripheral.busy = True
            manager.request(True)
            async with asyncio.timeout(1):
                while wifi.status.await_count < polls + 2:
                    await asyncio.sleep(.01)
            self.assertGreaterEqual(wifi.status.await_count, polls + 2)
            self.assertEqual((manager.peripheral.started, manager.peripheral.stopped), (1, 0))
        finally:
            manager.closing = True
            await asyncio.wait_for(task, 1)

    def test_blufi_device_name_characteristic_is_strictly_read_only(self):
        from dbus_next import DBusError, Variant
        from dbus_next.service import ServiceInterface
        char = DeviceName('XGO-DuckABCD')
        self.assertEqual(char.UUID, UUID.format('ff03'))
        self.assertEqual(char.Flags, ['read'])
        self.assertEqual(char.Value, b'XGO-DuckABCD')
        self.assertEqual([(m.name, m.in_signature, m.out_signature) for m in ServiceInterface._get_methods(char)],
                         [('ReadValue', 'a{sv}', 'ay')])
        self.assertEqual(char.ReadValue.__wrapped__(char, {}), b'XGO-DuckABCD')
        self.assertEqual(char.ReadValue.__wrapped__(char, {'offset': Variant('q', 4)}), b'DuckABCD')
        with self.assertRaises(DBusError):
            char.ReadValue.__wrapped__(char, {'offset': Variant('q', 99)})

    def test_mgmt_adv_data_packs_service_uuid_and_complete_local_name_in_legacy_limit(self):
        adv = build_adv_data('XGO-Duck8469')
        self.assertLessEqual(len(adv), 28)  # Leaves 3 bytes for kernel-managed Flags (total <= 31B)
        self.assertEqual(adv[:4], bytes([3, 0x03, 0xFF, 0xFF]))
        self.assertEqual(adv[4:6], bytes([13, 0x09]))
        self.assertEqual(adv[6:], b'XGO-Duck8469')

        long_adv = build_adv_data('XGO-Duck-Super-Long-Name-Exceeding-Limit')
        self.assertLessEqual(len(long_adv), 28)
        self.assertEqual(long_adv[5], 0x08)  # Shortened Local Name when truncated

        import struct
        parsed = parse_adv_features(struct.pack('<IBBBB', 0x0F, 251, 251, 16, 2) + bytes([1, 5]))
        self.assertEqual(parsed['max_instances'], 16)
        self.assertEqual(parsed['instances'], [1, 5])

        # Verify MgmtAdvertisement start/is_active/stop protocol sequence with a mocked MGMT command layer.
        sent = []
        mgmt = MgmtAdvertisement('XGO-Duck8469')
        class DummySock:
            def __init__(self): self.closed = False
            def close(self): self.closed = True
        dummy = DummySock()
        mgmt._open_socket = lambda: dummy
        def fake_cmd(opcode, payload=b''):
            sent.append((opcode, payload))
            if opcode == 0x003D:
                active = bytes([1]) if mgmt.instance == 1 else b''
                return 0, struct.pack('<IBBBB', 0x03, 251, 251, 16, len(active)) + active
            return 0, b''
        mgmt._cmd = fake_cmd
        mgmt.start()
        self.assertEqual(mgmt.instance, 1)
        self.assertTrue(mgmt.is_active())
        self.assertEqual([op for op, _ in sent], [0x003D, 0x0054, 0x0055, 0x003D])
        self.assertIn(b'XGO-Duck8469', sent[2][1])
        mgmt.stop()
        self.assertEqual(sent[-1], (0x003F, b'\x01'))
        self.assertTrue(dummy.closed)
        self.assertFalse(mgmt.is_active())


class BoardSerialTest(unittest.TestCase):
    def test_decimal_sysfs_serial_is_read_as_six_hex_digits(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'serial_number'
            self.assertIsNone(read_board_serial_number(path))
            for raw, expected in (('4660\n', BOARD_SERIAL), ('123456\n', '01E240'),
                                  ('305419896\n', '345678'), ('16777216\n', '000000'),
                                  ('4294967295\n', 'FFFFFF'),
                                  ('', None), ('0', None), ('-1', None), ('4294967296', None)):
                with self.subTest(raw=raw):
                    path.write_text(raw)
                    self.assertEqual(read_board_serial_number(path), expected)


class CloudResponseTest(unittest.IsolatedAsyncioTestCase):
    async def test_auto_region_prioritizes_china_and_confirms_winner_with_ota(self):
        cn = 'xl-api.xgorobot.com'
        global_host = 'xl-api.luwudynamics.ai'
        requests = []

        def respond(request):
            requests.append((request.url.host, request.url.path))
            self.assertEqual(request.method, 'POST')
            self.assertEqual(request.headers['Device-Id'], IDENTITY.lower())
            if request.url.path == '/xiaolu/ota/activate':
                self.assertEqual(request.content, b'')
                status = domestic if request.url.host == cn else international
                if status is None:
                    raise httpx.ReadTimeout('fixture timeout', request=request)
                if status == 'error':
                    return httpx.Response(200, json={'code': 500, 'msg': 'fixture'})
                return httpx.Response(status, content=b'success' if status == 200 else b'')
            return httpx.Response(200, json=ota_response)

        probe = CloudProbe()
        self.addAsyncCleanup(probe.close)
        await probe.client.aclose()
        probe.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        for domestic, international, winner, region in (
            (200, 200, cn, 'cn'), (200, 202, cn, 'cn'), (202, 200, global_host, 'global'),
            (200, 500, cn, 'cn'), (200, None, cn, 'cn'), (202, 202, None, None),
            (None, 200, None, None), ('error', 200, None, None), (202, None, None, None),
        ):
            with self.subTest(domestic=domestic, international=international):
                requests.clear()
                ota_response = {'mqtt': MQTT}
                with patch('ota.get_device_id', return_value=IDENTITY), patch('ota.get_client_id', return_value='fixture'):
                    if not winner and (domestic, international) != (202, 202):
                        with self.assertRaises(ValueError):
                            await probe({})
                    else:
                        result = await probe({})
                        self.assertEqual(result.get('auto_region'), region)
                        self.assertEqual(result['bound'], region is not None)
                self.assertCountEqual(requests[:2], [(cn, '/xiaolu/ota/activate'),
                                                     (global_host, '/xiaolu/ota/activate')])
                self.assertEqual(requests[2:], [(winner, '/xiaolu/ota/')] if winner else [])

        domestic, international = 200, 202
        ota_response = {'activation': {'code': 'fixture'}, 'mqtt': MQTT}
        with patch('ota.get_device_id', return_value=IDENTITY), patch('ota.get_client_id', return_value='fixture'):
            with self.assertRaisesRegex(ValueError, 'Binding changed'):
                await probe({})

    async def test_china_hit_cancels_an_unfinished_international_request(self):
        international_started = asyncio.Event()
        international_canceled = asyncio.Event()

        async def respond(request):
            if request.url.host == 'xl-api.xgorobot.com':
                await international_started.wait()
                return httpx.Response(200, content=b'success')
            international_started.set()
            try:
                await asyncio.Future()
            finally:
                international_canceled.set()

        probe = CloudProbe()
        self.addAsyncCleanup(probe.close)
        await probe.client.aclose()
        probe.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        self.assertEqual(await asyncio.wait_for(probe._find_region(IDENTITY.lower()), 1), 'cn')
        self.assertTrue(international_canceled.is_set())

    async def test_retry_after_is_applied_to_the_service_that_returns_429(self):
        now = 1.
        requests = []
        cn = 'xl-api.xgorobot.com'
        global_host = 'xl-api.luwudynamics.ai'
        responses = {cn: httpx.Response(202), global_host: httpx.Response(429,
                     headers={'Retry-After': formatdate(1020., usegmt=True)})}

        def respond(request):
            requests.append(request.url.host)
            return responses[request.url.host]

        probe = CloudProbe(clock=lambda: now)
        self.addAsyncCleanup(probe.close)
        await probe.client.aclose()
        probe.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        with patch('onboarding.time.time', return_value=1000.):
            with self.assertRaises(ValueError):
                await probe._find_region(IDENTITY.lower())
        now += 5
        requests.clear()
        responses[cn] = httpx.Response(200, content=b'success')
        self.assertEqual(await probe._find_region(IDENTITY.lower()), 'cn')
        self.assertEqual(requests, [cn])

        now += 15
        responses.update({cn: httpx.Response(429, headers={'Retry-After': '10'}),
                          global_host: httpx.Response(200, content=b'success')})
        with self.assertRaises(ValueError):
            await probe._find_region(IDENTITY.lower())
        now += 5
        requests.clear()
        responses[cn] = httpx.Response(202)
        with self.assertRaises(ValueError):
            await probe._find_region(IDENTITY.lower())
        self.assertEqual(requests, [])
        now += 5
        self.assertEqual(await probe._find_region(IDENTITY.lower()), 'global')

    async def test_ota_payload_and_binding_response_never_require_audio(self):
        import ota
        # The manager API returns MQTT alongside activation for an unbound
        # device. Activation must take precedence over those credentials.
        responses = [dict(activation={'code': 'fixture'}, mqtt=MQTT), dict(mqtt=MQTT),
                     dict(mqtt=MQTT), dict(firmware={})]
        bodies = []
        def respond(request):
            bodies.append(json.loads(request.content))
            self.assertEqual(request.headers['Device-Id'], IDENTITY.lower())
            payload = json.loads(request.content)
            self.assertEqual(payload['mac_address'], IDENTITY.lower())
            self.assertEqual(payload['board']['mac'], IDENTITY.lower())
            return httpx.Response(200, json=responses.pop(0))
        hardware = HardwareClient()
        self.addAsyncCleanup(hardware.close)
        await hardware.client.aclose()
        host_replies = iter([httpx.Response(200, json={'serial_number': BOARD_SERIAL}), httpx.Response(404),
                             httpx.Response(200, json={'serial_number': '00001234'}),
                             httpx.Response(200, json={'serial_number': None})])

        def host_response(request):
            self.assertEqual(request.url.path, '/serial-number')
            return next(host_replies)

        hardware.client = httpx.AsyncClient(transport=httpx.MockTransport(host_response), base_url='http://hardware')
        probe = CloudProbe(hardware)
        self.addAsyncCleanup(probe.close)
        await probe.client.aclose()
        probe.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
        cfg = dict(language='cn', ota_url='https://fixture.invalid/ota/')
        with patch('ota.get_device_id', return_value=IDENTITY), patch('ota.get_client_id', return_value='fixture'), \
             patch('ota.OtaManager._headers', return_value={'Device-Id': IDENTITY}), \
             patch('ota._read_app_version', return_value='0.2.0'):
            self.assertFalse((await probe(cfg))['bound'])
            result = await probe(cfg)
            self.assertTrue(result['bound'])
            self.assertEqual(result['mqtt'], MQTT)  # Signed credentials remain opaque.
            self.assertEqual(ota.get_device_id(), IDENTITY)  # Local/BluFi identity is unchanged.
            self.assertTrue((await probe(cfg))['bound'])  # An older host helper may still return eight digits.
            with self.assertRaises(ValueError):
                await probe(cfg)
        self.assertEqual(bodies[0]['board']['type'], 'XGO-Duck')
        self.assertEqual(bodies[0]['application']['name'], 'xgoduck-ai')
        self.assertEqual(bodies[0]['serial_number'], BOARD_SERIAL)
        for body in bodies[1:]:
            self.assertNotIn('serial_number', body)

    async def test_ota_drops_serial_on_redirects_and_plain_http(self):
        hardware = AsyncMock()
        hardware.serial_number.return_value = BOARD_SERIAL
        requests = []

        def respond(request):
            requests.append((str(request.url), json.loads(request.content)))
            if request.url.host == 'fixture.invalid' and request.url.scheme == 'https':
                return httpx.Response(307, headers={'location': 'http://redirected.invalid/ota/'})
            return httpx.Response(200, json={'mqtt': MQTT})

        probe = CloudProbe(hardware)
        self.addAsyncCleanup(probe.close)
        await probe.client.aclose()
        probe.client = httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True)
        with patch('ota.get_device_id', return_value=IDENTITY), patch('ota.get_client_id', return_value='fixture'):
            await probe({'ota_url': 'https://fixture.invalid/ota/'})
            await probe({'ota_url': 'http://fixture.invalid/ota/'})
        hardware.serial_number.assert_awaited_once()
        self.assertEqual([url for url, _ in requests], [
            'https://fixture.invalid/ota/', 'https://fixture.invalid/ota/', 'http://redirected.invalid/ota/',
            'http://fixture.invalid/ota/',
        ])
        self.assertEqual(requests[0][1]['serial_number'], BOARD_SERIAL)
        for _, body in requests[1:]:
            self.assertNotIn('serial_number', body)


class McpDeviceStatusIpTest(unittest.TestCase):
    def _make_app(self, onboarding_snapshot, network_response=None, status_response=None):
        from voice_application import application_type

        class FakeBase:
            def __init__(self, config):
                self.config = config
                self.audio = None

            def mcp_get_device_status(self):
                return {
                    'audio_speaker': {'volume': self._get_volume()},
                    'screen': {},
                    'network': self._wifi_info(),
                    'firmware_version': self._luwuos_version(),
                }

            def mcp_get_system_info(self):
                return {'application': {}, 'board': {}}

        runtime = Mock()
        runtime.config.get.return_value = {'volume': 55, 'output_gain_db': 0}
        runtime.onboarding.snapshot.return_value = onboarding_snapshot
        app = application_type(FakeBase, runtime)({'audio_available': True})
        app._luwuos_version = lambda: '0.3.10'

        real_client = httpx.Client

        def fake_client(*args, **kwargs):
            def handler(request):
                if request.url.path == '/network':
                    if isinstance(network_response, Exception):
                        raise network_response
                    return httpx.Response(200, json=network_response)
                if request.url.path == '/status':
                    if isinstance(status_response, Exception):
                        raise status_response
                    return httpx.Response(200, json=status_response)
                return httpx.Response(404)
            return real_client(transport=httpx.MockTransport(handler), base_url='http://gamepad')

        return app, fake_client

    def test_mcp_device_status_uses_ip_from_network_endpoint(self):
        app, fake_client = self._make_app(
            {'wifi_connected': True, 'ipv4': '192.168.31.99'},
            network_response={'type': 'wifi', 'ssid': 'Office', 'signal': 'strong', 'ip': '192.168.31.87'},
            status_response={'provisioning': {'network': {'connected': True, 'ipv4': '192.168.31.99'}}},
        )
        with patch('voice_application.httpx.Client', side_effect=fake_client), \
             patch.dict(os.environ, {'DUCK_DEVICE_ID': IDENTITY}):
            status = app.mcp_get_device_status()
            sys_info = app.mcp_get_system_info()
        self.assertEqual(status['network'], {'type': 'wifi', 'ssid': 'Office', 'signal': 'strong', 'ip': '192.168.31.87'})
        self.assertEqual(sys_info['board']['ip'], '192.168.31.87')

    def test_mcp_device_status_falls_back_to_onboarding_ipv4_for_legacy_host_support(self):
        app, fake_client = self._make_app(
            {'wifi_connected': True, 'ipv4': '192.168.31.115'},
            network_response={'type': 'wifi', 'ssid': 'Office', 'signal': 'medium'},
            status_response=httpx.ConnectError('should not query /status when onboarding has ipv4'),
        )
        with patch('voice_application.httpx.Client', side_effect=fake_client), \
             patch.dict(os.environ, {'DUCK_DEVICE_ID': IDENTITY}):
            status = app.mcp_get_device_status()
        self.assertEqual(status['network'], {'type': 'wifi', 'ssid': 'Office', 'signal': 'medium', 'ip': '192.168.31.115'})

    def test_mcp_device_status_falls_back_to_host_status_when_onboarding_has_no_ip(self):
        app, fake_client = self._make_app(
            {'wifi_connected': None, 'ipv4': None},
            network_response={'type': 'wifi', 'ssid': 'Office', 'signal': 'strong'},
            status_response={'provisioning': {'network': {'connected': True, 'ipv4': '192.168.31.219'}}},
        )
        with patch('voice_application.httpx.Client', side_effect=fake_client), \
             patch.dict(os.environ, {'DUCK_DEVICE_ID': IDENTITY}):
            status = app.mcp_get_device_status()
        self.assertEqual(status['network'], {'type': 'wifi', 'ssid': 'Office', 'signal': 'strong', 'ip': '192.168.31.219'})

    def test_mcp_device_status_omits_invalid_or_disconnected_ip(self):
        app, fake_client = self._make_app(
            {'wifi_connected': False, 'ipv4': '192.168.31.87'},
            network_response={'type': 'wifi', 'ip': '169.254.1.10'},
            status_response={'provisioning': {'network': {'connected': False, 'ipv4': '192.168.31.87'}}},
        )
        with patch('voice_application.httpx.Client', side_effect=fake_client), \
             patch.dict(os.environ, {'DUCK_DEVICE_ID': IDENTITY}):
            status = app.mcp_get_device_status()
            sys_info = app.mcp_get_system_info()
        self.assertEqual(status['network'], {'type': 'wifi'})
        self.assertNotIn('ip', sys_info['board'])
        self.assertNotIn('battery', status)

    def test_mcp_device_status_reports_battery_level_and_voltage(self):
        _, fake_client = self._make_app(
            {'wifi_connected': True, 'ipv4': '192.168.31.87'},
            network_response={'type': 'wifi', 'ssid': 'Office', 'signal': 'strong', 'ip': '192.168.31.87'},
        )
        from voice_application import application_type

        class FakeBase:
            def __init__(self, config):
                self.config = config
                self.audio = None

            def mcp_get_device_status(self):
                return {'audio_speaker': {'volume': 55}, 'screen': {}, 'network': self._wifi_info(), 'firmware_version': '0.3.10'}

        runtime = Mock(motion_port=9531, token='tok')
        runtime.config.get.return_value = {'volume': 55, 'output_gain_db': 0}
        runtime.onboarding.snapshot.return_value = {'wifi_connected': True, 'ipv4': '192.168.31.87'}
        app2 = application_type(FakeBase, runtime)({'audio_available': True})
        with patch('voice_application.httpx.Client', side_effect=fake_client):
            with patch('voice_application.local_ipc_request', return_value={
                'motion': {'voltage_v': 7.4, 'battery': {'voltage_v': 7.5, 'low': False}},
            }) as ipc_req:
                status = app2.mcp_get_device_status()
            ipc_req.assert_called_once_with(9531, 'tok', '/state', timeout=1.0)
            self.assertEqual(status['battery'], {'level': 50, 'charging': False, 'voltage_v': 7.5, 'low': False})

            # Fallback to motion.voltage_v when diagnostics battery.voltage_v is absent, and clamp >= 8.4V to 100%.
            with patch('voice_application.local_ipc_request', return_value={
                'motion': {'voltage_v': 8.45, 'battery': {'voltage_v': None, 'low': False}},
            }):
                status_full = app2.mcp_get_device_status()
            self.assertEqual(status_full['battery'], {'level': 100, 'charging': False, 'voltage_v': 8.45, 'low': False})

            # Low voltage clamps to 0% and preserves low flag.
            with patch('voice_application.local_ipc_request', return_value={
                'motion': {'voltage_v': 6.5, 'battery': {'voltage_v': 6.5, 'low': True}},
            }):
                status_low = app2.mcp_get_device_status()
            self.assertEqual(status_low['battery'], {'level': 0, 'charging': False, 'voltage_v': 6.5, 'low': True})

            # Missing voltage or IPC error omits battery cleanly.
            with patch('voice_application.local_ipc_request', return_value={
                'motion': {'voltage_v': None, 'battery': {'voltage_v': None, 'low': False}},
            }):
                self.assertNotIn('battery', app2.mcp_get_device_status())
            with patch('voice_application.local_ipc_request', side_effect=OSError('motion ipc down')):
                self.assertNotIn('battery', app2.mcp_get_device_status())


if __name__ == '__main__':
    unittest.main()
