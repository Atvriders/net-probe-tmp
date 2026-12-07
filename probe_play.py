#!/usr/bin/env python3
"""Generic external playback probe: simulates a video player (30 s buffer) against a media server.
All targets come from environment variables (repo secrets)."""
import http.client, json, os, ssl, time, urllib.parse, uuid

JF = os.environ["JF_BASE"].rstrip("/"); HOST = urllib.parse.urlsplit(JF).hostname
TOK, ITEM, UID = os.environ["JF_TOKEN"], os.environ["JF_ITEM"], os.environ["JF_UID"]
N = os.environ.get("N", "0"); DEV = "claude-gh-viewer-" + N
AUTH = 'MediaBrowser Client="net-probe", Device="viewer-%s", DeviceId="%s", Version="1.0", Token="%s"' % (N, DEV, TOK)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
CTX = ssl.create_default_context()
DIRECT_S, HLS_S = int(os.environ.get("DIRECT_S", "120")), int(os.environ.get("HLS_S", "105"))
START_AT = 3000.0   # begin ~50 min into the movie
TARGET, START = 30.0, 3.0   # player keeps 30 s buffered; starts/resumes once 3 s are buffered
R = {"job": N, "runner": "%s-%s" % (os.environ.get("RUNNER_OS", "?"), os.environ.get("RUNNER_ARCH", "?"))}

def log(*a): print(*a, flush=True)
def ename(e): return e.args[0] if isinstance(e, RuntimeError) else type(e).__name__
def conn(timeout=30): return http.client.HTTPSConnection(HOST, 443, context=CTX, timeout=timeout)

def api(method, path, body=None, c=None):
    own = c is None; c = c or conn()
    try:
        c.request(method, path, body=None if body is None else json.dumps(body),
                  headers={"User-Agent": UA, "Authorization": AUTH, "Content-Type": "application/json"})
        r = c.getresponse(); raw = r.read()
        if r.status >= 300: raise RuntimeError("HTTP %d on %s" % (r.status, path.split("?")[0].rsplit("/", 1)[-1]))
        return json.loads(raw) if raw[:1] in (b"{", b"[") else raw
    finally:
        if own: c.close()

def report(kind, psid, method, pos_s):
    body = {"ItemId": ITEM, "MediaSourceId": ITEM, "PlaySessionId": psid, "PlayMethod": method,
            "PositionTicks": int(pos_s * 1e7), "CanSeek": True, "IsPaused": False, "IsMuted": False}
    try: api("POST", "/Sessions/" + kind, body)
    except Exception as e: log("  (playback report %s failed: %s)" % (kind, ename(e)))

class Player:
    """Media clock: plays when >= START s buffered, stalls when the buffer runs dry."""
    def __init__(self):
        self.t0 = self.last = time.perf_counter(); self.have = self.pos = 0.0; self.playing = False
        self.filled = False; self.startup = None; self.stalls = 0; self.stall_time = 0.0; self.stall_since = None; self.min_buf = None
    def tick(self):
        now = time.perf_counter(); dt = now - self.last; self.last = now
        if self.playing:
            self.pos += dt
            if self.pos >= self.have:
                over = self.pos - self.have; self.pos = self.have; self.playing = False
                self.stalls += 1; self.stall_since = now - over
            else:
                b = self.have - self.pos
                if b >= TARGET - 0.5: self.filled = True
                if self.filled: self.min_buf = b if self.min_buf is None else min(self.min_buf, b)
    def add(self, media_s):
        self.tick(); self.have += media_s
        if not self.playing and self.have - self.pos >= START:
            now = time.perf_counter()
            if self.startup is None: self.startup = now - self.t0
            elif self.stall_since is not None: self.stall_time += now - self.stall_since; self.stall_since = None
            self.playing = True
    def ahead(self): self.tick(); return self.have - self.pos
    def finish(self):
        self.tick()
        if self.stall_since is not None: self.stall_time += time.perf_counter() - self.stall_since; self.stall_since = None
    def summary(self):
        return dict(startup_s=None if self.startup is None else round(self.startup, 2), stalls=self.stalls,
                    stall_s=round(self.stall_time, 1), lowest_buffer_after_fill_s=None if self.min_buf is None else round(self.min_buf, 1),
                    played_s=round(self.pos, 1))

def direct_play(bitrate):
    """Original file, no transcoding (what a capable TV/app gets)."""
    Bps = bitrate / 8.0; off = int(START_AT * Bps); psid = uuid.uuid4().hex
    path = "/Videos/%s/stream?static=true&mediaSourceId=%s&deviceId=%s&playSessionId=%s" % (ITEM, ITEM, DEV, psid)
    report("Playing", psid, "DirectPlay", START_AT)
    p = Player(); buf = memoryview(bytearray(1 << 18)); got = 0; busy_t = 0.0; reconnects = 0
    c = r = None; end = time.perf_counter() + DIRECT_S; next_rep = time.perf_counter() + 10; next_line = time.perf_counter() + 10
    win_bytes = 0; win_t0 = time.perf_counter(); fill_rates = []
    try:
        while time.perf_counter() < end:
            if p.ahead() >= TARGET:
                time.sleep(0.1)
            else:
                if r is None:
                    c = conn(15)
                    c.request("GET", path, headers={"User-Agent": UA, "Authorization": AUTH, "Range": "bytes=%d-" % (off + got)})
                    r = c.getresponse()
                    if r.status not in (200, 206): raise RuntimeError("HTTP %d on stream" % r.status)
                t = time.perf_counter()
                try: k = r.readinto(buf)
                except Exception: k = 0
                busy_t += time.perf_counter() - t
                if not k:
                    reconnects += 1; c.close(); r = None; continue
                got += k; win_bytes += k; p.add(k / Bps)
            now = time.perf_counter()
            if now >= next_line:
                rate = win_bytes * 8 / (now - win_t0) / 1e6; fill_rates.append(rate)
                log("  t=%3.0fs  buffer %5.1f s  %-8s  downloaded %6.1f Mbps (last 10 s)" % (now - p.t0, p.have - p.pos, "playing" if p.playing else "STALLED", rate))
                win_bytes = 0; win_t0 = now; next_line = now + 10
            if now >= next_rep: report("Playing/Progress", psid, "DirectPlay", START_AT + p.pos); next_rep = now + 10
    finally:
        if c: c.close()
        p.finish(); report("Playing/Stopped", psid, "DirectPlay", START_AT + p.pos)
    out = p.summary(); out.update(media_mbps=round(bitrate / 1e6, 1), fetch_mbps_while_downloading=round(got * 8 / max(busy_t, 1e-3) / 1e6),
                                  downloaded_mb=round(got / 1e6), reconnects=reconnects)
    return out

PROFILE = {"Name": "net-probe", "MaxStreamingBitrate": 20000000, "MaxStaticBitrate": 20000000, "MusicStreamingTranscodingBitrate": 192000,
           "DirectPlayProfiles": [], "ContainerProfiles": [], "CodecProfiles": [], "SubtitleProfiles": [], "ResponseProfiles": [],
           "TranscodingProfiles": [{"Container": "ts", "Type": "Video", "VideoCodec": "h264", "AudioCodec": "aac", "Context": "Streaming",
                                    "Protocol": "hls", "MaxAudioChannels": "2", "MinSegments": 1, "BreakOnNonKeyFrames": True}]}

def hls_play():
    """20 Mbit/s H.264 transcode over HLS (what a remote browser/Roku on Auto typically gets)."""
    q = "UserId=%s&StartTimeTicks=0&IsPlayback=true&AutoOpenLiveStream=true&MediaSourceId=%s&MaxStreamingBitrate=20000000" % (UID, ITEM)
    t0 = time.perf_counter()
    pi = api("POST", "/Items/%s/PlaybackInfo?%s" % (ITEM, q), {"DeviceProfile": PROFILE})
    ms = pi["MediaSources"][0]; psid = pi.get("PlaySessionId") or uuid.uuid4().hex; turl = ms.get("TranscodingUrl")
    if not turl: raise RuntimeError("server offered no transcode")
    c = conn(60)
    master = api("GET", turl, c=c).decode()
    base = urllib.parse.urljoin(turl, next(l for l in master.splitlines() if l and not l.startswith("#")))
    segs, d = [], None
    for l in api("GET", base, c=c).decode().splitlines():
        if l.startswith("#EXTINF:"): d = float(l[8:].split(",")[0])
        elif l and not l.startswith("#"): segs.append((d, urllib.parse.urljoin(base, l)))
    acc, i = 0.0, 0
    while i < len(segs) and acc < START_AT: acc += segs[i][0]; i += 1
    report("Playing", psid, "Transcode", acc)
    p = Player(); times = []; nbytes = 0; end = time.perf_counter() + HLS_S; next_rep = time.perf_counter() + 10
    try:
        while time.perf_counter() < end and i < len(segs):
            if p.ahead() >= TARGET: time.sleep(0.1); continue
            sd, u = segs[i]; ts = time.perf_counter()
            for attempt in (1, 2):
                try:
                    data = api("GET", u, c=c); break
                except (http.client.HTTPException, OSError):
                    c.close(); c = conn(60)
            te = time.perf_counter() - ts; times.append((te, sd)); nbytes += len(data); p.add(sd); i += 1
            log("  segment %3d: %4.1f s of video fetched in %5.2f s (%5.1f Mbps)  buffer %5.1f s  %s"
                % (len(times), sd, te, len(data) * 8 / max(te, 1e-3) / 1e6, p.have - p.pos, "playing" if p.playing else "STALLED"))
            now = time.perf_counter()
            if now >= next_rep: report("Playing/Progress", psid, "Transcode", acc + p.pos); next_rep = now + 10
    finally:
        p.finish(); c.close()
        try: api("DELETE", "/Videos/ActiveEncodings?deviceId=%s&playSessionId=%s" % (DEV, psid))
        except Exception as e: log("  (stop transcode failed: %s)" % ename(e))
        report("Playing/Stopped", psid, "Transcode", acc + p.pos)
    out = p.summary()
    if times:
        out.update(first_segment_s=round(times[0][0], 2), segments=len(times),
                   speed_vs_realtime=round(sum(x[1] for x in times[1:]) / max(sum(x[0] for x in times[1:]), 1e-3), 1) if len(times) > 1 else None,
                   slowest_segment_s=round(max(x[0] for x in times), 2), stream_mbps=round(nbytes * 8 / max(sum(x[1] for x in times), 1e-3) / 1e6, 1))
    return out

try:
    tr = api("GET", "/cdn-cgi/trace").decode()
    R["colo"] = dict(l.split("=", 1) for l in tr.splitlines() if "=" in l).get("colo")
except Exception as e:
    R["colo"] = "error " + ename(e)
info = api("GET", "/Items?Ids=%s&Fields=MediaSources&UserId=%s" % (ITEM, UID))["Items"][0]
src = next(m for m in info["MediaSources"] if m["Id"] == ITEM)
log("== vantage: %s, Cloudflare %s | movie source: %.1f Mbps average" % (R["runner"], R["colo"], src["Bitrate"] / 1e6))
log("== 1. ORIGINAL QUALITY (direct play, no transcoding) for %d s" % DIRECT_S)
try: R["direct"] = direct_play(src["Bitrate"])
except Exception as e: R["direct"] = {"error": ename(e)}
log("  RESULT direct:", json.dumps(R["direct"]))
time.sleep(3)
log("== 2. TRANSCODED 20 Mbit/s 1080p H.264 (HDR->SDR on the GPU) for %d s" % HLS_S)
try: R["transcode"] = hls_play()
except Exception as e: R["transcode"] = {"error": ename(e)}
log("  RESULT transcode:", json.dumps(R["transcode"]))
log("RESULT " + json.dumps(R))
log("== done")
