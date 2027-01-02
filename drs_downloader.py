#!/usr/bin/env python3
"""DRS test downloader: pick or follow Ö1 shows in the browser and save them as MP3.

Needs Python 3.9 or newer and nothing else. Start it with
    python3 drs_downloader.py
and stop it with Ctrl+C. See README.md for the folders and file names.
"""
import argparse
import gzip
import hashlib
import html
import http.client
import ipaddress
import json
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue

HERE = Path(__file__).resolve().parent
FEED = "https://audioapi.orf.at/oe1/api/json/5.0/broadcasts?_o=oe1.orf.at"
DAY_FEED = FEED.replace("?", "/{day}?")     # one day; ORF had 30 days back and about 8 weeks ahead
LIVE = "https://orf-live.ors-shoutcast.at/oe1-q2a"      # 192 kbit/s, the same as the downloads
ALLOWED_HOSTS = ("orf.at", "apa.at", "ors-shoutcast.at")   # the only places audio and show details may come from
REQUIRE_HTTPS = True
USER_AGENT = "DRS-Downloader/0.1"
FEED_MAX_AGE = 300        # seconds before the show list is fetched again
DAYS_AHEAD = 28           # shown day by day on the page
DAYS_LISTED = 63          # looked through for live-only shows; ORF had about 8 weeks
DAYS_BACK = 30            # ORF deletes each show exactly 30 days after it aired
PAST_MAX_AGE = 24 * 3600  # the same for days that are over
PLAN_MAX_AGE = 6 * 3600   # seconds before a day outside the main feed is fetched again
DAY_RETRY = 600           # seconds before a day that failed is asked for again
CHECK_EVERY = 60          # seconds between looks for finished shows to download
SETTLE = 600              # seconds after the end before a followed show is fetched
FOLLOW_RETRY = 600        # seconds before a failed followed show is tried again; triples up to 6 hours
PARALLEL = 4              # downloads at the same time; ORF sends each one at about 10 times playing speed
LEAD = 60                 # seconds a live recording starts before the planned time
TAIL = 120                # seconds it goes on after the end; ORF is rarely more than a minute off
RECORD_EVERY = 5          # seconds between looks for shows to record
STALL = 20                # seconds without data before the live stream is opened again
RECONNECT = 3             # seconds between attempts to open the live stream
SHORTEST = 5              # seconds; a shorter recording counts as none
PLAYER_WAIT = 300         # seconds that a paused player may leave a file waiting
KEEP_AWAKE = 3600         # seconds before a recording from which the Mac may not go to sleep by itself
HOME_NETWORKS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")    # only these may be allowed in
BRANCH = "downloader"     # the branch new versions come from
PULL_EVERY = 600          # seconds between looks for a new version
ATTEMPTS = 3
TEST_FILE = "live-1-minute.mp3"
RETRY_WAIT = 5            # seconds, multiplied by the attempt number
MISSING_OK = 5            # seconds a file may be shorter than ORF's stated length
SHARE_EVERY = 60          # seconds between looks for files to copy to the share, if nothing new was saved
SHARE_WAIT = 1800         # longest pause after failures
SHARE_TIMEOUT = 3600      # seconds for one file
MB_PER_MINUTE = 1.44      # 192 kbit/s, for size estimates only


def build_number():
    """Changes with every change to the program or its page."""
    return hashlib.sha256(b"".join((HERE / n).read_bytes() for n in ("drs_downloader.py", "page.html"))).hexdigest()[:12]


BUILD = build_number()


# ---------- time, names, exclude list ----------

def parse_time(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def vienna(moment):
    """UTC to Austrian local time (EU summer time rule, so no time zone files are needed on Windows)."""
    def last_sunday(month):
        day = datetime(moment.year, month, 31, 1, tzinfo=timezone.utc)
        return day - timedelta(days=(day.weekday() + 1) % 7)
    moment = moment.astimezone(timezone.utc)
    summer = last_sunday(3) <= moment < last_sunday(10)
    return moment.astimezone(timezone(timedelta(hours=2 if summer else 1)))


def plain(text):
    """ORF text without HTML."""
    text = re.sub(r"<br\s*/?>|</p>", " ", text or "", flags=re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]*>", "", text))).strip()


UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss",
                         "–": "-", "—": "-", "’": "'", "‘": "'"})


def file_title(text):
    """Title as a file name. ':' becomes '_', which drsMOBILE shows as ':' again."""
    text = text.translate(UMLAUTS).replace("&", " und ").replace(":", "_").replace("/", "-")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^A-Za-z0-9 _\-.,'()!]", "", text)
    return re.sub(r"\s+", " ", text)[:150].strip(" .") or "Untitled"


def fold(text):
    return re.sub(r"\s+", " ", text).strip().casefold()


class Excludes:
    """drs-excludes.txt: one entry per line; a show is hidden if its series or title contains an entry."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()

    def entries(self):
        try:
            lines = self.path.read_text(encoding="utf-8-sig").splitlines()
        except FileNotFoundError:
            return []
        return [line.strip() for line in lines if line.strip() and not line.startswith("#")]

    def add(self, entry):
        entry = re.sub(r"\s+", " ", entry).strip()
        with self.lock:
            if entry and fold(entry) not in map(fold, self.entries()):
                old = self.path.read_text(encoding="utf-8-sig") if self.path.exists() else ""
                if old and not old.endswith("\n"):
                    old += "\n"
                self.path.write_text(old + entry + "\n", encoding="utf-8")

    def remove(self, entry):
        with self.lock:
            lines = self.path.read_text(encoding="utf-8-sig").splitlines()
            self.path.write_text("".join(x + "\n" for x in lines if fold(x) != fold(entry)), encoding="utf-8")


# ---------- ORF ----------

def tls_context():
    context = ssl.create_default_context()
    if not context.cert_store_stats()["x509_ca"] and os.path.exists("/etc/ssl/cert.pem"):
        context.load_verify_locations("/etc/ssl/cert.pem")   # python.org builds on a Mac come without certificates
    return context


def check_url(url):
    parts = urllib.parse.urlsplit(url)
    host = parts.hostname or ""
    if not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise ValueError(f"unexpected address in the ORF data: {host or url[:80]}")
    if REQUIRE_HTTPS and parts.scheme != "https":
        raise ValueError(f"unencrypted address in the ORF data: {host}")
    return url


class CheckedRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def open_url(url, timeout=30):
    request = urllib.request.Request(check_url(url), headers={"User-Agent": USER_AGENT})
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=tls_context()), CheckedRedirects)
    return opener.open(request, timeout=timeout)


def get_json(url):
    with open_url(url) as response:
        data = json.load(response)
    return data["payload"] if isinstance(data, dict) and "payload" in data else data


class Show:
    def __init__(self, raw, day):
        self.id = str(raw["id"])
        self.day = str(day)
        self.href = raw["href"]
        self.series = plain(raw.get("programTitle"))
        self.title = plain(raw.get("title")) or self.series or "Untitled"
        self.text = plain(raw.get("subtitle"))
        self.start = parse_time(raw["start"])
        self.end = parse_time(raw["end"])
        self.planned = parse_time(raw.get("scheduledStart") or raw["start"])
        self.offered = bool(raw.get("isOnDemand"))
        self.expires = parse_time(raw["expiry"]) if raw.get("expiry") else None
        self.program = str(raw.get("program") or "")
        self.key = str(raw.get("programKey") or "")
        self.running = raw.get("state") in ("S", "P")       # scheduled or on air

    @property
    def name(self):
        if self.series and fold(self.series) not in fold(self.title):
            return f"{self.series}: {self.title}"
        return self.title

    @property
    def label(self):
        """Name of the series. Until ORF fills in the episode, the series name is in the title."""
        return self.series or self.title

    @property
    def slot(self):
        return vienna(self.planned).strftime("%H:%M")

    @property
    def seconds(self):
        return (self.end - self.start).total_seconds()

    def state(self):
        if self.end > datetime.now(timezone.utc):
            return "later"
        if self.expires and self.expires <= datetime.now(timezone.utc):
            return "gone"
        return "ready" if self.offered else "missing"


class Programme:
    def __init__(self):
        self.lock = threading.Lock()
        self.days = {}          # the main feed: today and the 7 days before
        self.others = {}        # further days, one request each: day -> (shows, time loaded)
        self.tried = {}         # day -> time of the last request, so a failing day is not asked for every minute
        self.shows = {}
        self.loaded = 0
        self.busy = False       # further days are being fetched
        self.problem = ""

    def load(self, force=False):
        with self.lock:
            if force or not self.days or time.time() - self.loaded > FEED_MAX_AGE:
                days = {str(d["day"]): [Show(b, d["day"]) for b in d["broadcasts"]] for d in get_json(FEED)}
                self.days = days
                # Keep shows that have left the list, because they may still be waiting in the queue.
                self.shows.update({s.id: s for shows in days.values() for s in shows})
                self.loaded = time.time()
            return self.days

    def load_others(self, force=False):
        """Fetch the coming weeks and the older days, where missing or out of date."""
        days = self.load()
        first, today = (datetime.strptime(d, "%Y%m%d") for d in (min(days), max(days)))
        wanted = [today + timedelta(days=n) for n in range(1, DAYS_LISTED + 1)]
        far = (today + timedelta(days=DAYS_AHEAD)).strftime("%Y%m%d")      # ORF may have nothing yet after this
        day = first - timedelta(days=1)
        while day >= today - timedelta(days=DAYS_BACK):
            wanted.append(day)
            day -= timedelta(days=1)
        wanted = [d.strftime("%Y%m%d") for d in wanted]
        now = time.time()
        due = [d for d in wanted if force or ((d not in self.others or now - self.others[d][1] > (PLAN_MAX_AGE if d > max(days) else PAST_MAX_AGE))
                                              and now - self.tried.get(d, 0) > DAY_RETRY)]
        self.tried.update(dict.fromkeys(due, now))

        def fetch(day):
            try:
                return day, [Show(b, day) for b in get_json(DAY_FEED.format(day=day))], ""
            except urllib.error.HTTPError as error:
                if error.code in (404, 410) and day < min(days):
                    return day, [], ""              # ORF has deleted this day
                return day, None, explain(error)
            except Exception as error:              # keep what we had and try again at the next check
                return day, None, explain(error)
        self.busy = bool(due)
        try:
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(fetch, due))
        finally:
            self.busy = False
        with self.lock:
            for day, shows, _ in results:
                if shows or (shows is not None and not min(days) <= day <= far):
                    self.others[day] = (shows, time.time())
                    self.shows.update({s.id: s for s in shows})
            self.others = {d: v for d, v in self.others.items() if d in wanted}
        if due:
            errors = [e for day, shows, e in results
                      if shows is None or (not shows and max(days) < day <= far)]
            self.problem = max(errors, default="") or ("ORF sent an empty day" if errors else "")

    def all_days(self):
        with self.lock:
            return {**{d: shows for d, (shows, _) in self.others.items()}, **self.days}


# ---------- MP3 ----------

BITRATES = {1: (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
            2: (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)}
RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}


def id3_size(head):
    if len(head) >= 10 and head[:3] == b"ID3":
        return 10 + (head[6] << 21 | head[7] << 14 | head[8] << 7 | head[9])
    return 0


def frame(data, pos):
    """(length in bytes, length in seconds) of the MP3 frame at pos, or None."""
    if pos + 4 > len(data) or data[pos] != 0xFF or data[pos + 1] & 0xE0 != 0xE0:
        return None
    version, layer = data[pos + 1] >> 3 & 3, data[pos + 1] >> 1 & 3
    rate, freq, pad = data[pos + 2] >> 4, data[pos + 2] >> 2 & 3, data[pos + 2] >> 1 & 1
    if version == 1 or layer != 1 or rate in (0, 15) or freq == 3:
        return None
    hertz = RATES[version][freq]
    kbit = BITRATES[1 if version == 3 else 2][rate]
    samples = 1152 if version == 3 else 576
    return samples // 8 * kbit * 1000 // hertz + pad, samples / hertz


def mp3_seconds(path):
    """Real playing time, counted frame by frame."""
    data = path.read_bytes()
    pos, total = id3_size(data[:10]), 0.0
    while pos + 4 <= len(data):
        found = frame(data, pos)
        if found:
            if pos + found[0] > len(data):
                break                       # the last frame was cut off
            total += found[1]
            pos += found[0]
        else:
            pos = data.find(b"\xff", pos + 1)
            if pos < 0:
                break
    return total


def id3_tag(show):
    def entry(name, body):
        return name.encode() + len(body).to_bytes(4, "big") + b"\0\0" + body

    def text(name, value):
        return entry(name, b"\1" + value.encode("utf-16"))
    aired = vienna(show.planned)
    body = (text("TIT2", show.title) + text("TALB", show.series or show.title) + text("TPE1", "Ö1")
            + text("TYER", str(aired.year)) + text("TDAT", aired.strftime("%d%m"))
            + entry("COMM", b"\1ger" + "".encode("utf-16") + b"\0\0" + show.text.encode("utf-16")))
    size = len(body)
    return b"ID3\3\0\0" + bytes(size >> shift & 0x7F for shift in (21, 14, 7, 0)) + body


# ---------- downloads ----------

class Cancelled(Exception):
    pass


def write_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    temp.replace(path)


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        path.replace(path.with_suffix(".damaged.json"))
        return None


class Library:
    """Remembers what was saved where, in drs-downloads.json inside the target folder."""

    def __init__(self, root):
        self.root = root
        self.file = root / "drs-downloads.json"
        self.lock = threading.RLock()
        self.reserved = set()
        self.share = None           # set by App if finished files are to be copied to a Windows share
        root.mkdir(parents=True, exist_ok=True)
        self.saved = read_json(self.file) or {}

    def path_of(self, key):
        with self.lock:
            entry = self.saved.get(key)
        path = self.root / entry["file"] if entry else None
        return path if path and path.is_file() else None

    def playable(self, key):
        """The file that the page may send out for this key: only a saved MP3 inside the target folder."""
        path = self.root / TEST_FILE if key == "test" else self.path_of(key)
        if not path or path.suffix.lower() != ".mp3" or not path.is_file():
            return None
        return path if self.root.resolve() in path.resolve().parents else None

    def delete(self, keys):
        """Delete the files. The entries stay, so that a followed show is not fetched again by itself."""
        failed = []
        for key in keys:
            path = self.playable(key) if key in self.saved else None
            if not path:
                continue                        # already gone, for example deleted on another device
            try:
                path.unlink()
                print(f"deleted {path.relative_to(self.root)}")
            except OSError as error:
                failed.append(f"{path.name}: {explain(error)}")
        if failed:
            raise OSError("not deleted: " + "; ".join(failed))

    def listing(self):
        """Everything that was saved and is still there, newest show first."""
        with self.lock:
            entries = list(self.saved.items())
        shows = [{"key": key, "show": e["show"], "aired": e["aired"], "seconds": e["file_seconds"], "bytes": e["bytes"],
                  "live": bool(e.get("recorded")), "area": key.split(":")[0],
                  "share": e.get("share")} for key, e in entries if self.playable(key)]
        return {"saved": sorted(shows, key=lambda x: x["aired"], reverse=True)}

    def reserve(self, show, area):
        """A free file name; the caller must call release()."""
        aired = vienna(show.planned)
        folder = self.root / ("CLONE" if area == "clone" else "") / aired.strftime("%Y") / aired.strftime("%m")
        title = file_title(show.name) + (" (live)" if area == "live" else "")
        timed = aired.strftime("%d-%H%M-") + title
        names = [timed] if area == "clone" else [aired.strftime("%d-") + title, timed]
        names += [f"{timed} ({n})" for n in range(2, 100)]
        with self.lock:
            for name in names:
                path = folder / (name + ".mp3")
                if not path.exists() and path not in self.reserved:
                    self.reserved.add(path)
                    return path
        raise OSError("no free file name")

    def release(self, path):
        with self.lock:
            self.reserved.discard(path)

    def add(self, key, show, path, seconds, **more):
        with self.lock:
            self.saved[key] = {"file": path.relative_to(self.root).as_posix(), "show": show.name,
                               "aired": vienna(show.planned).isoformat(), "orf_seconds": round(show.seconds),
                               "file_seconds": round(seconds, 1), "bytes": path.stat().st_size,
                               "saved": datetime.now().astimezone().isoformat(timespec="seconds"), **more}
            if self.share:
                self.saved[key]["share"] = ""       # still to be copied
            write_json(self.file, self.saved)
        if self.share:
            self.share.wake.set()


class Share:
    """Copies every finished file to a Windows share with smbclient. The file here stays.

    address is //server/share or //server/share/folder; login is a file with username=, password= and domain= lines.
    What is still to be copied is kept in drs-downloads.json, so a restart or a server that is off loses nothing.
    """
    ADDRESS = re.compile(r"//([A-Za-z0-9._-]+)/([A-Za-z0-9._ $-]+)((?:/[A-Za-z0-9._ -]+)*)/?")
    ABSENT = ("NT_STATUS_NO_SUCH_FILE", "NT_STATUS_OBJECT_NAME_NOT_FOUND", "NT_STATUS_OBJECT_PATH_NOT_FOUND")
    REASONS = {"LOGON_FAILURE": "the server refused the user name or password",
               "ACCESS_DENIED": "this user may not write there", "BAD_NETWORK_NAME": "the server has no share of that name",
               "OBJECT_NAME_NOT_FOUND": "the folder does not exist on the share",
               "OBJECT_PATH_NOT_FOUND": "the folder does not exist on the share", "HOST_UNREACHABLE": "the server can't be reached", "IO_TIMEOUT": "the server does not answer",
               "CONNECTION_REFUSED": "the server does not accept connections", "NOT_FOUND": "the server was not found",
               "DISK_FULL": "the disk of the server is full", "ACCOUNT_LOCKED_OUT": "the account is locked"}

    def __init__(self, library, address, login):
        found = self.ADDRESS.fullmatch(address.strip())
        if not found or ".." in address.split("/"):
            raise ValueError(f"“{address}” is not a share like //192.168.1.5/DRSdownloads")
        self.library, self.address, self.login = library, address.strip().rstrip("/"), login
        self.service = f"//{found[1]}/{found[2]}"
        self.base = [part for part in found[3].split("/") if part]
        self.wake = threading.Event()
        self.problem = ""

    def smb(self, *commands):
        """Output of smbclient. Its exit code only tells about the last command, so callers look at the result."""
        try:
            done = subprocess.run(["smbclient", self.service, "-A", self.login, "-c", ";".join(commands)], cwd=self.library.root,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=SHARE_TIMEOUT)
        except FileNotFoundError:
            raise OSError("smbclient is not installed") from None
        except subprocess.TimeoutExpired:
            raise OSError("the server is too slow or stopped answering") from None
        return done.stdout.decode("utf-8", "replace")

    def reason(self, output):
        codes = [c for c in re.findall(r"NT_STATUS_(\w+)", output) if c != "OBJECT_NAME_COLLISION"]
        for code in codes:
            for part, text in self.REASONS.items():
                if part in code:
                    return text
        return codes[-1] if codes else (output.strip().splitlines() or ["no answer from smbclient"])[-1]

    def remote(self, *parts):
        return '"' + "\\".join([*self.base, *parts]) + '"'

    def size(self, path):
        """Bytes of a file on the share, or None if it is not there."""
        output = self.smb(f"ls {path}")
        found = re.search(r"^  .+?\s+[A-Z]*\s+(\d+)  \w{3} \w{3} +\d+ [\d:]+ \d{4}$", output, re.M)
        if found:
            return int(found[1])
        if any(code in output for code in self.ABSENT):
            return None
        raise OSError(self.reason(output))

    def copy(self, entry):
        """Copy one saved file and return where it is on the share. Nothing there is ever overwritten."""
        local = self.library.root / entry["file"]
        size = local.stat().st_size
        *folders, name = entry["file"].split("/")
        stem, aired = name[:-len(".mp3")], parse_time(entry["aired"])
        names = [stem]
        if not stem.startswith(aired.strftime("%d-%H%M-")):
            names.append(aired.strftime("%d-%H%M-") + stem[3:])
        names += [f"{names[-1]} ({n})" for n in range(2, 100)]
        for stem in names:
            there = self.size(self.remote(*folders, stem + ".mp3"))
            if there == size:                   # copied before, but the program was stopped before it could note that
                return "/".join([*folders, stem + ".mp3"])
            if there is None:
                break
        else:
            raise OSError("no free file name")
        target, part = self.remote(*folders, stem + ".mp3"), self.remote(*folders, stem + ".mp3.part")
        depth = len(self.base)
        every = [*self.base, *folders]
        made = ['mkdir "' + "\\".join(every[:n]) + '"' for n in range(depth + 1, len(every) + 1)]
        when = time.strftime("%Y:%m:%d-%H:%M:%S", time.localtime(aired.timestamp()))
        output = self.smb(*made, f'put "{entry["file"]}" {part}')
        if self.size(part) != size:
            raise OSError(self.reason(output))
        output = self.smb(f"utimes {part} -1 -1 {when} -1", f"rename {part} {target}")
        if self.size(target) != size:
            raise OSError(self.reason(output))
        return "/".join([*folders, stem + ".mp3"])

    def ready(self):
        """Why the folder on the share can't be opened, or ""."""
        output = self.smb("ls " + self.remote("*"))
        return "" if "blocks of size" in output else self.reason(output)

    def probe(self):
        """Write and delete a small file, for the installer. Returns what is wrong, or ""."""
        name = f"drs-test-{secrets.token_hex(4)}.part"
        problem = self.ready()
        if not problem:
            output = self.smb(f'put "drs_downloader.py" {self.remote(name)}')
            if self.size(self.remote(name)) is None:
                return self.reason(output)
            output = self.smb(f"del {self.remote(name)}")
            if self.size(self.remote(name)) is not None:
                return f"{name} could be written but not deleted: {self.reason(output)}"
        return problem

    def waiting(self):
        with self.library.lock:
            keys = [k for k, e in self.library.saved.items() if e.get("share") == ""]
        return [k for k in keys if self.library.path_of(k)]

    def check(self):
        """Copy everything that waits. One file that fails does not hold up the others."""
        problem = ""
        keys = self.waiting()
        if keys:
            problem = self.ready()
            if problem:
                keys = []
        for key in keys:
            with self.library.lock:
                entry = dict(self.library.saved[key])
            try:
                where = self.copy(entry)
            except FileNotFoundError:
                continue                        # deleted on the page meanwhile
            except OSError as error:
                problem = str(error)
                continue
            with self.library.lock:
                self.library.saved[key]["share"] = where
                write_json(self.library.file, self.library.saved)
            print(f"copied  {where} to {self.address}")
        return problem

    def run(self):
        failures = 0
        while True:
            self.wake.clear()
            try:
                problem = self.check()
            except Exception as error:          # one bad round must not end the copying
                problem = str(error) or type(error).__name__
            if problem and problem != self.problem:
                print(f"share {self.address}: {problem}; it will be tried again")
            self.problem = problem
            failures = failures + 1 if problem else 0
            self.wake.wait(min(SHARE_WAIT, SHARE_EVERY * 2 ** min(failures - 1, 10)) if failures else SHARE_EVERY)


class Downloads:
    def __init__(self, library):
        self.library = library
        self.jobs = {}
        self.lock = threading.Lock()
        self.queue = Queue()
        self.stopping = False
        for _ in range(PARALLEL):
            threading.Thread(target=self.work, daemon=True).start()

    def add(self, show, area):
        key = f"{area}:{show.id}"
        with self.lock:
            job = self.jobs.get(key)
            if self.library.path_of(key) or (job and job["state"] in ("waiting", "loading")):
                return False
            job = {"key": key, "show": show, "area": area, "state": "waiting", "done": 0, "started": 0,
                   "error": "", "cancel": False, "ended": 0}
            self.jobs[key] = job
        self.queue.put(job)
        return True

    def cancel(self):
        with self.lock:
            for job in self.jobs.values():
                if job["state"] in ("waiting", "loading"):
                    job["cancel"] = True

    def view(self):
        with self.lock:
            return {k: {"state": j["state"], "done": round(j["done"], 3), "left": self.left(j), "error": j["error"]}
                    for k, j in self.jobs.items()}

    @staticmethod
    def left(job):
        """Seconds to go, once there is enough data to tell."""
        spent = time.time() - job["started"]
        if job["state"] != "loading" or spent < 5 or job["done"] < 0.01:
            return None
        return round(spent * (1 - job["done"]) / job["done"])

    def work(self):
        while True:
            job = self.queue.get()
            try:
                self.run(job)
                job["state"] = "saved"
            except Cancelled:
                job["state"] = "cancelled"
            except Exception as error:          # one bad show must not stop the others
                job["state"], job["error"] = "failed", explain(error)
                print(f"FAILED  {job['show'].name}: {job['error']}")
            finally:
                job["ended"] = time.time()

    def run(self, job):
        show = job["show"]
        target = self.library.reserve(show, job["area"])
        part = target.with_name(target.name + ".part")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            for attempt in range(1, ATTEMPTS + 1):
                self.check(job)
                job["done"], job["started"], job["state"] = 0, time.time(), "loading"
                try:
                    seconds = self.fetch(job, part)
                    took = max(0.1, time.time() - job["started"])       # TEMPORARY speed factor
                    break
                except (urllib.error.URLError, OSError, EOFError) as error:
                    code = getattr(error, "code", None)
                    gone = code is not None and 400 <= code < 500 and code not in (408, 429)
                    disk = getattr(error, "errno", None) in (13, 28, 30)
                    if attempt == ATTEMPTS or gone or disk:
                        raise
                    print(f"retry   {show.name}: {explain(error)}")
                    self.pause(job, RETRY_WAIT * attempt)
            self.check(job)
            part.replace(target)
            aired = show.planned.timestamp()
            os.utime(target, (aired, aired))    # file date = air date, as in the old system
            self.library.add(job["key"], show, target, seconds,
                             download_seconds=round(took, 1), attempts=attempt)         # TEMPORARY speed factor
            print(f"saved   {target.relative_to(self.library.root)} ({seconds / took:.2f}x)")
        finally:
            self.library.release(target)
            part.unlink(missing_ok=True)

    def check(self, job):
        if job["cancel"] or self.stopping:
            raise Cancelled

    def pause(self, job, seconds):
        until = time.time() + seconds
        while time.time() < until:
            self.check(job)
            time.sleep(0.2)

    def fetch(self, job, part):
        show = job["show"]
        streams = get_json(show.href + "?_o=oe1.orf.at").get("streams") or []
        if not streams:
            raise ValueError("ORF offers no audio for this show")
        expected = sum(s["duration"] for s in streams) / 1000
        guess = max(1, expected / 60 * MB_PER_MINUTE * 1e6)
        written = 0
        with part.open("wb") as out:
            out.write(id3_tag(show))
            for stream in streams:
                url = re.sub(r"\{[^}]*\}", "", stream["urls"]["progressive"])
                with open_url(url) as response:
                    kind = response.headers.get_content_type()
                    if not (kind.startswith("audio/") or kind == "application/octet-stream"):
                        raise EOFError(f"ORF sent {kind} instead of audio")
                    size = response.headers.get("Content-Length")
                    if size and len(streams) == 1:
                        guess = max(1, int(size))
                    got, skip = 0, None
                    while True:
                        self.check(job)
                        block = response.read(1 << 16)
                        if not block:
                            break
                        got += len(block)
                        written += len(block)
                        if skip is None:
                            skip = id3_size(block[:10])    # drop ORF's own tag, ours is already there
                        cut = min(skip, len(block))
                        skip -= cut
                        out.write(block[cut:])
                        job["done"] = min(0.99, written / guess)
                    if size and got < int(size):
                        raise EOFError("the connection ended early")
        seconds = mp3_seconds(part)
        if seconds < expected - MISSING_OK:
            raise EOFError(f"incomplete: {seconds / 60:.1f} of {expected / 60:.1f} minutes arrived")
        return seconds


def explain(error):
    if isinstance(error, urllib.error.HTTPError):
        return "no longer available at ORF" if error.code in (404, 410) else f"ORF answered with error {error.code}"
    if isinstance(error, urllib.error.URLError):
        return f"no connection to ORF ({error.reason})"
    if getattr(error, "errno", None) == 28:
        return "the disk is full"
    return str(error) or type(error).__name__


# ---------- followed shows ----------

class Follows:
    """Series and single episodes to download by themselves, in drs-follows.json inside the target folder."""

    def __init__(self, programme, downloads):
        self.programme, self.downloads, self.library = programme, downloads, downloads.library
        self.file = self.library.root / "drs-follows.json"
        self.lock = threading.RLock()
        data = read_json(self.file) or {}
        self.series = data.get("series", [])
        self.episodes = data.get("episodes", [])
        self.skipped = data.get("skipped", [])      # cancelled by hand, so not fetched again
        self.tests = data.get("tests", [])          # shows to record live as well, to compare with the download
        self.open = {k if ":" in k else "years:" + k: v     # unfinished recordings: key -> {"file", "spans"}
                     for k, v in data.get("recording", {}).items()}
        self.tries = {}
        self.wake = threading.Event()
        self.force = False

    def save(self):
        write_json(self.file, {"series": self.series, "episodes": self.episodes, "skipped": self.skipped,
                               "recording": self.open, "tests": self.tests})

    # --- changes from the page

    def add(self, kind, show):
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self.lock:
            if kind == "series" and not any(fold(s["name"]) == fold(show.label) for s in self.series):
                self.series.append({"name": show.label, "program": show.program, "since": now, "skip": []})
            elif kind in ("episode", "test"):
                entries = self.tests if kind == "test" else self.episodes
                if not any(e["id"] == show.id for e in entries):
                    entries.append({"id": show.id, "key": show.key, "label": show.label, "title": show.title,
                                    "name": show.name, "start": show.planned.isoformat()})
            if show.id in self.skipped:
                self.skipped.remove(show.id)
            self.save()
        self.wake.set()

    def remove(self, kind, which):
        with self.lock:
            if kind == "series":
                self.series = [s for s in self.series if s["name"] != which]
            elif kind == "test":
                self.tests = [e for e in self.tests if e["id"] != which]
            else:
                self.episodes = [e for e in self.episodes if e["id"] != which]
            self.save()

    def pick(self, show, on):
        """The tick box of a show that has not aired: follow it, or leave it out of a followed series."""
        with self.lock:
            by_series = any(self.wants(f, show) for f in self.series)
            if on:
                if show.id in self.skipped:
                    self.skipped.remove(show.id)
                if not by_series:
                    self.add("episode", show)
            else:
                self.episodes = [e for e in self.episodes if e["id"] != show.id]
                if by_series and show.id not in self.skipped:
                    self.skipped.append(show.id)
            self.save()
        self.wake.set()

    def set_slot(self, name, slot, on):
        with self.lock:
            for s in self.series:
                if s["name"] == name:
                    s["skip"] = sorted(set(s["skip"]) - {slot} | (set() if on else {slot}))
            self.save()
        self.wake.set()

    # --- matching

    @staticmethod
    def belongs(series, show):
        """Same series name, or a variant ORF runs under the same programme number ("Spielräume Spezial")."""
        name, label = fold(series["name"]), fold(show.label)
        return label == name or (show.program == series["program"] and label.startswith(name)
                                 and not label[len(name)].isalnum())

    def wants(self, series, show):
        return (self.belongs(series, show) and show.slot not in series["skip"]
                and show.end > parse_time(series["since"]))

    @staticmethod
    def find(episode, shows):
        """The followed episode in the current programme, also if ORF gave it another number or time."""
        start = parse_time(episode["start"])
        same = [s for s in shows if fold(s.label) == fold(episode["label"])]
        titled = [s for s in same if s.series and fold(s.title) == fold(episode["title"])]
        for choice in ([s for s in shows if s.id == episode["id"]],
                       [s for s in shows if s.key and s.key == episode["key"]],
                       titled,
                       [s for s in same if s.planned == start]):
            if choice:
                return min(choice, key=lambda s: abs(s.planned - start))
        return None

    def wanted(self, shows):
        """Every show that a followed series or episode asks for."""
        with self.lock:
            found = {s.id: s for s in shows if any(self.wants(f, s) for f in self.series)}
            for episode in self.episodes:
                show = self.find(episode, shows)
                if show:
                    found[show.id] = show
        return [s for s in found.values() if s.id not in self.skipped]

    def tested(self, shows):
        with self.lock:
            return [s for s in (self.find(e, shows) for e in self.tests) if s]

    # --- the regular check

    def check(self):
        force, self.force = self.force, False
        self.programme.load()
        self.programme.load_others(force)
        shows = [s for day in self.programme.all_days().values() for s in day]
        now = datetime.now(timezone.utc)
        with self.lock:
            before = json.dumps([self.episodes, self.skipped, self.tests])
            wanted = [s for s in shows if any(self.wants(f, s) for f in self.series)]
            for episode in self.episodes:
                show = self.find(episode, shows)
                if show:
                    if show.id != episode["id"]:
                        episode["id"], episode["key"] = show.id, show.key
                    episode["start"] = show.planned.isoformat()
                    wanted.append(show)
            # Saved episodes leave the list after a week.
            self.episodes = [e for e in self.episodes if not (
                "years:" + e["id"] in self.library.saved and now - parse_time(e["start"]) > timedelta(days=7))]
            for entry in self.tests:
                show = self.find(entry, shows)
                if show:
                    entry.update(id=show.id, key=show.key, start=show.planned.isoformat())
            self.tests = [e for e in self.tests if now - parse_time(e["start"]) < timedelta(days=DAYS_BACK)]
            for show in wanted:
                job = self.downloads.jobs.get("years:" + show.id)
                if job and job["state"] == "cancelled" and show.id not in self.skipped:
                    self.skipped.append(show.id)
                if self.due(show, job, now):
                    self.downloads.add(show, "years")
            if json.dumps([self.episodes, self.skipped, self.tests]) != before:
                self.save()

    def due(self, show, job, now):
        over = (now - show.end).total_seconds()
        # A file that was saved once and then deleted by the user is not fetched again.
        if (show.state() != "ready" or over < SETTLE or (show.running and over < 6 * 3600)
                or show.id in self.skipped or "years:" + show.id in self.library.saved):
            return False
        if job:
            if job["state"] != "failed":
                return False
            tries = self.tries.get(show.id, 0)
            if time.time() - job["ended"] < min(6 * 3600, FOLLOW_RETRY * 3 ** min(tries, 5)):
                return False
            self.tries[show.id] = tries + 1
        return True

    def run(self):
        told = ""
        while True:
            self.wake.clear()
            try:
                self.check()
                problem = self.programme.problem
            except Exception as error:      # for example no network; the next round tries again
                problem = self.programme.problem = explain(error)
            if problem and problem != told:
                print(f"programme check: {problem}")
            told = problem
            self.wake.wait(CHECK_EVERY)

    # --- for the page

    def mark(self, show):
        with self.lock:
            return {"series": next((f["name"] for f in self.series if self.belongs(f, show)), None),
                    "off": any(self.belongs(f, show) and show.slot in f["skip"] for f in self.series),
                    "episode": any(e["id"] == show.id for e in self.episodes),
                    "test": any(e["id"] == show.id for e in self.tests),
                    "auto": show.id not in self.skipped and (any(self.wants(f, show) for f in self.series)
                                                             or any(e["id"] == show.id for e in self.episodes))}

    def view(self):
        days = self.programme.all_days()
        shows = sorted((s for day in days.values() for s in day), key=lambda s: s.planned)
        now = datetime.now(timezone.utc)

        def when(show):
            return {"day": vienna(show.planned).strftime("%Y%m%d"), "time": show.slot}
        with self.lock:
            series = []
            for f in self.series:
                mine = [s for s in shows if self.belongs(f, s)]
                coming = [s for s in mine if s.end > now and s.slot not in f["skip"] and s.id not in self.skipped]
                slots = sorted({s.slot for s in mine if s.end > now} | set(f["skip"]))
                series.append({"name": f["name"], "count": len(coming),
                               "live": [{"id": s.id, "name": s.name, "over": s.end <= now, **when(s)}
                                        for s in mine if self.wants(f, s) and not s.offered and s.id not in self.skipped],
                               "slots": [{"time": t, "on": t not in f["skip"]} for t in slots],
                               "next": {"name": coming[0].name, **when(coming[0])} if coming else None})
            episodes = []
            for e in self.episodes:
                show = self.find(e, shows)
                start = parse_time(e["start"])
                note = ""
                if not show:
                    if "years:" + e["id"] in self.library.saved:
                        pass
                    elif start < now - timedelta(days=DAYS_BACK):
                        note = "Too old, ORF has deleted it"
                    elif vienna(start).strftime("%Y%m%d") in days:
                        note = "No longer in ORF's programme"
                elif not show.offered:
                    pass                    # the page shows how the live recording is doing
                elif show.id in self.skipped:
                    note = "Cancelled"
                elif fold(show.title) != fold(e["title"]):
                    note = f"Announced as “{e['name']}” when you followed it"
                episodes.append({"id": e["id"], "job": show.id if show else e["id"],
                                 "name": show.name if show else e["name"], "over": (show.end if show else start) <= now, "note": note,
                                 "live": bool(show and not show.offered),
                                 "bad": note.startswith(("No longer", "Too old")),
                                 **(when(show) if show else {"day": vienna(start).strftime("%Y%m%d"),
                                                             "time": vienna(start).strftime("%H:%M")})})
            tests = []
            for e in self.tests:
                show = self.find(e, shows)
                lengths = [self.library.saved.get(f"{area}:{e['id']}", {}).get("file_seconds") for area in ("live", "years")]
                tests.append({"id": e["id"], "name": show.name if show else e["name"], "live": lengths[0], "download": lengths[1],
                              "over": (show.end if show else parse_time(e["start"])) <= now,
                              "day": vienna(parse_time(e["start"])).strftime("%Y%m%d"),
                              "time": vienna(parse_time(e["start"])).strftime("%H:%M")})
            return {"tests": sorted(tests, key=lambda x: (x["day"], x["time"])), "series": sorted(series, key=lambda x: fold(x["name"])),
                    "episodes": sorted(episodes, key=lambda x: (x["day"], x["time"]))}


# ---------- live recording ----------

def overlap(spans, start, end):
    """Seconds between start and end that are covered by the spans."""
    covered, done = 0, start
    for a, b in sorted(spans):
        a, b = max(a, done), min(b, end)
        if b > a:
            covered, done = covered + b - a, b
    return covered


def capture(path, spans, until, stopped, progress=lambda: None):
    """Append the live stream to path until the time until() gives. Opens it again whenever it breaks off.

    spans collects [first, last] times with sound. Returns the last problem, or "".
    """
    problem = ""
    with path.open("ab") as out:
        while time.time() < until() and not stopped():
            span = None
            try:
                with open_url(LIVE, STALL) as response:
                    kind = response.headers.get_content_type()
                    if not kind.startswith("audio/"):
                        raise EOFError(f"ORF sent {kind} instead of audio")
                    while time.time() < until() and not stopped():
                        block = response.read1(1 << 14)
                        now = time.time()
                        if not block:
                            raise EOFError("the live stream ended")
                        if span and now - span[1] > STALL:
                            raise EOFError("the computer was asleep")
                        if not span:
                            span = [now, now]
                            spans.append(span)
                        span[1] = now
                        out.write(block)
                        progress()
            except (urllib.error.URLError, OSError, EOFError, http.client.HTTPException) as error:
                if getattr(error, "errno", None) in (13, 28, 30):
                    raise                       # the disk is full or not writable
                if explain(error) != problem:
                    print(f"live stream: {explain(error)}; opening it again")
                problem = explain(error)
                pause = time.time() + RECONNECT
                while time.time() < min(pause, until()) and not stopped():
                    time.sleep(0.1)
    return problem


class Recorder:
    """Records followed shows that ORF does not offer for download, and any show as a test."""

    def __init__(self, programme, follows, downloads):
        self.programme, self.follows, self.downloads = programme, follows, downloads
        self.library = downloads.library
        self.awake = None
        self.test = {"state": "", "text": ""}

    def shows(self):
        return [s for day in self.programme.all_days().values() for s in day]

    def run(self):
        while not self.downloads.stopping:
            try:
                self.check()
            except Exception as error:          # one bad round must not end the recording service
                print(f"recording: {explain(error)}")
            time.sleep(RECORD_EVERY)

    def check(self):
        now, jobs = time.time(), self.downloads.jobs
        shows = self.shows()
        soon = False
        for show, area in ([(s, "years") for s in self.follows.wanted(shows) if not s.offered]
                           + [(s, "live") for s in self.follows.tested(shows)]):
            key = f"{area}:{show.id}"
            job = jobs.get(key)
            if key in self.library.saved or (job and job["state"] == "recording"):
                continue
            start, end = show.planned.timestamp(), show.end.timestamp()
            soon = soon or now < end and start - now < KEEP_AWAKE
            if start - LEAD <= now < end and not (job and now - job["ended"] < 60):
                self.begin(show, area)
        self.keep_awake(soon or self.busy())
        # Left over from a run that was stopped in the middle of a show that has ended by now.
        known = {s.id: s for s in shows}
        for key in list(self.follows.open):
            show, job = known.get(key.split(":")[1]), jobs.get(key)
            if show and show.end.timestamp() + TAIL < now and not (job and job["state"] == "recording"):
                self.finish_old(show, key)

    def busy(self):
        return any(j["state"] == "recording" for j in list(self.downloads.jobs.values()))

    def begin(self, show, area):
        key = f"{area}:{show.id}"
        job = {"key": key, "show": show, "area": area, "state": "recording", "done": 0, "started": time.time(),
               "error": "", "cancel": False, "ended": 0}
        with self.downloads.lock:
            self.downloads.jobs[key] = job
        threading.Thread(target=self.work, args=(job,), daemon=True).start()

    def open_part(self, show, key):
        """Path and spans of the unfinished recording: the one from before a restart, or a new one."""
        with self.follows.lock:
            old = self.follows.open.get(key)
            if old and (self.library.root / old["file"]).is_file():
                return self.library.root / old["file"], self.old_spans(old)
            path = self.library.reserve(show, key.split(":")[0])
            self.library.release(path)
            part = path.with_name(f"{path.name}.{show.id}.rec")
            part.parent.mkdir(parents=True, exist_ok=True)
            part.write_bytes(id3_tag(show))
            spans = []
            self.follows.open[key] = {"file": part.relative_to(self.library.root).as_posix(), "spans": spans}
            self.follows.save()
            return part, spans

    def old_spans(self, entry):
        """After a crash the end of the last span is missing; the file's own time tells it."""
        spans = entry["spans"]
        if spans:
            spans[-1][1] = max(spans[-1][1], (self.library.root / entry["file"]).stat().st_mtime)
        return spans

    def work(self, job):
        show, key = job["show"], job["key"]
        try:
            part, spans = self.open_part(show, key)
            print(f"recording live: {show.name}")
            count = [len(spans)]

            def until():
                # ORF moves the end while a show is on air, so look at the newest programme.
                current = self.programme.shows.get(show.id, show)
                return max(show.end, current.end).timestamp() + TAIL

            def progress():
                first = show.planned.timestamp() - LEAD
                job["done"] = max(0, min(0.99, (time.time() - first) / (until() - first)))
                if len(spans) != count[0]:
                    count[0] = len(spans)
                    with self.follows.lock:
                        self.follows.save()
            problem = capture(part, spans, until, lambda: job["cancel"] or self.downloads.stopping, progress)
            with self.follows.lock:
                self.follows.save()
            if job["cancel"]:
                self.drop(key, part)
                with self.follows.lock:
                    if job["area"] == "live":
                        self.follows.tests = [e for e in self.follows.tests if e["id"] != show.id]
                    else:
                        self.follows.skipped.append(show.id)
                    self.follows.save()
                raise Cancelled
            if self.downloads.stopping and time.time() < until():
                raise Cancelled                 # goes on, or is finished, at the next start
            self.finish(self.programme.shows.get(show.id, show), key, part, spans, problem)
            job["state"] = "saved"
        except Cancelled:
            job["state"] = "cancelled"
        except Exception as error:
            job["state"], job["error"] = "failed", explain(error)
            print(f"FAILED  {show.name}: {job['error']}")
        finally:
            job["ended"] = time.time()

    def drop(self, key, part):
        part.unlink(missing_ok=True)
        with self.follows.lock:
            self.follows.open.pop(key, None)
            self.follows.save()

    def finish(self, show, key, part, spans, problem=""):
        seconds = mp3_seconds(part)
        if not spans or seconds < SHORTEST:
            self.drop(key, part)
            raise EOFError("nothing could be recorded" + (f": {problem}" if problem else ""))
        length = show.seconds
        heard = overlap(spans, show.start.timestamp(), show.end.timestamp())
        # Less sound in the file than time on the stream means that some of it got lost on the way.
        lost = max(0, sum(b - a for a, b in spans) - seconds - 30)
        missing = min(length, max(0, length - heard) + lost)
        target = self.library.reserve(show, key.split(":")[0])
        try:
            part.replace(target)
        finally:
            self.library.release(target)
        os.utime(target, (show.planned.timestamp(),) * 2)
        self.library.add(key, show, target, seconds, recorded=True, missing_seconds=round(missing))
        with self.follows.lock:
            self.follows.open.pop(key, None)
            self.follows.save()
        print(f"recorded {target.relative_to(self.library.root)}"
              + (f" (about {missing / 60:.0f} min missing)" if missing >= 30 else ""))

    def finish_old(self, show, key):
        entry = self.follows.open[key]
        part = self.library.root / entry["file"]
        if not part.is_file():
            with self.follows.lock:
                self.follows.open.pop(key)
                self.follows.save()
            return
        self.finish(show, key, part, self.old_spans(entry))

    def keep_awake(self, on):
        if sys.platform != "darwin":
            return
        if on and (self.awake is None or self.awake.poll() is not None):
            self.awake = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
        elif not on and self.awake:
            self.awake.terminate()
            self.awake.wait()
            self.awake = None

    def cancel(self, number, area="years"):
        job = self.downloads.jobs.get(f"{area}:{number}")
        if job and job["state"] == "recording":
            job["cancel"] = True

    def start_test(self, length=60):
        if self.test["state"] != "running":
            self.test = {"state": "running", "text": "Recording for a minute …"}
            threading.Thread(target=self.run_test, args=(length,), daemon=True).start()

    def run_test(self, length):
        path, spans = self.library.root / TEST_FILE, []
        try:
            path.unlink(missing_ok=True)
            stop = time.time() + length
            problem = capture(path, spans, lambda: stop, lambda: self.downloads.stopping)
            seconds = mp3_seconds(path)
            if seconds < length * 0.8 or problem:
                raise EOFError(f"{problem or 'the sound is too short'}; {seconds:.0f} seconds arrived")
            self.test = {"state": "ok", "text": f"It works. The minute is saved as {TEST_FILE}."}
        except Exception as error:
            self.test = {"state": "failed", "text": f"Recording failed: {explain(error)}"}


# ---------- network access ----------

class Network:
    """Who may open the page from other computers. Off at first; kept in drs-network.json in the target folder."""

    def __init__(self, root):
        self.file = root / "drs-network.json"
        data = read_json(self.file) or {}
        self.on = data.get("on") is True
        self.allow = []
        for entry in data.get("allow", []):
            try:
                self.allow.append(self.parse(entry))
            except ValueError as error:
                print(f"network: {error}")
        self.on = self.on and bool(self.allow)
        self.refused = []           # newest last, for the page
        self.changed = False        # the server has to listen on another address

    @staticmethod
    def parse(text):
        """An address or a range of the home network. Everything else would open the page to strangers."""
        try:
            found = ipaddress.ip_network(str(text).strip(), strict=False)
        except ValueError:
            raise ValueError(f"“{text}” is not an address like 192.168.1.20 or a range like 192.168.1.0/24") from None
        if found.version != 4 or not any(found.subnet_of(ipaddress.ip_network(n)) for n in HOME_NETWORKS):
            raise ValueError(f"“{text}” is not an address of a home network")
        return found

    def set(self, on, allow):
        allow = [self.parse(a) for a in allow if str(a).strip()]
        if on and not allow:
            raise ValueError("Enter at least one address that may connect")
        self.changed = self.changed or on != self.on
        self.on, self.allow = on, allow
        self.refused = [a for a in self.refused if not self.entry(a)]
        write_json(self.file, {"on": on, "allow": [self.show(a) for a in allow]})

    @staticmethod
    def show(entry):
        return str(entry.network_address if entry.prefixlen == 32 else entry)

    def entry(self, address):
        """The narrowest entry that lets this address in, or None."""
        ip = ipaddress.ip_address(address)
        return max((a for a in self.allow if ip in a), key=lambda a: a.prefixlen, default=None)

    def refuse(self, address):
        if address not in self.refused:
            self.refused = [*self.refused, address][-5:]
            print(f"refused a connection from {address}")

    @staticmethod
    def own_address():
        """This computer's address in the network. Nothing is sent."""
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            try:
                probe.connect(("192.0.2.1", 9))
                return probe.getsockname()[0]
            except OSError:
                return ""

    def view(self, port):
        own = self.own_address()
        return {"on": self.on, "allow": [self.show(a) for a in self.allow], "refused": self.refused[::-1],
                "address": f"http://{own}:{port}" if own else ""}


# ---------- web page ----------

class App:
    def __init__(self, root):
        self.token = secrets.token_urlsafe(16)
        # Read once, so that a program still running after an update keeps the page that belongs to it.
        self.page = (HERE / "page.html").read_text(encoding="utf-8").replace(
            "__TOKEN__", self.token).replace("__BUILD__", BUILD)
        self.programme = Programme()
        self.sending = []               # files on their way to a player
        self.library = Library(root)
        # The list belongs to the user, so it lives with the downloads; exclude.txt is only what it starts with.
        excludes = root / "drs-excludes.txt"
        if not excludes.exists() and (HERE / "exclude.txt").exists():
            shutil.copyfile(HERE / "exclude.txt", excludes)
        self.excludes = Excludes(excludes)
        self.downloads = Downloads(self.library)
        self.follows = Follows(self.programme, self.downloads)
        self.recorder = Recorder(self.programme, self.follows, self.downloads)
        self.network = Network(root)
        if os.environ.get("DRS_SHARE", "").strip():
            self.library.share = Share(self.library, os.environ["DRS_SHARE"], os.environ.get("DRS_SHARE_LOGIN", ""))

    def start(self):
        if self.library.share:
            threading.Thread(target=self.library.share.run, daemon=True).start()
        threading.Thread(target=self.follows.run, daemon=True).start()
        threading.Thread(target=self.recorder.run, daemon=True).start()

    def listing(self, force):
        feed = self.programme.load(force)
        if force:
            self.follows.force = True
            self.follows.wake.set()
        today = max(feed)
        far = (datetime.strptime(today, "%Y%m%d") + timedelta(days=DAYS_AHEAD)).strftime("%Y%m%d")
        entries = [(e, fold(e)) for e in self.excludes.entries()]
        result = []
        for day, shows in sorted(self.programme.all_days().items()):
            rows = []
            for s in shows:
                if s.state() == "gone" or (day > far and s.offered):
                    continue                    # of the far days the page only needs the live-only shows
                name, follow = fold(f"{s.series} {s.title}"), self.follows.mark(s)
                hidden = next((e for e, f in entries if f in name), None)
                rows.append({"id": s.id, "time": s.slot, "series": s.series, "label": s.label,
                             "title": s.title, "name": s.name, "text": s.text, "seconds": round(s.seconds),
                             "state": s.state(), "until": s.expires and s.expires.isoformat(), "offered": s.offered, "follow": follow,
                             "hiddenBy": None if follow["series"] or follow["episode"] else hidden})
            if not rows:
                continue
            result.append({"day": day, "ahead": day > today, "far": day > far, "shows": rows})
        return {"days": result, "today": today, "lastDay": max(d for d, shows in self.programme.all_days().items() if shows), "folder": str(self.library.root), "mbPerMinute": MB_PER_MINUTE,
                "follows": self.follows.view()}

    def status(self):
        with self.library.lock:
            saved = {k: v["file"] for k, v in self.library.saved.items()}
            recorded = {k: v["missing_seconds"] for k, v in self.library.saved.items() if v.get("recorded")}
            shared = {k: v["share"] for k, v in self.library.saved.items() if "share" in v}
            # TEMPORARY speed factor: playing time divided by download time of the attempt that worked
            speed = {k: [v["file_seconds"] / v["download_seconds"], v["attempts"]]
                     for k, v in self.library.saved.items() if v.get("download_seconds")}
        there = {k: f for k, f in saved.items() if (self.library.root / f).is_file()}
        deleted, saved = [k for k in saved if k not in there], there
        # The page loads the list again when "version" changes.
        version = f"{self.programme.loaded}/{len(self.programme.others)}/" \
                  f"{max((t for _, t in list(self.programme.others.values())), default=0)}"
        share = self.library.share
        return {"shared": shared, "share": share and {"address": share.address, "problem": share.problem},
                "jobs": self.downloads.view(), "speed": speed, "saved": saved, "deleted": deleted, "recorded": recorded,
                "test": self.recorder.test, "build": BUILD, "version": version,
                "busy": self.programme.busy or self.follows.force, "problem": self.programme.problem, "free": shutil.disk_usage(self.library.root).free}

    def download(self, data):
        area = "clone" if data.get("area") == "clone" else "years"
        shows = [self.programme.shows.get(str(i)) for i in data.get("ids", [])]
        return {"added": sum(self.downloads.add(s, area) for s in shows if s and s.state() == "ready")}

    def busy(self):
        return (any(j["state"] in ("waiting", "loading", "recording") for j in self.downloads.view().values())
                or self.recorder.test["state"] == "running")

    def follow(self, data):
        show = self.programme.shows.get(str(data["id"]))
        if not show:
            raise ValueError("this show is no longer in the list; reload it")
        if data["kind"] == "test":
            if show.state() != "later":
                raise ValueError("this show is already over")
            self.follows.pick(show, True)       # the download to compare with
            self.follows.add("test", show)
        else:
            self.follows.add("episode" if data["kind"] == "episode" else "series", show)

    def pick(self, data):
        show = self.programme.shows.get(str(data["id"]))
        if not show:
            raise ValueError("this show is no longer in the list; reload it")
        self.follows.pick(show, bool(data["on"]))

    def open_folder(self):
        root = str(self.library.root)
        if sys.platform == "darwin":
            subprocess.Popen(["open", root])
        elif os.name == "nt":
            os.startfile(root)
        else:
            subprocess.Popen(["xdg-open", root])


def handler_for(app, port):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    forwarded = ("Cf-Ray", "Cf-Connecting-Ip", "X-Forwarded-For", "Forwarded")

    class Handler(BaseHTTPRequestHandler):
        timeout = 30            # seconds for a silent connection
        def log_message(self, *args):
            pass

        def send(self, code, body, kind="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            if len(data) > 5000 and "gzip" in self.headers.get("Accept-Encoding", ""):
                data = gzip.compress(data, 3)
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def local(self):
            """Is the page open on this very computer, and not through a tunnel that runs here?"""
            return self.client_address[0] == "127.0.0.1" and not any(h in self.headers for h in forwarded)

        def allowed(self, need_token):
            address, host = self.client_address[0], self.headers.get("Host", "")
            ok = host in hosts
            if address != "127.0.0.1":
                entry = app.network.on and app.network.entry(address)
                if not entry:
                    app.network.refuse(address)
                    self.send(403, {"error": f"{address} may not connect. Allow it on the downloader's own computer, under Settings."})
                    return False
                # Only this page may talk to the program, not a website that points its name at this computer.
                # A single allowed address, such as a tunnel, may use any name.
                ok = ok or entry.prefixlen == 32 or re.fullmatch(rf"[\d.]+:{port}", host) is not None
            if need_token:
                ok = ok and secrets.compare_digest(self.headers.get("X-DRS-Token", ""), app.token)
            if not ok:
                self.send(403, {"error": "not allowed; reload the page"})
            return ok

        def do_GET(self):
            url = urllib.parse.urlsplit(self.path)
            if url.path == "/":
                if self.allowed(False):
                    self.send(200, app.page.replace("__LOCAL__", "yes" if self.local() else "no"), "text/html")
            elif url.path == "/api/shows":
                if self.allowed(True):
                    self.answer(lambda: app.listing("force" in url.query))
            elif url.path == "/file":           # no token: a player can't send one, and other websites can't read the answer
                if self.allowed(False):
                    self.send_file(dict(urllib.parse.parse_qsl(url.query)))
            elif url.path == "/api/saved":
                if self.allowed(True):
                    self.answer(app.library.listing)
            elif url.path == "/api/status":
                if self.allowed(True):
                    self.answer(app.status)
            elif url.path == "/api/network":
                if self.allowed(True) and self.only_local():
                    self.answer(lambda: app.network.view(port))
            else:
                self.send(404, {"error": "not found"})

        def send_file(self, query):
            """Send a saved show, or the part of it that a player asks for when somebody jumps ahead."""
            path = app.library.playable(query.get("key", ""))
            if not path:
                return self.send(404, {"error": "This file is not there any more."})
            size = path.stat().st_size
            first, last, wanted = 0, size - 1, re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
            if wanted and any(wanted.groups()):
                if wanted[1]:
                    first, last = int(wanted[1]), min(int(wanted[2] or last), last)
                else:
                    first = max(0, size - int(wanted[2]))
                if first > last:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    return self.end_headers()
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
            else:
                self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(last - first + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Cache-Control", "private, no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            kind = "attachment" if "save" in query else "inline"
            self.send_header("Content-Disposition", f"{kind}; filename*=UTF-8''{urllib.parse.quote(path.name, safe='')}")
            self.end_headers()
            self.connection.settimeout(PLAYER_WAIT)
            app.sending.append(path)
            try:
                with path.open("rb") as file:
                    file.seek(first)
                    left = last - first + 1
                    while left > 0:
                        block = file.read(min(65536, left))
                        if not block:
                            break
                        self.wfile.write(block)
                        left -= len(block)
            except OSError:                     # the player was closed, or has been paused for long
                self.close_connection = True
            finally:
                app.sending.remove(path)

        def only_local(self):
            if not self.local():
                self.send(400, {"error": "Network access can only be changed on the downloader's own computer."})
            return self.local()

        def set_network(self, data):
            app.network.set(bool(data["on"]), list(data["allow"]))
            if app.network.changed:             # listen again on the other address, after this answer is out
                threading.Timer(0.3, self.server.shutdown).start()
            return app.network.view(port)

        def do_POST(self):
            if not self.allowed(True):
                return
            actions = {"/api/download": app.download,
                       "/api/cancel": lambda d: app.downloads.cancel(),
                       "/api/hide": lambda d: app.excludes.add(str(d["entry"])),
                       "/api/unhide": lambda d: app.excludes.remove(str(d["entry"])),
                       "/api/follow": app.follow,
                       "/api/pick": app.pick,
                       "/api/delete": lambda d: app.library.delete([str(k) for k in d["keys"]]),
                       "/api/unfollow": lambda d: app.follows.remove(d["kind"], str(d["which"])),
                       "/api/stop": lambda d: app.recorder.cancel(str(d["id"]), "live" if d.get("area") == "live" else "years"),
                       "/api/test": lambda d: app.recorder.start_test(),
                       "/api/slot": lambda d: app.follows.set_slot(str(d["name"]), str(d["slot"]), bool(d["on"])),
                       "/api/network": self.set_network,
                       "/api/open": lambda d: app.open_folder()}
            action = actions.get(self.path)
            if not action:
                return self.send(404, {"error": "not found"})
            if self.path in ("/api/network", "/api/open") and not self.only_local():
                return None
            length = int(self.headers.get("Content-Length") or 0)
            if length > 1_000_000:
                return self.send(413, {"error": "too much data"})
            data = json.loads(self.rfile.read(length) or b"{}")
            self.answer(lambda: action(data) or {})

        def answer(self, make):
            try:
                self.send(200, make())
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as error:
                self.send(502, {"error": explain(error)})

    return Handler


def running_status(port):
    """What a downloader that already listens on this port says about itself, or None if it is something else."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    address = f"http://127.0.0.1:{port}"
    try:
        with opener.open(address + "/", timeout=5) as answer:
            page = answer.read().decode("utf-8", "replace")
        token = re.search(r'\bTOKEN = "([^"]+)"', page)
        if "<title>DRS downloader</title>" not in page or not token:
            return None
        with opener.open(urllib.request.Request(address + "/api/status", headers={"X-DRS-Token": token[1]}), timeout=5) as answer:
            return json.load(answer)
    except (OSError, ValueError, http.client.HTTPException):
        return None


def listener(port):
    """Process number of the downloader that listens on this port (Mac and Linux), or None."""
    def output(*command):
        try:
            return subprocess.run(command, capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    for pid in output(lsof, "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN").split():
        if "drs_downloader.py" in output("ps", "-o", "command=", "-p", pid):
            return int(pid)
    return None


def stop_old(port):
    """Stop an older downloader on this port, so that a start after an update really runs the new version.

    Returns "stopped", "same" if it is this very version, or "" if it stays.
    """
    status = running_status(port)
    if status is None:
        return ""
    if status.get("build") == BUILD:
        return "same"
    pid = listener(port)
    if not pid:
        return ""
    jobs = [j["state"] for j in status.get("jobs", {}).values()]
    busy = sum(state in ("loading", "waiting", "recording") for state in jobs)
    if busy:
        print(f"An older version of the downloader is still running, with {busy} unfinished download(s) or recording(s).")
        try:
            answer = input("Stop it and start the new version? Unfinished downloads have to be picked again. [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes", "j", "ja"):
            return ""
    print("Stopping the older version ...")
    for sign, seconds in ((signal.SIGINT, 15), (signal.SIGTERM, 5)):
        try:
            os.kill(pid, sign)
        except ProcessLookupError:
            return "stopped"
        until = time.time() + seconds
        while time.time() < until:
            if listener(port) != pid:
                return "stopped"
            time.sleep(0.3)
    return ""


def pull():
    """Fetch a new version if this folder is a clone of the downloader branch. Returns a problem, or ""."""
    def git(*command):
        return subprocess.run(["git", "-C", str(HERE), *command], capture_output=True, text=True, timeout=120,
                              stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if not (HERE / ".git").exists():
        return ""
    try:
        if git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip() != BRANCH:
            return ""                           # somebody works here; leave it alone
        if git("status", "--porcelain", "--untracked-files=no").stdout.strip():
            return "files in this folder were changed by hand, so new versions are not fetched"
        result = git("pull", "--ff-only", "--quiet")
        return (result.stderr.strip().splitlines() or ["git failed"])[-1] if result.returncode else ""
    except (OSError, subprocess.SubprocessError) as error:
        return explain(error)


def new_version():
    """Number of a changed and working version in this folder, or None."""
    try:
        found = build_number()
        if found == BUILD:
            return None
        ok = subprocess.run([sys.executable, str(HERE / "drs_downloader.py"), "--check"], capture_output=True,
                            text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None                             # for example while the files are being replaced
    return found if ok.returncode == 0 and ok.stdout.strip() == found else None


def watch_for_update(app, every=5):
    """Restart by itself after an update, but never in the middle of a download or a recording."""
    seen, told, pulled, problem = None, False, 0, ""
    while not app.downloads.stopping:
        time.sleep(every)
        if time.time() - pulled > PULL_EVERY:
            pulled, before = time.time(), problem
            problem = pull()
            if problem and problem != before:
                print(f"update: {problem}")
        found = new_version()
        if found and found == seen:             # unchanged for one round, so the copying is over
            if not app.busy() and not app.sending:
                print("A new version is in the folder. Restarting ...", flush=True)
                app.recorder.keep_awake(False)
                rest = [a for a in sys.argv[1:] if a != "--no-browser"]
                os.execv(sys.executable, [sys.executable, str(HERE / "drs_downloader.py"), *rest, "--no-browser"])
            if not told:
                print("A new version is in the folder. It starts when downloads, recordings and playing are finished.")
                told = True
        seen = found


def listen(port, network, tries=1):
    """A server for this computer only, or for the network too."""
    for left in reversed(range(tries)):
        try:
            return ThreadingHTTPServer(("0.0.0.0" if network else "127.0.0.1", port), BaseHTTPRequestHandler)
        except OSError:
            if not left:
                raise
            time.sleep(0.3)


def answers(port):
    # A Mac lets two programs share a port if one listens on 127.0.0.1 and the other on all addresses.
    try:
        socket.create_connection(("127.0.0.1", port), timeout=2).close()
        return True
    except OSError:
        return False


def main():
    parser = argparse.ArgumentParser(description="Pick Ö1 shows in the browser and save them as MP3.")
    parser.add_argument("--folder", type=Path, default=Path.home() / "Music" / "DRS-Test", help="where to save")
    parser.add_argument("--port", type=int, default=8020)
    parser.add_argument("--no-browser", action="store_true", help="do not open the page")
    parser.add_argument("--check", action="store_true", help="only print the version number")
    parser.add_argument("--check-share", action="store_true", help="only try to write to the share in DRS_SHARE")
    args = parser.parse_args()
    if args.check_share:
        try:
            problem = Share(argparse.Namespace(root=HERE), os.environ.get("DRS_SHARE", ""), os.environ.get("DRS_SHARE_LOGIN", "")).probe()
        except (OSError, ValueError) as error:
            problem = str(error)
        print(problem or "The share works.")
        return 1 if problem else 0
    if args.check:
        print(BUILD)
        return 0
    address = f"http://127.0.0.1:{args.port}/"
    # Take the port first, so a second start never touches the running one's files.
    server, found = None, ""
    for _ in range(2):
        try:
            if answers(args.port):
                raise OSError("in use")
            server = listen(args.port, False)
            break
        except OSError:
            found = found or stop_old(args.port)
            if found != "stopped":
                break
    if found == "same":
        print(f"This version is already running in another window: {address}")
        if not args.no_browser:
            webbrowser.open(address)
        return 0
    if not server:
        print(f"NOT STARTED: port {args.port} is in use, so the downloader is probably still running in another window.\n"
              f"To use that one, open {address}\n"
              f"To restart it, for example after an update, press Ctrl+C in that window first, then start again here.\n"
              f"If it is another program, choose another port, for example: --port {args.port + 1}")
        return 1
    app = App(args.folder.expanduser().resolve())
    if app.network.on:
        server.server_close()
        server = listen(args.port, True, 10)
    server.RequestHandlerClass = handler_for(app, args.port)
    app.start()
    if os.name == "posix":
        threading.Thread(target=watch_for_update, args=(app,), daemon=True).start()
    print(f"DRS downloader: {address}\nSaving to:      {app.library.root}\nFollowed shows download while this window is open. Stop with Ctrl+C.\n")
    if app.network.on:
        print(f"Open to the network for: {', '.join(app.network.show(a) for a in app.network.allow)}\n")
    if not args.no_browser:
        threading.Timer(0.5, webbrowser.open, [address]).start()
    try:
        while True:
            server.serve_forever(0.1)
            # It returns only when network access was switched on or off. Downloads go on meanwhile.
            app.network.changed = False
            server.server_close()
            server = listen(args.port, app.network.on, 20)
            server.RequestHandlerClass = handler_for(app, args.port)
            print(f"network access is now {'on' if app.network.on else 'off'}")
    except KeyboardInterrupt:
        print("\nStopping ...")
        app.downloads.stopping = True
        deadline = time.time() + 10
        while time.time() < deadline and any(j["state"] in ("loading", "recording") for j in app.downloads.view().values()):
            time.sleep(0.2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
