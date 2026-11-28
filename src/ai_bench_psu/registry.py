# SPDX-License-Identifier: Apache-2.0
"""Driver names -> classes.

``driver = "owon-scpi"`` in the config picks a built-in driver by name;
``driver = "package.module:ClassName"`` loads one from outside this package
(it must be importable: the installed launchers also look in
``/usr/local/lib/bench-psu-drivers``). See ``docs/adding-a-driver.md``.
"""

from __future__ import annotations

import importlib

from .model import PsuDriver, SensorDriver, parse_options

PSU_DRIVERS = {
    "owon-scpi": "ai_bench_psu.drivers.psu.owon_scpi:OwonScpiDriver",
    "sim": "ai_bench_psu.drivers.psu.sim:SimPsuDriver",
}
SENSOR_DRIVERS = {
    "temper": "ai_bench_psu.drivers.sensor.temper:TemperDriver",
    "sim-temp": "ai_bench_psu.drivers.sensor.sim:SimTempDriver",
}


def _load(name: str, table: dict, base: type, kind: str) -> type:
    spec = table.get(name) or (name if ":" in name else None)
    if spec is None:
        raise ValueError(f"unknown {kind} driver {name!r}; built in: {', '.join(sorted(table))}, "
                         "or module:Class")
    module, _, attr = spec.partition(":")
    try:
        cls = getattr(importlib.import_module(module), attr)
    except (ImportError, AttributeError) as exc:
        raise ValueError(f"{kind} driver {name!r} cannot be loaded: {exc}") from exc
    if not (isinstance(cls, type) and issubclass(cls, base)):
        raise ValueError(f"{kind} driver {name!r} is not a {base.__name__}")
    return cls


def psu_class(name: str) -> type[PsuDriver]:
    return _load(name, PSU_DRIVERS, PsuDriver, "PSU")


def sensor_class(name: str) -> type[SensorDriver]:
    return _load(name, SENSOR_DRIVERS, SensorDriver, "sensor")


def psu_options(psu_cfg) -> dict:
    """The [psu] driver options with the driver's defaults filled in."""
    cls = psu_class(psu_cfg.driver)
    return parse_options(cls.OPTIONS, psu_cfg.options, f"[psu] driver {psu_cfg.driver!r}")


def make_psu(psu_cfg, **hooks) -> PsuDriver:
    return psu_class(psu_cfg.driver)(psu_cfg.options, **hooks)


def make_sensor(sensor_cfg, **hooks) -> SensorDriver:
    return sensor_class(sensor_cfg.driver)(sensor_cfg.options, **hooks)
