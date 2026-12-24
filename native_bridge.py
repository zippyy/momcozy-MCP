#!/usr/bin/env python3
"""Temporary video-only BM04 bridge from the owner's already-running Android app."""
import argparse
import collections
import datetime
import http.server
import json
import queue
import re
import signal
import threading
import time

START = re.compile(rb'\x00\x00\x00\x01|\x00\x00\x01')
MAX_PACKET = 4_000_000
STALE = 5.0
MAX_CLIENTS = 4
JS = r'''
'use strict';
const av = Process.getModuleByName('libavcodec.so');
const addr = av.findExportByName('avcodec_send_packet');
if (!addr || Process.pointerSize !== 8) {
  send({kind:'error'});
} else {
  let selected = null;
  function types(b) {
    const result = new Set();
    for (let i=0; i+4 < b.length; i++) {
      if(b[i]!==0 || b[i+1]!==0) continue;
      let k = -1;
      if(b[i+2]===1) k=i+3;
      else if(b[i+2]===0 && b[i+3]===1) k=i+4;
      if(k<0 || k+1>=b.length) continue;
      if ((b[k]&128)===0 && (b[k+1]&7)!==0) result.add((b[k]>>1)&63);
      i=k;
    }
    return result;
  }
  Interceptor.attach(addr, {
    onEnter(args) {
      this.bytes = null;
      try {
        const ctx = args[0].toString();
        if(selected !== null && selected !== ctx) return;
        const pkt = args[1];
        if(pkt.isNull()) return;
        const p = pkt.add(24).readPointer();
        const sz = pkt.add(32).readS32();
        if(p.isNull() || sz<6 || sz>4000000) return;
        const h = new Uint8Array(p.readByteArray(5));
        if(h[0]!==0 || h[1]!==0 || (h[2]!==1 && !(h[2]===0 && h[3]===1))) return;
        const data = p.readByteArray(sz);
        if(selected === null) {
          const ts = types(new Uint8Array(data));
          const irap = [16,17,18,19,20,21].some(t=>ts.has(t));
          if(!irap || !ts.has(32) || !ts.has(33) || !ts.has(34)) return;
        }
        this.ctx = ctx;
        this.bytes = data;
      } catch(e) { this.bytes = null; }
    },
    onLeave(retval) {
      if(this.bytes===null || retval.toInt32()!==0) return;
      if(selected===null) selected=this.ctx;
      if(selected!==this.ctx) return;
      send({kind:'packet'},this.bytes);
    }
  });
  send({kind:'ready'});
}
'''


def nal_types(packet):
    if not 6 <= len(packet) <= MAX_PACKET:
        return set()
    starts = list(START.finditer(packet))
    if not starts or starts[0].start() != 0:
        return set()
    result = set()
    for i, m in enumerate(starts):
        end = starts[i+1].start() if i+1 < len(starts) else len(packet)
        k = m.end()
        if k+2 > end or packet[k]&128 or not packet[k+1]&7:
            return set()
        result.add((packet[k]>>1)&63)
    return result


def complete_keyframe(types):
    return {32,33,34} <= types and bool(types.intersection(range(16,22)))


class Subscriber:
    def __init__(self):
        self.q = queue.Queue(maxsize=100)
        self.started = False
        self.dead = threading.Event()


class Hub:
    def __init__(self):
        self.lock = threading.Lock()
        self.subs = set()
        self.ready = False
        self.keyframes = 0
        self.packets = 0
        self.bytes = 0
        self.last = None
        self.last_utc = None
        self.stopped = False

    def publish(self, packet):
        types = nal_types(packet)
        if not types:
            return
        key = complete_keyframe(types)
        with self.lock:
            if self.stopped:
                return
            if not self.keyframes and not key:
                return
            if self.last is not None and time.monotonic()-self.last > STALE:
                for s in self.subs:
                    s.dead.set()
                self.subs.clear()
                if not key:
                    return
            self.keyframes += int(key)
            self.packets += 1
            self.bytes += len(packet)
            self.last = time.monotonic()
            self.last_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
            for s in tuple(self.subs):
                if not s.started:
                    if not key:
                        continue
                    s.started = True
                try:
                    s.q.put_nowait(packet)
                except queue.Full:
                    # Never silently drop a fragment and continue a damaged GOP.
                    s.dead.set()
                    self.subs.discard(s)

    def status(self):
        with self.lock:
            connected = (not self.stopped and self.ready and self.last is not None
                         and time.monotonic()-self.last < STALE)
            return dict(codec='hevc', connected=connected,
                        state='streaming' if connected else ('stopped' if self.stopped else 'waiting_for_video'),
                        source='momcozy_app_decoder', width=1280, height=720, fps=25,
                        dimensions_and_fps='observed BM04 defaults; not measured by this bridge',
                        audio_sample_rate=0, audio_channels=0, audio_units=0,
                        raw_video_bytes=self.bytes, video_units=self.packets,
                        keyframes=self.keyframes, last_video=self.last_utc,
                        clients=len(self.subs))

    def subscribe(self):
        with self.lock:
            if (self.stopped or not self.ready or self.last is None or
                    time.monotonic()-self.last >= STALE or len(self.subs)>=MAX_CLIENTS):
                return None
            s=Subscriber()
            self.subs.add(s)
            return s

    def unsubscribe(self,s):
        with self.lock:
            self.subs.discard(s)
            s.dead.set()

    def stop(self):
        with self.lock:
            self.stopped=True
            for s in self.subs:
                s.dead.set()
            self.subs.clear()


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(http.server.BaseHTTPRequestHandler):
    # HTTP/1.0 close-delimited body; no recording, no remote listeners, no CORS.
    def log_message(self,*args):
        pass

    def do_GET(self):
        if self.headers.get('Host') not in (f'127.0.0.1:{self.server.server_port}', f'localhost:{self.server.server_port}'):
            self.send_error(403)
            return
        hub=self.server.hub
        if self.path=='/status':
            data=json.dumps(hub.status()).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(data)))
            self.send_header('Cache-Control','no-store')
            self.end_headers()
            self.wfile.write(data)
            return
        if self.path=='/audio.pcm':
            self.send_error(501,'Video-only temporary bridge')
            return
        if self.path not in ('/video','/video.hevc'):
            self.send_error(404)
            return
        s=hub.subscribe()
        if s is None:
            self.send_error(503,'Camera unavailable or viewer limit reached')
            return
        try:
            self.connection.settimeout(8)
            self.send_response(200)
            self.send_header('Content-Type','video/hevc')
            self.send_header('Cache-Control','no-store')
            self.end_headers()
            while not s.dead.is_set():
                try:
                    packet=s.q.get(timeout=STALE)
                except queue.Empty:
                    break
                if s.dead.is_set():
                    break
                self.wfile.write(packet)
        except (OSError,ConnectionError):
            pass
        finally:
            hub.unsubscribe(s)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--device',default='emulator-5554')
    p.add_argument('--port',type=int,default=8765)
    ns=p.parse_args()
    if not 1024 <= ns.port <= 65535:
        p.error('port must be between 1024 and 65535')
    import frida
    hub=Hub()
    try:
        server=Server(('127.0.0.1',ns.port),Handler)
    except OSError:
        raise SystemExit('Could not bind local bridge port. Stop the Go bridge first.')
    server.hub=hub
    session=script=None
    ready=threading.Event()
    finished=threading.Event()
    errors=[]
    def message(msg,data):
        if msg.get('type')=='send':
            kind=msg.get('payload',{}).get('kind')
            if kind=='ready':
                with hub.lock:
                    hub.ready=True
                ready.set()
            elif kind=='packet' and data:
                hub.publish(bytes(data))
            elif kind=='error':
                errors.append('Unsupported app decoder or architecture')
                ready.set()
        elif msg.get('type')=='error':
            errors.append('Decoder hook failed; make sure the live camera is open')
            ready.set()
            finished.set()
    def detached(*args):
        hub.stop()
        finished.set()
    def stop(*args):
        finished.set()
    signal.signal(signal.SIGINT,stop)
    signal.signal(signal.SIGTERM,stop)
    thread=None
    try:
        dev=frida.get_device(ns.device,timeout=10)
        app=next((a for a in dev.enumerate_applications() if a.identifier=='com.lute.momcozy' and a.pid),None)
        if not app:
            raise SystemExit('Open the Momcozy app and the BM04 live view in the emulator first.')
        session=dev.attach(app.pid)
        session.on('detached',detached)
        script=session.create_script(JS)
        script.on('message',message)
        script.load()
        if not ready.wait(10) or errors:
            raise SystemExit(errors[0] if errors else 'Decoder hook did not initialize')
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        print(f'Native BM04 bridge: http://127.0.0.1:{ns.port}/status',flush=True)
        print('Keep exactly one BM04 live view open. Waiting for a complete HEVC keyframe.',flush=True)
        announced=False
        while not finished.wait(0.5):
            if hub.status()['connected'] and not announced:
                print('Receiving complete-format HEVC keyframes from the app.',flush=True)
                announced=True
        if errors:
            print(errors[0],flush=True)
    except (frida.TransportError,frida.ProcessNotFoundError,frida.InvalidOperationError,frida.PermissionDeniedError) as e:
        raise SystemExit('Could not attach to the foreground Momcozy app: '+type(e).__name__) from None
    finally:
        hub.stop()
        if thread:
            server.shutdown()
            thread.join(timeout=2)
        server.server_close()
        if script:
            try: script.unload()
            except Exception: pass
        if session:
            try: session.detach()
            except Exception: pass

if __name__=='__main__':
    main()
