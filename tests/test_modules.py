"""Read-only modules: fake frames/sockets/HA, no actual device or account."""
import asyncio
import base64
import copy
import importlib
import json
from datetime import datetime,timezone,timedelta
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import yaml
import test_events as fixture
import test_coordinator as co

p=importlib.import_module('testcore.inspection')
m=importlib.import_module('testintegration.inspection')

def pairings(body='<Users><User id="1" username="fake-user" controllerID="fake-app" perm="admin"/></Users>'):
    return '<Response type="PAIRINGS">'+body+'</Response>'

def reply(spec,value=b'FakeRX',status=0):
    address,endpoint,group,param,op,_=spec
    args=[group,param,op,0,status,*value]
    body=[0x50,0x91,address,endpoint,8,len(args)+1]
    body+=[p.checksum(body),*args,p.checksum(args)]
    plain=bytes([0x55,len(body),*body,len(body)])
    key=b'fake-key'
    return '<Response type="T4_REQUEST"><T4 key="'+base64.b64encode(key).decode()+'">'+base64.b64encode(p.xor_data(plain,key)).decode()+'</T4></Response>'

class ProtocolTests(unittest.TestCase):
    def test_summary_has_no_identifiers(self):
        value=p.pairing_summary(pairings(),'fake-user','fake-app')
        self.assertEqual(value,{'users':1,'admins':1,'pending':0,'role':'admin'})
        self.assertNotIn('fake',json.dumps(value))
    def test_pending_not_counted_as_admin(self):
        x=pairings('<Users/><PreAss><User id="2" username="pending" controllerID="x" perm="admin"/></PreAss>')
        self.assertEqual(p.pairing_summary(x,'fake-user','fake-app')['admins'],0)
    def test_duplicates_rejected(self):
        x=pairings('<Users>'+('<User id="1" username="x" controllerID="y"/>'*2)+'</Users>')
        with self.assertRaises(p.ReadFailure):p.pairing_summary(x,'x','y')
    def test_partial_not_complete(self):
        with self.assertRaises(p.ReadFailure):p.pairing_summary(pairings(''),'x','y')
    def test_entity_expansion_forbidden(self):
        with self.assertRaises(p.ReadFailure):p.response_root('<!DOCTYPE x><Response type="PAIRINGS"/>','PAIRINGS')
    def test_error_no_private_info(self):
        x='<Response type="T4_REQUEST"><Error><Code>5</Code><Info>PRIVATE</Info></Error></Response>'
        with self.assertRaises(p.ReadFailure) as c:p.response_root(x,'T4_REQUEST')
        self.assertTrue(c.exception.t4_rejected);self.assertNotIn('PRIVATE',str(c.exception))
    def test_error_5_pairings_not_global_t4(self):
        with self.assertRaises(p.ReadFailure) as c:p.response_root('<Response type="PAIRINGS"><Error><Code>5</Code></Error></Response>','PAIRINGS')
        self.assertFalse(c.exception.t4_rejected)
    def test_only_allowlisted_get_info(self):
        for spec in p.ALLOWED_READS:
            root=ET.fromstring(p.read_body(spec));node=root.find('T4')
            plain=p.xor_data(base64.b64decode(node.text),base64.b64decode(node.get('key')))
            self.assertIn(plain[11],(0x99,0x89));self.assertNotIn(plain[11],(0xA9,0x29))
            self.assertEqual(root.findtext('Protocol'),'DMP')
        with self.assertRaises(ValueError):p.read_body((0,3,4,0x80,0x29,'raw'))
    def test_matching_response(self):
        spec=p.READS['receiver'][0][1]
        self.assertEqual(p.dmp_value(reply(spec),spec),'FakeRX')
    def test_wrong_address_not_accepted(self):
        spec=p.READS['receiver'][0][1]
        with self.assertRaises(p.ReadFailure):p.dmp_value(reply(spec),p.READS['receiver'][1][1])
    def test_dmp_unsupported(self):
        spec=p.READS['pro'][0][1]
        with self.assertRaises(p.ReadFailure) as c:p.dmp_value(reply(spec,status=0xF0),spec)
        self.assertEqual(c.exception.state,'rejected');self.assertFalse(c.exception.t4_rejected)
    def test_raw_not_invented_physical_number(self):
        spec=p.READS['controller'][0][1];v=p.dmp_value(reply(spec,b'\x00\x02'),spec)
        self.assertEqual(v,{'bytes':2,'raw_hex':'0002','decoded':False})
    def test_unknown_allff_not_zero(self):
        spec=p.READS['controller'][0][1]
        with self.assertRaises(p.ReadFailure):p.dmp_value(reply(spec,b'\xff'),spec)
    def test_session_no_reconnect_on_rejected_read(self):
        class Dispatcher:
            def exchange(self,data,**kwargs):
                root=ET.fromstring(data.strip(b'\x02\x03'));self.kind=root.get('type')
                return [('<Response type="T4_REQUEST" id="'+root.get('id')+'"><Error><Code>5</Code></Error></Response>').encode()]
        d=Dispatcher();c=NS(healthy=True,session=fixture.nhk.NHKSession(1,b'x','fake-user','fake-app','fake-module'),dispatcher=d)
        session=fixture.client.NiceGateSession([fixture.credential()]);session._clients[('fake-module','local')]=('local',c)
        with self.assertRaises(p.ReadFailure):session.inspect_read('pro',p.READS['pro'][0][1])
        self.assertEqual(d.kind,'T4_REQUEST');self.assertEqual(len(session._clients),1)
        self.assertEqual(session.connection_count,0)
    def test_no_arbitrary_nhk_request(self):
        with self.assertRaises(ValueError):p.exchange(None,'CHANGE')


class ModuleTests(unittest.IsolatedAsyncioTestCase):
    def owner(self):
        o=co.Tests().owner();o.data=fixture.client.parse_status(fixture.status_xml())
        o.last_observation=datetime.now(timezone.utc).isoformat();o.last_status_error=None
        class Session:
            event_stream_active=True
            def __init__(self):self.calls=[];self.reject=False
            def inspect_read(self,key,spec,index):
                self.calls.append(key)
                if key=='users':return {'role':'admin','users':2,'admins':2,'pending':0}
                if self.reject:raise p.ReadFailure('rejected','NHK 5 — команда не поддерживается',t4_rejected=True)
                return 'FakeRX'
        o.session=Session();return o
    async def test_default_no_reads(self):
        o=self.owner();await o.inspection.async_check();self.assertEqual(o.session.calls,[])
    async def test_enabled_users_read(self):
        o=self.owner();o.inspection.enabled['users']=True
        await o.inspection.async_check();self.assertEqual(o.session.calls,['users'])
        self.assertEqual(o.inspection.records['users']['state'],'available')
    async def test_single_t4_reject_shared(self):
        o=self.owner();o.session.reject=True;o.inspection.enabled={k:True for k in p.MODULES}
        await o.inspection.async_check();self.assertEqual(o.session.calls,['users','receiver'])
        for k in ('receiver','controller','pro'):self.assertEqual(o.inspection.records[k]['state'],'rejected')
        await o.inspection.async_check();self.assertEqual(o.session.calls,['users','receiver','users'])
    async def test_motion_yields_without_packet(self):
        o=self.owner();o.data=fixture.client.parse_status(fixture.status_xml('opening'));o.inspection.enabled['users']=True
        await o.inspection.async_check();self.assertEqual(o.session.calls,[])
        self.assertEqual(o.inspection.records['users']['state'],'waiting')
    async def test_pending_command_yields(self):
        o=self.owner();o._command_pending=1;o.inspection.enabled['users']=True
        await o.inspection.async_check();self.assertEqual(o.session.calls,[])
    async def test_stale_yields(self):
        o=self.owner();o.last_observation=(datetime.now(timezone.utc)-timedelta(seconds=80)).isoformat();o.inspection.enabled['users']=True
        await o.inspection.async_check();self.assertEqual(o.session.calls,[])
    async def test_command_follow_window_yields(self):
        o=self.owner();o._post_command_refresh_tasks.add('fake-task');o.inspection.enabled['users']=True
        await o.inspection.async_check();self.assertEqual(o.session.calls,[])
    async def test_offline_does_not_connect(self):
        o=self.owner();o.session.event_stream_active=False;o.inspection.enabled['users']=True
        await o.inspection.async_check();self.assertEqual(o.session.calls,[])
    async def test_cache_survives_reload_no_reads(self):
        o=self.owner();o.session.reject=True;o.inspection.enabled['pro']=True
        await o.inspection.async_check();cache=o.inspection._store.data
        n=m.InspectionModules(o);n._store.data=cache;await n.async_load()
        self.assertEqual(n.t4_rejection,'NHK 5 — команда не поддерживается')
        self.assertEqual(o.session.calls,['pro'])
    async def test_cache_identity_change_invalidates(self):
        o=self.owner();o.inspection.t4_rejection='NHK 5 — команда не поддерживается';await o.inspection.async_save()
        cache=o.inspection._store.data;o.entry.data['device_id']='different'
        n=m.InspectionModules(o);n._store.data=cache;await n.async_load();self.assertIsNone(n.t4_rejection)
    async def test_flags_no_network(self):
        o=self.owner();o.inspection.set_options({m.CONF_MODULES:{'users':True}})
        self.assertEqual(o.session.calls,[])
    async def test_events_bounded(self):
        o=self.owner()
        for i in range(30):o.inspection.observe_event(o.data,str(i))
        self.assertEqual(len(o.inspection.events),12)
        self.assertNotIn('latitude',json.dumps(o.inspection.events))
    async def test_diagnostics_do_not_advance_gate_freshness(self):
        o=self.owner();o.inspection.enabled['users']=True;before=o.last_observation
        await o.inspection.async_check();self.assertEqual(o.last_observation,before)
        self.assertEqual(o.data.status,'closed')
    async def test_reentrant_read_not_queued(self):
        o=self.owner();o.inspection._running=True
        with self.assertRaises(m.ReadFailure):await o.inspection.async_check()


class Contracts(unittest.TestCase):
    def test_original_services_preserved(self):
        r=fixture.ROOT;old=yaml.safe_load((Path(__file__).parent/'fixtures/services_v080.yaml').read_text(encoding='utf-8'))
        new=yaml.safe_load((r/'services.yaml').read_text(encoding='utf-8'))
        for k,v in old.items():self.assertEqual(new[k],v,k)
        self.assertEqual(set(new)-set(old),{'inspect_modules'})
    def test_russian_new_ui(self):
        x=json.loads((fixture.ROOT/'translations/ru.json').read_text(encoding='utf-8'))
        self.assertIn('modules',x['options']['step']['init']['menu_options'])
        self.assertEqual(set(x['options']['step']['modules']['data']),set(p.MODULES))
    def test_no_actuator_builder_in_inspection(self):
        text=(fixture.ROOT/'nice_gate_core/inspection.py').read_text(encoding='utf-8')
        self.assertNotIn('build_dmp_write_frame',text)
        self.assertNotIn('.change(',text)

if __name__=='__main__':unittest.main()
