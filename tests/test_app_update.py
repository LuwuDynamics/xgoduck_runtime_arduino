"""Tools metadata and board-side caching without the network or any devices."""
import asyncio
import io
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
import app_update


def response(version='0.3.11', **overrides):
    firmware = dict(version=version, sha256='a' * 64)
    firmware.update(overrides)
    return io.BytesIO(json.dumps({'categories': [
        {'id': 'other', 'models': [{'id': 'duck', 'firmware': {'version': '9.0.0'}}]},
        {'id': 'xgo', 'models': [{'id': 'mini'}, {'id': 'duck', 'firmware': firmware}]}
    ]}).encode())


class AppUpdateTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0.
        self.updates = app_update.AppUpdates(clock=lambda: self.now)
        self.fetch = self.enterContext(patch.object(app_update, 'urlopen'))

    async def test_same_release_and_local_newer_do_not_prompt(self):
        self.fetch.return_value = response()
        for current in ('0.3.11', '0.3.12', '0.10.0', '1.0.0', None, '0.3.9-dev'):
            info = await self.updates.check(current)
            self.assertEqual(info, dict(latest_version='0.3.11', update_available=False))
        self.assertTrue((await self.updates.check('0.3.9'))['update_available'])
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.fetch.call_args.args, ('https://tools.xgorobot.com/api/config',))

    async def test_two_pages_share_a_single_request_and_refresh_after_six_hours(self):
        self.fetch.side_effect = [response(), response('0.3.12')]
        check = lambda: self.updates.check('0.3.11')
        results = await asyncio.gather(check(), check())
        self.assertEqual(results[0], results[1])
        self.now = 6 * 3600 - 1
        self.assertFalse((await check())['update_available'])
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(self.fetch.call_args.args, ('https://tools.xgorobot.com/api/config',))
        self.now += 1
        self.assertEqual(await check(), dict(latest_version='0.3.12', update_available=True))
        self.assertEqual(self.fetch.call_count, 2)

    async def test_offline_does_not_claim_up_to_date_and_recovers(self):
        self.fetch.side_effect = [OSError('offline'), response('0.3.12')]
        for self.now in (0, 60):
            self.assertEqual(await self.updates.check('0.3.11'),
                             dict(latest_version=None, update_available=False))
        self.assertEqual(self.fetch.call_count, 1)
        self.now = 300
        self.assertTrue((await self.updates.check('0.3.11'))['update_available'])

    async def test_malformed_or_uninstallable_release_does_not_prompt(self):
        for payload in (io.BytesIO(b'<html>'), io.BytesIO(b'{"categories":[]}'), response('0.3.12-beta'),
                        response('0.3.012'), response(42), response('1.0.0', sha256='invalid'),
                        io.BytesIO(b'x' * (app_update.MAX_CONFIG_BYTES + 1))):
            self.fetch.return_value = payload
            result = await app_update.AppUpdates().check('0.3.11')
            self.assertEqual(result, dict(latest_version=None, update_available=False))
