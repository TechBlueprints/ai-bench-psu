# SPDX-License-Identifier: Apache-2.0
"""Configuration, read from a TOML file (``/etc/bench-psu/config.toml``).

Every key has a default, so a config written by an older installer keeps
working after an upgrade. A file with ``[serial]`` (bench-psu 0.2/0.3) is read
as ``[psu]`` with ``driver = "owon-scpi"``.

Sections: ``[psu]`` (``driver`` plus the driver's own options), ``[[sensor]]``
(any number), ``[[interlock]]`` (any number), ``[poll]``, ``[http]``,
``[limits]``, ``[behaviour]``.
"""

from __future__ import annotations

import ipaddress
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import registry
from .control import Ceilings
from .interlock import InterlockConfig
from .model import parse_options

DEFAULT_PATH = "/etc/bench-psu/config.toml"
NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")


@dataclass
class PsuConfig:
    driver: str = "owon-scpi"
    options: dict = field(default_factory=dict)  # the driver's own keys; defaults come from the driver


@dataclass
class SensorConfig:
    name: str
    driver: str
    interval: float = 1.0
    stale_after: float | None = None  # a reading older than this is not "ok"; default max(3, 3 x interval)
    channels: dict = field(default_factory=dict)  # driver channel id -> channel name
    options: dict = field(default_factory=dict)

    @property
    def stale_s(self) -> float:
        return self.stale_after if self.stale_after is not None else max(3.0, 3 * self.interval)


@dataclass
class Config:
    psu: PsuConfig = field(default_factory=PsuConfig)
    sensors: list = field(default_factory=list)  # [SensorConfig]
    interlocks: list = field(default_factory=list)  # [InterlockConfig]
    reconnect_interval: float = 2.0
    poll_interval: float = 0.25
    setpoint_interval: float = 5.0
    stale_after: float = 3.0  # seconds without a successful poll before the link counts as stale
    sample_interval_on: float = 2.0  # journal "sample" lines while the output is on (0 = never)
    sample_interval_off: float = 60.0  # ... and while it is off (0 = never)
    listen: str = "0.0.0.0"
    port: int = 8100
    token_file: str = "/etc/bench-psu/token"
    write_allow_from: list = field(default_factory=list)  # empty = any address with the token
    allowed_hosts: list = field(default_factory=list)  # extra Host names on top of IPs, localhost, hostname, FQDN
    request_timeout: float = 10.0  # socket timeout for one HTTP connection
    ceilings: Ceilings = field(default_factory=Ceilings)
    output_off_on_exit: bool = False
    mcp: bool = True
    path: str | None = None

    def write_networks(self):
        return [ipaddress.ip_network(n, strict=False) for n in self.write_allow_from]

    def channel_map(self) -> dict:
        """channel name -> (sensor name, driver channel id)."""
        return {name: (s.name, ch) for s in self.sensors for ch, name in s.channels.items()}


# section -> key -> (type, attribute name)
_SECTIONS = {
    "poll": {"interval": (float, "poll_interval"), "setpoint_interval": (float, "setpoint_interval"),
             "stale_after": (float, "stale_after"), "sample_interval_on": (float, "sample_interval_on"),
             "sample_interval_off": (float, "sample_interval_off")},
    "http": {"listen": (str, "listen"), "port": (int, "port"), "token_file": (str, "token_file"),
             "write_allow_from": (list, "write_allow_from"), "allowed_hosts": (list, "allowed_hosts"),
             "request_timeout": (float, "request_timeout"), "mcp": (bool, "mcp")},
    "limits": {"max_voltage": (float, "max_voltage"), "max_current": (float, "max_current"),
               "ovp_margin": (float, "ovp_margin"), "ocp_margin": (float, "ocp_margin")},
    "behaviour": {"output_off_on_exit": (bool, "output_off_on_exit")},
}
_TABLES = {"psu", "serial", "sensor", "interlock"}

_SENSOR_KEYS = {"name": (str, None), "driver": (str, None), "interval": (float, 1.0),
                "stale_after": (float, None), "channels": (dict, None)}
_INTERLOCK_KEYS = {"name": (str, None), "channel": (str, None), "max_c": (float, None),
                   "min_c": (float, None), "stale_after": (float, 5.0)}


def _typed(where: str, key: str, value, typ):
    if typ is float and isinstance(value, int) and not isinstance(value, bool):
        value = float(value)
    if not isinstance(value, typ) or (typ is not bool and isinstance(value, bool)):
        raise ValueError(f"{where} {key} must be {typ.__name__}")
    if typ is list and not all(isinstance(x, str) for x in value):
        raise ValueError(f"{where} {key} must be a list of strings")
    return value


def _psu(p, data: dict) -> tuple[PsuConfig, float]:
    if "psu" in data and "serial" in data:
        raise ValueError(f"{p}: [psu] and the older [serial] cannot both be present")
    legacy = "serial" in data
    section = dict(data.get("serial" if legacy else "psu", {}))
    if not isinstance(section, dict):
        raise ValueError(f"{p}: [psu] must be a table")
    where = f"{p}: [{'serial' if legacy else 'psu'}]"
    if legacy and "driver" in section:
        raise ValueError(f"{where} has no driver key; rename the section to [psu] to choose one")
    driver = _typed(where, "driver", section.pop("driver", "owon-scpi"), str)
    reconnect = _typed(where, "reconnect_interval", section.pop("reconnect_interval", 2.0), float)
    cls = registry.psu_class(driver)
    parse_options(cls.OPTIONS, section, where)  # validate now, so a bad key stops the start
    return PsuConfig(driver, section), reconnect


def _sensor(p, i: int, table) -> SensorConfig:
    where = f"{p}: [[sensor]] #{i + 1}"
    if not isinstance(table, dict):
        raise ValueError(f"{where} must be a table")
    table = dict(table)
    values = {}
    for key, (typ, default) in _SENSOR_KEYS.items():
        if key in table:
            values[key] = _typed(where, key, table.pop(key), typ)
        elif default is None and key in ("name", "driver"):
            raise ValueError(f"{where} needs {key}")
        else:
            values[key] = default
    name = values["name"]
    if not NAME.match(name):
        raise ValueError(f"{where}: name {name!r} must be lower-case letters, digits, - or _")
    where = f"{p}: [[sensor]] {name}"
    cls = registry.sensor_class(values["driver"])
    options = table  # what is left belongs to the driver
    parse_options(cls.OPTIONS, options, where)
    ids = cls.channel_ids(parse_options(cls.OPTIONS, options, where))
    channels = values["channels"]
    if channels is None:
        if not ids:
            raise ValueError(f"{where} needs channels = {{ <driver channel> = \"<name>\" }}")
        channels = {ch: ch for ch in ids}
    for ch, cname in channels.items():
        if not isinstance(cname, str) or not NAME.match(cname):
            raise ValueError(f"{where}: channel name {cname!r} must be lower-case letters, digits, - or _")
        if ids is not None and ch not in ids:
            raise ValueError(f"{where}: driver {values['driver']!r} has no channel {ch!r} "
                             f"(it has {', '.join(ids)})")
    if not 0.1 <= values["interval"] <= 3600:
        raise ValueError(f"{where}: interval must be 0.1-3600 s")
    return SensorConfig(name, values["driver"], values["interval"], values["stale_after"],
                        dict(channels), options)


def _interlock(p, i: int, table) -> InterlockConfig:
    where = f"{p}: [[interlock]] #{i + 1}"
    if not isinstance(table, dict):
        raise ValueError(f"{where} must be a table")
    unknown = set(table) - set(_INTERLOCK_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown key(s) {sorted(unknown)}")
    values = {}
    for key, (typ, default) in _INTERLOCK_KEYS.items():
        if key in table:
            values[key] = _typed(where, key, table[key], typ)
        elif key in ("name", "channel"):
            raise ValueError(f"{where} needs {key}")
        else:
            values[key] = default
    if not NAME.match(values["name"]):
        raise ValueError(f"{where}: name {values['name']!r} must be lower-case letters, digits, - or _")
    return InterlockConfig(**values)


def load(path: str | None = None) -> Config:
    cfg = Config()
    p = Path(path or DEFAULT_PATH)
    if not p.exists():
        if path is not None:
            raise FileNotFoundError(path)
        return cfg
    data = tomllib.loads(p.read_text())
    cfg.path = str(p)
    unknown = set(data) - set(_SECTIONS) - _TABLES
    if unknown:
        raise ValueError(f"{p}: unknown section(s) {sorted(unknown)}")
    cfg.psu, cfg.reconnect_interval = _psu(p, data)
    sensors = data.get("sensor", [])
    interlocks = data.get("interlock", [])
    if not isinstance(sensors, list) or not isinstance(interlocks, list):
        raise ValueError(f"{p}: write sensors and interlocks as [[sensor]] and [[interlock]]")
    cfg.sensors = [_sensor(p, i, t) for i, t in enumerate(sensors)]
    cfg.interlocks = [_interlock(p, i, t) for i, t in enumerate(interlocks)]
    limits = {"max_voltage": cfg.ceilings.max_voltage, "max_current": cfg.ceilings.max_current,
              "ovp_margin": cfg.ceilings.ovp_margin, "ocp_margin": cfg.ceilings.ocp_margin}
    for section, keys in _SECTIONS.items():
        values = data.get(section, {})
        if not isinstance(values, dict):
            raise ValueError(f"{p}: [{section}] must be a table")
        for key, value in values.items():
            if key not in keys:
                raise ValueError(f"{p}: unknown key [{section}] {key}")
            typ, attr = keys[key]
            value = _typed(f"{p}: [{section}]", key, value, typ)
            if section == "limits":
                limits[attr] = value
            else:
                setattr(cfg, attr, value)
    cfg.ceilings = Ceilings(**limits)
    cfg.ceilings.check_against(registry.psu_class(cfg.psu.driver).capabilities)
    if not 1 <= cfg.port <= 65535:
        raise ValueError("port must be 1-65535")
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    """Cross-checks that hold for a config built in code as well as one read from a file."""
    cfg.write_networks()
    if cfg.poll_interval < 0.05:
        raise ValueError("poll interval below 0.05 s would starve the CH340")
    if cfg.stale_after <= cfg.poll_interval:
        raise ValueError("stale_after must be longer than the poll interval")
    names = [s.name for s in cfg.sensors]
    if len(set(names)) != len(names):
        raise ValueError("two [[sensor]] tables have the same name")
    channel_names = [n for s in cfg.sensors for n in s.channels.values()]
    dup = {n for n in channel_names if channel_names.count(n) > 1}
    if dup:
        raise ValueError(f"channel name(s) {sorted(dup)} used by more than one sensor channel")
    lnames = [il.name for il in cfg.interlocks]
    if len(set(lnames)) != len(lnames):
        raise ValueError("two [[interlock]] tables have the same name")
    for il in cfg.interlocks:
        if il.channel not in channel_names:
            raise ValueError(f"interlock {il.name}: channel {il.channel!r} is not provided by any "
                             "[[sensor]]; the daemon will not start with an interlock it cannot read")
