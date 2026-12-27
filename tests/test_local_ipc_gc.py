import gc
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
import local_ipc  # noqa: E402


class LocalIpcGcTest(unittest.TestCase):
    def test_request_creates_zero_cyclic_garbage(self):
        def dispatch(method, path, body):
            if path == '/err':
                raise ValueError('bad request')
            return {'ok': True, 'method': method, 'path': path, 'echo': body}

        srv = local_ipc.JsonServer(0, 'secret-token', dispatch)
        port = srv.server.server_port
        srv.start()
        try:
            self.assertTrue(local_ipc.request(port, 'secret-token', '/status')['ok'])
            self.assertEqual(
                local_ipc.request(port, 'secret-token', '/echo', {'v': 1})['echo'],
                {'v': 1},
            )
            with self.assertRaisesRegex(ValueError, 'bad request'):
                local_ipc.request(port, 'secret-token', '/err')

            gc.disable()
            try:
                gc.collect()
                for i in range(50):
                    res = local_ipc.request(port, 'secret-token', '/status')
                    self.assertTrue(res['ok'])
                    res2 = local_ipc.request(port, 'secret-token', '/hb', {'seq': i})
                    self.assertEqual(res2['echo']['seq'], i)
                cyclic_count = gc.collect()
            finally:
                gc.enable()
            self.assertEqual(
                cyclic_count, 0,
                f'local_ipc.request leaked {cyclic_count} cyclic objects over 100 calls',
            )
        finally:
            srv.close()

    def test_main_freezes_startup_gc_before_policy_worker(self):
        src = (ROOT / 'python' / 'main.py').read_text(encoding='utf-8')
        freeze_pos = src.find('gc.freeze()')
        worker_start_pos = src.find('worker.start()')
        self.assertGreater(freeze_pos, 0, 'main.py must call gc.freeze()')
        self.assertGreater(worker_start_pos, freeze_pos, 'gc.freeze() must run before worker.start()')


if __name__ == '__main__':
    unittest.main()
