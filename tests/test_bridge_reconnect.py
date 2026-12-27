"""Run the bundled RouterBridge and SerialLink against a deterministic peer."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
LIBRARIES = ROOT / 'sketch/libraries'


@unittest.skipUnless(shutil.which('c++'), 'Requires a host C++ compiler')
class BridgeReconnectTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        work = tempfile.TemporaryDirectory(prefix='duck-bridge-reconnect-')
        cls.addClassCleanup(work.cleanup)
        build = Path(work.name)
        # The test supplies Zephyr scheduling, UART and RPC endpoints.
        for name in ('Arduino.h', 'Arduino_RPClite.h', 'zephyr/kernel.h', 'zephyr/sys/atomic.h'):
            header = build / name
            header.parent.mkdir(exist_ok=True, parents=True)
            header.touch()
        bridge = LIBRARIES / 'Arduino_RouterBridge/src'
        cls.exe = build / 'reconnect'
        subprocess.run([
            'c++', '-std=c++17', '-I', build, '-I', bridge,
            '-I', LIBRARIES / 'Arduino_RPClite/src',
            Path(__file__).with_name('bridge_reconnect.cpp'),
            *sorted((bridge / 'seriallink').glob('*.cpp')), '-o', cls.exe,
        ], check=True, timeout=60)

    def test_reset_and_link_timeout(self):
        for cause in ('peer-reset', 'link-timeout'):
            for where in ('idle', 'callback', 'response', 'rebind', 'probe',
                          'waiting-reply', 'notification', 'partial'):
                with self.subTest(cause=cause, where=where):
                    subprocess.run([self.exe, where, cause], check=True, timeout=5)

    def test_stalled_peers(self):
        for where in ('zero-window', 'lost-reply', 'handshake'):
            with self.subTest(where=where):
                subprocess.run([self.exe, where], check=True, timeout=5)


if __name__ == '__main__':
    unittest.main()
