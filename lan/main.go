package main

import (
    "context"
    "encoding/binary"
    "encoding/json"
    "flag"
    "fmt"
    "log"
    "net"
    "net/http"
    "os"
    "os/signal"
    "path/filepath"
    "sync"
    "syscall"
    "time"

    tuyalan "github.com/luukvisser/tuya-lan"
)

type credentials struct {
    DeviceID string `json:"device_id"`
    LocalKey string `json:"local_key"`
    Password string `json:"p2p_password"`
    UID string `json:"uid"`
}

type subscriber struct {
    ch chan []byte
    waiting bool
}

type hub struct {
    mu sync.Mutex
    video bool
    codec string
    subs map[*subscriber]struct{}
    vps, sps, pps []byte
}

func newHub(video bool, codec ...string) *hub {
    c := "h264"
    if len(codec)>0 {c=codec[0]}
    return &hub{video:video, codec:c, subs:make(map[*subscriber]struct{})}
}

func (h *hub) subscribe() *subscriber {
    h.mu.Lock()
    defer h.mu.Unlock()
    s := &subscriber{ch:make(chan []byte, 128), waiting:h.video}
    h.subs[s] = struct{}{}
    return s
}

func (h *hub) remove(s *subscriber) {
    h.mu.Lock()
    defer h.mu.Unlock()
    if _, ok := h.subs[s]; ok {
        delete(h.subs,s)
        close(s.ch)
    }
}

func (h *hub) reset() {
    h.mu.Lock()
    defer h.mu.Unlock()
    for s := range h.subs {
        close(s.ch)
        delete(h.subs,s)
    }
    h.vps, h.sps, h.pps = nil,nil,nil
}

func annexb(nal []byte) []byte {
    dst := make([]byte,4+len(nal))
    dst[3]=1
    copy(dst[4:],nal)
    return dst
}

func (h *hub) publish(payload []byte) {
    if len(payload)==0 {return}
    h.mu.Lock()
    defer h.mu.Unlock()
    data:=append([]byte(nil),payload...)
    var typ byte
    keyframe := false
    if h.video {
        if h.codec=="hevc" {
            if len(payload)<2 {return}
            typ=(payload[0]>>1)&63
            data=annexb(payload)
            if typ==32 {h.vps=data}
            if typ==33 {h.sps=data}
            if typ==34 {h.pps=data}
            keyframe=typ>=16 && typ<=21
        } else {
            typ=payload[0]&31
            data=annexb(payload)
            if typ==7 {h.sps=data}
            if typ==8 {h.pps=data}
            keyframe=typ==5
        }
    }
    for s:=range h.subs {
        chunk:=data
        if h.video && s.waiting {
            if !keyframe || len(h.sps)==0 || len(h.pps)==0 ||
                (h.codec=="hevc" && len(h.vps)==0) {continue}
            chunk=make([]byte,0,len(h.vps)+len(h.sps)+len(h.pps)+len(data))
            chunk=append(chunk,h.vps...)
            chunk=append(chunk,h.sps...)
            chunk=append(chunk,h.pps...)
            chunk=append(chunk,data...)
            s.waiting=false
        }
        select {
        case s.ch<-chunk:
        default:
            // Never slow the camera for a blocked or slow local reader.
            close(s.ch)
            delete(h.subs,s)
        }
    }
}

const maxNAL=8*1024*1024

type depacketizer struct { fu []byte; codec string; bm04Prefixed bool }

// The upstream SDK emits H.264 RTP payloads rather than Annex-B NAL units.
// RFC 6184 single NAL, STAP-A, and FU-A are supported.
// A missing or malformed fragment is discarded, not fabricated.
func (d *depacketizer) push(p []byte) [][]byte {
    if d.codec=="hevc" {return d.pushHEVC(p)}
    if len(p)==0 || len(p)>maxNAL {d.fu=nil;return nil}
    typ:=p[0]&31
    switch {
    case typ>=1 && typ<=23:
        d.fu=nil
        return [][]byte{append([]byte(nil),p...)}
    case typ==24:
        d.fu=nil
        var out [][]byte
        p=p[1:]
        for len(p)>=2 {
            n:=int(binary.BigEndian.Uint16(p[:2]))
            p=p[2:]
            if n<1 || n>len(p) {return nil}
            out=append(out,append([]byte(nil),p[:n]...))
            p=p[n:]
        }
        if len(p)!=0 {return nil}
        return out
    case typ==28:
        if len(p)<3 {d.fu=nil;return nil}
        start,end:=p[1]&128!=0,p[1]&64!=0
        if start {
            d.fu=append([]byte{(p[0]&224)|(p[1]&31)},p[2:]...)
        } else if len(d.fu)>0 {
            if len(d.fu)+len(p)-2>maxNAL {d.fu=nil;return nil}
            d.fu=append(d.fu,p[2:]...)
        } else {return nil}
        if end {
            n:=d.fu
            d.fu=nil
            return [][]byte{n}
        }
    default:
        d.fu=nil
    }
    return nil
}

// HEVC RTP payload reconstruction (RFC 7798).
// The observed BM04 uses single NALs, aggregation packets (48) and FUs (49).
// DONL is not negotiated on this native LAN path; assume absent.
func (d *depacketizer) pushHEVC(p []byte) [][]byte {
    // Experimental BM04 long-header mismatch: on some IDR fragments the
    // upstream parser leaves eight additional bytes before the RTP payload.
    // This legacy fallback only restores prefix alignment, not missing data.
    // The build-time split-record repair restores the actual trailing byte
    // before the upstream media parser; normal repaired packets skip this.
    if len(p) >= 12 && p[0] != 0x62 && p[8] == 0x62 && p[9] == 0x01 {
        switch p[10] {
        case 0x93:
            d.bm04Prefixed = true
            p = p[8:]
        case 0x13, 0x53:
            if d.bm04Prefixed {p = p[8:]} 
            if p[2] == 0x53 {d.bm04Prefixed = false}
        default:
            d.bm04Prefixed = false
        }
    } else if len(p) >= 3 && p[0] == 0x62 && p[2] & 0x80 != 0 {
        d.bm04Prefixed = false
    }
    if len(p)<2 || len(p)>maxNAL {d.fu=nil;return nil}
    typ:=(p[0]>>1)&63
    switch {
    case typ<=47:
        d.fu=nil
        return [][]byte{append([]byte(nil),p...)}
    case typ==48:
        d.fu=nil
        var out [][]byte
        p=p[2:]
        for len(p)>=2 {
            n:=int(binary.BigEndian.Uint16(p[:2]))
            p=p[2:]
            if n<2 || n>len(p) {return nil}
            out=append(out,append([]byte(nil),p[:n]...))
            p=p[n:]
        }
        if len(p)!=0 {return nil}
        return out
    case typ==49:
        if len(p)<4 {d.fu=nil;return nil}
        start,end:=p[2]&128!=0,p[2]&64!=0
        fuType:=p[2]&63
        if start && end {d.fu=nil;return nil}
        if start {
            // Preserve forbidden bit, layer ID and temporal ID.
            d.fu=append([]byte{(p[0]&0x81)|(fuType<<1),p[1]},p[3:]...)
        } else if len(d.fu)>=2 &&
            d.fu[0]==((p[0]&0x81)|(fuType<<1)) && d.fu[1]==p[1] {
            if len(d.fu)+len(p)-3>maxNAL {d.fu=nil;return nil}
            d.fu=append(d.fu,p[3:]...)
        } else {d.fu=nil;return nil}
        if end {
            n:=d.fu
            d.fu=nil
            return [][]byte{n}
        }
    default:
        d.fu=nil
    }
    return nil
}

type status struct {
    Codec string `json:"codec"`
    RawVideoBytes uint64 `json:"raw_video_bytes"`
    DecodedNALUnits uint64 `json:"decoded_nal_units"`
    Keyframes uint64 `json:"keyframes"`
    DecodedNALTypes [64]uint64 `json:"decoded_nal_types"`
    Connected bool `json:"connected"`
    State string `json:"state"`
    Width int `json:"width"`
    Height int `json:"height"`
    FPS int `json:"fps"`
    SampleRate int `json:"audio_sample_rate"`
    Channels int `json:"audio_channels"`
    VideoUnits uint64 `json:"video_units"`
    AudioUnits uint64 `json:"audio_units"`
    LastVideo time.Time `json:"last_video"`
    LastAudio time.Time `json:"last_audio"`
}

type bridge struct {
    mu sync.Mutex
    st status
    video,audio *hub
    dep depacketizer
    codec string
    generation uint64
}

func (b *bridge) snapshot() status {
    b.mu.Lock()
    defer b.mu.Unlock()
    return b.st
}

func (b *bridge) resetState(state string) uint64 {
    b.mu.Lock()
    defer b.mu.Unlock()
    b.generation++
    b.st=status{State:state,Codec:b.codec}
    b.dep=depacketizer{codec:b.codec}
    b.video.reset()
    b.audio.reset()
    return b.generation
}

func (b *bridge) onVideo(g uint64, f *tuyalan.VideoFrame) {
    if f==nil {return}
    b.mu.Lock()
    defer b.mu.Unlock()
    if b.generation!=g {return}
    b.st.VideoUnits++
    b.st.RawVideoBytes+=uint64(len(f.NAL))
    b.st.LastVideo=time.Now().UTC()
    // Some short Tuya media subheaders do not carry trustworthy dimensions.
    // Keep the first sensible complete description for this session.
    if b.st.Width==0 && f.Width>=160 && f.Width<=4096 &&
        f.Height>=120 && f.Height<=4096 && f.FPS>=1 && f.FPS<=60 &&
        f.Width%2==0 && f.Height%2==0 {
        b.st.Width,b.st.Height,b.st.FPS=f.Width,f.Height,f.FPS
    }
    for _,nal:=range b.dep.push(f.NAL) {
        if len(nal)==0 {continue}
        typ:=nal[0]&31
        keyframe:=typ==5
        if b.codec=="hevc" {
            typ=(nal[0]>>1)&63
            keyframe=typ>=16 && typ<=21
        }
        b.st.DecodedNALUnits++
        b.st.DecodedNALTypes[typ]++
        if keyframe {b.st.Keyframes++}
        b.video.publish(nal)
    }
}

func (b *bridge) onAudio(g uint64, a *tuyalan.AudioFrame) {
    if a==nil || a.SampleRate<1 || a.Channels<1 || a.Channels>8 || len(a.Samples)==0 {
        return
    }
    if len(a.Samples)%(2*a.Channels)!=0 {return}
    b.mu.Lock()
    defer b.mu.Unlock()
    if b.generation!=g {return}
    if b.st.SampleRate!=0 && (b.st.SampleRate!=a.SampleRate || b.st.Channels!=a.Channels) {
        // Header change invalidates current PCM reader format.
        b.audio.reset()
    }
    b.st.SampleRate=a.SampleRate
    b.st.Channels=a.Channels
    b.st.AudioUnits++
    b.st.LastAudio=time.Now().UTC()
    b.audio.publish(a.Samples)
}

func (b *bridge) run(ctx context.Context, cfg credentials, ip string) {
    for ctx.Err()==nil {
        g:=b.resetState("connecting")
        client:=tuyalan.NewClient(cfg.DeviceID,cfg.LocalKey,cfg.Password,cfg.UID,
            []string{ip},[]tuyalan.Version{tuyalan.V33},
            func(f *tuyalan.VideoFrame){b.onVideo(g,f)},
            func(a *tuyalan.AudioFrame){b.onAudio(g,a)})
        start,cancel:=context.WithTimeout(ctx,45*time.Second)
        err:=client.Start(start)
        if err==nil {
            b.mu.Lock()
            if b.generation==g {
                b.st.Connected=true
                b.st.State="streaming"
            }
            b.mu.Unlock()
            log.Print("Camera LAN session connected")
            ticker:=time.NewTicker(time.Second)
            started:=time.Now()
        session:
            for {
                select {
                case <-ctx.Done(): break session
                case <-ticker.C:
                    st:=b.snapshot()
                    if (st.LastVideo.IsZero() && time.Since(started)>15*time.Second) ||
                       (!st.LastVideo.IsZero() && time.Since(st.LastVideo)>12*time.Second) {
                        log.Print("Video stalled; reconnecting")
                        break session
                    }
                }
            }
            ticker.Stop()
        } else {
            // Do not log SDK errors: they may contain credential material.
            log.Print("Camera connection failed; retrying")
        }
        client.Close()
        cancel()
        b.resetState("reconnecting")
        select {
        case <-ctx.Done(): return
        case <-time.After(5*time.Second):
        }
    }
}

func serveStream(w http.ResponseWriter,r *http.Request,h *hub,contentType string) {
    if r.Method!="GET" {http.Error(w,"GET required",405);return}
    f,ok:=w.(http.Flusher)
    if !ok {http.Error(w,"streaming unavailable",500);return}
    s:=h.subscribe()
    defer h.remove(s)
    w.Header().Set("Content-Type",contentType)
    w.Header().Set("Cache-Control","no-store")
    w.Header().Set("X-Content-Type-Options","nosniff")
    w.WriteHeader(200)
    f.Flush()
    for {
        select {
        case <-r.Context().Done():return
        case p,ok:=<-s.ch:
            if !ok {return}
            // Avoid indefinitely blocking on idle clients.
            _=http.NewResponseController(w).SetWriteDeadline(time.Now().Add(5*time.Second))
            if _,err:=w.Write(p);err!=nil{return}
            f.Flush()
        }
    }
}

func main() {
    home,err:=os.UserHomeDir()
    if err!=nil {log.Fatal("Could not find home directory")}
    credPath:=flag.String("credentials",filepath.Join(home,".config","momcozy-mcp","lan-camera.json"),"private camera credential JSON")
    ip:=flag.String("ip","","camera private IPv4 address (required)")
    port:=flag.Int("port",8765,"loopback HTTP port")
    codec:=flag.String("codec","hevc","camera video codec: hevc or h264")
    flag.Parse()
    if *codec!="hevc" && *codec!="h264" {log.Fatal("Use hevc or h264")}
    addr:=net.ParseIP(*ip)
    if addr==nil || addr.To4()==nil || !addr.IsPrivate() {log.Fatal("Use the camera's private IPv4 address")}
    st,err:=os.Stat(*credPath)
    if err!=nil || st.Mode().Perm()&0077!=0 {log.Fatal("Credential file missing or not private; chmod 600")}
    raw,err:=os.ReadFile(*credPath)
    if err!=nil {log.Fatal("Could not read credentials")}
    var cfg credentials
    if json.Unmarshal(raw,&cfg)!=nil || cfg.DeviceID=="" || len(cfg.LocalKey)!=16 || cfg.Password=="" || cfg.UID=="" {
        log.Fatal("Incomplete or invalid camera credentials")
    }
    b:=&bridge{codec:*codec,video:newHub(true,*codec),audio:newHub(false),st:status{State:"starting",Codec:*codec}}
    mux:=http.NewServeMux()
    mux.HandleFunc("/status",func(w http.ResponseWriter,r *http.Request) {
        if r.Method!="GET" {http.Error(w,"GET required",405);return}
        w.Header().Set("Content-Type","application/json")
        w.Header().Set("Cache-Control","no-store")
        _=json.NewEncoder(w).Encode(b.snapshot())
    })
    // One generic URL as well as the codec-specific URL.
    videoHandler:=func(w http.ResponseWriter,r *http.Request){
        if !b.snapshot().Connected {http.Error(w,"camera not connected",503);return}
        serveStream(w,r,b.video,"video/"+b.codec)
    }
    mux.HandleFunc("/video",videoHandler)
    mux.HandleFunc("/video."+b.codec,videoHandler)
    mux.HandleFunc("/audio.pcm",func(w http.ResponseWriter,r *http.Request){
        s:=b.snapshot()
        if !s.Connected || s.SampleRate==0 {http.Error(w,"audio not ready",503);return}
        w.Header().Set("X-Sample-Rate",fmt.Sprint(s.SampleRate))
        w.Header().Set("X-Channels",fmt.Sprint(s.Channels))
        serveStream(w,r,b.audio,"application/octet-stream")
    })
    listener,err:=net.Listen("tcp",fmt.Sprintf("127.0.0.1:%d",*port))
    if err!=nil {log.Fatal("Could not bind local bridge port")}
    ctx,cancel:=signal.NotifyContext(context.Background(),os.Interrupt,syscall.SIGTERM)
    defer cancel()
    server:=&http.Server{Handler:mux,ReadHeaderTimeout:5*time.Second}
    done:=make(chan struct{})
    go func(){defer close(done);b.run(ctx,cfg,*ip)}()
    go func(){
        if err:=server.Serve(listener);err!=nil && err!=http.ErrServerClosed {log.Print("HTTP server stopped");cancel()}
    }()
    log.Printf("Local BM04 bridge: http://127.0.0.1:%d/status",*port)
    <-ctx.Done()
    b.video.reset()
    b.audio.reset()
    _=server.Close()
    <-done
}
