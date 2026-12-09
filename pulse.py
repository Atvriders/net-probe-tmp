#!/usr/bin/env python3
"""Scheduled outside-in speed + ping check.

Targets come only from environment variables (repository secrets). Nothing that identifies the
target is printed or saved: the result row holds numbers, the Cloudflare data-center code and the
runner's cloud region.
"""
import csv, datetime as dt, http.client, io, json, os, random, socket, ssl, time, urllib.parse, urllib.request

SPEED = os.environ["SPEED_BASE"].rstrip("/")   # speed-test server (served through the tunnel)
SITE = os.environ["SITE_BASE"].rstrip("/")     # media server (served through the tunnel)
MASK = os.environ.get("MASK_DOMAIN", "")
CF = "https://speed.cloudflare.com"            # Cloudflare's own server: the "is the runner itself fine?" baseline
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 Edg/131.0"
CTX = ssl.create_default_context()
COLS = ["time_utc", "time_central", "runner", "region", "colo", "edge_ms", "cf_ping_ms", "speed_ping_ms", "jf_ping_ms",
        "jf_ping_max_ms", "cf_mbps", "site_mbps", "site_worst_1s_mbps", "upload_mbps", "retest_mbps", "status", "notes"]


def log(*a):
    print(*a, flush=True)


def err(e):
    # Only our own messages ("HTTP 502") or the exception TYPE: library messages can contain hostnames.
    return e.args[0] if isinstance(e, RuntimeError) else type(e).__name__


def conn(base):
    return http.client.HTTPSConnection(urllib.parse.urlsplit(base).hostname, 443, context=CTX, timeout=20)


def trace(base):
    c = conn(base)
    try:
        c.request("GET", "/cdn-cgi/trace", headers={"User-Agent": UA})
        r = c.getresponse()
        body = r.read().decode("utf-8", "replace")
        if r.status != 200:
            raise RuntimeError("HTTP %d" % r.status)
    finally:
        c.close()
    return dict(l.split("=", 1) for l in body.splitlines() if "=" in l).get("colo", "?")


def azure_region():
    try:
        q = urllib.request.Request("http://169.254.169.254/metadata/instance/compute/location?api-version=2021-02-01&format=text",
                                   headers={"Metadata": "true"})
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(q, timeout=2) as r:
            return r.read().decode()[:32].strip()
    except Exception:
        return ""


def tcp_rtt(base, n=7):
    """TCP handshake time to the nearest Cloudflare server = pure network distance."""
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
    return sorted(out)


def http_ping(base, method, path, n=10):
    """Request round trips on one warm connection, like a speed test's ping (first request warms up, not counted)."""
    c = conn(base)
    out = []
    try:
        for i in range(n + 1):
            t = time.perf_counter()
            c.request(method, path, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
            r = c.getresponse()
            r.read()
            if r.status >= 400:
                raise RuntimeError("HTTP %d" % r.status)
            if i:
                out.append((time.perf_counter() - t) * 1000)
            time.sleep(0.1)
    finally:
        c.close()
    return sorted(out)


def download(base, path, secs, cap, one_request=False):
    """ONE connection, like a browser tab or video player. Returns (Mbit/s, per-second Mbit/s list)."""
    c = conn(base)
    buf = memoryview(bytearray(1 << 20))
    got = win = 0
    t0 = last = time.perf_counter()
    per = []
    done = False
    try:
        while not done:
            p = path if one_request else "%s%sn=%d" % (path, "&" if "?" in path else "?", random.getrandbits(30))
            c.request("GET", p, headers={"User-Agent": UA})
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
                    win, last = 0, now
                if now - t0 >= secs or got >= cap:
                    done = True
                    break
                if not k:
                    break
            if one_request:
                break
    finally:
        c.close()
    return round(got * 8 / (time.perf_counter() - t0) / 1e6), per


def upload(base, path, size):
    data = os.urandom(size)
    c = conn(base)
    try:
        t = time.perf_counter()
        c.request("POST", "%s?n=%d" % (path, random.getrandbits(30)), body=data,
                  headers={"User-Agent": UA, "Content-Type": "application/octet-stream"})
        r = c.getresponse()
        r.read()
        if r.status != 200:
            raise RuntimeError("HTTP %d" % r.status)
        return round(size * 8 / (time.perf_counter() - t) / 1e6)
    finally:
        c.close()


row = dict.fromkeys(COLS, "")
notes, failed = [], []
now = dt.datetime.now(dt.timezone.utc)
row["time_utc"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
try:
    from zoneinfo import ZoneInfo
    row["time_central"] = now.astimezone(ZoneInfo("America/Chicago")).strftime("%Y-%m-%d %H:%M")
except Exception:
    row["time_central"] = (now - dt.timedelta(hours=6)).strftime("%Y-%m-%d %H:%M")
row["runner"] = "%s-%s" % (os.environ.get("RUNNER_OS", "local"), os.environ.get("RUNNER_ARCH", "?"))
row["region"] = azure_region()


def show(v):
    if isinstance(v, list) and v and isinstance(v[0], float):        # ping samples
        return "min %d · median %d · max %d" % (round(v[0]), round(v[len(v) // 2]), round(v[-1]))
    if isinstance(v, tuple):                                          # download: (Mbit/s, per-second list)
        return "%d   per second: %s" % (v[0], " ".join(map(str, v[1])) or "-")
    return str(v)


def step(label, key, fn, site=True):
    try:
        v = fn()
        log("  %-34s %s" % (label, show(v)))
        return v
    except Exception as e:
        log("  %-34s FAILED: %s" % (label, err(e)))
        (failed if site else notes).append("%s %s" % (key, err(e)))
        return None


med = lambda xs: round(xs[len(xs) // 2])
log("== where this check runs from")
row["colo"] = step("Cloudflare data center", "colo", lambda: trace(SPEED)) or ""
log("  %-34s %s / %s" % ("runner / cloud region", row["runner"], row["region"] or "?"))
log("== ping (ms, median of 10)")
v = step("network to Cloudflare (TCP)", "edge", lambda: tcp_rtt(SPEED), site=False)
row["edge_ms"] = med(v) if v else ""
v = step("Cloudflare's own server", "cf_ping", lambda: http_ping(CF, "GET", "/__down?bytes=0"), site=False)
row["cf_ping_ms"] = med(v) if v else ""
v = step("speed-test server (via tunnel)", "speed_ping", lambda: http_ping(SPEED, "HEAD", "/downloading"))
row["speed_ping_ms"] = med(v) if v else ""
v = step("media server (via tunnel)", "jf_ping", lambda: http_ping(SITE, "GET", "/System/Ping"))
if v:
    row["jf_ping_ms"], row["jf_ping_max_ms"] = med(v), round(v[-1])
log("== speed (Mbit/s, one connection)")
v = step("Cloudflare's own server, 50 MB", "cf_down", lambda: download(CF, "/__down?bytes=50000000", 15, 50e6, one_request=True), site=False)
row["cf_mbps"] = v[0] if v else ""
v = step("speed-test server, 10 s download", "site_down", lambda: download(SPEED, "/downloading", 10, 400e6))
if v:
    row["site_mbps"] = v[0]
    steady = v[1][1:] or v[1]           # skip the first second (connection ramp-up)
    row["site_worst_1s_mbps"] = min(steady) if steady else ""
v = step("speed-test server, 25 MB upload", "site_up", lambda: upload(SPEED, "/upload", 25000000))
row["upload_mbps"] = v if v is not None else ""

issues = []
cf = row["cf_mbps"] if row["cf_mbps"] != "" else None
site = row["site_mbps"] if row["site_mbps"] != "" else None
if site is not None and cf is not None and site < 150 and cf >= 2 * site:
    issues.append("slow download %s (Cloudflare %s)" % (site, cf))
if row["site_worst_1s_mbps"] != "" and row["site_worst_1s_mbps"] < 20 and (cf or 0) >= 100:
    issues.append("stall: worst second %s" % row["site_worst_1s_mbps"])
for key, label in (("speed_ping_ms", "speed-server ping"), ("jf_ping_ms", "media-server ping")):
    if row[key] != "" and row[key] > 300:
        issues.append("%s %s ms" % (label, row[key]))
issues += failed
if issues:
    log("== possible issue, re-testing in 15 s: " + "; ".join(issues))
    time.sleep(15)
    v = step("speed-test server, re-test 8 s", "retest", lambda: download(SPEED, "/downloading", 8, 300e6))
    row["retest_mbps"] = v[0] if v else ""
    row["status"] = "ISSUE"
elif cf is not None and cf < 100:
    row["status"] = "runner-slow"      # the runner's own network was poor: not the site's fault
else:
    row["status"] = "ok"
txt = "; ".join(issues + notes)
row["notes"] = txt.replace(MASK, "***") if MASK else txt

buf = io.StringIO()
csv.writer(buf, lineterminator="\n").writerow([row[c] for c in COLS])
open("row.txt", "w").write(buf.getvalue())
log("RESULT " + json.dumps(row))
summary = os.environ.get("GITHUB_STEP_SUMMARY")
if summary:
    with open(summary, "a") as f:
        f.write("### %s (Central) - %s\n\n| measure | value |\n|---|---|\n" % (row["time_central"], row["status"]))
        for c in COLS[4:]:
            f.write("| %s | %s |\n" % (c, row[c]))
