#!/usr/bin/env python3
"""One-shot SCUM chat -> Discord relay for GitHub Actions. READ-ONLY on the game server.
Logs are PUBLIC: this script only ever prints counts, never chat text, names, SteamIDs, host or paths."""
import os, re, sys, json, time
import urllib.request, urllib.error
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import paramiko

STATE_PATH = os.environ.get("STATE_PATH", "state/state.json")
LOCAL_TZ = ZoneInfo("Africa/Johannesburg")
MAXLEN = 1900
MAX_READ = 512 * 1024
DEADLINE = time.time() + 240          # stop retrying well inside the 5 min cadence
DRY = os.environ.get("DRY_RUN") == "1"

LINE_RE = re.compile(r"^(\d{4})\.(\d\d)\.(\d\d)-(\d\d)\.(\d\d)\.(\d\d): '(\d{17}):(.*?)\((\d+)\)' '([^:']+?): (.*)'?$", re.S)
ESC_RE = re.compile(r"([\\*_~`|>#\[\]])")

def esc(s):
    return ESC_RE.sub(r"\\\1", s.replace("@", "@\u200b"))

def fmt(line):
    line = line.strip("\r\n\ufeff \x00")
    if not line: return None
    m = LINE_RE.match(line)
    if not m:
        return None if "Game version" in line else "> " + esc(line)[:400]
    y, mo, d, h, mi, s, sid, name, _pid, chan, msg = m.groups()
    msg = msg[:-1] if msg.endswith("'") else msg
    ts = datetime(int(y), int(mo), int(d), int(h), int(mi), int(s), tzinfo=timezone.utc).astimezone(LOCAL_TZ)  # log times are UTC
    return "`%s` **[%s]** %s (%s): %s" % (ts.strftime("%H:%M:%S"), esc(chan), esc(name), sid, esc(msg))

def post(content):
    if DRY: return 204
    url = os.environ["DISCORD_WEBHOOK_URL"].strip()
    body = json.dumps({"content": content, "allowed_mentions": {"parse": []}, "username": "SCUM Chat Relay"}).encode()
    delay = 3
    while time.time() < DEADLINE:
        req = urllib.request.Request(url, data=body, method="POST",
              headers={"Content-Type": "application/json", "User-Agent": "scum-chat-relay-gha/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try: wait = float(json.loads(e.read()).get("retry_after", 2))
                except Exception: wait = 2
                print("rate limited, waiting %.1fs" % wait); time.sleep(min(wait, 30) + 0.5); continue
            if 500 <= e.code < 600:
                print("webhook HTTP %d, retrying" % e.code)
            else:
                raise RuntimeError("webhook HTTP %d" % e.code)
        except RuntimeError: raise
        except Exception as e:
            print("webhook network error (%s), retrying" % type(e).__name__)
        time.sleep(delay); delay = min(delay * 2, 30)
    raise RuntimeError("deadline reached before Discord accepted the batch")

def save(st):
    os.makedirs(os.path.dirname(STATE_PATH) or ".", exist_ok=True)
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f: json.dump(st, f)
    os.replace(tmp, STATE_PATH)

def load():
    try:
        with open(STATE_PATH) as f:
            st = json.load(f)
        return st if "file" in st and "offset" in st else None
    except Exception:
        return None

def batches(items):
    """items: [(text, end_offset)] -> yields (content, end_offset_of_last_line)."""
    cur, end = "", None
    for text, off in items:
        if len(text) > MAXLEN: text = text[:MAXLEN - 3] + "..."
        if cur and len(cur) + 1 + len(text) > MAXLEN:
            yield cur, end; cur = text
        else:
            cur = cur + "\n" + text if cur else text
        end = off
    if cur: yield cur, end

def main():
    base = os.environ["SFTP_PATH"].rstrip("/") + "/SaveFiles/Logs/"
    t = paramiko.Transport((os.environ["SFTP_HOST"], int(os.environ.get("SFTP_PORT", "22"))))
    t.banner_timeout = 20
    t.connect(username=os.environ["SFTP_USER"], password=os.environ["SFTP_PASSWORD"])
    sftp = paramiko.SFTPClient.from_transport(t)
    posted = 0
    try:
        names = sorted(a.filename for a in sftp.listdir_attr(base) if a.filename.startswith("chat_") and a.filename.endswith(".log"))
        if not names: print("no chat logs found"); return
        st = load()
        if st is None:
            size = sftp.stat(base + names[-1]).st_size
            save({"file": names[-1], "offset": size})
            print("first run: seeded state at end of newest log (no backlog posted)"); return
        todo = [n for n in names if n >= st["file"]]
        if not todo or todo[0] != st["file"]:
            todo = [n for n in names if n > st["file"]]; st = {"file": todo[0] if todo else st["file"], "offset": 0}
        for name in todo:
            if name != st["file"]: st = {"file": name, "offset": 0}
            while time.time() < DEADLINE:
                size = sftp.stat(base + name).st_size
                off = st["offset"]
                if size < off: off = 0
                if size <= off: break
                with sftp.open(base + name, "rb") as f:
                    f.seek(off); data = f.read(min(size - off, MAX_READ))
                if off == 0 and data[:2] == b"\xff\xfe": data = data[2:]; off += 2
                # SCUM writes a newline BEFORE each line, so the newest line has no trailing newline.
                # Take newline-terminated records, plus a trailing record if it is a complete line
                # (matches the chat format and ends with a quote) or the file is closed (a newer log exists).
                nl = data.rfind(b"\n\x00")
                while nl > 0 and nl % 2: nl = data.rfind(b"\n\x00", 0, nl)
                head = data[:nl + 2] if nl >= 0 else b""
                rest = data[len(head):]
                if len(rest) % 2: rest = rest[:-1]
                records = head.decode("utf-16-le", errors="replace").split("\n")[:-1] if head else []
                consumed = len(head)
                if rest:
                    tail = rest.decode("utf-16-le", errors="replace").strip("\r\ufeff \x00")
                    closed = name != names[-1]
                    complete = bool(LINE_RE.match(tail)) and tail.endswith("'")
                    if tail and (closed or complete or "Game version" in tail):
                        records.append(tail); consumed += len(rest)
                if not records: break
                items, pos = [], off
                for k, raw in enumerate(records):
                    if k < len(records) - (1 if consumed > len(head) else 0) or consumed == len(head):
                        pos += len((raw + "\n").encode("utf-16-le"))
                    else:
                        pos += len(raw.encode("utf-16-le"))
                    f_ = fmt(raw)
                    if f_: items.append((f_, pos))
                end_all = off + consumed
                for content, end in batches(items):
                    post(content); posted += content.count("\n") + 1
                    st["offset"] = end; save(st)      # advance only after Discord accepted
                st["offset"] = end_all; save(st)
            # move on to next file only after this one is drained (or deadline)
        print("done: posted %d line(s)" % posted)
    finally:
        try: sftp.close()
        except Exception: pass
        t.close()

if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("run failed: %s" % type(e).__name__)   # never print message: could contain host/paths
        sys.exit(1)
