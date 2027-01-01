"""Check the release advertised by the Tools installer without delaying control."""
import asyncio
import http.client
import json
import re
import time
from urllib.request import urlopen


CONFIG_URL = 'https://tools.xgorobot.com/api/config'
CACHE_SECONDS = 6 * 3600
RETRY_SECONDS = 300
MAX_CONFIG_BYTES = 512 * 1024


def version_tuple(value):
    if isinstance(value, str) and re.fullmatch(r'(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}', value):
        return tuple(map(int, value.split('.')))
    return None


def fetch_release():
    with urlopen(CONFIG_URL, timeout=3) as response:
        raw = response.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError('Tools configuration too large')
    config = json.loads(raw)
    # Match the installer's model selection and require an installable bundle.
    firmware = next((m['firmware'] for c in config['categories'] if c['id'] == 'xgo'
                     for m in c['models'] if m['id'] == 'duck'), None)
    if not isinstance(firmware, dict):
        raise ValueError('No Duck release')
    if not version_tuple(firmware['version']) or not re.fullmatch('[0-9a-fA-F]{64}', firmware['sha256']):
        raise ValueError('Invalid Duck release')
    return firmware['version']


class AppUpdates:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._expires = 0
        self._latest = None
        self._lock = asyncio.Lock()

    async def check(self, installed):
        # Both web UIs share this result, including concurrent first visits.
        async with self._lock:
            if self._clock() >= self._expires:
                try:
                    self._latest = await asyncio.wait_for(asyncio.to_thread(fetch_release), timeout=5)
                except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, RecursionError):
                    self._latest = None
                self._expires = self._clock() + (CACHE_SECONDS if self._latest else RETRY_SECONDS)
            latest = self._latest
        current = version_tuple(installed)
        return dict(latest_version=latest, update_available=bool(latest and current and version_tuple(latest) > current))
