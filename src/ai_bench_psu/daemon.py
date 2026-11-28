# SPDX-License-Identifier: Apache-2.0
"""``bench-psud``: the only process that talks to the bench supply and its sensors.

One worker thread owns the PSU driver. It polls the supply a few times a
second, keeps the latest state, and runs write jobs queued by the HTTP API
and the MCP endpoint, one at a time, between polls. One more thread per
configured temperature sensor reads it at its own interval.

Starting, stopping, restarting or reconnecting sends **queries only**. The
daemon never switches the output on by itself. It switches the output off
only on a clean stop with ``output_off_on_exit`` set in the config (default
off), or when a configured interlock trips. Before anything but the identity
query is sent, the driver must confirm the identity the config names.

Every state change, write, refused write and a periodic measurement sample is
one JSON line on stdout, which systemd puts in the journal.
"""

from __future__ import annotations

import argparse
import hmac
import html
import ipaddress
import json
import queue
import signal
import socket
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, config as config_mod, mcp, registry
from .config import Config, SensorConfig, load
from .control import ConflictError, Controller, CycleError, InterlockError, LimitError
from .interlock import Interlock
from .model import (
    DeviceError, LinkLost, ParseError, PortBusy, ProbeAborted, ProbeRefused, ReadbackMismatch,
    ReplyTimeout, TransportError, Unsupported, WrongDevice,
)

_log_lock = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def log_event(event: str, **fields) -> None:
    """One JSON object per line. Never call from a signal handler."""
    line = json.dumps({"ts": now_iso(), "event": event, **fields}, separators=(",", ":"), default=str)
    with _log_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


class NotConnected(TransportError):
    pass


@dataclass
class Job:
    name: str
    fn: object
    done: threading.Event = field(default_factory=threading.Event)
    started: bool = False
    cancelled: bool = False
    result: object = None
    error: BaseException | None = None


_LIVE = {"type": "boolean", "default": False,
         "description": "With the output on, write without switching it off and back on first."}

# ---- operations shared by the HTTP API and MCP ---------------------------
# name -> (handler(controller, args) -> dict, JSON schema of args, description)
OPS = {
    "set_voltage": (
        lambda c, a: c.set_voltage(a.get("volts")),
        {"type": "object", "properties": {"volts": {"type": "number", "minimum": 0}},
         "required": ["volts"]},
        "Set the voltage setpoint. Applied live. Refused above the host ceiling or closer than "
        "the OVP margin to the OVP limit.",
    ),
    "set_current": (
        lambda c, a: c.set_current(a.get("amps"), live=a.get("live", False)),
        {"type": "object", "properties": {"amps": {"type": "number", "minimum": 0}, "live": _LIVE},
         "required": ["amps"]},
        "Set the current limit (constant-current level). If the output is on it is switched off, "
        "the value written, and switched back on, unless live=true. Refused above the host ceiling "
        "or closer than the OCP margin to the OCP limit.",
    ),
    "set_voltage_current": (
        lambda c, a: c.set_both(a.get("volts"), a.get("amps"), live=a.get("live", False)),
        {"type": "object", "properties": {
            "volts": {"type": "number", "minimum": 0}, "amps": {"type": "number", "minimum": 0},
            "live": _LIVE},
         "required": ["volts", "amps"]},
        "Set voltage and current together, with at most one output off/on cycle (only when the "
        "current changes while the output is on).",
    ),
    "set_output": (
        lambda c, a: c.set_output(a.get("on")),
        {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"]},
        "Switch the output on or off. Switching on is refused while a setpoint is above a host "
        "ceiling or too close to its protection limit, and while an interlock is not ok.",
    ),
    "set_ovp": (
        lambda c, a: c.set_ovp(a.get("volts"), live=a.get("live", False)),
        {"type": "object", "properties": {"volts": {"type": "number", "minimum": 0}, "live": _LIVE},
         "required": ["volts"]},
        "Set the over-voltage protection limit (at least the OVP margin above the voltage "
        "setpoint). If the output is on it is cycled off/on unless live=true.",
    ),
    "set_ocp": (
        lambda c, a: c.set_ocp(a.get("amps"), live=a.get("live", False)),
        {"type": "object", "properties": {"amps": {"type": "number", "minimum": 0}, "live": _LIVE},
         "required": ["amps"]},
        "Set the over-current protection limit (at least the OCP margin above the current "
        "setpoint). If the output is on it is cycled off/on unless live=true: writing the OCP "
        "limit with current flowing is the case reported to trip OCP on the owon-scpi family.",
    ),
    "set_lock": (
        lambda c, a: c.set_lock(a.get("locked")),
        {"type": "object", "properties": {"locked": {"type": "boolean"}}, "required": ["locked"]},
        "Lock or unlock the front panel. Unverified where the supply has no lock query.",
    ),
}

HTTP_ROUTES = {
    "/api/voltage": "set_voltage",
    "/api/current": "set_current",
    "/api/set": "set_voltage_current",
    "/api/output": "set_output",
    "/api/ovp": "set_ovp",
    "/api/ocp": "set_ocp",
    "/api/lock": "set_lock",
}
# write endpoints that are not PSU operations
SPECIAL_ROUTES = ("/api/probe", "/api/counters/reset", "/api/interlocks/reset")

ERROR_STATUS = [
    (LimitError, HTTPStatus.UNPROCESSABLE_ENTITY, "limit"),
    (InterlockError, HTTPStatus.CONFLICT, "interlock"),
    (ConflictError, HTTPStatus.CONFLICT, "conflict"),
    (ProbeRefused, HTTPStatus.CONFLICT, "conflict"),
    (ProbeAborted, HTTPStatus.BAD_GATEWAY, "probe-aborted"),
    (CycleError, HTTPStatus.BAD_GATEWAY, "cycle-failed"),
    (ReadbackMismatch, HTTPStatus.BAD_GATEWAY, "readback-mismatch"),
    (DeviceError, HTTPStatus.BAD_GATEWAY, "device-error"),
    (Unsupported, HTTPStatus.NOT_IMPLEMENTED, "unsupported"),
    (WrongDevice, HTTPStatus.SERVICE_UNAVAILABLE, "wrong-device"),
    (NotConnected, HTTPStatus.SERVICE_UNAVAILABLE, "not-connected"),
    (LinkLost, HTTPStatus.SERVICE_UNAVAILABLE, "link-lost"),
    (ReplyTimeout, HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
    (TimeoutError, HTTPStatus.GATEWAY_TIMEOUT, "timeout"),
    (TransportError, HTTPStatus.BAD_GATEWAY, "transport"),
    (ValueError, HTTPStatus.BAD_REQUEST, "bad-request"),
]


def classify(exc: BaseException) -> tuple[HTTPStatus, str]:
    for typ, status, kind in ERROR_STATUS:
        if isinstance(exc, typ):
            return status, kind
    return HTTPStatus.INTERNAL_SERVER_ERROR, "internal"


# ---- sensors ---------------------------------------------------------------
class SensorWorker:
    """One thread per [[sensor]]: open, identify, read every ``interval`` s,
    reopen after an error. Keeps the latest value per driver channel."""

    def __init__(self, cfg: SensorConfig, factory, stop_event: threading.Event, reconnect_interval: float):
        self.cfg = cfg
        self.name = cfg.name
        self.factory = factory
        self.stop_event = stop_event
        self.reconnect_interval = reconnect_interval
        self._lock = threading.Lock()
        self.values: dict = {}  # driver channel -> (celsius, monotonic time of the read)
        self.identity: dict | None = None
        self.link = {"state": "connecting", "last_error": None, "connects": 0, "last_read_mono": None}
        self.thread = threading.Thread(target=self._run, name=f"sensor-{cfg.name}", daemon=True)

    def get(self, channel: str):
        """(celsius, age_s) of the latest valid reading, or (None, None)."""
        with self._lock:
            got = self.values.get(channel)
        if got is None:
            return None, None
        return got[0], time.monotonic() - got[1]

    def status(self) -> dict:
        with self._lock:
            link = dict(self.link)
            identity = self.identity
        mono = link.pop("last_read_mono")
        link["age_s"] = None if mono is None else round(time.monotonic() - mono, 3)
        if link["state"] == "ok" and (mono is None or time.monotonic() - mono > self.cfg.stale_s):
            link["state"] = "stale"
        if not self.thread.is_alive() and self.thread.ident is not None:
            link["state"] = "worker-dead"
        link["ok"] = link["state"] == "ok"
        return {"driver": self.cfg.driver, "identity": identity, "interval": self.cfg.interval,
                "channels": dict(self.cfg.channels), "link": link}

    def _set_link(self, state: str, error: str | None = None) -> None:
        with self._lock:
            previous = self.link["state"]
            self.link["state"] = state
            if error is not None:
                self.link["last_error"] = error
        if previous != state:
            log_event("sensor_link", sensor=self.name, state=state, previous=previous, error=error)

    def _run(self) -> None:
        drv = None
        while not self.stop_event.is_set():
            try:
                if drv is None:
                    try:
                        drv = self.factory()
                        drv.open()
                        ident = drv.identify()
                    except Exception as exc:
                        state = ("unsupported" if isinstance(exc, Unsupported) else
                                 "busy" if isinstance(exc, PortBusy) else "absent")
                        if drv is not None:
                            try:
                                drv.close()
                            except Exception:
                                pass
                        drv = None
                        self._set_link(state, f"{type(exc).__name__}: {exc}")
                        self.stop_event.wait(self.reconnect_interval)
                        continue
                    with self._lock:
                        self.identity = ident.as_dict()
                        self.link["connects"] += 1
                    log_event("sensor_identity", sensor=self.name, **ident.as_dict())
                t0 = time.monotonic()
                try:
                    values = drv.read()
                except Exception as exc:
                    try:
                        drv.close()
                    except Exception:
                        pass
                    drv = None
                    self._set_link("lost", f"{type(exc).__name__}: {exc}")
                    self.stop_event.wait(self.reconnect_interval)
                    continue
                now = time.monotonic()
                with self._lock:
                    for ch, v in values.items():
                        if v is not None and ch in self.cfg.channels:
                            self.values[ch] = (float(v), now)
                    self.link["last_read_mono"] = now
                missing = [ch for ch in self.cfg.channels if values.get(ch) is None]
                if missing:
                    with self._lock:
                        self.link["last_error"] = f"no valid reading on {', '.join(missing)}"
                self._set_link("ok")
                self.stop_event.wait(max(0.0, self.cfg.interval - (time.monotonic() - t0)))
            except Exception as exc:  # never let a sensor thread die quietly
                log_event("sensor_worker_error", sensor=self.name, error=f"{type(exc).__name__}: {exc}")
                drv = None
                self.stop_event.wait(self.reconnect_interval)
        if drv is not None:
            try:
                drv.close()
            except Exception:
                pass


class Daemon:
    def __init__(self, cfg: Config, port_factory=None, psu_factory=None, sensor_factories=None):
        """``port_factory`` (tests) is handed to the PSU driver in place of its
        own port; ``psu_factory`` replaces the driver altogether; and
        ``sensor_factories`` maps a sensor name to a factory for its driver."""
        config_mod.validate(cfg)
        self.cfg = cfg
        self.port_factory = port_factory
        if psu_factory is None:
            def psu_factory():
                hooks = {"port_factory": self.port_factory} if self.port_factory is not None else {}
                return registry.make_psu(cfg.psu, **hooks)
        self.psu_factory = psu_factory
        self.psu_options = registry.psu_options(cfg.psu)
        self.jobs: queue.Queue[Job] = queue.Queue()
        self.stop_event = threading.Event()
        self.psu = None
        self.ctl: Controller | None = None
        self.started = now_iso()
        self.started_mono = time.monotonic()
        self._lock = threading.Lock()
        self.state = {
            "identity": None, "output": None, "mode": "unknown", "mode_code": None,
            "setpoints": {"voltage": None, "current": None},
            "protection": {"ovp_limit": None, "ocp_limit": None, "ovp_tripped": None,
                           "ocp_tripped": None, "otp_tripped": None},
            "measured": {"voltage": None, "current": None, "power": None},
            "energy": {"wh": 0.0, "ah": 0.0, "output_on_s": 0.0, "since": self.started},
            "front_panel_lock": None,
        }
        self.link = {"state": "connecting", "device": self.psu_options.get("device"), "last_poll": None,
                     "last_poll_mono": None, "consecutive_timeouts": 0, "connects": 0,
                     "last_error": None, "connected_since": None}
        self._poll_window = (time.monotonic(), 0)
        self._last_energy_mono: float | None = None
        self._last_sample_mono = 0.0
        self.poll_hz = 0.0
        self.worker = threading.Thread(target=self._worker, name="psu-worker", daemon=True)
        sensor_factories = sensor_factories or {}
        self.sensors: dict[str, SensorWorker] = {}
        for s in cfg.sensors:
            factory = sensor_factories.get(s.name) or (lambda s=s: registry.make_sensor(s))
            self.sensors[s.name] = SensorWorker(s, factory, self.stop_event, cfg.reconnect_interval)
        self.channels = cfg.channel_map()  # channel name -> (sensor name, driver channel)
        self._ilock = threading.Lock()
        self.interlocks = [Interlock(c, self.started_mono) for c in cfg.interlocks]
        self._last_force_fail = 0.0

    # ---- public ----------------------------------------------------------
    def start(self) -> None:
        c = self.cfg.ceilings
        log_event("start", version=__version__, driver=self.cfg.psu.driver,
                  device=self.psu_options.get("device"),
                  max_voltage=c.max_voltage, max_current=c.max_current,
                  ovp_margin=c.ovp_margin, ocp_margin=c.ocp_margin,
                  expect_idn_prefix=self.psu_options.get("expect_idn_prefix"),
                  output_off_on_exit=self.cfg.output_off_on_exit,
                  sensors={s.name: s.driver for s in self.cfg.sensors},
                  interlocks=[i.as_dict() for i in self.interlocks])
        for w in self.sensors.values():
            w.thread.start()
        self.worker.start()

    def stop(self, timeout: float = 10.0) -> None:
        self.stop_event.set()
        self.worker.join(timeout)
        for w in self.sensors.values():
            w.thread.join(timeout)

    def threads_alive(self) -> bool:
        return self.worker.is_alive() and all(w.thread.is_alive() for w in self.sensors.values())

    def submit(self, name: str, fn, timeout: float = 15.0):
        job = Job(name, fn)
        self.jobs.put(job)
        if not job.done.wait(timeout):
            with self._lock:
                if not job.started:
                    job.cancelled = True
            if job.cancelled:
                raise TimeoutError(f"{name}: worker busy, request dropped before it was sent")
            job.done.wait()  # it is running: never abandon a write mid-sequence
        if job.error is not None:
            raise job.error
        return job.result

    def run_op(self, name: str, args: dict, source: str) -> dict:
        if name == "reset_counters":
            with self._lock:
                self.state["energy"] = {"wh": 0.0, "ah": 0.0, "output_on_s": 0.0, "since": now_iso()}
            log_event("counters_reset", source=source)
            return {"energy": dict(self.state["energy"])}
        if name == "reset_interlocks":
            return self.reset_interlocks(source)
        handler = OPS[name][0]
        try:
            result = self.submit(name, lambda: handler(self.ctl, args))
        except Exception as exc:
            _, kind = classify(exc)
            log_event("write_failed", op=name, args=args, source=source, kind=kind, error=str(exc))
            raise
        if name == "set_lock":
            with self._lock:
                self.state["front_panel_lock"] = result.get("locked")
        log_event("write", op=name, args=args, source=source, result=result)
        return result

    def run_probe(self, level: str, source: str) -> list[dict]:
        log_event("probe", level=level, source=source)
        try:
            rows = self.submit("probe", lambda: self.psu.probe(level, self.cfg.ceilings), timeout=60.0)
        except ProbeRefused as exc:
            log_event("probe_refused", level=level, source=source, reason=str(exc))
            raise
        except ProbeAborted as exc:
            log_event("probe_failed", level=level, source=source, error=str(exc),
                      cleanup=[r["command"] for r in exc.rows if "cleanup" in (r.get("note") or "")
                               or r.get("result") == "cleanup-failed"])
            raise
        except Exception as exc:
            log_event("probe_failed", level=level, source=source, error=str(exc))
            raise
        log_event("probe_done", level=level, rows=len(rows),
                  results={r["command"]: r["result"] for r in rows})
        return rows

    # ---- temperatures and interlocks -----------------------------------------
    def temperature(self, channel: str):
        """(celsius, age_s) of a named channel's latest valid reading, or (None, None)."""
        where = self.channels.get(channel)
        if where is None:
            return None, None
        return self.sensors[where[0]].get(where[1])

    def temperatures(self) -> dict:
        out = {}
        for name, (sensor, ch) in self.channels.items():
            value, age = self.sensors[sensor].get(ch)
            ok = value is not None and age is not None and age <= self.sensors[sensor].cfg.stale_s
            out[name] = {"celsius": value if ok else None, "last_celsius": value, "sensor": sensor,
                         "channel": ch, "age_s": None if age is None else round(age, 3), "ok": ok}
        return out

    def _update_interlocks(self) -> None:
        if not self.interlocks:
            return
        now = time.monotonic()
        events = []
        with self._ilock:
            for il in self.interlocks:
                value, age = self.temperature(il.cfg.channel)
                for event, fields in il.evaluate(value, age, now):
                    events.append((event, {**fields, "output": self.state["output"]}))
        for event, fields in events:
            log_event(event, **fields)

    def interlock_block(self) -> str | None:
        """Why output-on is refused right now, or None. Called from the worker
        (through the controller's gate) just before an output-on is sent."""
        self._update_interlocks()
        with self._ilock:
            reasons = [r for r in (il.block_reason() for il in self.interlocks) if r]
        return "; ".join(reasons) or None

    def reset_interlocks(self, source: str) -> dict:
        self._update_interlocks()
        with self._ilock:
            holding = [il for il in self.interlocks if il.state == "tripped"]
            if holding:
                raise ConflictError("reset refused while the condition holds: "
                                    + "; ".join(f"{il.name}: {il.reason}" for il in holding))
            reset = [il.name for il in self.interlocks if il.reset()]
            states = [il.as_dict() for il in self.interlocks]
        log_event("interlock_reset", source=source, reset=reset)
        return {"reset": reset, "interlocks": states}

    def _enforce_interlocks(self) -> None:
        """Output OFF while an interlock is tripped. Readback-verified by the
        driver, retried, and logged loudly when it fails."""
        with self._ilock:
            tripped = [il for il in self.interlocks if il.state == "tripped"]
        if not tripped or self.psu is None or self.state["output"] is False:
            return
        if time.monotonic() - self._last_force_fail < 1.0:
            return
        names = [il.name for il in tripped]
        reasons = [il.reason for il in tripped]
        errors = []
        for _ in range(3):
            try:
                self.psu.set_output(False)
            except LinkLost as exc:
                errors.append(str(exc))
                self._disconnect(str(exc))
                break
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                continue
            with self._lock:
                self.state["output"] = False
            log_event("interlock_output_off", interlocks=names, reasons=reasons, attempts=len(errors) + 1)
            return
        self._last_force_fail = time.monotonic()
        log_event("interlock_output_off_failed", level="critical", interlocks=names, reasons=reasons,
                  errors=errors, note="THE OUTPUT MAY STILL BE ON")

    def _interlock_tick(self) -> None:
        if self.interlocks:
            self._update_interlocks()
            self._enforce_interlocks()

    # ---- status --------------------------------------------------------------
    def status(self) -> dict:
        with self._lock:
            st = json.loads(json.dumps(self.state))
            link = dict(self.link)
        mono = link.pop("last_poll_mono")
        age = None if mono is None else time.monotonic() - mono
        link["age_s"] = None if age is None else round(age, 3)
        link["poll_hz"] = round(self.poll_hz, 2)
        link["reconnects"] = max(0, link["connects"] - 1)
        link["worker_alive"] = self.worker.is_alive()
        if link["state"] == "ok" and (age is None or age > self.cfg.stale_after):
            link["state"] = "stale"
        if not link["worker_alive"] and self.worker.ident is not None:
            link["state"] = "worker-dead"
        link["ok"] = link["state"] == "ok"
        warnings = []
        sp = st["setpoints"]
        c = self.cfg.ceilings
        if sp["voltage"] is not None and sp["voltage"] > c.max_voltage:
            warnings.append(f"voltage setpoint {sp['voltage']} V is above the host ceiling {c.max_voltage} V")
        if sp["current"] is not None and sp["current"] > c.max_current:
            warnings.append(f"current setpoint {sp['current']} A is above the host ceiling {c.max_current} A")
        if link["state"] == "stale":
            warnings.append(f"link stale: no successful poll for {link['age_s']} s")
        elif link["state"] != "ok":
            warnings.append(f"link {link['state']}: {link['last_error'] or 'no data yet'}")
        if any(st["protection"][k] for k in ("ovp_tripped", "ocp_tripped", "otp_tripped")):
            warnings.append("a protection has tripped")
        temps = self.temperatures()
        sensors = {name: w.status() for name, w in self.sensors.items()}
        for name, s in sensors.items():
            if not s["link"]["ok"]:
                warnings.append(f"sensor {name} {s['link']['state']}: {s['link']['last_error'] or 'no data yet'}")
        with self._ilock:
            interlocks = [il.as_dict() for il in self.interlocks]
        for il in interlocks:
            if il["state"] == "tripped":
                warnings.append(f"interlock {il['name']} tripped: {il['reason']}")
            elif il["state"] == "latched":
                warnings.append(f"interlock {il['name']} latched: {il['reason']}; reset it to allow output-on")
                if st["output"]:
                    warnings.append(f"the output is on while interlock {il['name']} is latched "
                                    "(switched on at the supply)")
            elif il["state"] == "waiting":
                warnings.append(f"interlock {il['name']} waiting for a first reading from {il['channel']}")
        return {
            "time": now_iso(),
            **st,
            "link": link,
            "ceilings": {"max_voltage": c.max_voltage, "max_current": c.max_current,
                         "ovp_margin": c.ovp_margin, "ocp_margin": c.ocp_margin},
            "warnings": warnings,
            "daemon": {"version": __version__, "started": self.started,
                       "output_off_on_exit": self.cfg.output_off_on_exit,
                       "writes_enabled": bool(read_token(self.cfg.token_file)),
                       "driver": self.cfg.psu.driver},
            "temperatures": temps,
            "sensors": sensors,
            "interlocks": interlocks,
        }

    # ---- worker ------------------------------------------------------------
    def _set_link(self, state: str, error: str | None = None) -> None:
        with self._lock:
            previous = self.link["state"]
            self.link["state"] = state
            if error is not None:
                self.link["last_error"] = error
        if previous != state:
            log_event("link", state=state, previous=previous, error=error)

    def _connect(self) -> bool:
        drv = None
        try:
            drv = self.psu_factory()
            drv.open()
        except PortBusy as exc:
            self._set_link("busy", str(exc))
            return False
        except (TransportError, OSError) as exc:
            self._set_link("absent", str(exc))
            return False
        try:
            ident = drv.identify()
        except WrongDevice as exc:
            drv.close()
            self._set_link("wrong-device", str(exc))
            return False
        except (TransportError, ParseError, OSError) as exc:
            drv.close()
            self._set_link("no-reply", f"identity query failed: {exc}")
            return False
        self.psu = drv
        self.ctl = Controller(drv, self.cfg.ceilings, self.interlock_block if self.interlocks else None)
        with self._lock:
            self.state["identity"] = ident.as_dict()
            self.link["consecutive_timeouts"] = 0
            self.link["connected_since"] = now_iso()
            self.link["connects"] += 1
        self._last_energy_mono = None
        log_event("identity", **ident.as_dict())
        self._refresh(full=True)
        return self.psu is not None

    def _disconnect(self, reason: str) -> None:
        if self.psu is not None:
            try:
                self.psu.close()
            except Exception:
                pass
        self.psu = self.ctl = None
        self._last_energy_mono = None
        self._set_link("lost", reason)

    def _drain_jobs(self, error: BaseException) -> None:
        while True:
            try:
                job = self.jobs.get_nowait()
            except queue.Empty:
                return
            job.error = error
            job.done.set()

    def _worker(self) -> None:
        next_poll = next_full = 0.0
        while not self.stop_event.is_set():
            try:
                if self.psu is None:
                    self._update_interlocks()
                    if not self._connect():
                        self._drain_jobs(NotConnected(
                            f"supply not connected ({self.link['state']}: {self.link['last_error']})"))
                        self.stop_event.wait(self.cfg.reconnect_interval)
                        continue
                    self._interlock_tick()
                    next_poll = time.monotonic() + self.cfg.poll_interval
                    next_full = time.monotonic() + self.cfg.setpoint_interval
                try:
                    job = self.jobs.get(timeout=max(0.0, next_poll - time.monotonic()))
                except queue.Empty:
                    job = None
                if job is not None:
                    self._run_job(job)
                    if self.psu is not None:
                        self._refresh(full=True)
                        next_full = time.monotonic() + self.cfg.setpoint_interval
                    self._interlock_tick()
                    continue
                full = time.monotonic() >= next_full
                self._refresh(full=full)
                self._interlock_tick()
                if full:
                    next_full = time.monotonic() + self.cfg.setpoint_interval
                # fixed rate: schedule from the previous slot, not from now
                next_poll += self.cfg.poll_interval
                if next_poll < time.monotonic() - self.cfg.poll_interval:
                    next_poll = time.monotonic() + self.cfg.poll_interval
            except Exception as exc:  # never let the only owner of the port die quietly
                log_event("worker_error", error=f"{type(exc).__name__}: {exc}",
                          where=traceback.format_exc(limit=3).splitlines()[-3:])
                self._disconnect(f"worker error: {type(exc).__name__}: {exc}")
                self.stop_event.wait(self.cfg.reconnect_interval)
        self._shutdown()

    def _run_job(self, job: Job) -> None:
        with self._lock:
            if job.cancelled:
                job.done.set()
                return
            job.started = True
        try:
            if self.psu is None:
                raise NotConnected("supply not connected")
            job.result = job.fn()
        except LinkLost as exc:
            job.error = exc
            self._disconnect(str(exc))
        except BaseException as exc:  # reported to the caller
            job.error = exc
        finally:
            job.done.set()

    def _refresh(self, full: bool) -> None:
        psu = self.psu
        if psu is None:
            return
        try:
            r = psu.poll()
            sp = psu.read_settings() if full else None
        except LinkLost as exc:
            self._disconnect(str(exc))
            return
        except ReplyTimeout as exc:
            with self._lock:
                self.link["consecutive_timeouts"] = psu.link_stats().get("consecutive_timeouts", 0)
                self.link["last_error"] = str(exc)
            return
        except (TransportError, ParseError) as exc:
            with self._lock:
                self.link["last_error"] = str(exc)
            log_event("poll_error", error=str(exc))
            return
        measured = {"voltage": r.voltage, "current": r.current, "power": r.power}
        flags = r.flags()
        output = r.output
        now = time.monotonic()
        changes = []
        with self._lock:
            st = self.state
            # energy: integrate the previous interval while the output was on
            if self._last_energy_mono is not None and st["output"]:
                dt = min(now - self._last_energy_mono, self.cfg.stale_after)
                e = st["energy"]
                e["wh"] = round(e["wh"] + measured["power"] * dt / 3600.0, 6)
                e["ah"] = round(e["ah"] + measured["current"] * dt / 3600.0, 6)
                e["output_on_s"] = round(e["output_on_s"] + dt, 3)
            self._last_energy_mono = now
            if st["output"] != output:
                changes.append(("output", {"output": output, "previous": st["output"]}))
                st["output"] = output
            if r.mode is not None:
                if st["mode"] != r.mode or st["mode_code"] != r.mode_code:
                    changes.append(("mode", {"mode": r.mode, "mode_code": r.mode_code,
                                             "previous": st["mode"]}))
                st["mode"], st["mode_code"] = r.mode, r.mode_code
            elif not output:
                st["mode"], st["mode_code"] = "standby", None
            if flags is not None:
                old = {k: st["protection"][k] for k in flags}
                if old != flags:
                    changes.append(("protection", {**flags, "previous": old}))
                st["protection"].update(flags)
            st["measured"] = measured
            if sp is not None:
                new = {"voltage": sp.voltage, "current": sp.current}
                lim = {"ovp_limit": sp.ovp, "ocp_limit": sp.ocp}
                old_sp = dict(st["setpoints"])
                old_lim = {k: st["protection"][k] for k in lim}
                if old_sp != new or old_lim != lim:
                    changes.append(("setpoints", {**new, **lim}))
                st["setpoints"] = new
                st["protection"].update(lim)
            self.link["last_poll"] = now_iso()
            self.link["last_poll_mono"] = now
            self.link["consecutive_timeouts"] = 0
            start, count = self._poll_window
            count += 1
            if now - start >= 5.0:
                self.poll_hz = count / (now - start)
                self._poll_window = (now, 0)
            else:
                self._poll_window = (start, count)
            interval = self.cfg.sample_interval_on if output else self.cfg.sample_interval_off
            sample = None
            if interval > 0 and now - self._last_sample_mono >= interval:
                self._last_sample_mono = now
                sample = {**measured, "output": output, "mode": st["mode"],
                          "wh": st["energy"]["wh"], "ah": st["energy"]["ah"]}
        if sample is not None and self.channels:
            sample["temperature"] = {name: t["celsius"] for name, t in self.temperatures().items()}
        if self.link["state"] != "ok":
            self._set_link("ok")
        for event, fields in changes:
            log_event(event, **fields)
        if sample is not None:
            log_event("sample", **sample)

    def _shutdown(self) -> None:
        self._drain_jobs(NotConnected("daemon is stopping"))
        if self.psu is not None and self.cfg.output_off_on_exit:
            try:
                self.psu.set_output(False)
                log_event("output_off_on_exit", output=False)
            except Exception as exc:
                log_event("output_off_on_exit_failed", error=str(exc))
        if self.psu is not None:
            self.psu.close()
        self.psu = self.ctl = None
        log_event("stop")


# ---- auth ------------------------------------------------------------------
def read_token(path: str) -> str | None:
    try:
        with open(path) as f:
            token = f.read().strip()
    except OSError:
        return None
    return token or None


def check_write(cfg: Config, authorization: str | None, client_ip: str) -> tuple[bool, HTTPStatus, str]:
    """(allowed, status, reason). Fails closed when no token is configured."""
    expected = read_token(cfg.token_file)
    if expected is None:
        return False, HTTPStatus.SERVICE_UNAVAILABLE, "writes are disabled: no token file on the host"
    nets = cfg.write_networks()
    if nets:
        try:
            addr = ipaddress.ip_address(client_ip)
        except ValueError:
            addr = None
        if addr is None or not any(addr in n for n in nets):
            return False, HTTPStatus.FORBIDDEN, f"writes are not allowed from {client_ip}"
    if not authorization or not authorization.startswith("Bearer "):
        return False, HTTPStatus.UNAUTHORIZED, "writes need Authorization: Bearer <token>"
    given = authorization[len("Bearer "):].strip()
    if not hmac.compare_digest(given.encode(), expected.encode()):
        return False, HTTPStatus.FORBIDDEN, "wrong token"
    return True, HTTPStatus.OK, ""


def host_names(cfg: Config) -> set[str]:
    """Host header names accepted besides IP literals (DNS-rebinding guard)."""
    names = {"localhost"}
    for name in (socket.gethostname(), socket.getfqdn()):
        if name:
            names.add(name.lower())
    names.update(h.lower() for h in cfg.allowed_hosts)
    return names


def host_ok(host_header: str | None, names: set[str]) -> bool:
    if not host_header:
        return True  # HTTP/1.0 without Host: not a browser, nothing to rebind
    host = host_header.strip().lower()
    if host.startswith("["):  # [IPv6]:port
        host = host[1:].split("]", 1)[0]
    elif host.count(":") == 1:
        host = host.split(":", 1)[0]
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return host.rstrip(".") in names


# ---- HTTP ------------------------------------------------------------------
def status_page(st: dict) -> str:
    def v(x, unit=""):
        if x is None:
            return "—"
        if isinstance(x, (int, float)) and not isinstance(x, bool):
            return f"{x:g} {unit}".strip()
        return str(x)
    ident = st["identity"] or {}
    e = st["energy"]
    rows = [
        ("Output", "ON" if st["output"] else ("OFF" if st["output"] is False else "—")),
        ("Mode", st["mode"]),
        ("Measured", f"{v(st['measured']['voltage'], 'V')} · {v(st['measured']['current'], 'A')} · {v(st['measured']['power'], 'W')}"),
        ("Setpoints", f"{v(st['setpoints']['voltage'], 'V')} · {v(st['setpoints']['current'], 'A')}"),
        ("OVP / OCP", f"{v(st['protection']['ovp_limit'], 'V')} · {v(st['protection']['ocp_limit'], 'A')}"),
        ("Tripped", ", ".join(k[:3].upper() for k in ("ovp_tripped", "ocp_tripped", "otp_tripped")
                              if st["protection"][k]) or "none"),
        ("Energy", f"{e['wh']:.3f} Wh · {e['ah']:.3f} Ah since {e['since']}"),
        ("Host ceilings", f"{st['ceilings']['max_voltage']:g} V · {st['ceilings']['max_current']:g} A"),
        ("Link", f"{st['link']['state']} · {st['link']['poll_hz']} Hz · age {v(st['link']['age_s'], 's')}"),
        ("Identity", f"{ident.get('manufacturer', '—')} {ident.get('model', '')} #{ident.get('serial', '')} fw {ident.get('firmware', '')}"),
    ]
    for name, t in (st.get("temperatures") or {}).items():
        rows.append((f"Temperature {name}", f"{t['celsius']:.1f} °C" if t["celsius"] is not None
                     else f"— (sensor {t['sensor']}: no fresh reading)"))
    for il in st.get("interlocks") or []:
        limits = " · ".join(x for x in (f"max {il['max_c']:g} °C" if il["max_c"] is not None else "",
                                        f"min {il['min_c']:g} °C" if il["min_c"] is not None else "") if x)
        rows.append((f"Interlock {il['name']}", f"{il['state']} ({il['channel']}{', ' + limits if limits else ''})"
                     + (f": {il['reason']}" if il["reason"] else "")))
    rows.append(("Daemon", f"bench-psud {st['daemon']['version']} since {st['daemon']['started']}"))
    body = "\n".join(f"<tr><th>{html.escape(k)}</th><td>{html.escape(str(val))}</td></tr>" for k, val in rows)
    warn = "".join(f"<li>{html.escape(w)}</li>" for w in st["warnings"])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="2"><title>Bench PSU</title>
<style>
:root{{--bg:#fff;--fg:#111;--mut:#666;--line:#ddd;--warn:#a40}}
@media (prefers-color-scheme:dark){{:root{{--bg:#111;--fg:#eee;--mut:#999;--line:#333;--warn:#f96}}}}
body{{background:var(--bg);color:var(--fg);font:16px/1.4 system-ui,sans-serif;margin:0;padding:16px;max-width:640px}}
table{{border-collapse:collapse;width:100%}}th,td{{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line)}}
th{{color:var(--mut);font-weight:500;width:9em}}ul{{color:var(--warn)}}small{{color:var(--mut)}}
</style></head><body>
<h1>Bench PSU</h1>
<table>{body}</table>
<ul>{warn}</ul>
<small>Read-only page. JSON at <a href="/api/status">/api/status</a>. Writes: the <code>benchctl</code> CLI, the API with a token, or MCP at /mcp.</small>
</body></html>"""


MAX_BODY = 65536


def make_handler(d: Daemon):
    names = host_names(d.cfg)

    class Handler(BaseHTTPRequestHandler):
        server_version = f"bench-psud/{__version__}"
        protocol_version = "HTTP/1.1"
        timeout = d.cfg.request_timeout  # socket timeout: a stalled client cannot hold a thread

        def log_message(self, fmt, *args):  # quiet; writes are logged as events
            pass

        def _send(self, status, payload, ctype="application/json", extra=None):
            body = payload if isinstance(payload, bytes) else (
                payload.encode() if isinstance(payload, str) else json.dumps(payload, default=str).encode())
            self.send_response(status)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if "json" in ctype or "html" in ctype else ""))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if self.close_connection:
                self.send_header("Connection", "close")
            for k, val in (extra or {}).items():
                self.send_header(k, val)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _read_body(self) -> bytes | None:
            """Read the whole body before any reply, so a keep-alive connection
            stays in step. None (and the connection marked to close) when the
            length is unusable."""
            raw_len = self.headers.get("Content-Length")
            if self.headers.get("Transfer-Encoding"):
                self.close_connection = True
                return None
            try:
                length = int(raw_len) if raw_len else 0
            except ValueError:
                self.close_connection = True
                return None
            if length < 0 or length > MAX_BODY:
                self.close_connection = True
                return None
            return self.rfile.read(length) if length else b""

        def _guard(self) -> bool:
            """DNS-rebinding guard for every request: the Host header must be an
            IP literal or one of this host's names, and a browser Origin must
            match the Host. False after sending 403."""
            if not host_ok(self.headers.get("Host"), names):
                self._send(403, {"ok": False, "error": "unknown Host header; add it to [http] allowed_hosts"})
                return False
            origin = self.headers.get("Origin")
            if origin and origin.split("://", 1)[-1].lower() != (self.headers.get("Host") or "").lower():
                self._send(403, {"ok": False, "error": "cross-origin request refused"})
                return False
            return True

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            if not self._guard():
                return
            path = self.path.split("?", 1)[0]
            if path == "/api/status":
                return self._send(200, d.status())
            if path == "/api/health":
                st = d.status()
                return self._send(200 if st["link"]["ok"] else 503,
                                  {"ok": st["link"]["ok"], "link": st["link"]["state"],
                                   "age_s": st["link"]["age_s"]})
            if path in ("/", "/index.html"):
                return self._send(200, status_page(d.status()), "text/html")
            if path == "/mcp":
                return self._send(405, {"error": "this MCP server has no SSE stream; POST JSON-RPC"},
                                  extra={"Allow": "POST"})
            return self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            raw = self._read_body()  # always first
            if raw is None:
                return self._send(400, {"ok": False, "error": "bad or missing Content-Length"})
            if not self._guard():
                return
            path = self.path.split("?", 1)[0]
            client = self.client_address[0]
            try:
                body = json.loads(raw) if raw else {}
                if not isinstance(body, (dict, list)):
                    raise ValueError("request body must be a JSON object")
            except (ValueError, json.JSONDecodeError) as exc:
                return self._send(400, {"ok": False, "error": f"bad JSON: {exc}"})
            if path == "/mcp":
                if not d.cfg.mcp:
                    return self._send(404, {"error": "MCP is disabled in the config"})
                authorization = self.headers.get("Authorization")
                writer = False
                if authorization:  # a token was offered: it must be right
                    writer, status, reason = check_write(d.cfg, authorization, client)
                    if not writer:
                        log_event("write_refused", path=path, source=client, status=int(status), reason=reason)
                        return self._send(status, {"error": reason})
                response = mcp.handle(d, body, writer=writer, source=f"mcp:{client}")
                if response is None:
                    return self._send(202, b"", "application/json")
                return self._send(200, response)
            op = HTTP_ROUTES.get(path)
            if op is None and path not in SPECIAL_ROUTES:
                return self._send(404, {"ok": False, "error": "not found"})
            allowed, status, reason = check_write(d.cfg, self.headers.get("Authorization"), client)
            if not allowed:
                log_event("write_refused", path=path, source=client, status=int(status), reason=reason)
                return self._send(status, {"ok": False, "error": reason},
                                  extra={"WWW-Authenticate": "Bearer"} if status == 401 else None)
            if not isinstance(body, dict):
                return self._send(400, {"ok": False, "error": "request body must be a JSON object"})
            try:
                if path == "/api/probe":
                    rows = d.run_probe(str(body.get("level", "queries")), f"http:{client}")
                    return self._send(200, {"ok": True, "rows": rows})
                if path == "/api/counters/reset":
                    return self._send(200, {"ok": True, "result": d.run_op("reset_counters", {}, f"http:{client}")})
                if path == "/api/interlocks/reset":
                    return self._send(200, {"ok": True, "result": d.run_op("reset_interlocks", {}, f"http:{client}"),
                                            "status": d.status()})
                result = d.run_op(op, body, f"http:{client}")
            except Exception as exc:
                status, kind = classify(exc)
                payload = {"ok": False, "kind": kind, "error": str(exc), "status": d.status()}
                if isinstance(exc, ProbeAborted):
                    payload["rows"] = exc.rows
                return self._send(status, payload)
            return self._send(200, {"ok": True, "result": result, "status": d.status()})

    return Handler


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(d: Daemon, listen: str, port: int) -> Server:
    return Server((listen, port), make_handler(d))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="bench-psud", description=__doc__.splitlines()[0])
    ap.add_argument("--config", default=None, help="TOML config (default /etc/bench-psu/config.toml)")
    ap.add_argument("--simulate", action="store_true",
                    help="drive a simulated supply (driver sim) and simulated sensors (sim-temp)")
    ap.add_argument("--listen", default=None)
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args(argv)
    try:
        cfg = load(args.config)
    except (ValueError, OSError) as exc:
        log_event("config_error", error=str(exc))
        print(f"bench-psud: config: {exc}", file=sys.stderr)
        return 2
    if args.listen:
        cfg.listen = args.listen
    if args.port:
        cfg.port = args.port
    if args.simulate:
        cfg.psu = config_mod.PsuConfig("sim", {k: v for k, v in cfg.psu.options.items()
                                               if k in registry.psu_class("sim").OPTIONS and k != "device"})
        for s in cfg.sensors:
            s.driver, s.options = "sim-temp", {"channels": list(s.channels)}
    d = Daemon(cfg)
    server = serve(d, cfg.listen, cfg.port)
    done = threading.Event()
    received = []

    def on_signal(signum, _frame):
        # No I/O here: a print inside a signal handler can re-enter stdout.
        received.append(signum)
        done.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    d.start()
    http_thread = threading.Thread(target=server.serve_forever, name="http", daemon=True)
    http_thread.start()
    log_event("listening", listen=cfg.listen, port=cfg.port, mcp=cfg.mcp)
    exit_code = 0
    while not done.wait(1.0):
        # Watchdog: if a thread died anyway, exit non-zero so systemd restarts
        # us (a restart sends queries only, the output is untouched).
        if not d.threads_alive() or not http_thread.is_alive():
            log_event("fatal", worker_alive=d.worker.is_alive(), http_alive=http_thread.is_alive(),
                      sensors_alive={n: w.thread.is_alive() for n, w in d.sensors.items()})
            exit_code = 1
            break
    if received:
        log_event("signal", signal=signal.Signals(received[0]).name)
    server.shutdown()
    d.stop()
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
