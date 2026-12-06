#!/usr/bin/env python3
"""Generic external network probe. Every target comes from environment variables (repo secrets)."""
import http.client, json, os, random, socket, ssl, subprocess, sys, threading, time, urllib.parse, urllib.request

SPEED = os.environ["SPEED_BASE"].rstrip("/")
JF = os.environ["JF_BASE"].rstrip("/")
TOK = os.environ.get("JF_TOKEN", "")
ITEM = os.environ.get("JF_ITEM", "")
EMULATE = os.environ.get("EMULATE") == "1"
CF = "https://speed.cloudflare.com"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 Edg/131.0"
CTX = ssl.create_default_context()
R = {"job": os.environ.get("N", "?"), "runner": "%s-%s" % (os.environ.get("RUNNER_OS", "?"), os.environ.get("RUNNER_ARCH", "?"))}


def log(*a):
    print(*a, flush=True)


def err(e):
    return e.args[0] if isinstance(e, RuntimeError) else type(e).__name__


def conn(base):
    return http.client.HTTPSConnection(urllib.parse.urlsplit(base).hostname, 443, context=CTX, timeout=20)


def get_text(base, path):
    c = conn(base)
    try:
        c.request("GET", path, headers={"User-Agent": UA})
        r = c.getresponse()
        body = r.read()
        if r.status != 200:
            raise RuntimeError("HTTP %d" % r.status)
        return body.decode("utf-8", "replace")
    finally:
        c.close()


def trace(base):
    d = dict(l.split("=", 1) for l in get_text(base, "/cdn-cgi/trace").splitlines() if "=" in l)
    return "%s (%s)" % (d.get("colo"), d.get("loc"))


def azure_region():
    try:
        q = urllib.request.Request("http://169.254.169.254/metadata/instance/compute/location?api-version=2021-02-01&format=text",
                                   headers={"Metadata": "true"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(q, timeout=2) as r:
            return r.read().decode()[:32].strip() or None
    except Exception:
        return None


def tcp_rtt(base, n=7):
    """TCP handshake time to the Cloudflare edge = network round trip to the nearest Cloudflare server."""
    ip = socket.getaddrinfo(urllib.parse.urlsplit(base).hostname, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    out = []
    for _ in range(n):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(5)
        t = time.perf_counter()
        s.connect((ip, 443))
        out.append((time.perf_counter() - t) * 1000)
        s.close()
        time.sleep(0.1)
    out.sort()
    return [round(out[0]), round(out[len(out) // 2])]


def origin_rtt(n=10):
    """HTTP round trip through Cloudflare + tunnel to the home server on a warm connection (a speed-test 'ping')."""
    c = conn(JF)
    out = []
    try:
        for i in range(n + 1):
            t = time.perf_counter()
            c.request("GET", "/System/Ping", headers={"User-Agent": UA})
            r = c.getresponse()
            r.read()
            if r.status != 200:
                raise RuntimeError("HTTP %d" % r.status)
            if i:
                out.append((time.perf_counter() - t) * 1000)
            time.sleep(0.05)
    finally:
        c.close()
    out.sort()
    return [round(out[0]), round(out[len(out) // 2])]


def download(base, path, secs, cap, headers=None, one_request=False):
    """ONE TCP connection (what a browser tab or video player uses). Returns [Mbit/s, MB, seconds, per-second Mbit/s]."""
    c = conn(base)
    buf = memoryview(bytearray(1 << 20))
    got = win = 0
    t0 = last = time.perf_counter()
    per = []
    done = False
    try:
        while not done:
            p = path if one_request else "%s%sn=%d" % (path, "&" if "?" in path else "?", random.getrandbits(30))
            hd = {"User-Agent": UA}
            hd.update(headers or {})
            c.request("GET", p, headers=hd)
            r = c.getresponse()
            if r.status not in (200, 206):
                raise RuntimeError("HTTP %d" % r.status)
            while True:
                k = r.readinto(buf)
                now = time.perf_counter()
                got += k or 0
                win += k or 0
                if now - last >= 1:
                    per.append(round(win * 8 / (now - last) / 1e6))
                    win = 0
                    last = now
                if now - t0 >= secs or got >= cap:
                    done = True
                    break
                if not k:
                    break
            if one_request:
                break
    finally:
        c.close()
    el = time.perf_counter() - t0
    return [round(got * 8 / el / 1e6), round(got / 1e6), round(el, 1), per]


def multi(base, path, streams, secs, cap):
    """Several separate connections at once (how fast.com / parallel speed tests get their bigger number)."""
    out = [None] * streams

    def w(i):
        try:
            out[i] = download(base, path, secs, cap / streams)
        except Exception as e:
            out[i] = e

    ts = [threading.Thread(target=w, args=(i,)) for i in range(streams)]
    t0 = time.perf_counter()
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    el = time.perf_counter() - t0
    mb = sum(o[1] for o in out if isinstance(o, list))
    errs = [err(o) for o in out if isinstance(o, Exception)]
    return [round(mb * 8 / el), mb, round(el, 1)] + ([errs] if errs else [])


def upload(base, path, size):
    data = os.urandom(size)
    c = conn(base)
    try:
        t = time.perf_counter()
        c.request("POST", "%s?n=%d" % (path, random.getrandbits(30)), body=data,
                  headers={"User-Agent": UA, "Content-Type": "application/octet-stream"})
        r = c.getresponse()
        r.read()
        el = time.perf_counter() - t
        if r.status != 200:
            raise RuntimeError("HTTP %d" % r.status)
    finally:
        c.close()
    return round(size * 8 / el / 1e6)


def phase():
    out = {}

    def step(name, fn):
        try:
            out[name] = fn()
        except Exception as e:
            out[name] = "error " + err(e)
        log("  %-44s %s" % (name, out[name]))

    step("edge_rtt_ms[min,med]", lambda: tcp_rtt(SPEED))
    step("site_ping_ms[min,med]", origin_rtt)
    step("cloudflare_own_server_1conn[Mbps,MB,s]", lambda: download(CF, "/__down?bytes=50000000", 15, 50e6, one_request=True)[:3])
    step("speedtest_site_1conn[Mbps,MB,s,per-sec]", lambda: download(SPEED, "/downloading", 10, 600e6))
    step("speedtest_site_6conn[Mbps,MB,s]", lambda: multi(SPEED, "/downloading", 6, 8, 800e6))
    if TOK and ITEM:
        off = random.randint(5, 40) * 1000000000
        step("movie_stream_1conn[Mbps,MB,s,per-sec]", lambda: download(
            JF, "/Videos/%s/stream?static=true&mediaSourceId=%s" % (ITEM, ITEM), 12, 600e6,
            headers={"Authorization": 'MediaBrowser Token="%s"' % TOK, "Range": "bytes=%d-" % off}, one_request=True))
    return out


log("== vantage")
R["azure_region"] = azure_region()
for k, base in (("colo_cloudflare_test", CF), ("colo_site", SPEED)):
    try:
        R[k] = trace(base)
    except Exception as e:
        R[k] = "error " + err(e)
for k in ("runner", "azure_region", "colo_cloudflare_test", "colo_site"):
    log("  %-44s %s" % (k, R[k]))
log("  utc", time.strftime("%H:%M:%S", time.gmtime()))

log("== normal network")
R["normal"] = phase()
try:
    R["normal"]["site_upload_25MB_Mbps"] = upload(SPEED, "/upload", 25000000)
except Exception as e:
    R["normal"]["site_upload_25MB_Mbps"] = "error " + err(e)
log("  %-44s %s" % ("site_upload_25MB_Mbps", R["normal"]["site_upload_25MB_Mbps"]))

if EMULATE and sys.platform.startswith("linux"):
    def sh(cmd):
        return subprocess.run(cmd, shell=True, capture_output=True, text=True)
    dev = sh("ip -o route get 1.1.1.1").stdout.split(" dev ")[1].split()[0]
    base_ping = R["normal"].get("site_ping_ms[min,med]")
    add = max(0, 110 - (base_ping[0] if isinstance(base_ping, list) else 30))
    rc = sh("sudo tc qdisc replace dev %s root netem delay %dms limit 200000" % (dev, add)).returncode
    log("== emulated high-latency network: +%d ms on every packet so the site ping is ~110 ms (tc rc=%d)" % (add, rc))
    try:
        R["emulated_110ms"] = phase()
        R["emulated_110ms"]["added_delay_ms"] = add
    finally:
        log("  emulation removed rc=%d" % sh("sudo tc qdisc del dev %s root" % dev).returncode)

log("RESULT " + json.dumps(R))
log("== done", time.strftime("%H:%M:%S", time.gmtime()))
