"""Sounds from Hannah's asset server: jingles, the alarm tone, chimes."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time

import aiohttp

from .store import AssetSettings

log = logging.getLogger(__name__)

# The namespace Hannah satellites use
_NAMESPACE = {"namespace": "satellite"}
_ASSET_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
# A changed sound is picked up after this long
_MANIFEST_TTL_S = 300.0
_TIMEOUT = aiohttp.ClientTimeout(total=10)


class AssetError(Exception):
    pass


class AssetClient:
    """Fetches sounds when they are needed and keeps them in memory."""

    def __init__(self, settings: AssetSettings):
        self._settings = settings
        self._source: tuple[str, str] = ("", "")
        self._manifest: dict = {}
        self._checked = 0.0
        self._files: dict[str, tuple[str, bytes]] = {}

    async def get(self, asset_id: str) -> bytes:
        if not _ASSET_ID.fullmatch(asset_id):
            raise AssetError("invalid asset id")
        url, token = self._settings.url, self._settings.token
        if not url:
            raise AssetError("no asset server configured")
        if (url, token) != self._source:
            self._source = (url, token)
            self._manifest, self._files, self._checked = {}, {}, 0.0
        try:
            return await self._fetch(url, token, asset_id)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            if asset_id in self._files:
                log.warning("Asset server not reachable, using the cached %r: %s", asset_id, exc)
                return self._files[asset_id][1]
            raise AssetError(str(exc) or "the asset server did not answer in time") from exc

    async def check(self) -> int:
        """How many sounds the server offers; raises AssetError if it cannot be asked."""
        try:
            async with self._session(self._settings.token) as session:
                return len(await self._read_manifest(session, self._settings.url))
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise AssetError(str(exc) or "the asset server did not answer in time") from exc

    def _session(self, token: str) -> aiohttp.ClientSession:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return aiohttp.ClientSession(headers=headers, timeout=_TIMEOUT, raise_for_status=True)

    async def _read_manifest(self, session: aiohttp.ClientSession, url: str) -> dict:
        async with session.get(f"{url}/manifest", params=_NAMESPACE) as response:
            manifest = await response.json(content_type=None)
        assets = manifest.get("assets") if isinstance(manifest, dict) else None
        if not isinstance(assets, dict):
            raise ValueError("this is not an asset manifest")
        return assets

    async def _fetch(self, url: str, token: str, asset_id: str) -> bytes:
        async with self._session(token) as session:
            if asset_id not in self._manifest or time.monotonic() - self._checked > _MANIFEST_TTL_S:
                self._manifest = await self._read_manifest(session, url)
                self._checked = time.monotonic()
            entry = self._manifest.get(asset_id)
            if entry is None:
                raise AssetError("the asset server does not have it")
            checksum = entry.get("sha256", "")
            cached = self._files.get(asset_id)
            if cached and cached[0] == checksum:
                return cached[1]
            async with session.get(f"{url}/assets/{asset_id}", params=_NAMESPACE) as response:
                data = await response.read()
        if checksum and hashlib.sha256(data).hexdigest() != checksum:
            raise AssetError("the download does not match its checksum")
        self._files[asset_id] = (checksum, data)
        return data
