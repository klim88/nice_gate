"""Optional durable NHK access; account bootstrap remains the bounded fallback."""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict
from datetime import datetime, timezone

from homeassistant.helpers.storage import Store
from .nice_gate_core import NiceGateSession
from .nice_gate_core.cloud import AccessoryCredential

CONF_ACCESS = 'credential_source'
SAVED = 'saved_with_cloud_fallback'
CLOUD = 'cloud_login'
MODES = {SAVED, CLOUD}


def mode(entry):
    value = entry.options.get(CONF_ACCESS, SAVED)
    return value if value in MODES else CLOUD


def scope(entry):
    # Private binding also invalidates a cache after an account/password change.
    return hashlib.sha256(json.dumps([entry.data.get(k) for k in
        ('device_id', 'username', 'password')], ensure_ascii=True).encode()).hexdigest()


def validated(value, expected_device):
    if not isinstance(value, dict):
        return None
    required = ('device_id', 'nhk_username', 'nhk_password', 'nhk_controller_id')
    if any(not isinstance(value.get(k), str) or not 1 <= len(value[k]) <= 256 for k in required):
        return None
    if not re.fullmatch(r'[0-9a-fA-F]{64}', value['nhk_password']):
        return None
    normalize = lambda v: re.sub(r'[:-]', '', str(v)).upper()
    if not re.fullmatch(r'[0-9A-F]{12}', normalize(value['device_id'])):
        return None
    if normalize(value['device_id']) != normalize(expected_device):
        return None
    names = AccessoryCredential.__dataclass_fields__
    if any(v is not None and (not isinstance(v, str) or len(v) > 512) for k, v in value.items() if k in names):
        return None
    return AccessoryCredential(**{k: value.get(k) for k in names})


class CredentialAccess:
    def __init__(self, owner):
        self.owner = owner
        self.store = Store(owner.hass, 1, 'nice_gate_credentials_' + owner.entry.entry_id,
                           private=True, atomic_writes=True)
        self.loaded = False
        self.record = None
        self.origin = 'not_loaded'
        self.cache_ready = False
        self.saved_at = None
        self.last_error = None
        self.cloud_attempts = 0
        self._blocked_until = 0.0
        self._force_cloud = False

    async def load(self):
        if self.loaded:
            return
        self.loaded = True
        try:
            data = await self.store.async_load()
        except Exception as exc:
            self.last_error = type(exc).__name__
            return
        if not isinstance(data, dict) or data.get('scope') != scope(self.owner.entry):
            return
        credential = validated(data.get('credential'), self.owner.entry.data.get('device_id'))
        if credential is not None:
            self.record = data
            self.saved_at = data.get('saved_at') if isinstance(data.get('saved_at'), str) else None
            self.cache_ready = data.get('rejected') is not True
            self._force_cloud = not self.cache_ready

    async def session(self, connection_mode, local_host, local_port):
        await self.load()
        entry = self.owner.entry
        if mode(entry) == SAVED and self.cache_ready and not self._force_cloud:
            credential = validated(self.record.get('credential'), entry.data.get('device_id'))
            if credential is not None:
                # Preserve the configured canonical device ID and all transport options.
                values = asdict(credential);values['device_id'] = entry.data['device_id']
                session = NiceGateSession([AccessoryCredential(**values)], timeout=12.0,
                    connection_mode=connection_mode, local_host=local_host, local_port=local_port)
                self.origin = 'saved_keys'
                return session, 0
        if mode(entry) == SAVED and time.monotonic() < self._blocked_until:
            raise RuntimeError('Cloud access recovery is temporarily deferred')
        self.cloud_attempts += 1
        try:
            session = await self.owner.hass.async_add_executor_job(NiceGateSession.login,
                entry.data['username'], entry.data['password'], 12.0,
                connection_mode, local_host, local_port)
        except Exception as exc:
            self.last_error = type(exc).__name__
            if mode(entry) == SAVED:
                self._blocked_until = time.monotonic() + 300
            raise RuntimeError('MyNice access bootstrap failed (' + type(exc).__name__ + ')') from None
        for device in session.devices():
            if device.device_id == entry.data['device_id']:
                self.origin = 'cloud_login'
                self._blocked_until = 0.0
                return session, device.index
        await self.owner.hass.async_add_executor_job(session.close)
        self.last_error = 'DeviceNotFound'
        if mode(entry) == SAVED:self._blocked_until = time.monotonic() + 300
        raise RuntimeError('Configured Nice device was not found in this account')

    async def confirmed(self, session, index):
        if mode(self.owner.entry) != SAVED or self.origin != 'cloud_login':
            return
        if session is not self.owner.session or self.owner._closed:
            return
        # A successful STATUS/INFO has authenticated these keys to the module.
        credential = validated(asdict(session.credentials[index]), self.owner.entry.data['device_id'])
        if credential is None:
            self.last_error = 'CredentialShapeUnsupported'
            return
        data = {'scope': scope(self.owner.entry), 'credential': asdict(credential),
                'saved_at': datetime.now(timezone.utc).isoformat(), 'rejected': False}
        try:
            await self.store.async_save(data)
        except Exception as exc:
            self.last_error = type(exc).__name__
            return  # Cache failure must not make working gate control unavailable.
        self.record = data;self.saved_at = data['saved_at']
        self.cache_ready = True;self._force_cloud = False;self.last_error = None
        self.origin = 'cloud_keys_saved'

    async def rejected(self):
        if mode(self.owner.entry) != SAVED:
            return False
        if self.origin not in ('saved_keys', 'cloud_keys_saved'):
            return False
        self._force_cloud = True;self.cache_ready = False
        self.last_error = 'NHKCredentialRejected'
        if self.record:
            data = dict(self.record, rejected=True)
            try:await self.store.async_save(data);self.record = data
            except Exception:pass
        return True

    def diagnostics(self):
        return {'mode': mode(self.owner.entry), 'origin': self.origin,
                'cache_ready': self.cache_ready, 'saved_at': self.saved_at,
                'last_error': self.last_error, 'cloud_attempts': self.cloud_attempts}
