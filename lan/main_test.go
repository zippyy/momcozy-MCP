package main

import (
    "bytes"
    "testing"
)

func TestDepacketizer(t *testing.T) {
    d:=depacketizer{}
    single:=[]byte{0x67,1,2}
    if v:=d.push(single);len(v)!=1 || !bytes.Equal(v[0],single) {t.Fatal("single NAL")}
    if v:=d.push([]byte{0x78,0,2,0x67,1,0,2,0x68,2});len(v)!=2 {t.Fatal("STAP-A")}
    if v:=d.push([]byte{0x7c,0x85,1,2});len(v)!=0 {t.Fatal("FU-A start")}
    if v:=d.push([]byte{0x7c,0x45,3,4});len(v)!=1 || !bytes.Equal(v[0],[]byte{0x65,1,2,3,4}) {t.Fatal("FU-A end")}
    if v:=d.push([]byte{0x7c,0x45,3,4});len(v)!=0 {t.Fatal("orphan FU-A")}
}

func TestVideoJoin(t *testing.T) {
    h:=newHub(true)
    h.publish([]byte{0x67,1})
    h.publish([]byte{0x68,2})
    s:=h.subscribe()
    h.publish([]byte{0x61,3})
    select {case <-s.ch:t.Fatal("must wait for IDR");default:}
    h.publish([]byte{0x65,4})
    want:=[]byte{0,0,0,1,0x67,1,0,0,0,1,0x68,2,0,0,0,1,0x65,4}
    select {
    case v:=<-s.ch: if !bytes.Equal(v,want) {t.Fatal("SPS/PPS/IDR")}
    default:t.Fatal("missing cached parameters")
    }
    h.remove(s)
}


func TestHEVCDepacketizer(t *testing.T) {
    d:=depacketizer{codec:"hevc"}
    single:=[]byte{0x40,1,2}
    if v:=d.push(single);len(v)!=1 || !bytes.Equal(v[0],single) {t.Fatal("HEVC single NAL")}
    ap:=[]byte{0x60,1,0,3,0x42,1,11,0,3,0x44,1,12}
    v:=d.push(ap)
    if len(v)!=2 || !bytes.Equal(v[0],[]byte{0x42,1,11}) || !bytes.Equal(v[1],[]byte{0x44,1,12}) {t.Fatal("HEVC AP")}
    // H265 type 19 (IDR_W_RADL) with two FU fragments.
    if v:=d.push([]byte{0x62,1,0x93,1,2});len(v)!=0 {t.Fatal("HEVC FU start")}
    if v:=d.push([]byte{0x62,1,0x53,3,4});len(v)!=1 || !bytes.Equal(v[0],[]byte{0x26,1,1,2,3,4}) {t.Fatal("HEVC FU end")}
    if v:=d.push([]byte{0x62,1,0x53,3,4});len(v)!=0 {t.Fatal("HEVC orphan FU")}
    if v:=d.push([]byte{0x60,1,0,10,1});len(v)!=0 {t.Fatal("HEVC malformed AP")}
}

func TestHEVCJoin(t *testing.T) {
    h:=newHub(true,"hevc")
    h.publish([]byte{0x40,1,1})
    h.publish([]byte{0x42,1,2})
    h.publish([]byte{0x44,1,3})
    s:=h.subscribe()
    h.publish([]byte{0x02,1,4})
    select {case <-s.ch:t.Fatal("must wait for IRAP");default:}
    h.publish([]byte{0x26,1,5})
    want:=[]byte{0,0,0,1,0x40,1,1,0,0,0,1,0x42,1,2,0,0,0,1,0x44,1,3,0,0,0,1,0x26,1,5}
    select {case v:=<-s.ch:if !bytes.Equal(v,want){t.Fatal("VPS/SPS/PPS/IDR")};default:t.Fatal("missing HEVC parameters")}
    h.remove(s)
}

// This synthetic test only checks the observed header alignment, not actual
// BM04 media integrity. It intentionally does not invent the missing byte.
func TestBM04PrefixedIDR(t *testing.T) {
    d:=depacketizer{codec:"hevc"}
    wrap:=func(p []byte) []byte {return append([]byte{0x61,0,0,0,0,0,0,0},p...)}
    if v:=d.push(wrap([]byte{0x62,1,0x93,1,2}));len(v)!=0 {t.Fatal("prefixed IDR start")}
    if v:=d.push(wrap([]byte{0x62,1,0x53,3,4}));len(v)!=1 || !bytes.Equal(v[0],[]byte{0x26,1,1,2,3,4}) {t.Fatal("prefixed IDR end")}
}
