#!/usr/bin/env python3
"""Docker reporter: runs the same check as the cloud runs (pulse.py) on a timer, from this machine's internet connection,
and adds each result row to the shared reports repository so the dashboard can show it.

Writing to that repository uses an SSH deploy key this container creates on its first start (kept in /data/ssh). Only
its public half is ever shown: the dashboard owner adds it to the reports repository with write access. Until then the
results wait in /data/pending.csv and are sent once the key works. /data/history.csv keeps a local copy of every result.

  reporter.py              run forever (the container's normal mode)
  reporter.py --once       one check, send, exit
  reporter.py --self-test  check the image's tools and GitHub's host key, exit
"""
import hashlib, json, math, os, pathlib, random, re, shutil, signal, subprocess, sys, tempfile, time
import urllib.error, urllib.request

APP = pathlib.Path(__file__).resolve().parent
DATA = pathlib.Path(os.environ.get("DATA_DIR") or "/data")
NAME = (os.environ.get("REPORTER_NAME") or "").strip()
REPO = os.environ.get("REPORT_REPO") or "Atvriders/net-probe-reports"
BRANCH = os.environ.get("REPORT_BRANCH") or "main"
INTERVAL = max(10.0, float(os.environ.get("INTERVAL_MINUTES") or 30)) * 60
KEY = DATA / "ssh" / "id_ed25519"
CLONE = DATA / "repo"
PENDING = DATA / "pending.csv"
HISTORY = DATA / "history.csv"
HEADER = DATA / "header.txt"
JF_TOKEN_FILE = DATA / "jf_token"
KNOWN_HOSTS = APP / "github_known_hosts"
GIT_URL = "ssh://git@ssh.github.com:443/%s.git" % REPO     # SSH over port 443 gets through most firewalls
DEVICE = "site-pulse-" + NAME
UA = "site-pulse-reporter/1.0"
MAX_PENDING = 2000
sent_count = 0
jf_refused = False


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S  ") + msg, flush=True)


class KeyNotAccepted(Exception):
    pass


def ssh_cmd(key=KEY):
    return ("ssh -i %s -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=%s "
            "-o ConnectTimeout=20" % (key, KNOWN_HOSTS))


def git(*args, cwd=None, timeout=180):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_SSH_COMMAND=ssh_cmd())
    r = subprocess.run(["git", *args], cwd=cwd or CLONE, env=env, capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        msg = (r.stderr or r.stdout or "").strip()
        last = msg.splitlines()[-1] if msg else "exit %d" % r.returncode
        if "read only" in msg:
            raise KeyNotAccepted("the key was added without write access")
        if "Permission denied" in msg or "Repository not found" in msg:
            raise KeyNotAccepted("the key isn't added there")
        raise RuntimeError("git %s: %s" % (args[0], last))
    return r.stdout


def ensure_key():
    if not KEY.exists():
        KEY.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(KEY.parent, 0o700)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "site-pulse " + NAME, "-f", str(KEY)], check=True)
        log("created this reporter's key")
    return KEY.with_name("id_ed25519.pub").read_text().strip()


def show_key(pub, why):
    log(why)
    print("\n    %s\n" % pub, flush=True)
    log("Send that line to the dashboard owner, who adds it at https://github.com/%s/settings/keys/new "
        "(title: %s, tick \"Allow write access\"). Results wait here until then." % (REPO, NAME))


# ---- media server sign-in (only for its download test; nothing is played) ----

def jf_call(method, path, token=None, body=None):
    auth = 'MediaBrowser Client="site-pulse", Device="Docker reporter", DeviceId="%s", Version="1.0"' % DEVICE
    if token:
        auth += ', Token="%s"' % token
    q = urllib.request.Request(os.environ["SITE_BASE"].rstrip("/") + path, method=method,
                               data=json.dumps(body).encode() if body is not None else None,
                               headers={"Authorization": auth, "Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(q, timeout=30) as r:
        return json.loads(r.read() or b"null")


def media_token():
    """JF_TOKEN if given, else sign in with JF_USER / JF_PASSWORD (the token is kept in /data and reused).
    Empty = skip the media server's download test."""
    given = (os.environ.get("JF_TOKEN") or "").strip()
    if given:
        return given
    user = (os.environ.get("JF_USER") or "").strip()
    if not user:
        return ""
    tok = JF_TOKEN_FILE.read_text().strip() if JF_TOKEN_FILE.exists() else ""
    if tok:
        try:
            jf_call("GET", "/Users/Me", tok)
            return tok
        except urllib.error.HTTPError as e:
            if e.code not in (401, 403):
                return tok                  # the server is having trouble: keep the token, the check will show it
        except Exception:
            return tok
    global jf_refused
    if jf_refused:
        return ""
    try:
        tok = jf_call("POST", "/Users/AuthenticateByName", body={"Username": user, "Pw": os.environ.get("JF_PASSWORD") or ""})["AccessToken"]
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):            # wrong user or password: retrying every check could lock the account
            jf_refused = True
            log("the media server refused JF_USER / JF_PASSWORD (HTTP %d). Its download test is off until this container "
                "restarts: fix them in docker-compose.yml, then docker compose up -d" % e.code)
        else:
            log("media server sign-in failed (HTTP %d): its download test is skipped this time" % e.code)
        return ""
    except Exception as e:
        log("media server sign-in failed (%s): its download test is skipped this time" % type(e).__name__)
        return ""
    JF_TOKEN_FILE.write_text(tok)
    os.chmod(JF_TOKEN_FILE, 0o600)
    log("signed in to the media server")
    return tok


# ---- the check ----

def run_check():
    tmp = tempfile.mkdtemp(prefix="check-")
    try:
        env = dict(os.environ, SOURCE=NAME, JF_TOKEN=media_token(), JF_DEVICE_ID=DEVICE)
        env.pop("GITHUB_ACTIONS", None)
        try:
            subprocess.run([sys.executable, "-u", str(APP / "pulse.py")], cwd=tmp, env=env, timeout=600)
        except subprocess.TimeoutExpired:
            log("the check took too long and was stopped")
            return None
        row, head = pathlib.Path(tmp, "row.txt"), pathlib.Path(tmp, "header.txt")
        if head.exists():
            HEADER.write_text(head.read_text())
        if not row.exists():
            log("the check produced no result")
            return None
        return row.read_text()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def send(rows):
    """Append rows to results.csv on the reports branch. Re-reads the branch before each try, so reporters that send
    at the same moment never conflict: the loser simply appends to the newer file and pushes again."""
    global sent_count
    if not (CLONE / ".git").is_dir():
        shutil.rmtree(CLONE, ignore_errors=True)
        git("clone", "--quiet", "--depth", "1", "--branch", BRANCH, GIT_URL, str(CLONE), cwd=DATA)
    last = None
    for attempt in range(6):
        git("fetch", "--quiet", "--depth", "1", "origin", BRANCH)
        git("reset", "--quiet", "--hard", "FETCH_HEAD")
        f = CLONE / "results.csv"
        text = f.read_text() if f.exists() else ""
        if not text.strip() and HEADER.exists():
            text = HEADER.read_text()
        if text and not text.endswith("\n"):
            text += "\n"
        f.write_text(text + "".join(rows))
        git("add", "results.csv")
        git("-c", "user.name=site-pulse reporter " + NAME, "-c", "user.email=%s@site-pulse.invalid" % NAME,
            "commit", "--quiet", "-m", "%s: %d result%s" % (NAME, len(rows), "" if len(rows) == 1 else "s"))
        try:
            git("push", "--quiet", "origin", "HEAD:" + BRANCH)
            break
        except RuntimeError as e:          # someone else pushed first: start over from their version
            last = e
            time.sleep(random.uniform(2, 5) * (attempt + 1))
    else:
        raise last
    sent_count += 1
    if sent_count % 20 == 0:               # drop the superseded copies of results.csv that each fetch leaves behind
        git("reflog", "expire", "--expire=now", "--all")
        git("gc", "--quiet", "--prune=now")


def cycle(pub):
    line = run_check()
    if line:
        if not HISTORY.exists() and HEADER.exists():
            HISTORY.write_text(HEADER.read_text())
        with open(HISTORY, "a") as f:
            f.write(line)
        with open(PENDING, "a") as f:
            f.write(line)
    rows = PENDING.read_text().splitlines(keepends=True) if PENDING.exists() else []
    if not rows:
        return
    rows = [r if r.endswith("\n") else r + "\n" for r in rows[-MAX_PENDING:]]
    try:
        send(rows)
        PENDING.unlink()
        log("sent %d result%s to the dashboard" % (len(rows), "" if len(rows) == 1 else "s"))
    except KeyNotAccepted as e:
        show_key(pub, "Can't send results yet: %s; %d result%s waiting."
                 % (e, len(rows), "" if len(rows) == 1 else "s"))
    except Exception as e:
        log("could not send results yet (%s); %d waiting, will retry after the next check" % (e, len(rows)))


# ---- setup ----

def config_errors():
    bad = []
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,24}", NAME) or NAME.lower() == "cloud":
        bad.append("REPORTER_NAME must be 1-24 letters, digits, dots, dashes or underscores (and not \"cloud\")")
    for k in ("SPEED_BASE", "SITE_BASE"):
        if not re.fullmatch(r"https://[^/\s]+/?", (os.environ.get(k) or "").strip()):
            bad.append("%s must be a site address like https://example.com" % k)
    if os.environ.get("JF_USER") and os.environ.get("JF_TOKEN"):
        bad.append("set JF_TOKEN or JF_USER/JF_PASSWORD, not both")
    return bad


def self_test():
    ok = True
    def check(label, cond, detail=""):
        nonlocal ok
        ok &= bool(cond)
        print("%-34s %s %s" % (label, "ok" if cond else "FAILED", detail), flush=True)
    for cmd in (["git", "--version"], ["ssh", "-V"], [sys.executable, "--version"]):
        r = subprocess.run(cmd, capture_output=True, text=True)
        check(cmd[0], r.returncode == 0, (r.stdout or r.stderr).strip())
    tmp = pathlib.Path(tempfile.mkdtemp())
    r = subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp / "k")], capture_output=True)
    check("ssh-keygen", r.returncode == 0 and (tmp / "k.pub").exists())
    r = subprocess.run([sys.executable, "-m", "py_compile", str(APP / "pulse.py")], capture_output=True, env=dict(os.environ, PYTHONPYCACHEPREFIX=str(tmp)))
    check("pulse.py compiles", r.returncode == 0)
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo("America/Chicago")
        check("time zones", True)
    except Exception as e:
        check("time zones", False, type(e).__name__)
    # a throwaway key is refused by GitHub, but only AFTER the host key check: proves github_known_hosts is right
    r = subprocess.run(ssh_cmd(tmp / "k").split() + ["-p", "443", "-T", "git@ssh.github.com"], capture_output=True, text=True, timeout=60)
    check("GitHub host key", "Permission denied" in r.stderr and "verification failed" not in r.stderr, " ".join(r.stderr.strip().splitlines()[-1:]))
    shutil.rmtree(tmp, ignore_errors=True)
    print("self-test", "ok" if ok else "FAILED", flush=True)
    sys.exit(0 if ok else 1)


def main():
    signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
    if "--self-test" in sys.argv:
        self_test()
    bad = config_errors()
    if bad:
        for b in bad:
            log("setting problem: " + b)
        log("fix the settings in docker-compose.yml, then: docker compose up -d")
        time.sleep(600)                    # keep a restart loop from flooding the log
        sys.exit(2)
    DATA.mkdir(parents=True, exist_ok=True)
    pub = ensure_key()
    log("reporter \"%s\": a check every %g minutes, results to github.com/%s" % (NAME, INTERVAL / 60, REPO))
    log("this reporter's key: " + pub)
    # spread reporters out and keep them clear of the cloud checks (:07 and :37): 15-25 minutes into each slot
    offset = 900 + int(hashlib.sha256(NAME.encode()).hexdigest(), 16) % 600
    while True:
        cycle(pub)
        if "--once" in sys.argv:
            return
        now = time.time()
        nxt = (math.floor((now - offset) / INTERVAL) + 1) * INTERVAL + offset
        if nxt - now < 120:
            nxt += INTERVAL
        log("next check at %s" % time.strftime("%H:%M", time.localtime(nxt)))
        time.sleep(nxt - now)


if __name__ == "__main__":
    main()
