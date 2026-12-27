"""Run with firmware FastAPI/httpx dependencies; no Bluetooth or motors touched."""
import asyncio
import threading
import time
import tempfile
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
import httpx
from fastapi import FastAPI

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'python'))
from gamepad import register_gamepad


class UI:
    def __init__(self): self.app=FastAPI()
    def expose_api(self, method, path, fn): self.app.add_api_route(path, fn, methods=[method])


class GamepadAPITest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.worker=Mock()
        self.worker.get.return_value.json.return_value={'bluetooth':{'available':True,'devices':[]},'input':{'connected':False}}
        self.worker.post.return_value.status_code=200
        self.controller=Mock(lock=threading.RLock(),input_source='web',roller_mode=False)
        self.ui=UI()
        with patch('gamepad.httpx.Client',return_value=self.worker):
            self.control=register_gamepad(self.ui,self.controller)
        self.temp=tempfile.TemporaryDirectory()
        self.control.bindings_path=Path(self.temp.name)/'bindings.json'
        self.client=httpx.AsyncClient(transport=httpx.ASGITransport(app=self.ui.app),base_url='http://duck:9527')

    async def asyncTearDown(self):
        await self.client.aclose()
        self.control.close()
        self.temp.cleanup()

    async def test_scan_requires_header_and_same_origin(self):
        for headers in ({},{'X-Duck-Gamepad':'1','Origin':'http://other'}):
            r=await self.client.post('/api/gamepad/scan',json={},headers=headers)
            self.assertEqual(r.status_code,403)
        self.worker.post.assert_not_called()
        r=await self.client.post('/api/gamepad/scan',json={},headers={'X-Duck-Gamepad':'1','Origin':'http://duck:9527'})
        self.assertEqual(r.status_code,200)
        self.worker.post.assert_called_once_with('/scan',json={},timeout=10)

    async def test_unknown_paths_and_oversized_body(self):
        headers={'X-Duck-Gamepad':'1'}
        self.assertEqual((await self.client.post('/api/gamepad/shell',json={},headers=headers)).status_code,404)
        self.assertEqual((await self.client.post('/api/gamepad/connect',content=b'x'*4097,headers=headers)).status_code,413)
        self.worker.post.assert_not_called()

    async def test_cannot_enable_without_input(self):
        r=await self.client.post('/api/gamepad/control',json={'enabled':True},headers={'X-Duck-Gamepad':'1'})
        self.assertEqual(r.status_code,400)
        self.controller.set_mode.assert_not_called()
        self.assertFalse(self.control.enabled)

    async def test_worker_auto_enables_without_webpage_and_respects_explicit_stop(self):
        self.controller.mode, self.controller.generation = 'shadow', 0
        self.controller.feedback, self.controller.arm_pending = Mock(enabled=False), False
        def snapshot():
            return {'input': dict(connected=True, auto_enable=True, id='paired',
                                  stamp=time.monotonic(), buttons={'start':False},
                                  axes=dict(lx=0., ly=0., rx=0., ry=0.))}
        self.worker.get.return_value.json.side_effect = snapshot
        for _ in range(50):
            if self.control.enabled:
                break
            await asyncio.sleep(.04)
        self.assertTrue(self.control.enabled)
        self.assertEqual(self.controller.input_source, 'gamepad')
        self.controller.set_mode.assert_not_called()
        self.worker.post.assert_not_called()
        r = await self.client.post('/api/gamepad/control',json={'enabled':False},
                                   headers={'X-Duck-Gamepad':'1'})
        self.assertEqual(r.status_code, 200)
        await asyncio.sleep(.75)
        self.assertFalse(self.control.enabled)
        self.assertEqual(self.controller.input_source, 'web')
        self.controller.set_mode.assert_called_once_with('off')

    async def test_usb_switch_requires_origin_header_and_does_not_command_motors(self):
        for headers in ({},{'X-Duck-Gamepad':'1','Origin':'http://other'}):
            r=await self.client.post('/api/gamepad/usb',json={'host':True},headers=headers)
            self.assertEqual(r.status_code,403)
        self.worker.post.assert_not_called()
        r=await self.client.post('/api/gamepad/usb',json={'host':False},headers={'X-Duck-Gamepad':'1'})
        self.assertEqual(r.status_code,200)
        self.worker.post.assert_called_once_with('/usb',json={'host':False},timeout=10)
        self.controller.set_mode.assert_not_called()

    async def test_read_only_status_never_arms(self):
        r=await self.client.get('/api/gamepad/status')
        self.assertEqual(r.status_code,200)
        self.assertFalse(r.json()['control']['enabled'])
        self.assertFalse(r.json()['control']['roller_mode'])
        self.controller.set_mode.assert_not_called()

    async def test_bindings_validation_and_persistence(self):
        headers={'X-Duck-Gamepad':'1'}
        r=await self.client.post('/api/gamepad/bindings',json={'operation':'clear','action':'walk'},headers=headers)
        self.assertEqual(r.status_code,200)
        self.assertIsNone(r.json()['control']['bindings']['walk'])
        self.assertTrue(self.control.bindings_path.exists())
        for body in ({'operation':'clear','action':'off'}, {'operation':'learn','action':'shell'}, {'operation':'learn','action':'pick'}):
            r=await self.client.post('/api/gamepad/bindings',json=body,headers=headers)
            self.assertEqual(r.status_code,400)
        r=await self.client.post('/api/gamepad/bindings',json={'operation':'reset'},headers=headers)
        self.assertEqual(r.json()['control']['bindings']['walk'],'start')
        for action in ('sit', 'roller', 'left_kick', 'right_kick'):
            self.assertIsNone(r.json()['control']['bindings'][action])
        self.worker.post.assert_not_called()
        self.controller.set_mode.assert_not_called()


if __name__=='__main__': unittest.main()
