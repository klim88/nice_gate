"""Offline coordinator/contract tests using a minimal HA stub, never HA network."""
import asyncio
import importlib
import hashlib
import ast
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import test_events as fixture


def module(name, **values):
    value=types.ModuleType(name)
    value.__dict__.update(values)
    sys.modules[name]=value
    return value


class Coordinator:
    @classmethod
    def __class_getitem__(cls, key):return cls
    def __init__(self,*args,**kwargs):
        self.data=None;self.hass=args[0];self.notifications=0
    def async_set_updated_data(self,data):self.data=data;self.notifications+=1
    def async_update_listeners(self):self.notifications+=1
    async def async_request_refresh(self):self.data=await self._async_update_data()


module('homeassistant')
module('homeassistant.config_entries',ConfigEntry=object)
module('homeassistant.const',CONF_PASSWORD='password',CONF_USERNAME='username',
       Platform=types.SimpleNamespace(COVER='cover',BUTTON='button',SWITCH='switch',DEVICE_TRACKER='device_tracker',SENSOR='sensor'))
module('homeassistant.core',HomeAssistant=object)
module('homeassistant.helpers')
class Store:
    def __init__(self,*args,**kwargs):self.data=None
    async def async_load(self):return self.data
    async def async_save(self,data):self.data=data
module('homeassistant.helpers.storage',Store=Store)
module('homeassistant.helpers.update_coordinator',DataUpdateCoordinator=Coordinator,UpdateFailed=RuntimeError)
pkg=module('testintegration');pkg.__path__=[str(fixture.ROOT)]
sys.modules['testintegration.nice_gate_core']=fixture.core
sys.modules['testintegration.nice_gate_core.client']=fixture.client
sys.modules['testintegration.nice_gate_core.inspection']=importlib.import_module('testcore.inspection')
sys.modules['testintegration.nice_gate_core.nhk']=importlib.import_module('testcore.nhk')
sys.modules['testintegration.nice_gate_core.cloud']=importlib.import_module('testcore.cloud')
cmod=importlib.import_module('testintegration.coordinator')


class Hass:
    def __init__(self):self.loop=asyncio.get_running_loop()
    async def async_add_executor_job(self,job,*args):return await asyncio.to_thread(job,*args)
    def async_create_task(self,coro):return asyncio.create_task(coro)


class Tests(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        entry=types.SimpleNamespace(entry_id='fake-entry',data={'username':'fake','password':'fake','device_id':'fake-module'},options={})
        return cmod.NiceGateDataUpdateCoordinator(Hass(),entry)

    async def test_event_updates_existing_contract_immediately(self):
        owner=self.owner();owner.session=object()
        owner.data=fixture.client.parse_status(fixture.status_xml())
        data=fixture.client.GateStatus('opening','unknown','unknown','unknown','',transport='local')
        owner._handle_stream_event(owner.session,data)
        self.assertEqual(owner.data.status,'opening')
        self.assertEqual(owner.data.timestamp,'fake-clock')
        self.assertEqual(owner.state_source,'event')
        self.assertEqual(owner.update_interval.total_seconds(),5)
        self.assertEqual(owner.notifications,1)

    async def test_event_closed_switches_to_rare_check(self):
        owner=self.owner();owner.session=object()
        owner._handle_stream_event(owner.session,fixture.client.parse_status(fixture.status_xml()))
        self.assertEqual(owner.update_interval.total_seconds(),60)

    async def test_diagnostics_do_not_reset_state_freshness_or_motion_polling(self):
        owner=self.owner();owner.session=object()
        owner.data=fixture.client.parse_status(fixture.status_xml('closing'))
        event=fixture.client.GateStatus('', '1','unknown','unknown','',transport='local')
        owner._handle_stream_event(owner.session,event)
        self.assertEqual(owner.data.status,'closing')
        self.assertEqual(owner.update_interval.total_seconds(),5)
        self.assertEqual(owner._last_event_monotonic,0)
        self.assertIsNone(owner.last_observation)

    async def test_diagnostic_does_not_call_success_or_reschedule_poll(self):
        owner=self.owner();owner.session=object()
        owner.data=fixture.client.parse_status(fixture.status_xml('closed'))
        owner.async_set_updated_data=lambda data: self.fail('diagnostic must not reset successful-update timer')
        owner._handle_stream_event(owner.session,fixture.client.GateStatus('', '1','unknown','unknown',''))
        self.assertEqual(owner.notifications,1)
        self.assertEqual(owner.data.status,'closed')

    async def test_detached_session_and_unloaded_events_ignored(self):
        owner=self.owner();owner.session=object();data=fixture.client.parse_status(fixture.status_xml())
        owner._handle_stream_event(object(),data)
        self.assertIsNone(owner.data)
        owner._closed=True;owner._handle_stream_event(owner.session,data)
        self.assertIsNone(owner.data)

    async def test_recent_event_suppresses_status_request(self):
        owner=self.owner();owner.session=types.SimpleNamespace(event_stream_active=True)
        data=fixture.client.parse_status(fixture.status_xml())
        owner._handle_stream_event(owner.session,data)
        owner._async_run_session_job=AsyncMock(side_effect=AssertionError('unexpected poll'))
        self.assertIs(await owner._async_update_data(),owner.data)

    async def test_failure_does_not_make_old_value_look_fresh(self):
        owner=self.owner();owner.data=fixture.client.parse_status(fixture.status_xml())
        owner._async_run_session_job=AsyncMock(side_effect=OSError('fake'))
        with self.assertRaises(RuntimeError):await owner._async_update_data()
        self.assertEqual(owner.last_status_error,'OSError')
        self.assertIsNone(owner.last_observation)
        self.assertEqual(owner.update_interval.total_seconds(),60)

    async def test_command_is_never_retried_after_ambiguous_error(self):
        owner=self.owner()
        call=AsyncMock(side_effect=RuntimeError('Empty NHK response'))
        owner.hass.async_add_executor_job=call
        owner._async_ensure_session=AsyncMock()
        owner.session=types.SimpleNamespace(command=lambda:None)
        with self.assertRaises(RuntimeError):await owner._async_run_session_job('command','open')
        self.assertEqual(call.await_count,1)

    async def test_close_cancels_tasks_and_closes_session(self):
        owner=self.owner();seen=[]
        owner.session=types.SimpleNamespace(close=lambda:seen.append('closed'))
        task=asyncio.create_task(asyncio.sleep(999));owner._post_command_refresh_tasks.add(task)
        await owner.async_close();await asyncio.sleep(0)
        self.assertTrue(task.cancelled());self.assertEqual(seen,['closed']);self.assertIsNone(owner.session)

    async def test_command_follow_is_bounded_not_every_second(self):
        owner=self.owner();owner.data=fixture.client.parse_status(fixture.status_xml('closed'))
        owner.async_request_refresh=AsyncMock()
        with patch.object(cmod.asyncio,'sleep',new=AsyncMock()):
            await owner._async_track_command_status('open')
        self.assertEqual(owner.async_request_refresh.await_count,6)

    async def test_new_event_during_info_cannot_be_overwritten(self):
        owner=self.owner();owner.session=types.SimpleNamespace(event_stream_active=True)
        closed=fixture.client.parse_status(fixture.status_xml('closed'))
        opened=fixture.client.parse_status(fixture.status_xml('open',tag='Event'))
        async def job(name,*args):
            if name=='status':return closed
            owner._handle_stream_event(owner.session,opened)
            return None
        owner._async_run_session_job=job
        self.assertEqual((await owner._async_update_data()).status,'open')


class Preservation(unittest.TestCase):
    def test_existing_actions_settings_and_ui_contracts_unchanged(self):
        fixtures=Path(__file__).parent/'fixtures'
        hashes=json.loads((Path(__file__).parent/'preservation.sha256.json').read_text())
        for path,expected in hashes.items():
            with self.subTest(path=path):
                self.assertEqual(expected,hashlib.sha256((fixture.ROOT/path).read_bytes().replace(b'\r\n',b'\n')).hexdigest())
        # Existing options forms and account/action behaviors remain bytecode-
        # equivalent; only menu/new read-module methods are added.
        def methods(path):
            tree=ast.parse(path.read_text(encoding='utf-8'))
            return {node.name+'.'+f.name:ast.dump(f,include_attributes=False)
                for node in tree.body if isinstance(node,ast.ClassDef)
                for f in node.body if isinstance(f,(ast.FunctionDef,ast.AsyncFunctionDef))}
        old,new=methods(fixtures/'config_flow_v081.txt'),methods(fixture.ROOT/'config_flow.py')
        for key,value in old.items():
            if key=='NiceGateOptionsFlow.async_step_init':continue
            self.assertEqual(value,new[key],key)


if __name__=='__main__':unittest.main(verbosity=2)
