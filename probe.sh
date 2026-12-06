#!/usr/bin/env bash
# Generic external throughput probe. All targets come from environment variables (repo secrets).
set -u
: "${SPEED_BASE:?}" "${JF_BASE:?}" "${JF_TOKEN:?}" "${JF_ITEM:?}"
UA='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 Edg/131.0'
mbps(){ awk -v b="$1" 'BEGIN{printf "%.0f", b*8/1e6}'; }

echo "== 0. vantage point"
curl -s -m 10 https://speed.cloudflare.com/cdn-cgi/trace | grep -E '^(loc|colo)='
date -u

echo "== 1. baseline: this runner's own speed to Cloudflare (no tunnel)"
r=$(curl -s -o /dev/null -m 60 -A "$UA" -w '%{speed_download} %{http_code}' 'https://speed.cloudflare.com/__down?bytes=50000000'); set -- $r; echo "cloudflare_down: $(mbps $1) Mbit/s (HTTP $2)"
head -c 25000000 /dev/urandom > /tmp/up.bin
r=$(curl -s -o /dev/null -m 60 -A "$UA" -X POST --data-binary @/tmp/up.bin -w '%{speed_upload} %{http_code}' 'https://speed.cloudflare.com/__up'); set -- $r; echo "cloudflare_up: $(mbps $1) Mbit/s (HTTP $2)"

echo "== 2. speed-test site: single download x5 (30 MB each)"
for i in 1 2 3 4 5; do r=$(curl -s -o /dev/null -m 60 -A "$UA" -w '%{speed_download} %{http_code} %{time_starttransfer}' "$SPEED_BASE/downloading?n=$RANDOM"); set -- $r; echo "single_$i: $(mbps $1) Mbit/s (HTTP $2, ttfb ${3}s)"; done

echo "== 3. speed-test site: 6 parallel downloads for 15 s (like OpenSpeedTest)"
start=$(date +%s.%N); end=$(( $(date +%s) + 15 ))
for s in 1 2 3 4 5 6; do ( tot=0; while [ "$(date +%s)" -lt "$end" ]; do b=$(curl -s -o /dev/null -m 20 -A "$UA" -w '%{size_download}' "$SPEED_BASE/downloading?n=$RANDOM$s"); tot=$((tot + ${b%.*})); done; echo "$tot" > /tmp/par_$s ) & done; wait
fin=$(date +%s.%N); total=$(cat /tmp/par_* | awk '{s+=$1} END{print s}')
awk -v t="$total" -v a="$start" -v b="$fin" 'BEGIN{printf "parallel_6x: %.0f Mbit/s (%.0f MB in %.1f s)\n", t*8/(b-a)/1e6, t/1e6, b-a}'

echo "== 4. speed-test site: upload 25 MB"
r=$(curl -s -o /dev/null -m 60 -A "$UA" -X POST --data-binary @/tmp/up.bin -w '%{speed_upload} %{http_code}' "$SPEED_BASE/upload?n=$RANDOM"); set -- $r; echo "upload: $(mbps $1) Mbit/s (HTTP $2)"

echo "== 5. media server: stream a 52 Mbit/s 4K movie for 20 s, twice"
for off in 8000000000 30000000000; do r=$(curl -s -o /dev/null -m 20 -A "$UA" -H "Authorization: MediaBrowser Token=\"$JF_TOKEN\"" -r ${off}- -w '%{speed_download} %{http_code} %{time_starttransfer} %{size_download}' "$JF_BASE/Videos/$JF_ITEM/stream?static=true&mediaSourceId=$JF_ITEM"); set -- $r; echo "stream_from_${off}: $(mbps $1) Mbit/s avg over 20 s (HTTP $2, ttfb ${3}s, $(awk -v b=$4 'BEGIN{printf "%.0f", b/1e6}') MB)"; done

echo "== 6. media server: per-second throughput, 20 s"
python3 - <<'PY'
import os, time, urllib.request
tok, item, base = os.environ['JF_TOKEN'], os.environ['JF_ITEM'], os.environ['JF_BASE']
ua = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36 Edg/131.0'
req = urllib.request.Request(f"{base}/Videos/{item}/stream?static=true&mediaSourceId={item}",
      headers={'User-Agent': ua, 'Authorization': f'MediaBrowser Token="{tok}"', 'Range': 'bytes=20000000000-'})
t0 = time.time(); last = t0; win = 0; got = 0; rates = []
try:
    with urllib.request.urlopen(req, timeout=20) as r:
        while time.time() - t0 < 20:
            b = r.read(262144)
            if not b: break
            got += len(b); win += len(b); now = time.time()
            if now - last >= 1: rates.append(win * 8 / (now - last) / 1e6); win = 0; last = now
    print("per_second_Mbps:", " ".join(f"{x:.0f}" for x in rates), f"| avg {got*8/(time.time()-t0)/1e6:.0f}")
except Exception as e:
    print("stream test error:", type(e).__name__, getattr(e, 'code', ''))
PY
rm -f /tmp/up.bin /tmp/par_*
echo "== done"; date -u
