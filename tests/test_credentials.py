"""Fake HA/cloud/NHK tests only. No account login, network or gate commands."""
import copy
from dataclasses import asdict
import importlib
import json
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch,AsyncMock
import test_coordinator as co
import test_events as fixture

m=importlib.import_module('testintegration.credential_access')
n=importlib.import_module('testcore.nhk')
cred=fixture.client.AccessoryCredential('AA:BB:CC:DD:EE:FF','fake-cloud','fake-user','01'*32,'fake-controller')

class AccessTests(unittest.IsolatedAsyncioTestCase):
    def owner(self,options=None):
        entry=NS(entry_id='fake-entry',data={'username':'fake-account','password':'fake-account-secret','device_id':cred.device_id},options=options or {})
        return co.cmod.NiceGateDataUpdateCoordinator(co.Hass(),entry)
    def record(self,owner):
        return {'scope':m.scope(owner.entry),'credential':asdict(cred),'saved_at':'fake-time','rejected':False}
    def cloud(self):
        return fixture.client.NiceGateSession([cred],connection_mode='local_only',local_host='fake-host')
    async def test_saved_keys_start_without_cloud(self):
        o=self.owner();o.credential_access.store.data=self.record(o)
        with patch.object(fixture.client.NiceGateSession,'login',side_effect=AssertionError('No cloud')):
            s,i=await o.credential_access.session('local_only','fake-host',443)
        self.assertEqual(s.credentials[0],cred);self.assertEqual(i,0)
        self.assertEqual(o.credential_access.origin,'saved_keys');self.assertEqual(o.credential_access.cloud_attempts,0)
        self.assertFalse(s._clients)
    async def test_missing_cache_uses_cloud_then_saves_only_after_confirmation(self):
        o=self.owner();s=self.cloud()
        with patch.object(fixture.client.NiceGateSession,'login',return_value=s) as login:
            result,index=await o.credential_access.session('local_only','fake-host',443)
        login.assert_called_once();self.assertIsNone(o.credential_access.store.data)
        o.session=result;await o.credential_access.confirmed(s,index)
        self.assertTrue(o.credential_access.cache_ready)
        self.assertEqual(o.credential_access.store.data['credential']['nhk_password'],cred.nhk_password)
    async def test_new_owner_reads_saved_file_data_no_oauth(self):
        first=self.owner();s=self.cloud();first.session=s
        first.credential_access.origin='cloud_login';await first.credential_access.confirmed(s,0)
        second=self.owner();second.credential_access.store.data=copy.deepcopy(first.credential_access.store.data)
        with patch.object(fixture.client.NiceGateSession,'login',side_effect=AssertionError):
            await second.credential_access.session('local_only','fake-host',443)
        self.assertEqual(second.credential_access.origin,'saved_keys')
    async def test_legacy_mode_ignores_saved_cache_and_preserves_no_save(self):
        o=self.owner({m.CONF_ACCESS:m.CLOUD});o.credential_access.store.data=self.record(o)
        s=self.cloud()
        with patch.object(fixture.client.NiceGateSession,'login',return_value=s) as login:
            o.session,index=await o.credential_access.session('cloud',None,443)
        original=copy.deepcopy(o.credential_access.store.data)
        await o.credential_access.confirmed(o.session,index)
        login.assert_called_once();self.assertEqual(original,o.credential_access.store.data)
    async def test_changed_account_password_invalidates_cache(self):
        o=self.owner();o.credential_access.store.data=self.record(o);o.entry.data['password']='different-fake'
        with patch.object(fixture.client.NiceGateSession,'login',return_value=self.cloud()) as login:
            await o.credential_access.session('local_only','fake-host',443)
        login.assert_called_once()
    async def test_foreign_device_and_invalid_hex_rejected(self):
        for field,value in [('device_id','FF:EE:DD:CC:BB:AA'),('nhk_password','not-hex')]:
            o=self.owner();r=self.record(o);r['credential'][field]=value;o.credential_access.store.data=r
            with patch.object(fixture.client.NiceGateSession,'login',return_value=self.cloud()) as login:
                await o.credential_access.session('local_only','fake-host',443)
            login.assert_called_once()
    async def test_cloud_outage_is_bounded_and_errors_redacted(self):
        o=self.owner()
        with patch.object(fixture.client.NiceGateSession,'login',side_effect=RuntimeError('PRIVATE_SECRET')) as login:
            for _ in range(2):
                with self.assertRaises(RuntimeError) as error:await o.credential_access.session('local_only','fake-host',443)
                self.assertNotIn('PRIVATE_SECRET',str(error.exception))
        login.assert_called_once()
    async def test_store_failure_does_not_break_working_status(self):
        o=self.owner();o.session=self.cloud();o.credential_access.origin='cloud_login'
        o.credential_access.store.async_save=AsyncMock(side_effect=OSError('private'))
        await o.credential_access.confirmed(o.session,0)
        self.assertFalse(o.credential_access.cache_ready);self.assertEqual(o.credential_access.last_error,'OSError')
    async def test_rejection_persisted_without_deleting_old_record(self):
        o=self.owner();o.credential_access.store.data=self.record(o)
        await o.credential_access.session('local_only','fake-host',443)
        self.assertTrue(await o.credential_access.rejected())
        self.assertTrue(o.credential_access.store.data['rejected'])
        self.assertEqual(o.credential_access.store.data['credential']['nhk_password'],cred.nhk_password)
    async def test_diagnostics_contain_no_secrets(self):
        o=self.owner();o.credential_access.store.data=self.record(o)
        await o.credential_access.session('local_only','fake-host',443)
        text=json.dumps(o.credential_access.diagnostics())
        for secret in (cred.nhk_username,cred.nhk_password,cred.nhk_controller_id,'fake-account-secret'):
            self.assertNotIn(secret,text)
    async def test_transport_timeout_reuses_keys_no_cloud(self):
        o=self.owner();o.entry.options.update(connection_mode='local_only',local_host='fake-host')
        o.credential_access.store.data=self.record(o)
        with patch.object(fixture.client.NiceGateSession,'login',side_effect=AssertionError('No cloud')):
            await o._async_ensure_session();first=o.session;await first_close(o,first)
            await o._async_ensure_session()
        self.assertEqual(o.session.credentials[0],cred)
    async def test_rejected_command_not_replayed(self):
        o=self.owner();s=self.cloud();o.session=s;o.credential_access.origin='saved_keys'
        o.credential_access.record=self.record(o);o.credential_access.cache_ready=True
        o._async_ensure_session=AsyncMock()
        with patch.object(s,'command',side_effect=n.NHKCredentialRejected('fake rejection')) as command:
            with self.assertRaises(n.NHKCredentialRejected):await o._async_run_session_job('command','open',0,1,False)
        command.assert_called_once();self.assertFalse(o.credential_access.cache_ready)
        if o._reconnect_task:o._reconnect_task.cancel()
    async def test_rejected_read_can_recover_once_from_cloud(self):
        o=self.owner();o.entry.options.update(connection_mode='local_only',local_host='fake-host')
        o.credential_access.store.data=self.record(o)
        good=self.cloud();status=fixture.client.parse_status(fixture.status_xml())
        with patch.object(fixture.client.NiceGateSession,'login',return_value=good) as login,patch.object(fixture.client.NiceGateSession,'status',side_effect=[n.NHKCredentialRejected('fake'),status]):
            result=await o._async_run_session_job('status',0,1,False)
        self.assertEqual(result.status,status.status);login.assert_called_once();self.assertTrue(o.credential_access.cache_ready)

async def first_close(o,s):
    s.close();o.session=None

class Classification(unittest.TestCase):
    def test_explicit_rejections_only(self):
        for code in ('1','2','10','18','20','15','17','5'):
            client=n.NHKClient('fake',443)
            client.connect_exchange=lambda **kw:('<Response type="CONNECT"><Error><Code>'+code+'</Code></Error></Response>','1234')
            expected=n.NHKCredentialRejected if code in ('1','2','10','18','20') else n.NHKError
            with self.assertRaises(expected) as error:
                client.connect_session('fake','fake','fake','01'*32)
            if code not in ('1','2','10','18','20'):self.assertNotIsInstance(error.exception,n.NHKCredentialRejected)

if __name__=='__main__':unittest.main()
