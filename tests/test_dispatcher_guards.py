"""0.8.3 regressions: fake framed transport only, never devices or cloud."""
import ast
import queue
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import test_events as fixture

dmod=fixture.dispatcher
def frame(kind,identifier):return ('\x02<Response type="'+kind+'" id="'+str(identifier)+'"/>\x03').encode()

class Transport:
    def __init__(self):
        self.q=queue.Queue();self.sent=[];self.closed=False;self.on_send=None
        self.readers=set();self.active=0;self.peak=0;self.lock=threading.Lock()
    def send_frame(self,value):
        self.sent.append(value)
        if self.on_send:self.on_send(value)
    def read_frame(self,timeout):
        with self.lock:
            self.readers.add(threading.get_ident());self.active+=1;self.peak=max(self.peak,self.active)
        try:
            try:return self.q.get(timeout=timeout)
            except queue.Empty:return b''
        finally:
            with self.lock:self.active-=1
    def shutdown(self):self.q.put(b'')
    def close(self):self.closed=True

class Tests(unittest.TestCase):
    def test_reply_survives_200_events_and_callbacks_are_not_lost(self):
        t=Transport();d=dmod.ResponseDispatcher(t);events=[];d.add_event_callback(events.append)
        reply=frame('INFO',1)
        def send(_):
            for value in [reply]+[frame('CHANGE',i) for i in range(100,300)]:t.q.put(value)
        t.on_send=send
        try:
            result=d.exchange(b'fake-read',expected_type='INFO',expected_id=1,timeout=1,post_response_listen_seconds=.15)
            self.assertIn(reply,result);self.assertLessEqual(len(result),64)
            self.assertEqual(len(events),200);self.assertEqual(t.sent,[b'fake-read']);self.assertEqual(t.peak,1)
        finally:d.close()

    def test_reply_in_middle_is_preserved_and_wrong_id_is_not_protected(self):
        p=dmod._PendingExchange('INFO',7,0);reply=frame('INFO',7)
        for value in [frame('INFO',8)]*20+[reply]+[frame('CHANGE',i) for i in range(120)]:
            dmod.ResponseDispatcher._append_exchange_frame(p,value)
        self.assertIn(reply,p.frames);self.assertEqual(len(p.frames),64)
        self.assertNotIn(frame('INFO',8),p.frames)

    def test_no_matching_reply_keeps_bounded_fifo(self):
        p=dmod._PendingExchange('INFO',7,0)
        values=[frame('CHANGE',i) for i in range(200)]
        for value in values:dmod.ResponseDispatcher._append_exchange_frame(p,value)
        self.assertEqual(p.frames,values[-64:])

    def test_retiring_reader_cannot_strand_next_exchange(self):
        t=Transport();d=dmod.ResponseDispatcher(t);retired=threading.Event();release=threading.Event()
        original=d._read_frames;calls=[]
        def read():
            calls.append(threading.current_thread());first=len(calls)==1
            original()
            if first:retired.set();release.wait(2)
        with patch.object(d,'_read_frames',read):
            d.start();self.assertTrue(retired.wait(1));old=calls[0]
            t.on_send=lambda _:t.q.put(frame('INFO',2))
            try:
                result=d.exchange(b'fake-read',expected_type='INFO',expected_id=2,timeout=.4)
                self.assertEqual(result,[frame('INFO',2)]);self.assertEqual(t.sent,[b'fake-read'])
                self.assertEqual(t.peak,1)
            finally:release.set();d.close();old.join(1)
        self.assertFalse(old.is_alive())

    def test_old_finalizer_does_not_clear_new_persistent_reader(self):
        t=Transport();d=dmod.ResponseDispatcher(t);retired=threading.Event();release=threading.Event();seen=[]
        original=d._read_frames;calls=[]
        def read():
            calls.append(threading.current_thread());first=len(calls)==1
            original()
            if first:retired.set();release.wait(2)
        with patch.object(d,'_read_frames',read):
            d.start();self.assertTrue(retired.wait(1));old=calls[0]
            d.add_event_callback(seen.append);t.on_send=lambda _:t.q.put(frame('INFO',2))
            try:
                self.assertEqual(d.exchange(b'fake-read',expected_type='INFO',expected_id=2,timeout=.4),[frame('INFO',2)])
                release.set();old.join(1);self.assertTrue(d.running)
                t.q.put(frame('CHANGE',3));deadline=time.monotonic()+1
                while not seen and time.monotonic()<deadline:time.sleep(.005)
                self.assertEqual(seen,[frame('CHANGE',3)]);self.assertEqual(t.peak,1)
            finally:release.set();d.close();old.join(1)
        self.assertFalse(d.running)

    def test_all_other_dispatcher_methods_unchanged(self):
        def methods(path):
            tree=ast.parse(path.read_text(encoding='utf-8'))
            return {node.name+'.'+f.name:ast.dump(f,include_attributes=False)
                for node in tree.body if isinstance(node,ast.ClassDef) for f in node.body
                if isinstance(f,(ast.FunctionDef,ast.AsyncFunctionDef))}
        old=methods(Path(__file__).parent/'fixtures/stream_dispatcher_v082.txt')
        new=methods(fixture.ROOT/'nice_gate_core/stream_dispatcher.py')
        allowed={'ResponseDispatcher._read_frames','ResponseDispatcher._append_exchange_frame'}
        self.assertEqual(set(old),set(new))
        self.assertEqual({k for k in old if old[k]!=new[k]},allowed)

if __name__=='__main__':unittest.main()
