#!/usr/bin/env python3
"""
sysdash - tiny system dashboard backend for a single Linux server.

* Standard library only (Python 3.8+). Reads /proc and /sys directly.
* Samples CPU, memory, swap, network, disk I/O and disk space every 3 seconds
  and keeps the last 24 hours in memory, saved to disk so restarts don't lose it.
* Scans a filesystem (default "/") into a pruned size tree for a treemap.
* Serves the dashboard page and a small JSON API. Meant to sit behind Apache
  (reverse proxy + auth) and listen on 127.0.0.1 only.
"""

import argparse
import gzip
import hashlib
import json
import math
import os
import signal
import socket
import stat
import sys
import threading
import time
from array import array
from bisect import bisect_left
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "1.1.0"

FIELDS = [
    "t",          # unix time of sample
    "cpu",        # % busy (100 - idle - iowait)
    "cpu_user",   # % user + nice
    "cpu_sys",    # % system + irq + softirq
    "cpu_iowait", # % iowait
    "cpu_steal",  # % steal (hypervisor took it - watch this on Lightsail burst instances)
    "mem_used",   # bytes, total - free - buffers/cache
    "mem_cache",  # bytes, buffers + page cache + reclaimable slab
    "mem_avail",  # bytes, MemAvailable
    "swap_used",  # bytes
    "net_rx",     # bytes/s received
    "net_tx",     # bytes/s sent
    "disk_read",  # bytes/s
    "disk_write", # bytes/s
    "disk_busy",  # % of time the busiest disk had I/O in flight
    "disk_used",  # bytes used on the scanned filesystem
    "load1",      # 1-minute load average
]

# Fields that spike. Averaged history also carries each bucket's highest sample
# for these, as "<name>_max", so a short spike still shows on the long ranges.
PEAK_FIELDS = ("cpu", "net_rx", "net_tx", "disk_read", "disk_write", "disk_busy")


def log(*args):
    """Print a line to stderr, which systemd puts in the journal."""
    print(*args, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# /proc readers
# --------------------------------------------------------------------------- #

def read_file(path):
    """Return the whole text of a file."""
    with open(path, "r") as f:
        return f.read()


def read_cpu():
    """Return the 8 cumulative CPU counters (in ticks) from the total line of /proc/stat."""
    line = read_file("/proc/stat").split("\n", 1)[0].split()
    v = [int(x) for x in line[1:9]]  # user nice system idle iowait irq softirq steal
    while len(v) < 8:
        v.append(0)
    return v


def read_meminfo():
    """Return /proc/meminfo as {name: bytes}."""
    out = {}
    for line in read_file("/proc/meminfo").splitlines():
        k, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            out[k] = int(parts[0]) * 1024
    return out


def default_ifaces():
    """Return the names of the interfaces that carry a default route (IPv4 or IPv6)."""
    names = set()
    try:
        for line in read_file("/proc/net/route").splitlines()[1:]:
            p = line.split()  # iface dest gateway flags refcnt use metric mask ...
            if len(p) > 7 and p[1] == "00000000" and p[7] == "00000000":
                names.add(p[0])
    except OSError:
        pass
    try:
        for line in read_file("/proc/net/ipv6_route").splitlines():
            p = line.split()  # dest dest_prefix_len ... iface
            if len(p) > 9 and p[0] == "0" * 32 and p[1] == "00" and p[9] != "lo":
                names.add(p[9])
    except OSError:
        pass
    return names


def read_net(ifaces):
    """Return total (bytes received, bytes sent) since boot, over `ifaces` or all but lo."""
    rx = tx = 0
    for line in read_file("/proc/net/dev").splitlines()[2:]:
        name, _, rest = line.partition(":")
        name = name.strip()
        if ifaces:
            if name not in ifaces:
                continue
        elif name == "lo":
            continue
        p = rest.split()
        rx += int(p[0])
        tx += int(p[8])
    return rx, tx


def disk_devices():
    """Return the names of the physical disks, skipping loop, RAM and mapped devices."""
    devs = []
    try:
        for name in os.listdir("/sys/block"):
            if name.startswith(("loop", "ram", "zram", "sr", "fd", "dm-", "md")):
                continue
            devs.append(name)
    except OSError:
        pass
    return set(devs)


def read_disks(devs):
    """Return {dev: (sectors_read, sectors_written, io_ticks_ms)}."""
    out = {}
    for line in read_file("/proc/diskstats").splitlines():
        p = line.split()
        if len(p) < 13 or p[2] not in devs:
            continue
        out[p[2]] = (int(p[5]), int(p[9]), int(p[12]))
    return out


def fs_usage(path):
    """Return total, used and available bytes, and % used, of the filesystem holding `path`."""
    s = os.statvfs(path)
    total = s.f_blocks * s.f_frsize
    free = s.f_bfree * s.f_frsize
    avail = s.f_bavail * s.f_frsize
    used = total - free
    return {"total": total, "used": used, "avail": avail,
            "pct": 100.0 * used / (used + avail) if used + avail else 0.0}


def uptime_seconds():
    """Return the seconds since boot."""
    return float(read_file("/proc/uptime").split()[0])


def static_info(scan_root):
    """Collect the facts about this machine that don't change while it is running."""
    u = os.uname()
    info = {"version": VERSION, "kernel": u.release, "arch": u.machine, "os": u.sysname,
            "cpu_count": os.cpu_count() or 1, "cpu_model": "", "disk_root": scan_root}
    try:
        for line in read_file("/etc/os-release").splitlines():
            if line.startswith("PRETTY_NAME="):
                info["os"] = line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    try:
        for line in read_file("/proc/cpuinfo").splitlines():
            if line.startswith("model name"):
                info["cpu_model"] = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    return info


# --------------------------------------------------------------------------- #
# History (one array('d') per field keeps memory small and sums fast)
# --------------------------------------------------------------------------- #

def round_column(name, values):
    """Round one field's values so the JSON stays small."""
    if name == "t":
        return [round(v, 1) for v in values]
    if name.startswith(("cpu", "disk_busy", "load")):
        return [round(v, 2) for v in values]
    return [int(v) for v in values]


class History:
    """Thread-safe store of the newest `capacity` samples, oldest first."""

    TRIM = 512  # old samples are dropped this many at a time, which is cheaper than one by one

    def __init__(self, capacity):
        """Start empty; at most `capacity` samples (plus TRIM) are kept."""
        self.cap = capacity
        self.cols = [array("d") for _ in FIELDS]
        self.lock = threading.Lock()       # guards cols
        self.save_lock = threading.Lock()  # one save at a time

    def append(self, row):
        """Add one sample, dropping the oldest ones once there are too many."""
        with self.lock:
            times = self.cols[0]
            if times and row[0] <= times[-1]:
                # The clock was set back. Forget the samples from the "future" so
                # times stay in order and recording carries on right away.
                keep = bisect_left(times, row[0])
                for c in self.cols:
                    del c[keep:]
            for c, v in zip(self.cols, row):
                c.append(v)
            if len(times) >= self.cap + self.TRIM:
                for c in self.cols:
                    del c[:-self.cap]

    def latest(self):
        """Return the newest sample as {field: value}, or None if there is none yet."""
        with self.lock:
            if not self.cols[0]:
                return None
            return {name: c[-1] for name, c in zip(FIELDS, self.cols)}

    def query(self, since, bucket=0):
        """Return {field: [values]} from time `since` on.

        bucket=0 returns every sample. Otherwise samples are averaged into
        clock-aligned buckets of that many seconds, with "_max" columns added.
        """
        with self.lock:  # copy what is needed, then work on it without blocking the sampler
            first = bisect_left(self.cols[0], since)
            cols = [c[first:] for c in self.cols]
        if not bucket:
            return {name: round_column(name, c) for name, c in zip(FIELDS, cols)}

        times = cols[0]
        starts, spans = [], []
        a = 0
        while a < len(times):
            start = math.floor(times[a] / bucket) * bucket
            b = max(a + 1, bisect_left(times, start + bucket, a))
            starts.append(start)
            spans.append((a, b))
            a = b
        out = {"t": round_column("t", starts)}
        for name, c in zip(FIELDS[1:], cols[1:]):
            parts = [c[a:b] for a, b in spans]
            out[name] = round_column(name, [sum(p) / len(p) for p in parts])
            if name in PEAK_FIELDS:
                out[name + "_max"] = round_column(name, [max(p) for p in parts])
        return out

    def save(self, path):
        """Write all samples to `path`, atomically.

        The file is gzipped: one line of JSON describing the columns, then each
        column's raw doubles.
        """
        with self.save_lock:
            with self.lock:
                count = len(self.cols[0])
                blobs = [c.tobytes() for c in self.cols]
            head = json.dumps({"fields": FIELDS, "count": count, "order": sys.byteorder})
            tmp = path + ".tmp"
            with gzip.open(tmp, "wb", 1) as f:
                f.write(head.encode() + b"\n")
                for blob in blobs:
                    f.write(blob)
            os.replace(tmp, path)

    def load(self, path, retention):
        """Read the samples from the last `retention` seconds; return how many were kept."""
        with gzip.open(path, "rb") as f:
            head = json.loads(f.readline())
            if "rows" in head:  # version 1.0 saved everything as one line of JSON
                saved = dict(zip(head["fields"], zip(*head["rows"])))
            else:
                saved = {}
                for name in head["fields"]:
                    col = array("d")
                    col.frombytes(f.read(8 * head["count"]))
                    if head["order"] != sys.byteorder:
                        col.byteswap()
                    saved[name] = col
        now = time.time()
        times = saved.get("t", ())
        a = bisect_left(times, now - retention)
        b = bisect_left(times, now)
        blank = [0.0] * (b - a)  # for fields the file doesn't have
        cols = [array("d", saved[name][a:b] if name in saved else blank) for name in FIELDS]
        if any(len(c) != b - a for c in cols):
            raise ValueError("columns have different lengths")
        with self.lock:
            self.cols = cols
        return b - a


# --------------------------------------------------------------------------- #
# Sampler
# --------------------------------------------------------------------------- #

class Sampler(threading.Thread):
    """Background thread that records one sample every `interval` seconds."""

    REFRESH = 20  # look for changed network routes and disks every this many samples

    def __init__(self, history, scan_root, interval):
        """Remember where to store samples and take the first counter readings."""
        super().__init__(daemon=True)
        self.h = history
        self.root = scan_root
        self.interval = interval
        self.info = static_info(scan_root)  # replaced, never modified, so readers need no lock
        self.ifaces = default_ifaces()
        self.devs = disk_devices()
        self.prev_cpu = read_cpu()
        self.prev_net = read_net(self.ifaces)
        self.prev_disk = read_disks(self.devs)
        self.prev_mono = time.monotonic()
        self.update_info(read_meminfo(), fs_usage(scan_root))

    def update_info(self, mem, fs):
        """Refresh the parts of `info` that can change, such as swap being added."""
        self.info = dict(self.info, hostname=socket.gethostname(),
                         mem_total=mem.get("MemTotal", 0), swap_total=mem.get("SwapTotal", 0),
                         disk_total=fs["total"], net_ifaces=sorted(self.ifaces) or ["(all)"],
                         disks=sorted(self.devs))

    def run(self):
        """Take a sample at every multiple of `interval` on the clock, forever."""
        step = self.interval
        last = 0
        ticks = 0
        while True:
            now = time.time()
            due = (math.floor(now / step) + 1) * step
            if due == last:  # woke a hair early; don't sample the same moment twice
                due += step
            time.sleep(due - now)
            last = due
            ticks += 1
            try:
                if ticks % self.REFRESH == 0 or not self.ifaces:
                    self.refresh_devices()
                self.h.append(self.sample(round(due, 1)))
            except Exception as e:  # never let the sampler die
                log("sampler error:", repr(e))

    def refresh_devices(self):
        """Pick up network route and disk changes (at boot the route can arrive late)."""
        ifaces = default_ifaces()
        if ifaces != self.ifaces:
            self.ifaces = ifaces
            self.prev_net = read_net(ifaces)
        self.devs = disk_devices()

    def sample(self, t):
        """Turn the change in each kernel counter into rates; return a row of FIELDS."""
        mono = time.monotonic()
        dt = max(mono - self.prev_mono, 0.001)
        self.prev_mono = mono

        cpu = read_cpu()
        d = [max(0, a - b) for a, b in zip(cpu, self.prev_cpu)]
        self.prev_cpu = cpu
        pct = 100.0 / (sum(d) or 1)
        user = pct * (d[0] + d[1])
        system = pct * (d[2] + d[5] + d[6])
        steal = pct * d[7]

        m = read_meminfo()
        free = m.get("MemFree", 0)
        cache = m.get("Buffers", 0) + m.get("Cached", 0) + m.get("SReclaimable", 0)
        used = max(0, m.get("MemTotal", 0) - free - cache)
        swap_used = max(0, m.get("SwapTotal", 0) - m.get("SwapFree", 0))

        net = read_net(self.ifaces)
        net_rx = max(0, net[0] - self.prev_net[0]) / dt
        net_tx = max(0, net[1] - self.prev_net[1]) / dt
        self.prev_net = net

        disks = read_disks(self.devs)
        sectors_read = sectors_written = busy_ms = 0
        for dev, now in disks.items():
            before = self.prev_disk.get(dev)
            if before:
                sectors_read += max(0, now[0] - before[0])
                sectors_written += max(0, now[1] - before[1])
                busy_ms = max(busy_ms, now[2] - before[2])
        self.prev_disk = disks

        fs = fs_usage(self.root)
        self.update_info(m, fs)
        return [
            t, user + system + steal, user, system, pct * d[4], steal,
            used, cache, m.get("MemAvailable", free), swap_used,
            net_rx, net_tx, sectors_read * 512 / dt, sectors_written * 512 / dt,
            min(100.0, busy_ms / (dt * 10.0)),
            fs["used"], os.getloadavg()[0],
        ]


# --------------------------------------------------------------------------- #
# Disk scanner (pruned size tree for the treemap)
# --------------------------------------------------------------------------- #

class Scanner:
    """Measures every file on one filesystem and keeps the result as a pruned size tree."""
    def __init__(self, root, state_dir, max_nodes):
        """Set up the scanner and reload the last finished scan from disk, if there is one."""
        self.root = root
        self.state_path = os.path.join(state_dir, "scan.json.gz") if state_dir else None
        self.max_nodes = max_nodes
        self.result_gz = None  # gzipped JSON bytes of the last finished scan
        self.result_meta = None
        self.running = False
        self.progress = {"files": 0, "bytes": 0, "started": 0}
        self.lock = threading.Lock()
        self.last_attempt = 0
        if self.state_path and os.path.exists(self.state_path):
            try:
                with open(self.state_path, "rb") as f:
                    blob = f.read()
                meta = json.loads(gzip.decompress(blob))["meta"]
                if meta["root"] == root:  # otherwise --root was changed; scan the new one
                    self.result_gz, self.result_meta = blob, meta
            except Exception as e:
                log("ignoring unreadable saved scan:", repr(e))

    def start(self):
        """Start a scan in the background; return False if one is already running."""
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.last_attempt = time.time()
        old = threading.stack_size(64 * 1024 * 1024)  # deep trees recurse deeply
        try:
            threading.Thread(target=self._run, daemon=True).start()
        finally:
            threading.stack_size(old)
        return True

    def status(self):
        """Return whether a scan is running, its progress, and facts about the last result."""
        return {"running": self.running, "progress": self.progress, "last": self.result_meta}

    def _run(self):
        """Thread body: scan the root, then compress, publish and save the result."""
        try:
            # lower this thread's CPU priority (Linux allows per-thread nice)
            try:
                os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 15)
            except (AttributeError, OSError):
                pass
            t0 = time.time()
            self.progress = {"files": 0, "bytes": 0, "started": t0}
            root_st = os.lstat(self.root)
            fs = fs_usage(self.root)
            # items smaller than this are folded into "N smaller items" blocks;
            # keeps the tree to roughly max_nodes nodes whatever the file count
            self.thresh = max(4096, fs["used"] // self.max_nodes)
            self.dev = root_st.st_dev
            self.seen = set()
            self.errors = 0
            size, files, kids = self._scan(self.root)
            size += root_st.st_blocks * 512
            tree = {"n": self.root, "s": size, "f": files, "c": kids}
            meta = {
                "root": self.root, "finished": time.time(),
                "duration": round(time.time() - t0, 1), "files": files,
                "bytes": size, "errors": self.errors, "threshold": self.thresh,
                "fs_total": fs["total"], "fs_used": fs["used"], "fs_avail": fs["avail"],
            }
            blob = gzip.compress(json.dumps({"meta": meta, "tree": tree},
                                            separators=(",", ":")).encode(), 6)
            self.result_gz, self.result_meta = blob, meta
            if self.state_path:
                tmp = self.state_path + ".tmp"
                with open(tmp, "wb") as f:
                    f.write(blob)
                os.replace(tmp, self.state_path)
            log("scan done: %d files, %.1fs, %d unreadable" % (files, meta["duration"], self.errors))
        except Exception as e:
            log("scan error:", repr(e))
        finally:
            self.seen = set()
            self.running = False

    def _scan(self, path):
        """Recursively measure `path`; return (bytes, file count, child nodes)."""
        total = files = own_files = own_bytes = 0
        kids = []
        small_s = small_n = 0  # items too small to show, folded into one block
        try:
            it = os.scandir(path)
        except OSError:
            self.errors += 1
            return 0, 0, []
        with it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    self.errors += 1
                    continue
                if stat.S_ISDIR(st.st_mode):
                    if st.st_dev != self.dev:
                        continue  # other filesystem (/proc, /sys, mounts...)
                    try:
                        s, f, sub = self._scan(e.path)
                    except RecursionError:
                        self.errors += 1
                        continue
                    s += st.st_blocks * 512
                    node = {"n": e.name, "s": s, "f": f, "c": sub} if s >= self.thresh else None
                else:
                    if st.st_nlink > 1:
                        key = st.st_ino if st.st_dev == self.dev else (st.st_dev, st.st_ino)
                        if key in self.seen:  # another name for a file already counted
                            continue
                        self.seen.add(key)
                    s, f = st.st_blocks * 512, 1
                    node = {"n": e.name, "s": s} if s >= self.thresh else None
                    own_files += 1
                    own_bytes += s
                total += s
                files += f
                if node is not None:
                    kids.append(node)
                else:
                    small_s += s
                    small_n += 1
        self.progress["files"] += own_files
        self.progress["bytes"] += own_bytes
        if small_n:
            kids.append({"n": "%d smaller item%s" % (small_n, "" if small_n == 1 else "s"),
                         "s": small_s, "o": 1})
        kids.sort(key=lambda k: -k["s"])
        return total, files, kids


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def number(q, name, default):
    """Return query parameter `name` as a finite float; ValueError if it isn't one."""
    v = float(q.get(name, [default])[0])
    if not math.isfinite(v):
        raise ValueError(name)
    return v


def make_handler(app):
    """Build the HTTP handler class, bound to `app`."""

    class Handler(BaseHTTPRequestHandler):
        """Serves the page and the JSON API."""

        server_version = "sysdash/" + VERSION
        timeout = 30  # seconds before giving up on a stalled client

        def log_message(self, fmt, *args):
            """Silence the default per-request logging; Apache already logs requests."""

        def send_body(self, code, body, ctype="application/json", gz=False, etag=None):
            """Send a complete response, gzipping or unzipping the body to suit the client.

            With an `etag`, the browser may keep a copy, and gets a short 304
            reply instead of the body while that copy is still current.
            """
            if etag and etag in self.headers.get("If-None-Match", ""):
                code, body, gz = 304, b"", False
            accepts_gz = "gzip" in self.headers.get("Accept-Encoding", "")
            if gz and not accepts_gz:
                body, gz = gzip.decompress(body), False
            elif not gz and accepts_gz and len(body) > 1400:
                body, gz = gzip.compress(body, 5), True
            try:
                self.send_response(code)
                if code != 304:
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "private, no-cache" if etag else "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Vary", "Accept-Encoding")
                if etag:
                    self.send_header("ETag", etag)
                if gz:
                    self.send_header("Content-Encoding", "gzip")
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionError, TimeoutError):
                self.close_connection = True  # the browser went away; nothing to do

        def send_json(self, obj, code=200):
            """Send `obj` as compact JSON."""
            self.send_body(code, json.dumps(obj, separators=(",", ":")).encode())

        def history(self, q):
            """Return the history asked for by the range, bucket and since parameters."""
            bucket = number(q, "bucket", 0)
            start = max(number(q, "since", 0), time.time() - number(q, "range", 900))
            if bucket <= app.sampler.interval:
                bucket = 0
            else:
                start = math.floor(start / bucket) * bucket
            return {"bucket": bucket, "data": app.history.query(start, bucket)}

        def live(self, q):
            """Return the current stats, plus history if a range was asked for."""
            out = {"info": dict(app.sampler.info, interval=app.sampler.interval,
                                retention_hours=app.retention_hours),
                   "uptime": uptime_seconds(), "now": time.time(),
                   "sample": app.history.latest(), "fs": fs_usage(app.scanner.root),
                   "load": os.getloadavg(), "scan": app.scanner.status()}
            if "range" in q:
                out["history"] = self.history(q)
            return out

        def do_GET(self):
            """Handle GET: the page, live stats, history, and scan results."""
            u = urlparse(self.path)
            q = parse_qs(u.query)
            p = u.path.rstrip("/") or "/"
            try:
                if p in ("/", "/index.html"):
                    try:
                        body, etag = app.page()
                    except OSError:
                        return self.send_body(404, b"index.html not found", "text/plain")
                    self.send_body(200, body, "text/html; charset=utf-8", gz=True, etag=etag)
                elif p == "/api/live":
                    self.send_json(self.live(q))
                elif p == "/api/history":
                    self.send_json(self.history(q))
                elif p == "/api/scan":
                    blob, meta = app.scanner.result_gz, app.scanner.result_meta
                    if blob is None or meta is None:
                        self.send_json({"meta": None, "tree": None, "scan": app.scanner.status()})
                    else:
                        self.send_body(200, blob, gz=True, etag='W/"%s"' % meta["finished"])
                elif p == "/api/scan/status":
                    self.send_json(app.scanner.status())
                else:
                    self.send_json({"error": "not found"}, 404)
            except (ValueError, OverflowError):
                self.send_json({"error": "bad params"}, 400)

        def do_POST(self):
            """Handle POST /api/scan: start a rescan."""
            if urlparse(self.path).path.rstrip("/") != "/api/scan":
                return self.send_json({"error": "not found"}, 404)
            meta = app.scanner.result_meta
            if meta and 0 <= time.time() - meta["finished"] < 30:
                return self.send_json({"started": False, "reason": "already scanned in the last 30 s"})
            self.send_json({"started": app.scanner.start()})

    return Handler


# --------------------------------------------------------------------------- #
# Putting it together
# --------------------------------------------------------------------------- #

class App:
    """Owns the history, sampler and scanner, and the files they are saved in."""

    def __init__(self, args):
        """Load saved state and prepare everything; nothing runs until start()."""
        state_dir = args.state_dir.split(":")[0]
        try:
            os.makedirs(state_dir, exist_ok=True)
        except OSError as e:
            log("can't use %s, so history won't survive a restart: %s" % (state_dir, e))
            state_dir = None
        self.state_dir = state_dir
        self.index_path = os.path.join(args.www, "index.html")
        self.page_cache = None  # (mtime, gzipped page, etag)
        self.retention_hours = args.retention_hours
        self.scan_every = args.scan_every_hours * 3600
        self.history = History(int(args.retention_hours * 3600 / args.interval) + 1)
        self.load_history()
        self.sampler = Sampler(self.history, args.root, args.interval)
        self.scanner = Scanner(args.root, state_dir, args.scan_nodes)

    def start(self):
        """Start sampling and the background chores."""
        self.sampler.start()
        threading.Thread(target=self.housekeeping, daemon=True).start()

    def load_history(self):
        """Load saved history, falling back to the file version 1.0 wrote."""
        for name in ("history.bin.gz", "history.json.gz"):
            path = os.path.join(self.state_dir or "", name)
            if not self.state_dir or not os.path.exists(path):
                continue
            try:
                log("loaded %d history samples" % self.history.load(path, self.retention_hours * 3600))
                return
            except Exception as e:  # a damaged file must not stop the service from starting
                log("ignoring unreadable %s: %r" % (name, e))

    def save_history(self):
        """Save history, then remove the file version 1.0 wrote, which is now out of date."""
        if not self.state_dir:
            return
        try:
            self.history.save(os.path.join(self.state_dir, "history.bin.gz"))
            old = os.path.join(self.state_dir, "history.json.gz")
            if os.path.exists(old):
                os.remove(old)
        except OSError as e:
            log("history save failed:", e)

    def housekeeping(self):
        """Thread body: save history every 5 minutes and start scans when they are due."""
        last_save = time.monotonic()
        while True:
            if self.scan_due():
                self.scanner.start()
            time.sleep(15)
            if time.monotonic() - last_save >= 300:
                self.save_history()
                last_save = time.monotonic()

    def scan_due(self):
        """Return whether it is time for an automatic scan (always, if there is no result yet)."""
        now = time.time()
        if self.scanner.running or 0 <= now - self.scanner.last_attempt < 600:
            return False  # busy, or the last try was recent and may have failed
        meta = self.scanner.result_meta
        if not meta:
            return self.scan_every > 0 or not self.scanner.last_attempt
        return self.scan_every > 0 and abs(now - meta["finished"]) > self.scan_every

    def page(self):
        """Return (gzipped page, etag), rereading the file only when it has changed."""
        mtime = os.stat(self.index_path).st_mtime_ns
        cached = self.page_cache
        if not cached or cached[0] != mtime:
            with open(self.index_path, "rb") as f:
                body = f.read()
            etag = 'W/"%s"' % hashlib.sha256(body).hexdigest()[:16]
            cached = self.page_cache = (mtime, gzip.compress(body, 9), etag)
        return cached[1:]


def parse_args():
    """Define and read the command-line options."""
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description="sysdash system dashboard backend")
    ap.add_argument("--version", action="version", version="sysdash " + VERSION)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--root", default="/", help="filesystem to measure and scan (default /)")
    ap.add_argument("--interval", type=float, default=3.0,
                    help="seconds between samples (default 3, minimum 1)")
    ap.add_argument("--retention-hours", type=float, default=24.0,
                    help="how much history to keep (default 24)")
    ap.add_argument("--scan-every-hours", type=float, default=6.0,
                    help="automatic rescan interval; 0 = only on demand")
    ap.add_argument("--scan-nodes", type=int, default=12000,
                    help="approximate treemap detail (more = finer, heavier page)")
    ap.add_argument("--state-dir", default=os.environ.get("STATE_DIRECTORY", "/var/lib/sysdash"))
    ap.add_argument("--www", default=os.path.join(here, "www"))
    args = ap.parse_args()
    if not args.interval >= 1:
        ap.error("--interval must be at least 1")
    if not 0 < args.retention_hours < math.inf:
        ap.error("--retention-hours must be more than 0")
    if args.scan_nodes < 1:
        ap.error("--scan-nodes must be at least 1")
    return args


def main():
    """Start everything, serve until told to stop, then save history."""
    args = parse_args()
    sys.setrecursionlimit(20000)  # the scanner recurses once per folder level
    app = App(args)
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(app))
    srv.daemon_threads = True

    def stop(*_):
        """Signal handler: ask the server to stop, from a thread because shutdown() blocks."""
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    app.start()
    log("sysdash %s listening on http://%s:%d" % (VERSION, args.host, args.port))
    srv.serve_forever()
    app.save_history()


if __name__ == "__main__":
    main()
