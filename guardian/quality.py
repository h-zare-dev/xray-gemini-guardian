"""Bounded network diagnostics through the selected Xray SOCKS route."""
from __future__ import annotations

import concurrent.futures
import hashlib
import ipaddress
import json
import math
import os
import socket
import statistics
import struct
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone

from .checker import xray_socks
from .profiles import ScopedTarget, select_targets, validate_vless

MODES = ("quick", "standard", "deep")
DEFAULTS = {
    "quick_samples": 10, "standard_samples": 15, "deep_samples": 30,
    "standard_down_mb": 20, "standard_up_mb": 5,
    "deep_down_mb": 100, "deep_up_mb": 25,
    "timeout": 12, "transfer_timeout": 45, "udp_timeout_ms": 1500,
    "standard_udp_samples": 30, "deep_udp_samples": 100,
    "pause": 2, "max_run_mb": 5000,
    "delay_warn_ms": 300, "jitter_warn_ms": 30, "loss_warn_pct": 2,
    "down_warn_mbps": 50, "up_warn_mbps": 20, "loaded_warn_ms": 100,
    "quick_interval": 0, "standard_interval": 0, "deep_interval": 0,
    "auto_reference": 1,
}
BOUNDS = {
    **{f"{m}_samples": (3, 60) for m in MODES},
    **{f"{m}_{d}_mb": (1, 200) for m in ("standard", "deep") for d in ("down", "up")},
    "timeout": (2, 30), "transfer_timeout": (10, 120), "udp_timeout_ms": (300, 5000),
    "standard_udp_samples": (5, 100), "deep_udp_samples": (10, 300),
    "pause": (0, 60), "max_run_mb": (1, 50000),
    "delay_warn_ms": (1, 10000), "jitter_warn_ms": (1, 1000), "loss_warn_pct": (1, 100),
    "down_warn_mbps": (1, 10000), "up_warn_mbps": (1, 10000), "loaded_warn_ms": (1, 10000),
    **{f"{m}_interval": (0, 10080) for m in MODES}, "auto_reference": (0, 1),
}
GOOGLE = "https://www.google.com/generate_204"
CF = "https://speed.cloudflare.com"
STUN_HOST = b"stun.l.google.com"
STUN_PORT = 19302


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_quality_setting(key, value):
    try:
        n = int(value)
        lo, hi = BOUNDS[key]
    except (ValueError, KeyError, TypeError):
        raise ValueError("مقدار عددی معتبر وارد کنید.") from None
    if not lo <= n <= hi or (key.endswith("_interval") and 0 < n < 30):
        raise ValueError(f"بازه مجاز: {lo} تا {hi}؛ فاصله دوره‌ای صفر یا حداقل ۳۰ دقیقه.")
    return n


class QualityStore:
    def migrate_quality(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS quality_settings(
            key TEXT PRIMARY KEY, value TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS quality_references(
            profile_id INTEGER PRIMARY KEY REFERENCES vless_profiles(id) ON DELETE CASCADE,
            port INTEGER NOT NULL CHECK(port BETWEEN 1 AND 65535))""")
        db.execute("""CREATE TABLE IF NOT EXISTS quality_runs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT NOT NULL, scope TEXT NOT NULL,
            settings TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT,
            state TEXT NOT NULL, total INTEGER NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS quality_results(
            run_id INTEGER NOT NULL REFERENCES quality_runs(id), sequence INTEGER NOT NULL,
            source_key TEXT NOT NULL, source_name TEXT NOT NULL, name TEXT NOT NULL,
            port INTEGER NOT NULL, identity TEXT NOT NULL, reference INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'NOT_TESTED', metrics TEXT NOT NULL DEFAULT '{}',
            PRIMARY KEY(run_id,sequence))""")
        db.execute("CREATE INDEX IF NOT EXISTS quality_identity_idx ON quality_results(identity,run_id)")
        db.executemany("INSERT OR IGNORE INTO quality_settings VALUES (?,?)",
                       [(k, str(v)) for k, v in DEFAULTS.items()])
        db.execute("INSERT OR IGNORE INTO quality_settings VALUES ('scope','all')")
        # A previous interrupted run must not appear to be running forever.
        db.execute("UPDATE quality_runs SET state='interrupted',finished_at=? WHERE state='running'", (now(),))

    def quality_settings(self):
        with self.connect() as db:
            return {k: int(v) if k in DEFAULTS else v
                    for k, v in db.execute("SELECT key,value FROM quality_settings")}

    def set_quality(self, key, value):
        n = validate_quality_setting(key, value)
        with self.connect() as db:
            db.execute("UPDATE quality_settings SET value=? WHERE key=?", (str(n), key))

    def set_quality_scope(self, scope):
        from .profiles import scope_keys
        scope_keys(self, scope)
        with self.connect() as db:
            db.execute("UPDATE quality_settings SET value=? WHERE key='scope'", (scope,))

    def quality_reference(self, pid):
        with self.connect() as db:
            row = db.execute("SELECT port FROM quality_references WHERE profile_id=?", (pid,)).fetchone()
            return row[0] if row else None

    def set_quality_reference(self, pid, port):
        self.profile(pid)
        if not 0 <= port <= 65535:
            raise ValueError("پورت باید ۱ تا ۶۵۵۳۵ باشد؛ صفر یعنی حذف مرجع.")
        with self.connect() as db:
            if port:
                db.execute("INSERT INTO quality_references VALUES (?,?) ON CONFLICT(profile_id) "
                           "DO UPDATE SET port=excluded.port", (pid, port))
            else:
                db.execute("DELETE FROM quality_references WHERE profile_id=?", (pid,))

    def begin_quality(self, mode, scope, settings, targets):
        with self.connect() as db:
            cur = db.execute("INSERT INTO quality_runs(mode,scope,settings,started_at,state,total) "
                             "VALUES (?,?,?,?,?,?)", (mode, scope, json.dumps(settings), now(), "running", len(targets)))
            db.executemany("INSERT INTO quality_results(run_id,sequence,source_key,source_name,name,port,identity,reference) "
                           "VALUES (?,?,?,?,?,?,?,?)", [(cur.lastrowid, i, t.source_key, t.source_name, t.name,
                           t.port, target_identity(t), int(ref)) for i, (t, ref) in enumerate(targets, 1)])
            return cur.lastrowid

    def save_quality(self, rid, seq, status, metrics):
        with self.connect() as db:
            db.execute("UPDATE quality_results SET status=?,metrics=? WHERE run_id=? AND sequence=?",
                       (status, json.dumps(metrics, allow_nan=False), rid, seq))

    def finish_quality(self, rid, state):
        with self.connect() as db:
            db.execute("UPDATE quality_runs SET state=?,finished_at=? WHERE id=?", (state, now(), rid))

    def quality_runs(self, limit=20, offset=0):
        with self.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM quality_runs ORDER BY id DESC LIMIT ? OFFSET ?", (limit,offset))]

    def quality_run(self, rid):
        with self.connect() as db:
            r = db.execute("SELECT * FROM quality_runs WHERE id=?", (rid,)).fetchone()
            return dict(r) if r else None

    def quality_rows(self, rid):
        with self.connect() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM quality_results WHERE run_id=? ORDER BY sequence", (rid,))]
        for r in rows:
            r.update(json.loads(r.pop("metrics")))
        return rows

    def quality_previous(self, identity, rid, mode):
        with self.connect() as db:
            rows = db.execute("SELECT q.metrics FROM quality_results q JOIN quality_runs r ON r.id=q.run_id "
                              "WHERE q.identity=? AND q.run_id<? AND r.mode=? AND q.status IN ('OK','PARTIAL') "
                              "ORDER BY q.run_id DESC LIMIT 10", (identity, rid, mode))
            return [json.loads(r[0]) for r in rows]


def target_identity(t):
    # No credentials or raw URLs in the report database.
    return hashlib.sha256(f"{t.source_key}\0{t.uri}\0{t.port}\0{getattr(t,'source_revision',0)}".encode()).hexdigest()


def quality_targets(store, scope, port=None, settings=None, warnings=None, selected=None):
    settings = settings or store.quality_settings()
    selected = select_targets(store, scope, port, warnings=warnings) if selected is None else list(selected)
    refs = {}
    if settings["auto_reference"]:
        for t in selected:
            if t.source_key.startswith("v") and t.source_key not in refs:
                p = store.quality_reference(int(t.source_key[1:]))
                if p is not None:
                    refs[t.source_key] = ScopedTarget(t.source_name, t.uri, p, t.source_key,
                                                      t.source_name, t.source_revision)
    result = []
    used = set()
    for t in selected:
        r = refs.get(t.source_key)
        if r and r.source_key not in used:
            result.append((r, True))
            used.add(r.source_key)
        if not r or t.port != r.port:
            result.append((t, False))
    if len(result) > 1000:
        raise ValueError("حداکثر ۱۰۰۰ خروجی با احتساب پورت‌های مرجع.")
    return result


def planned_mb(mode, settings, count):
    if mode == "quick":
        return 0
    return count * (settings[f"{mode}_down_mb"] + settings[f"{mode}_up_mb"])


def distribution(samples):
    if not samples:
        return {"min_ms": None, "median_ms": None, "p95_ms": None, "jitter_ms": None}
    ordered = sorted(samples)
    diffs = [abs(b-a) for a,b in zip(samples,samples[1:])]
    return {"min_ms": round(min(samples), 2), "median_ms": round(statistics.median(samples), 2),
            "p95_ms": round(ordered[math.ceil(.95*len(ordered))-1], 2),
            "jitter_ms": round(statistics.mean(diffs), 2) if diffs else None}


def curl_args(port, timeout, url, max_bytes=65536):
    # -q must be first: ignore ~/.curlrc. Empty noproxy prevents environment bypass.
    return ["curl", "-q", "--silent", "--show-error", "--proxy", f"socks5h://127.0.0.1:{port}",
            "--noproxy", "", "--proto", "=https", "--max-redirs", "0",
            "--connect-timeout", str(timeout), "--max-time", str(timeout),
            "--max-filesize", str(max_bytes), "--output", "/dev/null",
            "--write-out", "%{json}", url]


def curl_request(port, timeout, url, max_bytes=65536, upload=None, body=False):
    args = curl_args(port, timeout, url, max_bytes)
    if body:
        args[args.index("/dev/null")] = "-"
        args[args.index("%{json}")] = "\n%{json}"
    if upload is not None:
        args += ["--request", "POST", "--header", "Content-Type: application/octet-stream",
                 "--header", "Expect:", "--data-binary", "@-"]
    try:
        p = subprocess.run(args, input=upload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout+3, check=False)
        if body:
            payload, _, meta = p.stdout.rpartition(b"\n")
        else:
            payload, meta = b"", p.stdout
        data = json.loads(meta)
        if p.returncode != 0 or not 200 <= data["http_code"] < 300:
            return None, b""
        return data, payload
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return None, b""


def delay(port, timeout, url=GOOGLE):
    data, _ = curl_request(port, timeout, url)
    if not data or (url == GOOGLE and data["http_code"] != 204):
        return None
    return float(data["time_total"]) * 1000


def transfer(port, timeout, direction, size, stop, probe_timeout):
    if stop():
        return None, []
    if direction == "down":
        args = (port, timeout, f"{CF}/__down?bytes={size}", size)
        kwargs = {}
        field = "size_download"
    else:
        args = (port, timeout, f"{CF}/__up", 65536)
        kwargs = {"upload": os.urandom(size)}
        field = "size_upload"
    samples = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(curl_request, *args, **kwargs)
        while not future.done() and not stop():
            value = delay(port, min(probe_timeout, 5), f"{CF}/__down?bytes=0")
            if value is not None and not future.done():
                samples.append(value)
            if not future.done():
                time.sleep(.15)
        data, _ = future.result()
    if not data or int(data.get(field, -1)) != size:
        return None, samples
    speed = data["speed_download" if direction == "down" else "speed_upload"]
    return round(float(speed)*8/1_000_000, 2), samples


def recv_exact(sock, count):
    result = bytearray()
    while len(result) < count:
        part = sock.recv(count-len(result))
        if not part:
            raise OSError("SOCKS connection closed")
        result.extend(part)
    return bytes(result)


def stun_reply(packet, tid):
    if len(packet) < 4 or packet[:3] != b"\0\0\0":
        return False
    atyp = packet[3]
    if atyp == 1:
        pos = 10
    elif atyp == 4:
        pos = 22
    elif atyp == 3 and len(packet) > 4:
        pos = 7+packet[4]
    else:
        return False
    data = packet[pos:]
    return (len(data) >= 20 and data[:2] == b"\x01\x01" and
            data[4:8] == b"\x21\x12\xa4\x42" and data[8:20] == tid)


def udp_probe(port, count, timeout, stop):
    """STUN transaction loss across the entire proxied round trip, not raw WG loss."""
    samples, sent = [], 0
    try:
        with socket.create_connection(("127.0.0.1", port), timeout) as control, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            control.settimeout(timeout)
            control.sendall(b"\x05\x01\x00")
            if recv_exact(control, 2) != b"\x05\x00":
                raise OSError("SOCKS auth")
            control.sendall(b"\x05\x03\x00\x01"+b"\0"*6)
            reply = recv_exact(control, 4)
            if reply != b"\x05\x00\x00\x01":
                raise OSError("SOCKS UDP unavailable")
            addr = socket.inet_ntoa(recv_exact(control, 4))
            relay_port = struct.unpack("!H", recv_exact(control, 2))[0]
            if addr not in {"0.0.0.0", "127.0.0.1"} or not relay_port:
                raise OSError("Nonlocal relay rejected")
            udp.connect(("127.0.0.1", relay_port))
            header = b"\0\0\0\x03"+bytes([len(STUN_HOST)])+STUN_HOST+struct.pack("!H", STUN_PORT)
            for _ in range(count):
                if stop():
                    break
                tid = os.urandom(12)
                request = b"\x00\x01\x00\x00\x21\x12\xa4\x42"+tid
                start = time.monotonic()
                udp.send(header+request)
                sent += 1
                end = start+timeout
                while time.monotonic() < end:
                    udp.settimeout(max(.001, end-time.monotonic()))
                    try:
                        packet = udp.recv(4096)
                    except socket.timeout:
                        break
                    if stun_reply(packet, tid):
                        samples.append((time.monotonic()-start)*1000)
                        break
                if not stop():
                    time.sleep(.1)
    except OSError:
        return {"udp_sent": sent, "udp_received": len(samples), "udp_loss_pct": None,
                "udp_jitter_ms": None, "udp_state": "UNAVAILABLE"}
    verified = bool(samples) and sent > 0
    return {"udp_sent": sent, "udp_received": len(samples),
            "udp_loss_pct": round(100*(sent-len(samples))/sent, 2) if verified else None,
            "udp_jitter_ms": distribution(samples)["jitter_ms"],
            "udp_state": "MEASURED" if verified else "NO_RESPONSE"}


def measure(target, mode, settings, engine, stop):
    metrics = {"delay_url": GOOGLE, "speed_endpoint": CF, "udp_state": "NOT_REQUESTED"}
    port = int(engine["SOCKS_PORT"])
    timeout = settings["timeout"]
    with xray_socks(target.uri, target.port, port, int(engine["XRAY_STARTUP_TIMEOUT"]),
                    udp=(mode != "quick")):
        values, sent = [], 0
        for _ in range(settings[f"{mode}_samples"]):
            if stop():
                break
            value = delay(port, timeout)
            sent += 1
            if value is not None:
                values.append(value)
        metrics.update(distribution(values))
        metrics.update(http_sent=sent, http_received=len(values),
                       http_failure_pct=round(100*(sent-len(values))/sent, 2) if sent else None)
        if stop():
            return "STOPPED", metrics
        _, raw = curl_request(port, timeout, "https://www.cloudflare.com/cdn-cgi/trace", body=True)
        for line in raw.decode("utf-8", "replace").splitlines():
            key, _, value = line.partition("=")
            if key == "ip":
                try:
                    metrics["exit_ip"] = str(ipaddress.ip_address(value))
                except ValueError:
                    pass
            if key == "loc" and len(value) == 2 and value.isalpha():
                metrics["country"] = value.upper()
        idle = []
        for _ in range(3):
            if stop():
                break
            value = delay(port, timeout, f"{CF}/__down?bytes=0")
            if value is not None:
                idle.append(value)
        metrics["cf_idle_ms"] = distribution(idle)["median_ms"]
        metrics["cf_idle_samples"] = len(idle)
        if mode != "quick":
            for direction in ("down", "up"):
                if stop():
                    return "STOPPED", metrics
                speed, loaded = transfer(port, settings["transfer_timeout"], direction,
                                         settings[f"{mode}_{direction}_mb"]*1_000_000, stop, timeout)
                metrics[f"{direction}_mbps"] = speed
                metrics[f"{direction}_loaded_ms"] = distribution(loaded)["median_ms"]
                idle_ms = metrics["cf_idle_ms"]
                loaded_ms = metrics[f"{direction}_loaded_ms"]
                metrics[f"{direction}_added_ms"] = round(loaded_ms-idle_ms, 2) if loaded_ms is not None and idle_ms is not None else None
                metrics[f"{direction}_loaded_samples"] = len(loaded)
            if not stop():
                metrics.update(udp_probe(port, settings[f"{mode}_udp_samples"], settings["udp_timeout_ms"]/1000, stop))
        if stop():
            return "STOPPED", metrics
    if not values:
        reachable = bool(idle or metrics.get("exit_ip") or metrics.get("down_mbps") is not None or
                         metrics.get("up_mbps") is not None or metrics.get("udp_received"))
        return ("PARTIAL" if reachable else "FAILED"), metrics
    if not idle or not metrics.get("exit_ip") or (mode != "quick" and (
            metrics.get("down_mbps") is None or metrics.get("up_mbps") is None or
            metrics.get("udp_loss_pct") is None or metrics.get("down_loaded_ms") is None or
            metrics.get("up_loaded_ms") is None)):
        return "PARTIAL", metrics
    return "OK", metrics


def fmt(value, suffix=""):
    return "N/A" if value is None else f"{value:.2f}{suffix}" if isinstance(value, float) else f"{value}{suffix}"


QUALITY_ICONS = ("🟢", "🟡", "🔴")


def metric_grade(value, warn, good, lower=True):
    if value is None:
        return None
    if lower:
        return 2 if value > warn else 0 if value < good else 1
    return 2 if value < warn else 0 if value > good else 1


def delay_grade(row, settings):
    warn = settings["delay_warn_ms"]
    return metric_grade(row.get("median_ms"), warn, warn/2)


def jitter_grade(row, settings):
    warn = settings["jitter_warn_ms"]
    return metric_grade(row.get("jitter_ms"), warn, warn/3)


def grade(row, settings):
    # Execution status and network quality are distinct.
    if row["status"] not in {"OK", "PARTIAL"} or row.get("median_ms") is None:
        return "⚪"
    levels = [delay_grade(row, settings), jitter_grade(row, settings)]
    for field, threshold, low, factor in (
        ("udp_loss_pct", "loss_warn_pct", False, .25),
        ("down_mbps", "down_warn_mbps", True, 4),
        ("up_mbps", "up_warn_mbps", True, 5),
        ("down_added_ms", "loaded_warn_ms", False, .3),
        ("up_added_ms", "loaded_warn_ms", False, .3),
    ):
        warn = settings[threshold]
        levels.append(metric_grade(row.get(field), warn, warn*factor, lower=not low))
    if row["status"] == "PARTIAL" or row.get("http_failure_pct") or row.get("jitter_ms") is None:
        levels.append(1)
    return QUALITY_ICONS[max(v for v in levels if v is not None)]


def metric_icon(level):
    return "⚪" if level is None else QUALITY_ICONS[level]


def quality_counts(rows, settings):
    from collections import Counter
    return Counter(grade(row, settings) for row in rows if not row.get("reference"))


def quality_summary(rows, settings):
    counts = quality_counts(rows, settings)
    outputs = [r for r in rows if not r.get("reference")]
    def distribution_text(name, grader):
        values = [grader(r, settings) if r["status"] in {"OK", "PARTIAL"} else None for r in outputs]
        return name + "\n" + "\n".join(f"{icon} {label}: {values.count(i)}"
            for i, (icon,label) in enumerate(zip(QUALITY_ICONS,("خوب","متوسط","ضعیف")))) + f"\n⚪ نامشخص: {values.count(None)}"
    return ("ارزیابی کلی خروجی‌ها\n"
            f"🟢 خوب: {counts['🟢']}\n🟡 متوسط: {counts['🟡']}\n🔴 ضعیف: {counts['🔴']}\n⚪ نامشخص: {counts['⚪']}\n\n"
            + distribution_text("⏱ تأخیر HTTPS", delay_grade) + "\n\n"
            + distribution_text("〰️ نوسان HTTPS", jitter_grade) + "\n\n"
            "مرجع DIRECT در شمارش کیفیت خروجی‌ها نیست.")


def delay_bar(value, scale):
    if value is None:
        return "—"
    filled = max(1, min(10, math.ceil(max(0, value)/max(1, scale)*10)))
    return "█"*filled + "░"*(10-filled)


def quality_compact(row, settings, mode, scale):
    marker = " DIRECT" if row["reference"] else ""
    node = f" | {row['name']}" if row["source_key"].startswith("s") else ""
    status = row["status"]
    latency = row.get("median_ms")
    jitter = row.get("jitter_ms")
    di = metric_icon(delay_grade(row, settings))
    ji = metric_icon(jitter_grade(row, settings))
    text = (f"{grade(row, settings)} {row['port']}{marker}{node} | {status}\n"
            f"{di} D {fmt(latency,'ms')} {delay_bar(latency, scale)}\n"
            f"{ji} J {fmt(jitter,'ms')}")
    if mode != "quick":
        text += (f" | UDP loss {fmt(row.get('udp_loss_pct'),'%')}\n"
                 f"↓ {fmt(row.get('down_mbps'),'Mbps')} | ↑ {fmt(row.get('up_mbps'),'Mbps')}")
    if row.get("reference_delta_ms") is not None:
        text += f"\nΔ DIRECT {fmt(row['reference_delta_ms'],'ms')}"
    return text


def quality_line(row, settings, mode=None):
    name = row["source_name"] + (f" / {row['name']}" if row["source_key"].startswith("s") else "")
    marker = " [DIRECT]" if row["reference"] else ""
    text = (f"{grade(row, settings)} {name} — {row['port']}{marker}\n"
            f"وضعیت: {row['status']}\n\n"
            f"{metric_icon(delay_grade(row, settings))} Delay: {fmt(row.get('median_ms'),'ms')}\n"
            f"Min: {fmt(row.get('min_ms'),'ms')}\nP95: {fmt(row.get('p95_ms'),'ms')}\n"
            f"{metric_icon(jitter_grade(row, settings))} HTTP Jitter: {fmt(row.get('jitter_ms'),'ms')}\n"
            f"CF idle: {fmt(row.get('cf_idle_ms'),'ms')}\nHTTP fail: {fmt(row.get('http_failure_pct'),'%')}\n")
    if mode != "quick":
        text += (f"UDP loss: {fmt(row.get('udp_loss_pct'),'%')}\nUDP jitter: {fmt(row.get('udp_jitter_ms'),'ms')} ({row.get('udp_state','N/A')})\n"
                 f"↓ Download: {fmt(row.get('down_mbps'),'Mbps')}\n↑ Upload: {fmt(row.get('up_mbps'),'Mbps')}\n"
                 f"Loaded ↓: {fmt(row.get('down_loaded_ms'),'ms')}\nLoaded ↑: {fmt(row.get('up_loaded_ms'),'ms')}\n"
                 f"Loaded Δ ↓: {fmt(row.get('down_added_ms'),'ms')}\nLoaded Δ ↑: {fmt(row.get('up_added_ms'),'ms')}\n")
    return text + f"IP: {row.get('exit_ip','N/A')}\nCountry: {row.get('country','N/A')}"


def quality_report_chunks(rows, settings, mode, max_chars=3000):
    scale = max([r["median_ms"] for r in rows if r.get("median_ms") is not None]+[1])
    chunks = []
    current = ""
    previous_key = None
    for row in rows:
        key = row["source_key"]
        header = f"{row['source_name']} ({key})\nمقیاس Delay: 0–{scale:.0f}ms\n"
        block = quality_compact(row, settings, mode, scale)
        if key != previous_key:
            block = header + block
        if current and len(current)+len(block)+2 > max_chars:
            chunks.append(current.rstrip())
            current = ""
            if key == previous_key:
                block = header + block
        current += block + "\n\n"
        previous_key = key
    if current:
        chunks.append(current.rstrip())
    return chunks


def degradation(previous, current, threshold):
    values = [p["median_ms"] for p in previous if p.get("median_ms") is not None]
    value = current.get("median_ms")
    if len(values) < 3 or value is None:
        return False
    baseline = statistics.median(values[1:])
    return value >= max(threshold, baseline*2) and values[0] >= max(threshold, baseline*2)
