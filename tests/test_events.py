"""Offline-only regression tests. All credentials, frames and sockets are fake."""
import asyncio
import importlib
import importlib.util
import queue
import socket
import sys
import threading
import time
import types
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).parent.parent / 'custom_components' / 'nice_gate'
spec = importlib.util.spec_from_file_location('testcore', ROOT/'nice_gate_core/__init__.py',
    submodule_search_locations=[str(ROOT/'nice_gate_core')])
core = importlib.util.module_from_spec(spec)
sys.modules['testcore'] = core
spec.loader.exec_module(core)
client = importlib.import_module('testcore.client')
nhk = importlib.import_module('testcore.nhk')
persistent = importlib.import_module('testcore.persistent')
transport = importlib.import_module('testcore.stream_transport')
dispatcher = importlib.import_module('testcore.stream_dispatcher')


def status_xml(state='closed', tag='Response', message_id='1', device_id='1', extra=''):
    return (f'<{tag} id="{message_id}" type="STATUS"><Interface><Date>fake-clock</Date>'
        '<Settings><Location>1,2</Location></Settings></Interface><Devices>'
        f'<Device id="{device_id}"><Properties><DoorStatus>{state}</DoorStatus>'
        f'<Obstruct>0</Obstruct></Properties>{extra}</Device></Devices></{tag}>')


def credential():
    return client.AccessoryCredential('fake-module', None, 'fake-user', '00'*32, 'fake-app')


class FakeSocket:
    def __init__(self):
        self.q = queue.Queue()
        self.timeout = 1.0
        self.closed = False
        self.requests = []
        self.state = 'closed'
        self.fail_change = False
        self.readers = set()

    def settimeout(self, value): self.timeout = value
    def gettimeout(self): return self.timeout
    def sendall(self, framed):
        root = ET.fromstring(framed.strip(b'\x02\x03'))
        self.requests.append(root.get('type'))
        kind, mid = root.get('type'), root.get('id')
        if kind == 'CONNECT':
            xml = f'<Response type="CONNECT" id="{mid}"><Authentication sc="01020304" id="1"/></Response>'
        elif kind == 'STATUS':
            xml = status_xml(self.state, message_id=mid)
        elif kind == 'CHANGE':
            if self.fail_change:
                self.q.put(None)
                return
            xml = f'<Response type="CHANGE" id="{mid}"/>'
        else:
            xml = f'<Response type="{kind}" id="{mid}"/>'
        self.q.put(b'\x02'+xml.encode()+b'\x03')

    def recv(self, size):
        self.readers.add(threading.get_ident())
        try: item = self.q.get(timeout=self.timeout)
        except queue.Empty: raise socket.timeout()
        return b'' if item is None else item

    def event(self, state):
        self.q.put(b'\x02'+status_xml(state, tag='Event').encode()+b'\x03')
    def shutdown(self, how): self.q.put(None)
    def close(self): self.closed = True


class StreamTests(unittest.TestCase):
    def open_client(self, fake, **callbacks):
        c = persistent.PersistentNHKClient('fake', 443, timeout=.5, **callbacks)
        with patch.object(nhk.NHKClient, 'open', lambda owner: setattr(owner, '_sock', fake)):
            c.open()
        c.connect_session('fake-user','fake-app','fake-module','00'*32)
        self.addCleanup(c.close)
        return c

    def test_idle_push_without_status_request(self):
        fake, changes = FakeSocket(), []
        c = self.open_client(fake, event_callback=changes.append)
        fake.event('opening')
        deadline = time.monotonic()+1
        while not changes and time.monotonic()<deadline: time.sleep(.005)
        self.assertEqual(len(changes),1)
        self.assertEqual(fake.requests,['CONNECT'])
        self.assertTrue(c.healthy)

    def test_one_reader_and_reused_connection(self):
        fake = FakeSocket()
        c = self.open_client(fake)
        for _ in range(3): self.assertIn('closed',c.status())
        self.assertEqual(fake.requests.count('CONNECT'),1)
        self.assertEqual(len(fake.readers),1)

    def test_event_does_not_replace_matched_reply(self):
        fake, changes = FakeSocket(), []
        c = self.open_client(fake, event_callback=changes.append)
        fake.event('opening')
        self.assertIn('closed',c.status())
        deadline=time.monotonic()+1
        while not changes and time.monotonic()<deadline: time.sleep(.005)
        self.assertEqual(len(changes),1)

    def test_wrong_reply_id_is_not_accepted(self):
        fake=FakeSocket(); c=self.open_client(fake)
        fake.q.put(b'\x02<Response type="STATUS" id="999"/>\x03')
        self.assertIn('closed',c.status())

    def test_close_releases_reader_and_socket(self):
        fake=FakeSocket(); c=self.open_client(fake)
        d=c.dispatcher
        c.close()
        self.assertFalse(d.running)
        self.assertTrue(fake.closed)
        self.assertFalse(c.healthy)

    def test_failure_notification(self):
        fake, failures=FakeSocket(),[]
        c=self.open_client(fake,failure_callback=failures.append)
        fake.q.put(None)
        deadline=time.monotonic()+1
        while not failures and time.monotonic()<deadline:time.sleep(.005)
        self.assertEqual(len(failures),1)
        self.assertFalse(c.healthy)

    def test_fragmented_and_combined_frames(self):
        fake=FakeSocket(); t=transport.SocketFrameTransport(fake)
        fake.q.put(b'noise\x02<One');fake.q.put(b'/>\x03\x02<Two/>\x03')
        self.assertEqual(t.read_frame(.5),b'\x02<One/>\x03')
        self.assertEqual(t.read_frame(.5),b'\x02<Two/>\x03')

    def test_frame_buffer_bounded(self):
        fake=FakeSocket();t=transport.SocketFrameTransport(fake)
        fake.q.put(b'\x02'+b'a'*(1024*1024+1))
        with self.assertRaises(OSError):t.read_frame(.5)

    def test_writer_can_send_while_reader_idle(self):
        fake=FakeSocket();c=self.open_client(fake)
        start=time.monotonic();self.assertIn('closed',c.status())
        self.assertLess(time.monotonic()-start,.5)


class SessionTests(unittest.TestCase):
    def session(self): return client.NiceGateSession([credential()],connection_mode='local_first',local_host='fake')

    def test_merge_retains_missing_clock_location_and_events(self):
        prior=client.parse_status(status_xml(extra='<Events><LastEvent>7</LastEvent></Events>'))
        event=client.GateStatus('opening','unknown','unknown','unknown','',transport='local')
        merged=client.merge_event_status(prior,event)
        self.assertEqual(merged.status,'opening')
        self.assertEqual(merged.device_event,'7')
        self.assertEqual(merged.timestamp,'fake-clock')
        self.assertEqual(merged.latitude,1)

    def test_wrong_device_ignored(self):
        s=self.session();s._on_event(status_xml('open',tag='Event',device_id='2').encode(),'local')
        self.assertEqual(s.event_count,0)

    def test_valid_event_updates_callback(self):
        s=self.session();seen=[];s.event_callback=seen.append
        s._on_event(status_xml('opening',tag='Event').encode(),'local')
        self.assertEqual(seen[0].status,'opening')
        self.assertEqual(s.event_count,1)

    def test_response_not_an_event(self):
        s=self.session();s._on_event(status_xml().encode(),'local')
        self.assertEqual(s.event_count,0)

    def test_diagnostic_only_does_not_forge_status(self):
        s=self.session();seen=[];s.event_callback=seen.append
        s._on_event(b'<Event><Devices><Device id="1"><CauseCode>2</CauseCode></Device></Devices></Event>','local')
        self.assertEqual(s.event_count,1)
        prior=client.parse_status(status_xml('closing'))
        merged=client.merge_event_status(prior,seen[0])
        self.assertEqual(merged.status,'closing')
        self.assertEqual(merged.cause_code,'2')

    def test_obstruction_only_updates_without_false_terminal_state(self):
        s=self.session();seen=[];s.event_callback=seen.append
        s._on_event(b'<Event><Devices><Device id="1"><Obstruct>1</Obstruct></Device></Devices></Event>','local')
        merged=client.merge_event_status(client.parse_status(status_xml('opening')),seen[0])
        self.assertEqual(merged.status,'opening');self.assertEqual(merged.obstruct,'1')

    def test_diagnostic_context_door_status_is_not_a_state_event(self):
        s=self.session();seen=[];s.event_callback=seen.append
        xml=status_xml('open',tag='Event',extra='<EventDetails><CauseCode>2</CauseCode></EventDetails>').replace('type="STATUS"','type="DIAGNOSTIC"')
        s._on_event(xml.encode(),'local')
        prior=client.parse_status(status_xml('closed'))
        merged=client.merge_event_status(prior,seen[0])
        self.assertEqual(merged.status,'closed')
        self.assertEqual(merged.cause_code,'2')
        self.assertEqual(s._event_revision,0)

    def test_boolean_obstruction_keeps_original_ipad_contract(self):
        for value,wanted in [('true','1'),('false','0'),('1','1'),('0','0')]:
            xml=status_xml().replace('<Obstruct>0</Obstruct>','<Obstruct>'+value+'</Obstruct>')
            self.assertEqual(client.parse_status(xml).obstruct,wanted)

    def test_old_generation_event_ignored(self):
        s=self.session();s._stream_generation=2
        s._on_event(status_xml('open',tag='Event').encode(),'local',1)
        self.assertEqual(s.event_count,0)

    def test_closed_session_event_ignored(self):
        s=self.session();s.close();s._on_event(status_xml('open',tag='Event').encode(),'local')
        self.assertEqual(s.event_count,0)

    def test_explicit_unknown_not_closed(self):
        s=self.session();seen=[];s.event_callback=seen.append
        s._on_event(status_xml('unknown',tag='Event').encode(),'local')
        self.assertEqual(seen[0].status,'unknown')

    def test_persistent_session_reuses_socket(self):
        fake=FakeSocket();s=self.session()
        with patch.object(nhk.NHKClient,'open',lambda owner:setattr(owner,'_sock',fake)):
            self.assertEqual(s.status().status,'closed')
            self.assertEqual(s.status().status,'closed')
        self.assertEqual(s.connection_count,1)
        self.assertEqual(fake.requests.count('CONNECT'),1)
        s.close();self.assertTrue(fake.closed)

    def test_ambiguous_change_not_replayed_or_fallen_back(self):
        fake=FakeSocket();fake.fail_change=True;s=self.session()
        with patch.object(nhk.NHKClient,'open',lambda owner:setattr(owner,'_sock',fake)):
            with self.assertRaises(Exception):s.command('open')
        self.assertEqual(fake.requests.count('CHANGE'),1)
        self.assertEqual(fake.requests.count('CONNECT'),1)
        s.close()

    def test_info_module_and_drive_versions_separate(self):
        info=client.parse_info('<Response><Interface><Prod>module</Prod><VersionFW>one</VersionFW></Interface><Devices><Device id="1"><Prod>motor</Prod><VersionFW>two</VersionFW></Device></Devices></Response>')
        self.assertEqual(info.interface_product,'module')
        self.assertEqual(info.interface_version_firmware,'one')
        self.assertEqual(info.product,'motor')
        self.assertEqual(info.version_firmware,'two')


if __name__=='__main__':unittest.main(verbosity=2)
