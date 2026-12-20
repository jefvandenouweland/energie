#!/usr/bin/env python3
"""Minimal home energy monitor (standard library only).

Polls a HomeWizard P1 meter (HTTP), an Alfen EV charger (HTTPS API) and an SMA
inverter (Modbus TCP) once per second, keeps the last 24 h in memory, persists it
to one small binary file and serves a single-page graph UI plus a tiny JSON API.

Usage: python3 energy.py [config.json] [bmw-login]
"""
from __future__ import annotations

import gzip
import json
import math
import os
import re
import signal
import socket
import ssl
import struct
import sys
import threading
import time
from collections import deque
from datetime import datetime
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
WINDOW = 24 * 3600          # seconds of history kept
MAX_AGE = 5                 # a reading older than this (s) counts as missing (min.; slower sources get 2 x interval + 2)
STATIC = {"manifest.webmanifest": "application/manifest+json", "icon-192.png": "image/png",
          "icon-512.png": "image/png", "icon-maskable-512.png": "image/png", "apple-touch-icon.png": "image/png"}
HISTORY_STEP = 10           # seconds per bucket in /api/history
REC = struct.Struct("<I8i")  # ts, grid/solar/charger/home (W), water (mL), and P1 phases (W); NONE = missing
REC_V3 = struct.Struct("<I5i")
SAMPLE_FIELDS = ("grid", "solar", "charger", "home", "water", "phase_l1", "phase_l2", "phase_l3")
NONE = -(2 ** 31)

samples: deque = deque(maxlen=WINDOW + 60)  # ts followed by SAMPLE_FIELDS; ints or None
pending: list = []          # samples not yet written to disk
latest: dict = {}           # source -> (value, time.time())
acc: dict = {}              # volume sources: amount reported since the last sample
ACCUMULATE = ("water",)
intervals: dict = {}        # source -> seconds between polls (default 1)
water_info: dict = {"at": None, "interval": 300}  # time of the latest meter report, seconds between reports
peak_info: dict = {}        # monthly peak (capacity tariff) from the P1: w, at (local ISO time), seen
soc_events: list = []       # [(timestamp, percent)] battery charge of the car, newest last
soc_on = False              # BMW CarData configured
soc_path = None
bmw_charge_limit: tuple = None  # (timestamp, percent), BMW-configured target SoC
soc_energy_cache: dict = {
    "soc_ts": None, "last_ts": None, "last_w": None, "wh": 0.0, "complete": False,
}
soc_energy_lock = threading.Lock()
soc_refresh_guard = False
soc_refresh_report_ts = None
soc_refresh_last_at = None
soc_refresh_until = None
car_position: tuple = None  # (timestamp, latitude, longitude), in memory only
reference_position: tuple = None  # (latitude, longitude), from config
reference_name = "reference point"
position_path = None
dashboard_language = "nl"
dashboard_appliances: dict = {}
lock = threading.Lock()
io_lock = threading.Lock()
charger_poll_lock = threading.Lock()
charger_poll_paused = False
sources: dict = {}          # configured source name -> read() function
ev_control_lock = threading.Lock()
ev_control_file = None
ev_control_settings: dict = {}
ev_control_active = False
ev_control_recovery = False
ev_control_max_w = 0
ev_control_runtime: dict = {"target_w": None, "status": "waiting", "managed": False, "deactivating": False}
alfen_control_config: dict = {}
EV_CONTROL_MIN_A = 6
EV_CONTROL_VOLTAGE = 230
EV_CONTROL_PAUSE_ID = -12122008
EV_CONTROL_PAUSE_PROFILE = {
    "connectorId": 0,
    "csChargingProfiles": {
        "chargingProfileId": EV_CONTROL_PAUSE_ID & 0xFFFFFFFF,
        "chargingProfileKind": "Relative",
        "chargingProfilePurpose": "ChargingStationExternalConstraints",
        "stackLevel": 1000,
        "useLocalTime": True,
        "useRandomisedDelay": False,
        "chargingSchedule": {
            "chargingRateUnit": "A",
            "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 0}],
        },
    },
}
NTFY_TOPIC = None
NTFY_MINIMUM_PEAK_W = 3000
NTFY_MAXIMUM_PRIORITY_PEAK_W = 4000
quarter_limit_notification = None
quarter_limit_notification_lock = threading.Lock()


_log_lock = threading.Lock()


def log(msg: str) -> None:
    with _log_lock:  # one write per line, so lines from different threads don't get mixed up
        sys.stdout.write(time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg + "\n")
        sys.stdout.flush()


# --------------------------------------------------------------------------- devices
class Modbus:
    """Just enough Modbus TCP to read registers (function 3 or 4)."""

    def __init__(self, host: str, port: int, timeout: float = 3.0):
        self.host, self.port, self.timeout = host, port, timeout
        self.sock = None
        self.tid = 0

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _recv(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise IOError("connection closed")
            buf += chunk
        return buf

    def read(self, unit: int, func: int, addr: int, count: int) -> bytes:
        try:
            if self.sock is None:
                self.sock = socket.create_connection((self.host, self.port), self.timeout)
            self.tid = (self.tid + 1) & 0xFFFF
            self.sock.sendall(struct.pack(">HHHBBHH", self.tid, 0, 6, unit, func, addr, count))
            tid, _proto, length, _unit = struct.unpack(">HHHB", self._recv(7))
            body = self._recv(length - 1)
            if tid != self.tid:
                raise IOError("modbus transaction id mismatch")
            if body[0] & 0x80:
                raise IOError(f"modbus exception code {body[1]}")
            return body[2:2 + body[1]]
        except Exception:
            self.close()  # next call reconnects
            raise


class P1:
    """HomeWizard P1 local API v1 (GET /api/v1/data); one shared request per second for all readers."""

    def __init__(self, cfg: dict):
        self.cfg, self.conn, self.data, self.at, self.err = cfg, None, None, 0.0, None
        self.mu = threading.Lock()

    def get(self) -> dict:
        with self.mu:
            now = time.monotonic()
            if self.data is not None and now - self.at < 0.8:
                return self.data
            if self.err and now - self.err[0] < 0.8:
                raise self.err[1]
            try:
                if self.conn is None:
                    self.conn = HTTPConnection(self.cfg["host"], self.cfg.get("port", 80), timeout=3)
                self.conn.request("GET", "/api/v1/data")
                resp = self.conn.getresponse()
                body = resp.read()
                if resp.status != 200:
                    raise IOError(f"HTTP {resp.status} (is the Local API enabled in the app?)")
                self.data, self.at, self.err = json.loads(body), time.monotonic(), None
                return self.data
            except Exception as e:
                if self.conn:
                    self.conn.close()
                    self.conn = None
                self.data, self.err = None, (time.monotonic(), e)
                raise


def peak_update(d: dict) -> None:
    """Belgian capacity tariff: highest quarter-hour average of the month, straight from the meter.

    HomeWizard spells the field "montly_power_peak_w". It is part of the same /api/v1/data answer we
    already fetch for the grid power, so this costs no extra request.
    """
    if d.get("montly_power_peak_w") is None:
        return
    try:
        at = datetime.strptime(f"{int(d['montly_power_peak_timestamp']):012d}", "%y%m%d%H%M%S").isoformat()
    except (KeyError, TypeError, ValueError):
        at = None
    with lock:
        peak_info.update(w=float(d["montly_power_peak_w"]), at=at, seen=time.time())


def make_grid(p1: P1):
    """P1 active power in W (+ import, - export), including the three phases."""
    def read() -> dict:
        d = p1.get()
        peak_update(d)
        values = {"grid": float(d["active_power_w"]),
                  "three_phase": all(d.get(f"active_power_l{i}_w") is not None for i in range(1, 4)),
                  **{f"phase_l{i}": float(d[f"active_power_l{i}_w"])
                     for i in range(1, 4) if d.get(f"active_power_l{i}_w") is not None}}
        return values
    return read


def make_water(p1: P1):
    """Water used since the previous poll, in litres, from the water meter on the P1.

    The P1 only exposes the cumulative reading (m3) of a connected water meter in
    data["external"], refreshed whenever the meter reports (seconds to minutes). The volume
    is attributed to the moment a new reading arrives, so totals are exact.
    """
    st = {"key": None, "value": 0.0, "changed": time.monotonic()}

    def read() -> float:
        meters = [e for e in p1.get().get("external") or [] if e.get("type") == "water_meter"]
        if not meters:
            raise IOError("no water meter in the P1 'external' data (is it connected to the P1?)")
        value = float(meters[0]["value"])
        key = (meters[0].get("timestamp"), value)
        if key == st["key"]:
            if time.monotonic() - st["changed"] > 7200:
                raise IOError("water meter reading is stale (no new report for 2 h)")
            return 0.0
        used = 0.0 if st["key"] is None else max(0.0, (value - st["value"]) * 1000)
        st.update(key=key, value=value, changed=time.monotonic())
        water_info["at"] = time.time()
        return used

    return read


def make_alfen(cfg: dict):
    """Alfen charger via its local HTTPS API: GET /api/prop?ids=2221_16 (socket 1 total power, W).

    The charger uses a self-signed certificate (not verified) and a session cookie from
    POST /api/login. Without a "password" in the config no login is attempted.
    The charger only has a few session slots, so after every reading we POST /api/logout and
    close the connection (unless "logout": false); that keeps the Alfen app able to log in.
    """
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    prop = cfg.get("property", "2221_16")
    st = {"conn": None, "cookie": None, "logged_in": False}

    def request(method: str, path: str, body=None):
        if st["conn"] is None:
            st["conn"] = HTTPSConnection(cfg["host"], cfg.get("port", 443), timeout=5, context=ctx)
        headers = {"Content-Type": "application/json"}
        if st["cookie"]:
            headers["Cookie"] = st["cookie"]
        st["conn"].request(method, path, None if body is None else json.dumps(body), headers)
        resp = st["conn"].getresponse()
        return resp, resp.read()

    def login() -> None:
        body = {"username": cfg.get("username", "admin"), "password": cfg["password"], "displayname": "energy"}
        resp, _ = request("POST", "/api/login", body)
        if resp.status != 200:
            raise IOError(f"login failed (HTTP {resp.status}), check username/password")
        cookies = resp.msg.get_all("Set-Cookie") or []
        st["cookie"] = "; ".join(c.split(";")[0] for c in cookies) or None
        st["logged_in"] = True

    def logout() -> None:
        try:
            request("POST", "/api/logout")
        except Exception:  # noqa: BLE001 - best effort
            pass
        st["logged_in"], st["cookie"] = False, None
        if st["conn"]:
            st["conn"].close()
            st["conn"] = None

    def read() -> float:
        try:
            if "password" in cfg and not st["logged_in"]:
                login()
            ids = ",".join(dict.fromkeys((prop, "2129_0")))
            resp, data = request("GET", f"/api/prop?ids={ids}")
            if resp.status in (401, 403) and "password" in cfg:  # session expired
                login()
                resp, data = request("GET", f"/api/prop?ids={ids}")
            if resp.status != 200:
                raise IOError(f"HTTP {resp.status}")
            power = None
            limit = None
            for p in json.loads(data)["properties"]:
                if p["id"] == prop:
                    power = float(p["value"])
                elif p["id"] == "2129_0":
                    limit = float(p["value"])
            if power is None:
                raise IOError(f"property {prop} not in response")
            if limit is None:
                return power
            return {"charger": power, "charger_current_limit_a": limit}
        except Exception:
            if st["conn"]:
                st["conn"].close()
                st["conn"] = None
            raise
        finally:
            # also after a failed read, otherwise the session slot leaks
            if st["logged_in"] and "password" in cfg and cfg.get("logout", True):
                logout()

    def control_request(method: str, path: str, body=None, allow_bad_request: bool = False) -> None:
        try:
            if "password" in cfg and not st["logged_in"]:
                login()
            resp, data = request(method, path, body)
            if resp.status in (401, 403) and "password" in cfg:
                login()
                resp, data = request(method, path, body)
            if resp.status >= 400 and not (allow_bad_request and resp.status == 400):
                raise IOError(f"Alfen {method} {path} failed (HTTP {resp.status}): {data[:200]!r}")
        except Exception:
            if st["conn"]:
                st["conn"].close()
                st["conn"] = None
            raise
        finally:
            if "password" in cfg and cfg.get("logout", True):
                logout()

    def control_read_property(pid: str) -> float:
        try:
            if "password" in cfg and not st["logged_in"]:
                login()
            resp, data = request("GET", f"/api/prop?ids={pid}")
            if resp.status in (401, 403) and "password" in cfg:
                login()
                resp, data = request("GET", f"/api/prop?ids={pid}")
            if resp.status != 200:
                raise IOError(f"Alfen GET /api/prop?ids={pid} failed (HTTP {resp.status})")
            for prop_item in json.loads(data)["properties"]:
                if prop_item["id"] == pid:
                    return float(prop_item["value"])
            raise IOError(f"Alfen property {pid} missing from readback")
        except Exception:
            if st["conn"]:
                st["conn"].close()
                st["conn"] = None
            raise
        finally:
            if "password" in cfg and cfg.get("logout", True):
                logout()

    def set_current(amps: int, service_mode: bool = False) -> None:
        values = {"2129_0": {"id": "2129_0", "value": amps}}
        if service_mode:
            values.update({
                "3280_1": {"id": "3280_1", "value": 0},
                "3280_4": {"id": "3280_4", "value": 0},
            })
        control_request("POST", "/api/prop", values)
        actual = control_read_property("2129_0")
        if abs(actual - amps) > 0.1:
            raise IOError(f"Alfen did not apply current limit: requested {amps} A, read back {actual:g} A")
        phases = int(cfg.get("phases", 1))
        voltage = int(cfg.get("voltage", EV_CONTROL_VOLTAGE))
        power_kw = amps * phases * voltage / 1000
        message = f"EV control: Alfen charging limit set to {amps} A (approximately {power_kw:.1f} kW)"
        if service_mode:
            message += "; Alfen Solar Charging disabled"
        log(message)

    def set_service_mode() -> None:
        values = {
            "3280_1": {"id": "3280_1", "value": 0},
            "3280_4": {"id": "3280_4", "value": 0},
        }
        control_request("POST", "/api/prop", values)
        log("EV control: Alfen Solar Charging mode disabled")

    def set_green_mode() -> None:
        values = {
            "3280_1": {"id": "3280_1", "value": 2},
            "3280_4": {"id": "3280_4", "value": 0},
        }
        control_request("POST", "/api/prop", values)
        actual = control_read_property("3280_1")
        if abs(actual - 2) > 0.1:
            raise IOError(f"Alfen did not apply Green charging mode: read back {actual:g}")
        log("EV control: Alfen set to Green charging (solar charging)")

    def set_paused(paused: bool) -> None:
        if paused:
            set_current(0)
            control_request("POST", "/api/chargingprofiles?add", EV_CONTROL_PAUSE_PROFILE)
            log("EV control: Alfen charging paused (0 A limit and persistent 0 A charging profile)")
        else:
            control_request("POST", f"/api/chargingprofiles?clear={EV_CONTROL_PAUSE_ID}",
                            allow_bad_request=True)
            log("EV control: Alfen charging pause cleared")

    def close() -> None:
        if st["conn"] is not None:
            logout()

    read.close = close
    read.set_current = set_current
    read.set_service_mode = set_service_mode
    read.set_green_mode = set_green_mode
    read.set_paused = set_paused
    return read


def make_sma(cfg: dict):
    """SMA inverter: total AC power as S32 over 2 registers (W); NaN (night) -> 0."""
    mb = Modbus(cfg["host"], cfg.get("port", 502))
    unit, reg = cfg.get("unit", 3), cfg.get("register", 30775)

    def read() -> float:
        v = struct.unpack(">i", mb.read(unit, cfg.get("function", 3), reg, 2))[0]
        return 0.0 if v == NONE else float(v)

    return read


def poll_interval(cfg: dict, default: float, name: str) -> float:
    value = cfg.get("interval", default)
    if isinstance(value, bool):
        sys.exit(f'{name} "interval" must be a number of seconds >= 0.1')
    try:
        value = float(value)
    except (TypeError, ValueError):
        sys.exit(f'{name} "interval" must be a number of seconds >= 0.1')
    if not math.isfinite(value) or value < 0.1:
        sys.exit(f'{name} "interval" must be a number of seconds >= 0.1')
    return value


def water_report_interval(cfg) -> int:
    if isinstance(cfg, dict):
        value = cfg.get("report_interval", cfg.get("interval", 300))
    else:
        value = 300
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 1:
        sys.exit('HomeWizard "water.report_interval" must be a number of seconds >= 1')
    return int(value)


def parse_reference_position(cfg: dict) -> tuple:
    bmw_cfg = cfg.get("bmw") or {}
    if "home" not in bmw_cfg and "reference_position" not in cfg:
        return None, "reference point"
    try:
        if "home" in bmw_cfg:
            position = bmw_cfg["home"]
            if not isinstance(position, str) or len(position.split(",")) != 2:
                raise ValueError
            latitude, longitude = map(float, position.split(","))
            name = "Home"
        else:
            legacy = cfg["reference_position"]
            latitude, longitude = float(legacy["latitude"]), float(legacy["longitude"])
            name = str(legacy.get("name") or "Home")
    except (KeyError, TypeError, ValueError):
        sys.exit('"bmw.home" must be "latitude,longitude" (or use the legacy "reference_position" object)')
    if not math.isfinite(latitude) or not math.isfinite(longitude) or not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        sys.exit('"bmw.home" latitude must be between -90 and 90 and longitude between -180 and 180')
    return (latitude, longitude), name


def publish_reading(name: str, value):
    if isinstance(value, dict):
        reported = value.get(name)
        at = time.time()
        with lock:
            latest.update({key: (reading, at) for key, reading in value.items()})
        return reported
    with lock:
        if name in ACCUMULATE:  # volumes add up until the sampler takes them
            acc[name] = acc.get(name, 0.0) + value
            latest[name] = (0.0, time.time())
        else:
            latest[name] = (value, time.time())
    return value


def poller(name: str, read) -> None:
    ok = None
    while True:
        t0 = time.monotonic()
        try:
            if name == "charger":
                with charger_poll_lock:
                    value = None if charger_poll_paused else read()
                    reported = None if value is None else publish_reading(name, value)
            else:
                value = read()
                reported = None if value is None else publish_reading(name, value)
            if value is not None:  # None = nothing to report yet
                if ok is not True:
                    log(f"{name}: ok ({reported:g})")
                    ok = True
        except Exception as e:  # noqa: BLE001 - keep polling whatever happens
            if ok is not False:
                log(f"{name}: ERROR {type(e).__name__}: {e}")
                ok = False
        time.sleep(max(0.05, intervals.get(name, 1.0) - (time.monotonic() - t0)))


def fresh(name: str, now: float):
    r = latest.get(name)
    return r[0] if r and now - r[1] <= max(MAX_AGE, 2 * intervals.get(name, 1.0) + 2) else None


def quarter_grid_average(now: float):
    """Average sampled grid power over the current clock-aligned quarter hour."""
    quarter_start = int(now // 900) * 900
    with lock:
        rows = []
        for row in reversed(samples):
            if row[0] < quarter_start:
                break
            if row[0] <= now and row[1] is not None:
                rows.append((row[0], row[1]))
        rows.reverse()
    elapsed = now - quarter_start
    if elapsed <= 0 or not rows or rows[0][0] - quarter_start > MAX_AGE or now - rows[-1][0] > MAX_AGE:
        return None

    total = 0.0
    previous_ts, previous_grid = rows[0]
    if previous_ts - quarter_start > MAX_AGE:
        return None
    total += previous_grid * (previous_ts - quarter_start)
    for ts, grid in rows[1:]:
        if ts - previous_ts > MAX_AGE:
            return None
        total += previous_grid * (ts - previous_ts)
        previous_ts, previous_grid = ts, grid
    total += previous_grid * (now - previous_ts)
    return total / elapsed


def check_quarter_limit(now: float) -> None:
    global quarter_limit_notification
    if not NTFY_TOPIC:
        return
    with lock:
        grid = fresh("grid", now)
        limit_w = max(NTFY_MINIMUM_PEAK_W, peak_info.get("w", 0) or 0)
    average_w = quarter_grid_average(now)
    elapsed = now % 900
    if grid is None or average_w is None or elapsed <= 0:
        return

    projected_w = (average_w * elapsed + grid * (900 - elapsed)) / 900
    quarter = int(now // 900)
    if projected_w <= limit_w:
        return
    priority = 5 if projected_w >= NTFY_MAXIMUM_PRIORITY_PEAK_W else 3
    with quarter_limit_notification_lock:
        if (quarter_limit_notification is not None and
                quarter_limit_notification[0] == quarter and
                quarter_limit_notification[1] >= priority):
            return
        quarter_limit_notification = (quarter, priority)

    if dashboard_language == "nl":
        title = "Kwartierlimiet"
        message = (f"De kwartierlimiet dreigt te worden overschreden: "
                   f"verwacht {projected_w / 1000:.2f} kW bij een limiet van {limit_w / 1000:.2f} kW.")
    else:
        title = "Quarter-hour limit"
        message = (f"The quarter-hour limit may be exceeded: projected average "
                   f"{projected_w / 1000:.2f} kW against a limit of {limit_w / 1000:.2f} kW.")
    threading.Thread(target=send_ntfy, args=(title, message, priority), daemon=True).start()


def send_ntfy(title: str, message: str, priority: int) -> None:
    connection = HTTPSConnection("ntfy.sh", timeout=5)
    try:
        connection.request(
            "POST", f"/{NTFY_TOPIC}", body=message.encode(),
            headers={"Title": title, "Priority": str(priority), "Tags": "warning"},
        )
        response = connection.getresponse()
        response.read()
        if not 200 <= response.status < 300:
            log(f"ntfy notification failed: HTTP {response.status}")
    except (OSError, HTTPException) as e:
        log(f"ntfy notification failed: {e}")
    finally:
        connection.close()


def sampler(path: Path) -> None:
    last = 0
    while True:
        time.sleep(1.05 - (time.time() % 1))  # just after each wall-clock second
        now = time.time()
        ts = int(now)
        if ts <= last:
            if last - ts <= 5:
                continue
            compact(path, cutoff=ts)  # the clock stepped back (NTP sync): rewrite without future samples
            log(f"clock stepped back {last - ts} s; discarded newer samples")
        last = ts
        with lock:
            v = {n: fresh(n, now) for n in sources}
            phases = tuple(fresh(f"phase_l{i}", now) for i in range(1, 4))
            used = acc.pop("water", 0.0)  # litres reported since the previous sample
        g, s, c = v.get("grid"), v.get("solar"), v.get("charger")
        if s is not None:
            s = max(0.0, s)  # inverter standby noise
        if c is not None:
            c = max(0.0, c)
        # Home = what the house uses without the charger = grid + solar - charger.
        # Needs grid and solar (an unconfigured source counts as 0). If only the charger is
        # offline, home becomes grid + solar = the total consumption (the page then shows it
        # as "home + charger, distribution unknown"), so the total never disappears.
        # Clamped at 0 because the sources are not sampled at exactly the same instant.
        home = None
        if all(v[k] is not None for k in ("grid", "solar") if k in v):
            home = max(0.0, (g or 0) + (s or 0) - (c or 0))
        w = None if v.get("water") is None else used * 1000  # millilitres
        row = (ts,) + tuple(None if x is None else int(round(x)) for x in (g, s, c, home))
        row += (None if w is None else int(round(w)),)
        row += tuple(None if x is None else int(round(x)) for x in phases)
        with lock:
            samples.append(row)
            pending.append(row)
        check_quarter_limit(now)


# --------------------------------------------------------------------------- car battery (BMW CarData)
def position_add(ts: float, latitude: float, longitude: float) -> None:
    global car_position
    with lock:
        if car_position is not None and ts < car_position[0]:
            return
    if position_path:
        with io_lock:
            tmp = position_path.with_suffix(".tmp")
            tmp.write_text(json.dumps([ts, latitude, longitude]) + "\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, position_path)
    with lock:
        if car_position is None or ts >= car_position[0]:
            car_position = (ts, latitude, longitude)


def position_load(path: Path) -> None:
    global car_position, position_path
    position_path = path
    try:
        row = json.loads(path.read_text())
        ts, latitude, longitude = float(row[0]), float(row[1]), float(row[2])
    except FileNotFoundError:
        return
    except (IndexError, KeyError, TypeError, ValueError) as e:
        log(f"ignoring invalid saved car location in {path}: {e}")
        return
    if not all(map(math.isfinite, (ts, latitude, longitude))) or not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        log(f"ignoring invalid saved car location in {path}: coordinates out of range")
        return
    with lock:
        car_position = (ts, latitude, longitude)
    log(f"loaded last car location from {path}")


def soc_add(ts: float, value: float, key: str = "") -> None:
    global soc_refresh_guard, soc_refresh_report_ts
    ts = int(ts)
    with lock:
        if soc_events and ts <= soc_events[-1][0]:
            return  # older or duplicate report
        soc_events.append((ts, round(value, 1)))
    log(f"EV control: BMW SoC updated to {value:.1f}% ({key or 'CarData'})")
    with ev_control_lock:
        if soc_refresh_guard and soc_refresh_report_ts is not None and ts > soc_refresh_report_ts:
            soc_refresh_guard = False
            soc_refresh_report_ts = None
            log("EV control: received fresh BMW battery state; grid charging may resume below the configured threshold")
            if ev_control_file is not None:
                save_ev_control_settings(ev_control_settings)
    if soc_path:
        with io_lock, open(soc_path, "a") as f:
            f.write(json.dumps([ts, round(value, 1)]) + "\n")


def bmw_charge_limit_add(ts: float, value: float, key: str = "") -> None:
    global bmw_charge_limit
    if not math.isfinite(value) or not 0 <= value <= 100:
        log(f"EV control: invalid BMW charge limit {value!r} from {key}")
        return
    with lock:
        if bmw_charge_limit is None or ts >= bmw_charge_limit[0]:
            bmw_charge_limit = (int(ts), round(value, 1))
    log(f"EV control: BMW configured charge limit is {value:.1f}%")


def soc_load(path: Path) -> None:
    """Read the saved events, keep 24 h plus the one before it (to continue the line), rewrite the file."""
    global soc_path
    soc_path = path
    rows = []
    try:
        for line in path.read_text().splitlines():
            try:
                ts, v = json.loads(line)
                rows.append((int(ts), float(v)))
            except (ValueError, TypeError):
                pass
    except FileNotFoundError:
        return
    rows.sort()
    cutoff = time.time() - WINDOW
    keep = [r for r in rows if r[0] > cutoff]
    older = [r for r in rows if r[0] <= cutoff]
    soc_events.extend(older[-1:] + keep)
    path.write_text("".join(json.dumps(list(r)) + "\n" for r in soc_events))
    log(f"loaded {len(soc_events)} battery readings from {path}")


# --------------------------------------------------------------------------- persistence
def load(path: Path) -> None:
    legacy = path.with_name("samples-v3.bin")
    older_legacy = path.with_name("samples-v2.bin")
    src = path if path.exists() else legacy if legacy.exists() else older_legacy
    old_format = src != path
    try:
        record = REC if not old_format else REC_V3
        n = src.stat().st_size // record.size
    except FileNotFoundError:
        return
    if src.stat().st_size % record.size:
        # torn write (power loss): drop the partial record, otherwise later appends are misaligned
        with open(src, "r+b") as f:
            f.truncate(n * record.size)
        log(f"repaired {src}: removed a partial trailing record")
    keep = min(n, WINDOW)
    with open(src, "rb") as f:
        f.seek((n - keep) * record.size)
        data = f.read(keep * record.size)
    cutoff = time.time() - WINDOW
    now = int(time.time())
    has_future = False
    for ts, *vals in record.iter_unpack(data):
        if ts > now:
            has_future = True
        if cutoff < ts <= now:
            vals = [None if x == NONE else x for x in vals]
            if src == older_legacy:
                vals[4] = None
            if old_format:
                vals.extend((None, None, None))
            samples.append((ts,) + tuple(vals))
    log(f"loaded {len(samples)} samples from {src}")
    if old_format or has_future:
        compact(path)


def pack(rows) -> bytes:
    return b"".join(REC.pack(ts, *[NONE if x is None else x for x in vals]) for ts, *vals in rows)


def flush(path: Path) -> None:
    with io_lock:
        with lock:
            batch = pending[:]
        if batch:
            try:
                with open(path, "ab") as f:
                    f.write(pack(batch))
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as e:
                log(f"cannot persist samples: {type(e).__name__}: {e}")
            else:
                with lock:
                    del pending[:len(batch)]


def compact(path: Path, cutoff: int = None) -> None:
    """Rewrite the file with only the last 24 h (called hourly)."""
    with io_lock:
        with lock:
            snap = [s for s in samples if cutoff is None or s[0] < cutoff]
            if cutoff is not None:
                while samples and samples[-1][0] >= cutoff:
                    samples.pop()
                pending[:] = [r for r in pending if r[0] < cutoff]
        tmp = path.with_suffix(".tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(pack(snap))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError as e:
            log(f"cannot compact samples: {type(e).__name__}: {e}")
            return
        with lock:
            pending.clear()


def persist_loop(path: Path) -> None:
    last_compact = time.time()
    while True:
        time.sleep(60)  # one small append per minute keeps SD-card wear negligible
        flush(path)
        if time.time() - last_compact > 3600:
            compact(path)
            last_compact = time.time()


# --------------------------------------------------------------------------- web
def extras(history: bool = False) -> dict:
    """Monthly peak and car battery for the page."""
    with lock:
        out = {"peak": {k: peak_info.get(k) for k in ("w", "at", "avg")} if peak_info else None,
               "soc_on": soc_on, "soc_last": list(soc_events[-1]) if soc_events else None,
               "soc_charge_limit": list(bmw_charge_limit) if bmw_charge_limit else None}
        if car_position and reference_position:
            ts, latitude, longitude = car_position
            lat1, lon1 = map(math.radians, reference_position)
            lat2, lon2 = math.radians(latitude), math.radians(longitude)
            dlat, dlon = lat2 - lat1, lon2 - lon1
            a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
            out["car_distance"] = {"km": 6371.0088 * 2 * math.asin(math.sqrt(min(1.0, a))),
                                   "at": int(ts), "name": reference_name}
        if history and soc_on:
            cutoff = time.time() - WINDOW
            ev = [list(e) for e in soc_events if e[0] > cutoff]
            before = [list(e) for e in soc_events if e[0] <= cutoff][-1:]
            out["soc"] = before + ev
    if out["peak"] is not None:
        out["peak"]["avg"] = quarter_grid_average(time.time())
    out["ev_control"] = ev_control_snapshot()
    out["charger_session"] = charger_session_snapshot()
    return out


def ev_control_limits(alfen_cfg: dict) -> tuple:
    phases = alfen_cfg.get("phases", 1)
    max_current = alfen_cfg.get("max_current_a", 16)
    voltage = alfen_cfg.get("voltage", EV_CONTROL_VOLTAGE)
    for name, value in (("phases", phases), ("max_current_a", max_current), ("voltage", voltage)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            sys.exit(f'Alfen "{name}" must be a positive number')
    if any(int(value) != value for value in (phases, max_current, voltage)):
        sys.exit('Alfen "phases", "max_current_a", and "voltage" must be whole numbers')
    unit_w = int(phases) * int(voltage)
    minimum_w = EV_CONTROL_MIN_A * unit_w
    maximum_w = int(max_current) * unit_w
    if maximum_w < minimum_w:
        sys.exit(f'Alfen "max_current_a" must be at least {EV_CONTROL_MIN_A} A')
    return minimum_w, maximum_w, unit_w


def validate_ev_settings(settings: dict, minimum_w: int, maximum_w: int) -> dict:
    if not isinstance(settings, dict):
        raise ValueError("settings must be an object")
    values = {}
    for key, low, high, default in (
        ("injection_w", 0, 1400, 0),
        ("minimum_w", minimum_w, maximum_w, minimum_w),
        ("free_charge_to_pct", 30, 100, 80),
    ):
        value = settings.get(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or int(value) != value:
            raise ValueError(f"{key} must be a whole number")
        if not low <= value <= high:
            unit = "%" if key == "free_charge_to_pct" else "W"
            raise ValueError(f"{key} must be between {low} and {high}{unit}")
        if key == "free_charge_to_pct" and value % 5:
            raise ValueError(f"{key} must use 5% steps")
        values[key] = int(value)
    return values


def setup_ev_control(alfen_cfg: dict, data_dir: Path) -> None:
    global ev_control_file, ev_control_settings, ev_control_max_w, ev_control_active
    global alfen_control_config, ev_control_recovery, soc_refresh_guard
    global soc_refresh_report_ts, soc_refresh_last_at, soc_refresh_until
    minimum_w, ev_control_max_w, _unit_w = ev_control_limits(alfen_cfg)
    alfen_control_config = dict(alfen_cfg)
    ev_control_file = data_dir / "ev-control.json"
    defaults = {"injection_w": 0, "minimum_w": minimum_w, "free_charge_to_pct": 80}
    try:
        saved = json.loads(ev_control_file.read_text())
    except FileNotFoundError:
        saved = {}
    except (OSError, json.JSONDecodeError) as e:
        sys.exit(f"cannot read {ev_control_file}: {e}")
    if not isinstance(saved, dict) or type(saved.get("managed", False)) is not bool:
        sys.exit(f"invalid EV control settings in {ev_control_file}: expected an object")
    ev_control_recovery = saved.pop("managed", False)
    refresh_values = {}
    for key in ("soc_refresh_at", "soc_refresh_until", "soc_refresh_soc_ts"):
        value = saved.pop(key, None)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                  or value < 0 or value > 4102444800 or not math.isfinite(value)):
            sys.exit(f"invalid {key} in {ev_control_file}: expected a non-negative timestamp")
        refresh_values[key] = value
    soc_refresh_last_at = refresh_values["soc_refresh_at"]
    soc_refresh_until = refresh_values["soc_refresh_until"]
    soc_refresh_report_ts = refresh_values["soc_refresh_soc_ts"]
    soc_refresh_guard = soc_refresh_report_ts is not None
    saved.pop("quarter_limit_w", None)
    try:
        ev_control_settings = validate_ev_settings({**defaults, **saved}, minimum_w, ev_control_max_w)
    except (TypeError, ValueError) as e:
        sys.exit(f"invalid EV control settings in {ev_control_file}: {e}")
    unit_w = int(alfen_cfg.get("phases", 1)) * int(alfen_cfg.get("voltage", EV_CONTROL_VOLTAGE))
    if ev_control_settings["minimum_w"] % unit_w:
        sys.exit(f"saved minimum charging speed in {ev_control_file} must match a whole current step ({unit_w} W)")
    ev_control_active = ev_control_recovery


def save_ev_control_settings(settings: dict, managed=None) -> None:
    global ev_control_recovery
    if managed is None:
        managed = ev_control_recovery
    tmp = ev_control_file.with_suffix(".tmp")
    state = {
        "managed": managed,
        "soc_refresh_at": soc_refresh_last_at,
        "soc_refresh_until": soc_refresh_until,
        "soc_refresh_soc_ts": soc_refresh_report_ts,
        **settings,
    }
    with io_lock:
        tmp.write_text(json.dumps(state, indent=2) + "\n")
        os.replace(tmp, ev_control_file)
    ev_control_recovery = managed


def ev_control_snapshot() -> dict:
    target_w = status = None
    with lock:
        monthly_peak = peak_info.get("w", 0) or 0
    with ev_control_lock:
        active = ev_control_active
    with ev_control_lock:
        deactivating = ev_control_runtime["deactivating"]
    if not active and not deactivating:
        target_w, status, _amps = calculate_ev_target()
    with ev_control_lock:
        state = {
            "available": "charger" in sources and "grid" in sources,
            "enabled": ev_control_active,
            "max_w": ev_control_max_w,
            "quarter_limit_w": max(3000, monthly_peak),
            "minimum_possible_w": EV_CONTROL_MIN_A * int(alfen_control_config.get("phases", 1)) *
                                  int(alfen_control_config.get("voltage", EV_CONTROL_VOLTAGE)),
            "current_step_w": int(alfen_control_config.get("phases", 1)) *
                              int(alfen_control_config.get("voltage", EV_CONTROL_VOLTAGE)),
            **ev_control_settings,
            **ev_control_runtime,
        }
        if not ev_control_active and not state["deactivating"]:
            state.update(target_w=target_w, status=status)
    return state


def charger_session_snapshot() -> dict:
    """Summarize the Alfen socket state from readings we already collect."""
    now = time.time()
    with lock:
        charger = latest.get("charger")
        limit = latest.get("charger_current_limit_a")
    with ev_control_lock:
        ev_active = ev_control_active
        ev_status = ev_control_runtime["status"]
        ev_target = ev_control_runtime["target_w"]
    if charger is None or now - charger[1] > MAX_AGE * 2:
        return {"status": "offline", "power_w": None, "current_limit_a": None}
    power = float(charger[0])
    limit_a = float(limit[0]) if limit is not None and now - limit[1] <= MAX_AGE * 2 else None
    reported_soc = soc_events[-1][1] if soc_events else None
    target_soc = bmw_charge_limit[1] if bmw_charge_limit else None
    charging_complete = reported_soc is not None and target_soc is not None and reported_soc >= target_soc

    if ev_active and ev_target == 0:
        status = "finished" if charging_complete else "paused"
    elif power >= 50:
        status = "charging"
    elif limit_a is not None and limit_a <= 0.1:
        status = "disconnected"
    else:
        status = "finished" if charging_complete else "ready"
    return {"status": status, "power_w": power, "current_limit_a": limit_a}


def estimated_ev_soc(now: float) -> tuple:
    """Estimate SoC by treating each delivered kWh as one percentage point."""
    with soc_energy_lock:
        with lock:
            if not soc_events:
                return None, None, False
            soc_ts, reported_soc = soc_events[-1]
            latest_charger = latest.get("charger")
            reset = soc_energy_cache["soc_ts"] != soc_ts
            if reset:
                all_rows = list(samples)
                previous = next((row for row in reversed(all_rows) if row[0] <= soc_ts), None)
                points = [row for row in all_rows if row[0] > (previous[0] if previous else soc_ts)]
            else:
                points = []
                for row in reversed(samples):
                    if row[0] <= soc_energy_cache["last_ts"]:
                        break
                    points.append(row)
                points.reverse()

        if reset:
            complete = True
            if previous is not None:
                base_ts, base_w = previous[0], max(0, previous[3]) if previous[3] is not None else None
                complete = base_w is not None and soc_ts - base_ts <= 15
            elif points and points[0][0] - soc_ts <= 15 and points[0][3] is not None:
                base_ts, base_w = soc_ts, None
            else:
                base_ts, base_w, complete = soc_ts, None, False
            soc_energy_cache.update(soc_ts=soc_ts, last_ts=base_ts, last_w=base_w, wh=0.0, complete=complete)

        last_ts = soc_energy_cache["last_ts"]
        last_w = soc_energy_cache["last_w"]
        for row in points:
            ts, watts = row[0], max(0, row[3]) if row[3] is not None else None
            if ts <= last_ts:
                continue
            if last_w is None:
                if watts is None or ts - soc_ts > 15:
                    soc_energy_cache["complete"] = False
                last_ts, last_w = ts, watts
                continue
            dt = ts - last_ts
            if dt > 15 or watts is None or last_w is None:
                soc_energy_cache["complete"] = False
            elif soc_energy_cache["complete"]:
                soc_energy_cache["wh"] += (last_w + watts) * 0.5 * dt / 3600
            last_ts, last_w = ts, watts
        if latest_charger and latest_charger[1] > last_ts:
            ts = latest_charger[1]
            watts = max(0, latest_charger[0])
            dt = ts - last_ts
            if dt > 15 or watts is None or last_w is None:
                soc_energy_cache["complete"] = False
            elif soc_energy_cache["complete"]:
                soc_energy_cache["wh"] += (last_w + watts) * 0.5 * dt / 3600
            last_ts, last_w = ts, watts
        soc_energy_cache["last_ts"], soc_energy_cache["last_w"] = last_ts, last_w
        complete = soc_energy_cache["complete"]
        estimated = min(100.0, reported_soc + soc_energy_cache["wh"] / 1000) if complete else None
    return reported_soc, estimated, complete


def calculate_ev_target(now: float = None) -> tuple:
    now = time.time() if now is None else now
    with lock:
        grid = fresh("grid", now)
        charger_w = fresh("charger", now)
        monthly_peak = peak_info.get("w", 0) or 0
    quarter_avg = quarter_grid_average(now)
    with ev_control_lock:
        settings = dict(ev_control_settings)
        maximum_w = ev_control_max_w
        phases = int(alfen_control_config.get("phases", 1))
        voltage = int(alfen_control_config.get("voltage", EV_CONTROL_VOLTAGE))
    if grid is None or charger_w is None or quarter_avg is None:
        return None, "Waiting for valid P1, charger, and quarter-hour samples", None

    unit_w = phases * voltage
    physical_minimum_w = EV_CONTROL_MIN_A * unit_w
    minimum_w = settings["minimum_w"]
    export_w = max(0.0, -grid)
    charging = charger_w >= physical_minimum_w * 0.5
    reported_soc, estimated_soc, estimate_complete = estimated_ev_soc(now) if soc_on else (None, None, False)
    with lock:
        reported_soc_ts = soc_events[-1][0] if soc_events else None
    with ev_control_lock:
        refresh_guard = soc_refresh_guard
    free_charge_to_pct = settings["free_charge_to_pct"]
    soc_age = now - reported_soc_ts if reported_soc_ts is not None else None
    soc_is_fresh = soc_age is not None and 0 <= soc_age <= 1800
    soc_status = None
    solar_export_required = (
        not soc_on or not soc_is_fresh or reported_soc is None or refresh_guard or
        max(reported_soc, estimated_soc or 0) >= free_charge_to_pct
    )
    if solar_export_required:
        if not soc_on or reported_soc is None:
            soc_status = "BMW battery data unavailable; charging requires configured solar export"
        elif not soc_is_fresh:
            soc_status = "BMW battery data is stale; charging requires configured solar export"
        elif refresh_guard:
            soc_status = "Waiting for fresh BMW battery data; charging requires configured solar export"
        else:
            soc_status = "BMW free-charge threshold reached; charging requires configured solar export"
        solar_surplus = max(0.0, charger_w - grid) if charging else export_w
        required_surplus = max(1, settings["injection_w"])
        if solar_surplus < required_surplus:
            if charging and settings["injection_w"] > 0:
                return 0, "Available solar surplus below export threshold; charging paused", 0
            return 0, "Configured export threshold not reached", 0
        solar_target = max(minimum_w, solar_surplus)
    else:
        solar_target = max(minimum_w, charger_w - grid) if charging else max(minimum_w, export_w)
        if not estimate_complete:
            soc_status = (f"BMW estimate unavailable; recent SoC {reported_soc:.1f}% is below "
                          f"{free_charge_to_pct}% target; grid charging permitted")

    elapsed = now % 900
    remaining = max(1.0, 900 - elapsed)
    quarter_limit_w = max(3000, monthly_peak)
    grid_limit = (quarter_limit_w * 900 - quarter_avg * elapsed) / remaining
    allowed_w = max(0.0, charger_w + grid_limit - grid)
    target_w = min(maximum_w, solar_target, allowed_w)
    amps = int(target_w // unit_w)
    target_w = amps * unit_w
    if target_w < physical_minimum_w:
        return 0, "Quarter-hour limit reached; charging paused", 0
    if target_w < minimum_w:
        return target_w, "Quarter-hour limit reduced charging below configured minimum", amps
    if solar_export_required:
        return target_w, soc_status, amps
    if soc_status:
        return target_w, soc_status, amps
    return target_w, "Charging speed calculated", amps


def ev_control_safe_amps(settings: dict = None) -> int:
    settings = ev_control_settings if settings is None else settings
    unit_w = int(alfen_control_config.get("phases", 1)) * int(alfen_control_config.get("voltage", EV_CONTROL_VOLTAGE))
    return settings["minimum_w"] // unit_w


def ev_control_loop() -> None:
    global soc_refresh_guard, soc_refresh_report_ts, soc_refresh_last_at, soc_refresh_until
    charger = sources["charger"]
    last_amps = None
    last_pause_command_at = -math.inf
    with ev_control_lock:
        last_soc_refresh_at = soc_refresh_last_at if soc_refresh_last_at is not None else -math.inf
        soc_refresh_resume_at = soc_refresh_until if soc_refresh_until and soc_refresh_until > time.time() else None
        soc_refresh_started_soc_ts = soc_refresh_report_ts
        if soc_refresh_until is not None and soc_refresh_resume_at is None:
            soc_refresh_until = None
            save_ev_control_settings(ev_control_settings)
    last_logged_decision = None
    was_active = False
    mode_disabled = False
    while True:
        now = time.time()
        target_w, status, amps = None, "Waiting for valid P1 and charger readings", None
        try:
            with charger_poll_lock:
                with ev_control_lock:
                    enabled = ev_control_active
                    settings = dict(ev_control_settings)
                target_w, status, amps = calculate_ev_target(now)
                with lock:
                    charger_w = fresh("charger", now)
                if enabled:
                    reported_soc, estimated_soc, estimate_complete = estimated_ev_soc(now) if soc_on else (None, None, False)
                    if (soc_refresh_resume_at is None and soc_on and estimate_complete and reported_soc is not None
                            and estimated_soc is not None and reported_soc < settings["free_charge_to_pct"]
                            <= estimated_soc and charger_w is not None
                            and charger_w >= EV_CONTROL_MIN_A * int(alfen_control_config.get("phases", 1)) *
                            int(alfen_control_config.get("voltage", EV_CONTROL_VOLTAGE)) * 0.5
                            and now - last_soc_refresh_at >= 1800):
                        with lock:
                            current_soc_ts = soc_events[-1][0] if soc_events else None
                        with ev_control_lock:
                            soc_refresh_guard = True
                            soc_refresh_report_ts = current_soc_ts
                            soc_refresh_last_at = now
                            soc_refresh_until = now + 10
                            save_ev_control_settings(ev_control_settings, managed=True)
                        charger.set_paused(True)
                        charger.set_green_mode()
                        soc_refresh_started_soc_ts = current_soc_ts
                        soc_refresh_resume_at = soc_refresh_until
                        last_soc_refresh_at = now
                        last_amps = 0
                        mode_disabled = False
                        log("EV control: briefly paused charging to request fresh BMW battery data")

                    if soc_refresh_resume_at is not None and now < soc_refresh_resume_at:
                        target_w, amps = 0, 0
                        status = "Brief charging pause to refresh BMW battery data"
                        if last_amps != 0:
                            charger.set_paused(True)
                            charger.set_green_mode()
                        last_amps = 0
                    else:
                        if soc_refresh_resume_at is not None:
                            soc_refresh_resume_at = None
                            with ev_control_lock:
                                soc_refresh_until = None
                                save_ev_control_settings(ev_control_settings)
                            with lock:
                                report_updated = bool(
                                    soc_events and soc_refresh_started_soc_ts is not None and
                                    soc_events[-1][0] > soc_refresh_started_soc_ts
                                )
                            if report_updated:
                                with ev_control_lock:
                                    soc_refresh_guard = False
                                    soc_refresh_report_ts = None
                                    save_ev_control_settings(ev_control_settings)
                        target_w, status, amps = calculate_ev_target(now)
                    if target_w is None:
                        target_w, amps = 0, 0
                    if soc_refresh_resume_at is not None:
                        pass
                    elif amps == 0:
                        physical_minimum_w = EV_CONTROL_MIN_A * int(alfen_control_config.get("phases", 1)) * int(
                            alfen_control_config.get("voltage", EV_CONTROL_VOLTAGE))
                        charger_started_while_paused = (
                            charger_w is not None and charger_w >= physical_minimum_w * 0.5 and
                            now - last_pause_command_at >= 30
                        )
                        if charger_started_while_paused:
                            log("EV control: Alfen is using power while target is 0 kW; reapplying charging pause")
                        if last_amps != 0 or charger_started_while_paused:
                            charger.set_paused(True)
                            last_pause_command_at = now
                        if last_amps != 0:
                            charger.set_green_mode()
                            mode_disabled = False
                        last_amps = 0
                    else:
                        if last_amps != amps or not mode_disabled:
                            charger.set_current(amps, service_mode=not mode_disabled)
                            mode_disabled = True
                        if last_amps in (None, 0):
                            charger.set_paused(False)
                        last_amps = amps
                    was_active = True
                    managed = True
                else:
                    if was_active or ev_control_recovery:
                        with ev_control_lock:
                            ev_control_runtime.update(
                                status="Disabling EV control: setting safe charging limit",
                                deactivating=True,
                            )
                        charger.set_current(ev_control_safe_amps(settings))
                        log("EV control: safe charging limit set during deactivation")
                        with ev_control_lock:
                            ev_control_runtime.update(
                                status="Disabling EV control: restoring Green charging mode"
                            )
                        charger.set_green_mode()
                        log("EV control: Green charging mode restored during deactivation")
                        with ev_control_lock:
                            ev_control_runtime.update(
                                status="Disabling EV control: clearing charging pause"
                            )
                        charger.set_paused(False)
                        log("EV control: charging pause cleared; deactivation complete")
                        last_amps = None
                        was_active = False
                        mode_disabled = False
                        if ev_control_recovery:
                            save_ev_control_settings(settings, False)
                        with ev_control_lock:
                            ev_control_runtime.update(
                                status="EV control disabled; charger settings restored",
                                deactivating=False,
                            )
                        status = "EV control disabled; charger settings restored"
                    else:
                        with ev_control_lock:
                            ev_control_runtime.update(
                                status="EV control disabled; charger settings restored",
                                deactivating=False,
                            )
                        status = "EV control disabled; charger settings restored"
                    managed = False
            with lock:
                report_soc = soc_events[-1][1] if soc_events else None
                report_soc_ts = soc_events[-1][0] if soc_events else None
                grid_w = fresh("grid", time.time())
                charger_w = fresh("charger", time.time())
            with ev_control_lock:
                log_settings = dict(ev_control_settings)
                log_threshold = log_settings.get("free_charge_to_pct")
                log_injection = log_settings.get("injection_w")
            decision = (status, target_w is None or target_w <= 0)
            if decision != last_logged_decision:
                decision_time = time.time()
                estimated = estimated_ev_soc(decision_time)[1] if soc_on else None
                soc_age = decision_time - report_soc_ts if report_soc_ts is not None else None
                export_w = max(0, -grid_w) if grid_w is not None else None
                soc_text = f"{report_soc}% (age={soc_age:.0f}s)" if soc_age is not None else "unavailable"
                log(f"EV control: decision {'active' if enabled else 'dry run'}; target={target_w} W; "
                    f"status={status}; BMW SoC={soc_text}")
                log(
                    f"EV control: readings grid={grid_w} W, export={export_w} W, charger={charger_w} W; "
                    f"BMW estimate={estimated}%, "
                    f"grid-free target={log_threshold}%, injection threshold={log_injection} W"
                )
                last_logged_decision = decision
            with ev_control_lock:
                ev_control_runtime.update(target_w=target_w, status=status, managed=managed)
        except Exception as e:
            with ev_control_lock:
                ev_control_runtime.update(target_w=target_w, status=f"Control error: {type(e).__name__}", managed=enabled)
            log(f"EV control: ERROR {type(e).__name__}: {e}")
        time.sleep(10)


def charger_polling_state() -> dict:
    # No lock: the pollers hold charger_poll_lock for the whole Alfen exchange (seconds),
    # and reading one bool is atomic. Taking the lock here stalled /api/live every poll.
    return {"available": "charger" in sources, "paused": charger_poll_paused}


def three_phase_available() -> bool:
    now = time.time()
    with lock:
        return "grid" in sources and fresh("three_phase", now) is True


HISTORY_CACHE_S = 10  # the 24 h bucketing is costly; several tabs/reloads share one result
_history_cache: tuple = (0.0, None)
_history_mu = threading.Lock()


def build_history() -> dict:
    now = int(time.time())
    cutoff = now - WINDOW
    with lock:
        snap = [s for s in samples if s[0] > cutoff]
    buckets: dict = {}
    for ts, *vals in snap:
        b = buckets.setdefault(ts // HISTORY_STEP, [0, 0, [0] * len(SAMPLE_FIELDS), [0] * len(SAMPLE_FIELDS)])
        b[0] += 1
        b[1] += ts
        for i, x in enumerate(vals):
            if x is not None:
                b[2][i] += x
                b[3][i] += 1
    keys = sorted(buckets)
    out = {"t": [round(buckets[k][1] / buckets[k][0]) for k in keys]}
    for i, name in enumerate(SAMPLE_FIELDS):
        out[name] = [  # powers are averaged, water volumes are summed
            None if not buckets[k][3][i] else buckets[k][2][i] if name == "water"
            else round(buckets[k][2][i] / buckets[k][3][i])
            for k in keys
        ]
    out["until"] = snap[-1][0] if snap else now - 1
    return out


def history_payload() -> dict:
    global _history_cache
    with _history_mu:  # one build at a time; the others reuse it
        built_at, cached = _history_cache
        if cached is None or time.monotonic() - built_at >= HISTORY_CACHE_S:
            cached = build_history()
            _history_cache = (time.monotonic(), cached)
    now = int(time.time())
    out = dict(cached)  # "until" belongs to the cached buckets, so /api/live continues without a gap
    out["water_at"] = int(water_info["at"]) if water_info["at"] else None
    out["water_interval"] = water_info["interval"]
    out["now"] = now
    out["language"] = dashboard_language
    out["three_phase"] = three_phase_available()
    out["appliances"] = dashboard_appliances
    out["charger_polling"] = charger_polling_state()
    out["src"] = source_status()
    out.update(extras(history=True))
    return out


def live_payload(since: int) -> dict:
    now = int(time.time())
    out: list = []
    reload = since < now - 120 or since > now + 5  # client away too long, just started, or clock stepped back: refetch history
    if not reload:
        with lock:
            for s in reversed(samples):
                if s[0] <= since:
                    break
                out.append(s)
        out.reverse()
    return {"now": now, "reload": reload, "samples": out, "src": source_status(),
            "water_at": int(water_info["at"]) if water_info["at"] else None,
            "water_interval": water_info["interval"], "language": dashboard_language,
            "three_phase": three_phase_available(), "appliances": dashboard_appliances,
            "charger_polling": charger_polling_state(), **extras()}


def source_status() -> dict:
    now = time.time()
    with lock:
        return {n: fresh(n, now) is not None for n in sources}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive: one TCP connection for the 1 Hz polling
    timeout = 30  # drop idle connections (a vanished phone otherwise keeps a thread forever)

    def log_message(self, *args) -> None:
        pass

    def reply(self, body: bytes, ctype: str, status: int = 200, cache: str = "no-store") -> None:
        headers = [("Content-Type", ctype), ("Cache-Control", cache)]
        if len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body = gzip.compress(body, 5)
            headers.append(("Content-Encoding", "gzip"))
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path.startswith("/static/") and url.path[8:] in STATIC:  # app icon + manifest (fixed list)
            f = HERE / "static" / url.path[8:]
            try:
                self.reply(f.read_bytes(), STATIC[url.path[8:]], cache="public, max-age=86400")
            except FileNotFoundError:
                self.reply(b"not found", "text/plain", 404)
            except OSError as e:  # e.g. the service user may not read the file: say so once, don't spam
                if not getattr(Handler, "_warned", False):
                    Handler._warned = True
                    log(f"cannot read {f}: {e.strerror}. Fix with: sudo chmod -R a+rX {HERE / 'static'}")
                self.reply(b"not readable", "text/plain", 500)
        elif url.path in ("/", "/index.html"):
            self.reply((HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path == "/api/history":
            self.reply(json.dumps(history_payload()).encode(), "application/json")
        elif url.path == "/api/live":
            try:
                since = int(parse_qs(url.query).get("since", ["0"])[0])
            except ValueError:
                since = 0
            self.reply(json.dumps(live_payload(since)).encode(), "application/json")
        else:
            self.reply(b"not found", "text/plain", 404)

    def do_POST(self) -> None:
        global charger_poll_paused, ev_control_active, ev_control_settings
        url = urlparse(self.path)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if not 0 < length <= 1024:
            self.close_connection = True  # body not consumed: don't reuse this connection
            self.reply(b"invalid request size", "text/plain", 400)
            return
        raw = self.rfile.read(length)  # always consume the body so keep-alive stays in sync
        if url.path not in ("/api/charger-polling", "/api/ev-control"):
            self.reply(b"not found", "text/plain", 404)
            return
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self.reply(b"expected application/json", "text/plain", 415)
            return
        try:
            body = json.loads(raw)
        except ValueError:
            self.reply(b"invalid JSON request", "text/plain", 400)
            return
        if url.path == "/api/ev-control":
            if ev_control_file is None or "charger" not in sources or "grid" not in sources:
                self.reply(b"EV control requires configured Alfen and HomeWizard sources", "text/plain", 409)
                return
            if not isinstance(body, dict) or type(body.get("enabled")) is not bool:
                self.reply(b'"enabled" must be a boolean', "text/plain", 400)
                return
            if body["enabled"] and "password" not in alfen_control_config:
                self.reply(b"EV control requires the Alfen web password in config.json", "text/plain", 409)
                return
            try:
                minimum_w, maximum_w, unit_w = ev_control_limits(alfen_control_config)
                with ev_control_lock:
                    current_settings = dict(ev_control_settings)
                settings = validate_ev_settings({**current_settings, **body}, minimum_w, maximum_w)
                if settings["minimum_w"] % unit_w:
                    raise ValueError(f"minimum_w must use {unit_w} W current steps")
            except (TypeError, ValueError) as e:
                self.reply(str(e).encode(), "text/plain", 400)
                return
            with charger_poll_lock:
                if body["enabled"] and charger_poll_paused:
                    self.reply(b"resume Alfen polling before enabling EV control", "text/plain", 409)
                    return
                try:
                    save_ev_control_settings(settings, body["enabled"] or ev_control_recovery)
                except OSError as e:
                    if not body["enabled"]:
                        with ev_control_lock:
                            ev_control_settings = settings
                            ev_control_active = False
                    log(f"cannot save EV control settings: {e}")
                    self.reply(b"could not save EV control settings", "text/plain", 500)
                    return
                with ev_control_lock:
                    ev_control_settings = settings
                    ev_control_active = body["enabled"]
                    if not body["enabled"]:
                        log("EV control: deactivation requested; waiting for charger commands")
                        ev_control_runtime.update(
                            target_w=None,
                            status="Disabling EV control: waiting for charger requests",
                            managed=False,
                            deactivating=True,
                        )
                    else:
                        ev_control_runtime.update(
                            status="Automatic control is starting",
                            managed=True,
                            deactivating=False,
                        )
            self.reply(json.dumps(ev_control_snapshot()).encode(), "application/json")
            return
        if not isinstance(body, dict) or type(body.get("paused")) is not bool:
            self.reply(b'"paused" must be a boolean', "text/plain", 400)
            return
        with charger_poll_lock:
            if "charger" not in sources:
                self.reply(b"Alfen charger is not configured", "text/plain", 409)
                return
            if body["paused"] and ev_control_active:
                self.reply(b"disable EV control before pausing Alfen polling", "text/plain", 409)
                return
            if body["paused"]:
                close = getattr(sources["charger"], "close", None)
                if close:
                    close()
            charger_poll_paused = body["paused"]
            if charger_poll_paused:
                with lock:
                    latest.pop("charger", None)
            state = {"available": True, "paused": charger_poll_paused}
        self.reply(json.dumps(state).encode(), "application/json")


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if not isinstance(exc, (ConnectionError, TimeoutError)):  # a browser closing a page is normal, not an error
            log(f"request from {client_address[0]} failed: {exc!r}")


# --------------------------------------------------------------------------- main
def main() -> None:
    global soc_on, reference_position, reference_name, dashboard_language, dashboard_appliances
    global NTFY_TOPIC, NTFY_MINIMUM_PEAK_W, NTFY_MAXIMUM_PRIORITY_PEAK_W
    global soc_refresh_guard, soc_refresh_report_ts
    cfg_path = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "config.json"
    cfg = json.loads(cfg_path.read_text())
    ntfy_config = cfg.get("ntfy", {})
    if not isinstance(ntfy_config, dict):
        sys.exit('"ntfy" must be an object with an optional "topic"')
    ntfy_topic = ntfy_config.get("topic")
    if ntfy_topic is not None and (
        not isinstance(ntfy_topic, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ntfy_topic)
    ):
        sys.exit('"ntfy.topic" must be 1-64 letters, digits, hyphens, or underscores')
    NTFY_TOPIC = ntfy_topic
    minimum_peak_w = ntfy_config.get("minimum_peak_w", 3000)
    maximum_priority_peak_w = ntfy_config.get("maximum_priority_peak_w", 4000)
    for key, value in (("minimum_peak_w", minimum_peak_w),
                       ("maximum_priority_peak_w", maximum_priority_peak_w)):
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0):
            sys.exit(f'"ntfy.{key}" must be a positive number')
    if maximum_priority_peak_w < minimum_peak_w:
        sys.exit('"ntfy.maximum_priority_peak_w" must be at least "ntfy.minimum_peak_w"')
    NTFY_MINIMUM_PEAK_W = minimum_peak_w
    NTFY_MAXIMUM_PRIORITY_PEAK_W = maximum_priority_peak_w
    dashboard_language = cfg.get("language", "nl")
    if dashboard_language not in ("en", "nl"):
        sys.exit('"config "language" must be "en" or "nl"')
    appliance_config = cfg.get("appliances", {})
    if not isinstance(appliance_config, dict):
        sys.exit('"appliances" must be an object with optional "3phase", "l1", "l2", and "l3" names')
    if any(key not in ("3phase", "l1", "l2", "l3") for key in appliance_config):
        sys.exit('"appliances" may only contain "3phase", "l1", "l2", and "l3"')
    if any(not isinstance(value, str) for value in appliance_config.values()):
        sys.exit('each "appliances" entry must be a string')
    dashboard_appliances = {key: value.strip() for key, value in appliance_config.items() if value.strip()}
    reference_position, reference_name = parse_reference_position(cfg)

    homewizard_cfg = cfg.get("homewizard")
    p1 = P1(homewizard_cfg) if homewizard_cfg else None
    if p1:
        intervals["grid"] = poll_interval(homewizard_cfg, 1, "homewizard")
        for i in range(1, 4):
            intervals[f"phase_l{i}"] = intervals["grid"]
        sources["grid"] = make_grid(p1)
    if "sma" in cfg:
        intervals["solar"] = poll_interval(cfg["sma"], 1, "sma")
        sources["solar"] = make_sma(cfg["sma"])
    if "alfen" in cfg:
        intervals["charger"] = poll_interval(cfg["alfen"], 10, "alfen")  # be gentle with the charger
        sources["charger"] = make_alfen(cfg["alfen"])
    water_cfg = homewizard_cfg.get("water") if homewizard_cfg else None
    if water_cfg is None and cfg.get("water"):  # accept the former top-level setting
        water_cfg = cfg["water"]
    if water_cfg is not None and water_cfg is not False:
        if not isinstance(water_cfg, (bool, dict)):
            sys.exit('HomeWizard "water" must be an object or true')
        if not p1:
            sys.exit('"homewizard" is required to read its nested water meter')
        intervals["water"] = poll_interval(homewizard_cfg, 1, "homewizard")
        water_info["interval"] = water_report_interval(water_cfg)
        sources["water"] = make_water(p1)
    if not sources and "bmw" not in cfg:
        sys.exit("config has none of: homewizard, sma, alfen, bmw")

    data_dir = Path(cfg.get("data_dir") or os.environ.get("STATE_DIRECTORY") or HERE / "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    if "alfen" in cfg:
        setup_ev_control(cfg["alfen"], data_dir)
    if len(sys.argv) > 2 and sys.argv[2] == "bmw-login":  # one-time authorisation, then exit
        import bmw
        if "bmw" not in cfg:
            sys.exit('add a "bmw" section with your CarData client_id to the config first')
        return bmw.login(cfg["bmw"], data_dir)
    path = data_dir / "samples-v4.bin"
    load(path)

    if "bmw" in cfg:
        import bmw
        soc_on = True
        soc_load(data_dir / "soc.jsonl")
        with lock:
            latest_soc_ts = soc_events[-1][0] if soc_events else None
        with ev_control_lock:
            if (soc_refresh_guard and soc_refresh_report_ts is not None and latest_soc_ts is not None
                    and latest_soc_ts > soc_refresh_report_ts):
                soc_refresh_guard = False
                soc_refresh_report_ts = None
                log("EV control: saved BMW battery data is newer than the last refresh pause")
                if ev_control_file is not None:
                    save_ev_control_settings(ev_control_settings)
        if reference_position:
            position_load(data_dir / "car-position.json")
        stream = bmw.Stream(cfg["bmw"], bmw.Tokens(cfg["bmw"], data_dir / "bmw-tokens.json"),
                            soc_add, log, position_add if reference_position else None,
                            bmw_charge_limit_add)
        threading.Thread(target=stream.run, daemon=True).start()
    for name, read in sources.items():
        threading.Thread(target=poller, args=(name, read), daemon=True).start()
    if "charger" in sources:
        threading.Thread(target=ev_control_loop, daemon=True).start()
    threading.Thread(target=sampler, args=(path,), daemon=True).start()
    threading.Thread(target=persist_loop, args=(path,), daemon=True).start()

    try:
        server = Server((cfg.get("bind", "0.0.0.0"), cfg.get("port", 8080)), Handler)
    except OSError as e:
        port = cfg.get("port", 8080)
        hint = {13: "no permission for this port: ports below 1024 need the systemd unit with AmbientCapabilities=CAP_NET_BIND_SERVICE "
                    "(copy the new energy-monitor.service and run 'systemctl daemon-reload'), or use \"port\": 8080",
                98: "something else already listens on this port (an older copy of this program still running? "
                    "check with: sudo ss -ltnp | grep :" + str(port) + ")"}.get(e.errno, "")
        sys.exit(f"cannot listen on port {port}: {e.strerror}. {hint}")

    def stop(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log(f"serving on http://{cfg.get('bind', '0.0.0.0')}:{cfg.get('port', 8080)}  sources: {', '.join(sources)}")
    server.serve_forever()
    flush(path)
    log("stopped")


if __name__ == "__main__":
    main()
