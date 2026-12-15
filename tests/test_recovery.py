"""Recovery/display regression tests. No real sockets, HA or actuator calls."""
import ast
import asyncio
import importlib
import json
import types
import unittest
from unittest.mock import AsyncMock, patch

import test_coordinator as co
import test_events as fixture


class RouteTests(unittest.TestCase):
    def owner(self):
        return fixture.client.NiceGateSession([fixture.credential()],
            connection_mode='local_first', local_host='fake-local')

    def test_cloud_fallback_survives_expired_local_timer_and_receives_events(self):
        sock=fixture.FakeSocket();owner=self.owner();owner.connection_mode='cloud'
        seen=[];owner.event_callback=seen.append
        with patch.object(fixture.nhk.NHKClient,'open',lambda s:setattr(s,'_sock',sock)):
            owner.status();owner.connection_mode='local_first';owner._last_local_failure=-1000
            for _ in range(5):owner.status()
            sock.q.put(b'\x02'+fixture.status_xml('opening',tag='Event').encode()+b'\x03')
            for _ in range(100):
                if seen:break
                fixture.time.sleep(0.005)
            self.assertTrue(seen)
            self.assertEqual(seen[-1].status,'opening')
            self.assertEqual(owner.connection_count,1)
            self.assertEqual(sock.requests.count('CONNECT'),1)
            self.assertNotIn('CHANGE',sock.requests)
        owner.close()

    def test_no_healthy_fallback_prefers_local(self):
        owner=self.owner()
        for health in (False,):
            owner._clients[('fake-module','cloud')]=('cloud',types.SimpleNamespace(healthy=health))
            self.assertEqual(owner._transport_candidates()[0][0],'local')

    def test_cloud_policy_still_cloud_only(self):
        owner=self.owner();owner.connection_mode='cloud'
        self.assertEqual([x[0] for x in owner._transport_candidates()],['cloud'])

    def test_local_only_never_uses_saved_cloud_reader(self):
        owner=self.owner();owner.connection_mode='local_only'
        owner._clients[('fake-module','cloud')]=('cloud',types.SimpleNamespace(healthy=True))
        self.assertEqual([x[0] for x in owner._transport_candidates()],['local'])


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        entry=types.SimpleNamespace(entry_id='fake',data={'username':'fake','password':'fake','device_id':'fake'},options={})
        owner=co.cmod.NiceGateDataUpdateCoordinator(co.Hass(),entry)
        owner.session=types.SimpleNamespace(event_stream_active=False)
        owner.last_status_error='fake-disconnect'
        return owner

    async def test_first_read_failure_does_not_abandon_recovery(self):
        owner=self.owner()
        async def read():
            if owner.async_request_refresh.await_count==1:raise OSError('fake')
            owner.session.event_stream_active=True;owner.last_status_error=None
        owner.async_request_refresh=AsyncMock(side_effect=read)
        with patch.object(co.cmod.asyncio,'sleep',new=AsyncMock()) as sleep:
            await owner._async_recover_stream()
        self.assertEqual(owner.async_request_refresh.await_count,2)
        self.assertEqual([c.args[0] for c in sleep.await_args_list],[5,10])

    async def test_permanent_failure_has_only_three_reads(self):
        owner=self.owner();owner.async_request_refresh=AsyncMock(side_effect=OSError('fake'))
        with patch.object(co.cmod.asyncio,'sleep',new=AsyncMock()) as sleep:
            await owner._async_recover_stream()
        self.assertEqual(owner.async_request_refresh.await_count,3)
        self.assertEqual([c.args[0] for c in sleep.await_args_list],[5,10,30])

    async def test_recovered_event_prevents_extra_poll(self):
        owner=self.owner();owner.session.event_stream_active=True;owner.last_status_error=None
        owner.async_request_refresh=AsyncMock()
        with patch.object(co.cmod.asyncio,'sleep',new=AsyncMock()):await owner._async_recover_stream()
        owner.async_request_refresh.assert_not_called()

    async def test_unload_stops_recovery(self):
        owner=self.owner();owner._closed=True;owner.async_request_refresh=AsyncMock()
        with patch.object(co.cmod.asyncio,'sleep',new=AsyncMock()):await owner._async_recover_stream()
        owner.async_request_refresh.assert_not_called()

    async def test_after_start_one_existing_coordinator_read(self):
        owner=self.owner();owner.async_request_refresh=AsyncMock()
        await owner.async_after_start(owner.hass)
        owner.async_request_refresh.assert_awaited_once_with()

    async def test_after_start_does_nothing_after_unload(self):
        owner=self.owner();owner._closed=True;owner.async_request_refresh=AsyncMock()
        await owner.async_after_start(owner.hass)
        owner.async_request_refresh.assert_not_called()

    async def test_recent_event_still_suppresses_startup_status(self):
        owner=self.owner();owner.session.event_stream_active=True
        owner._handle_stream_event(owner.session,fixture.client.parse_status(fixture.status_xml()))
        owner._async_run_session_job=AsyncMock(side_effect=AssertionError('No additional request'))
        await owner.async_after_start(owner.hass)
        owner._async_run_session_job.assert_not_called()


class DisplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        co.module('homeassistant.components')
        co.module('homeassistant.components.sensor',SensorEntity=type('SensorEntity',(),{}))
        co.module('homeassistant.helpers.entity',EntityCategory=types.SimpleNamespace(DIAGNOSTIC='diagnostic'))
        co.sys.modules['homeassistant.helpers.update_coordinator'].CoordinatorEntity=type('CoordinatorEntity',(),{})
        cls.sensor=importlib.import_module('testintegration.sensor')

    def display(self,status,error=None):
        owner=types.SimpleNamespace(session=None,last_status_error=error,
            data=types.SimpleNamespace(status=status))
        # Native-value logic only; no entity registration or real HA imports.
        entity=object.__new__(self.sensor.NiceGateDiagnostic)
        entity.coordinator=owner;entity.key='status_text'
        return entity.native_value

    def test_stopped_never_claims_open_or_closed(self):
        self.assertEqual(self.display('stopped'),'Остановлены')

    def test_normal_states_have_explicit_russian_labels(self):
        for state,text in {'open':'Открыты','closed':'Закрыты','opening':'Открываются','closing':'Закрываются'}.items():
            self.assertEqual(self.display(state),text)

    def test_unknown_not_closed(self):
        self.assertEqual(self.display('unknown'),'Неизвестно')

    def test_error_does_not_show_old_closed_as_current(self):
        self.assertEqual(self.display('closed','OSError'),'Нет связи')

    def test_startup_hook_has_unload_subscription_and_no_speech_replay(self):
        source=(fixture.ROOT/'__init__.py').read_text(encoding='utf-8')
        self.assertEqual(source.count('async_at_started(hass, coordinator.async_after_start)'),1)
        self.assertIn('entry.async_on_unload(async_at_started(',source)
        node=next(x for x in ast.walk(ast.parse((fixture.ROOT/'coordinator.py').read_text()))
            if isinstance(x,ast.AsyncFunctionDef) and x.name=='async_after_start')
        calls=[x for x in ast.walk(node) if isinstance(x,ast.Call)]
        self.assertEqual(len(calls),1)
        self.assertEqual(calls[0].func.attr,'async_request_refresh')
        import yaml
        example=yaml.safe_load((fixture.ROOT.parent.parent/'examples/home_assistant/nice_gate_camera.yaml').read_text(encoding='utf-8'))
        self.assertEqual(example['camera_view'],'live')
        self.assertEqual(example['state_filter'],{'Закрыты':'grayscale(100%)'})
        self.assertEqual(example['tap_action'],{'action':'more-info','entity':'cover.vorota'})


if __name__=='__main__':unittest.main()
