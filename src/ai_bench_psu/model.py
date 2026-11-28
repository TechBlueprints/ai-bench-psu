# SPDX-License-Identifier: Apache-2.0
"""Driver contracts and the types and errors every driver shares.

A **PSU driver** speaks one family of bench power supplies; the daemon runs
exactly one. A **sensor driver** reads one temperature device, which may carry
several channels (a stick with a sensor inside and a probe on a lead); the
daemon runs any number. Drivers are registered by name in
:mod:`ai_bench_psu.registry` and chosen with ``driver = "..."`` in the config.

The daemon, the controller, the HTTP API, MCP and the display only ever see
these types, so the link states, the safety rules and the status document do
not depend on which driver is in use.

Rules for a PSU driver:

* ``open()`` and ``identify()`` send nothing that changes the device.
  ``identify()`` raises :class:`WrongDevice` unless the device is the one the
  options name; until it has passed, the daemon sends nothing else.
* Every setter writes, reads the value back and raises
  :class:`ReadbackMismatch` unless it matches. It returns the read-back value.
* A setter does only what it is asked: ceilings, margins and the output cycle
  for current changes are the controller's job (:mod:`ai_bench_psu.control`),
  driven by :attr:`PsuDriver.capabilities`.
* ``poll()`` is the fast path (the daemon calls it at 4 Hz); ``read_settings()``
  the slow one (every 5 s, and after every write).

Rules for a sensor driver: ``read()`` returns degrees Celsius per channel, or
``None`` for a channel with no valid reading. It never makes a value up.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar


# ---- errors ------------------------------------------------------------------
class TransportError(Exception):
    """Base class for link and device failures."""


class PortBusy(TransportError):
    """Another process holds the port (flock or TIOCEXCL)."""


class DeviceError(TransportError):
    """The device rejected a command (an ``ERR`` reply, a NAK)."""

    def __init__(self, command: str):
        super().__init__(f"device answered ERR to {command!r}")
        self.command = command


class ReplyTimeout(TransportError):
    """A query got no reply within the timeout."""


class LinkLost(TransportError):
    """Too many consecutive timeouts, or the device went away."""


class WrongDevice(TransportError):
    """The device on the port is not the one the config names."""


class Unsupported(TransportError):
    """The device, its firmware or its mode is not one this driver handles,
    or the driver has no such operation."""


class ReadbackMismatch(TransportError):
    def __init__(self, what: str, wanted, got):
        super().__init__(f"{what}: wrote {wanted!r}, read back {got!r}")
        self.what, self.wanted, self.got = what, wanted, got


class ParseError(ValueError):
    """A reply did not have the expected shape."""


class ProbeRefused(RuntimeError):
    """The probe would not start (nothing but queries was sent)."""


class ProbeAborted(RuntimeError):
    """The probe failed part-way; ``rows`` holds what ran, including the cleanup."""

    def __init__(self, message: str, rows: list):
        super().__init__(message)
        self.rows = rows


# ---- values ------------------------------------------------------------------
MODES = ("standby", "cv", "cc", "fault", "unknown")


@dataclass(frozen=True)
class Identity:
    manufacturer: str
    model: str
    serial: str
    firmware: str
    raw: str

    def as_dict(self) -> dict:
        return {"manufacturer": self.manufacturer, "model": self.model, "serial": self.serial,
                "firmware": self.firmware, "raw": self.raw}


@dataclass(frozen=True)
class Capabilities:
    """What the hardware can do. The controller checks requests against it
    before anything is sent; host ceilings must fit inside it."""
    max_voltage: float
    max_current: float
    voltage_step: float
    current_step: float
    max_ovp: float | None = None  # None: no settable OVP limit
    max_ocp: float | None = None  # None: no settable OCP limit
    has_lock: bool = False
    lock_readback: bool = False
    # With the output on, a change to the current setpoint, OVP or OCP goes
    # output OFF -> write -> output ON unless the caller asks for live.
    cycle_output_for_current_change: bool = True


@dataclass(frozen=True)
class Reading:
    """One fast poll. Flags are None when the device does not report them."""
    voltage: float
    current: float
    power: float
    output: bool
    mode: str | None = None  # one of MODES, None when the device does not say
    mode_code: int | None = None  # the device's own mode number, if it has one
    ovp_tripped: bool | None = None
    ocp_tripped: bool | None = None
    otp_tripped: bool | None = None

    def flags(self) -> dict | None:
        f = {"ovp_tripped": self.ovp_tripped, "ocp_tripped": self.ocp_tripped,
             "otp_tripped": self.otp_tripped}
        return None if all(v is None for v in f.values()) else f


@dataclass(frozen=True)
class Settings:
    """The slow read: setpoints and protection limits (None where there is none)."""
    voltage: float
    current: float
    ovp: float | None = None
    ocp: float | None = None
    lock: bool | None = None


# ---- options -----------------------------------------------------------------
def parse_options(spec: dict, given: dict, where: str) -> dict:
    """Check ``given`` against ``spec`` (key -> (type, default)) and fill the
    defaults. Ints are accepted for floats; nothing else is coerced."""
    unknown = set(given) - set(spec)
    if unknown:
        raise ValueError(f"{where}: unknown option(s) {sorted(unknown)}")
    out = {}
    for key, (typ, default) in spec.items():
        if key not in given:
            out[key] = default
            continue
        value = given[key]
        if typ is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, typ) or (typ is not bool and isinstance(value, bool)):
            raise ValueError(f"{where}: {key} must be {typ.__name__}")
        out[key] = value
    return out


# ---- contracts ---------------------------------------------------------------
class PsuDriver(ABC):
    NAME: ClassVar[str] = ""
    OPTIONS: ClassVar[dict] = {}  # key -> (type, default), from the [psu] section
    capabilities: ClassVar[Capabilities]
    PROBE_LEVELS: ClassVar[tuple] = ()

    def __init__(self, options: dict | None = None):
        self.options = parse_options(self.OPTIONS, options or {}, f"[psu] driver {self.NAME!r}")

    @abstractmethod
    def open(self) -> None:
        """Open the link. Sends nothing that changes the device."""

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def identify(self) -> Identity:
        """Read the identity and raise :class:`WrongDevice` unless it matches."""

    @abstractmethod
    def poll(self) -> Reading: ...

    @abstractmethod
    def read_settings(self) -> Settings: ...

    def read_output(self) -> bool:
        return self.poll().output

    @abstractmethod
    def set_voltage(self, volts: float) -> float: ...

    @abstractmethod
    def set_current(self, amps: float) -> float: ...

    def set_ovp(self, volts: float) -> float:
        raise Unsupported("this supply has no settable OVP limit")

    def set_ocp(self, amps: float) -> float:
        raise Unsupported("this supply has no settable OCP limit")

    @abstractmethod
    def set_output(self, on: bool) -> bool: ...

    def set_lock(self, locked: bool) -> bool | None:
        """Read-back state, or None when the device cannot report it."""
        raise Unsupported("this supply has no front-panel lock")

    def probe(self, level: str, ceilings) -> list[dict]:
        raise Unsupported("this driver has no conformance probe")

    def link_stats(self) -> dict:
        """Driver-specific link counters merged into the status ``link``."""
        return {}

    def describe(self) -> dict:
        return {"device": self.options.get("device")}


class SensorDriver(ABC):
    NAME: ClassVar[str] = ""
    OPTIONS: ClassVar[dict] = {}  # key -> (type, default), from a [[sensor]] table
    CHANNELS: ClassVar[tuple | None] = None  # static channel ids, when known before open()

    def __init__(self, options: dict | None = None):
        self.options = parse_options(self.OPTIONS, options or {}, f"[[sensor]] driver {self.NAME!r}")

    @classmethod
    def channel_ids(cls, options: dict) -> tuple | None:
        """The channel ids this driver will report with these options, if known
        before ``open()``; the config is checked against them."""
        return cls.CHANNELS

    @abstractmethod
    def open(self) -> None: ...

    @abstractmethod
    def close(self) -> None: ...

    @abstractmethod
    def identify(self) -> Identity: ...

    @abstractmethod
    def channels(self) -> list[str]: ...

    @abstractmethod
    def read(self) -> dict[str, float | None]:
        """Degrees Celsius per channel id; None for a channel with no valid reading."""
