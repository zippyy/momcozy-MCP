import json
import threading
import unittest
import urllib.request
from native_bridge import Hub, Server, Handler, nal_types, complete_keyframe

# Synthetic NAL headers only; these are not actual camera frames.
def nal(t, payload=b'abc'):
    return b'\x00\x00\x00\x01'+bytes((t<<1,1))+payload
KEY=b''.join(nal(t) for t in [32,33,34,19])
P=nal(1)

class TestBridge(unittest.TestCase):
    def test_types(self):
        self.assertEqual(nal_types(KEY),{32,33,34,19})
        self.assertTrue(complete_keyframe(nal_types(KEY)))
        self.assertFalse(complete_keyframe(nal_types(P)))
        self.assertEqual(nal_types(b'junk'),set())
    def test_boundaries(self):
        h=Hub(); h.ready=True
        h.publish(P); self.assertFalse(h.status()['connected'])
        h.publish(KEY); self.assertTrue(h.status()['connected'])
        s=h.subscribe(); self.assertIsNotNone(s)
        h.publish(P); self.assertTrue(s.q.empty())
        h.publish(KEY); h.publish(P)
        self.assertEqual(s.q.get_nowait(),KEY)
        self.assertEqual(s.q.get_nowait(),P)
        for _ in range(101): h.publish(P)
        self.assertTrue(s.dead.is_set())
        h.stop(); self.assertFalse(h.status()['connected'])
    def test_http(self):
        h=Hub(); h.ready=True; h.publish(KEY)
        server=Server(('127.0.0.1',0),Handler); server.hub=h
        t=threading.Thread(target=server.serve_forever,daemon=True);t.start()
        try:
            with urllib.request.urlopen(f'http://127.0.0.1:{server.server_port}/status',timeout=2) as r:
                self.assertTrue(json.load(r)['connected'])
        finally:
            server.shutdown();server.server_close();t.join()

if __name__=='__main__': unittest.main()
