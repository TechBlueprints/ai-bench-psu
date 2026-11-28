# SPDX-License-Identifier: Apache-2.0
"""The driver contracts, run against the simulated drivers, and the registry."""
import pytest

from ai_bench_psu import registry
from ai_bench_psu.config import PsuConfig, SensorConfig
from ai_bench_psu.drivers.psu.owon_scpi.simulator import SimulatedSupply
from ai_bench_psu.drivers.psu.sim import SimPsuDriver
from ai_bench_psu.drivers.sensor.sim import SimTempDriver, SimThermometer
from ai_bench_psu.model import (
    Identity, LinkLost, PsuDriver, Reading, ReadbackMismatch, SensorDriver, Settings,
    WrongDevice, parse_options,
)


def check_psu_contract(drv: PsuDriver, log) -> None:
    """What every PSU driver must do, given a way to see what was sent (``log()``)."""
    caps = drv.capabilities
    assert caps.max_voltage > 0 and caps.max_current > 0
    assert caps.voltage_step > 0 and caps.current_step > 0
    drv.open()
    assert log() == []  # open() sends nothing
    ident = drv.identify()
    assert isinstance(ident, Identity) and set(ident.as_dict()) == {
        "manufacturer", "model", "serial", "firmware", "raw"}
    r = drv.poll()
    assert isinstance(r, Reading) and isinstance(r.output, bool)
    assert r.mode in (None, "standby", "cv", "cc", "fault", "unknown")
    s = drv.read_settings()
    assert isinstance(s, Settings)
    assert drv.read_output() == r.output
    before = len(log())
    # every setter returns its read-back value
    assert drv.set_voltage(s.voltage) == pytest.approx(s.voltage)
    assert drv.set_current(s.current) == pytest.approx(s.current)
    if caps.max_ovp is not None:
        assert drv.set_ovp(s.ovp) == pytest.approx(s.ovp)
    if caps.max_ocp is not None:
        assert drv.set_ocp(s.ocp) == pytest.approx(s.ocp)
    assert drv.set_output(True) is True and drv.read_output() is True
    assert drv.set_output(False) is False
    assert len(log()) > before
    drv.close()


def test_sim_psu_meets_the_contract():
    s = SimulatedSupply()
    drv = SimPsuDriver({"reply_timeout": 0.05, "setter_error_window": 0.01}, supply=s)
    check_psu_contract(drv, lambda: list(s.log))


def test_sim_psu_readback_is_checked():
    s = SimulatedSupply(readback_offset=0.5)
    drv = SimPsuDriver({"reply_timeout": 0.05, "setter_error_window": 0.01}, supply=s)
    drv.open()
    with pytest.raises(ReadbackMismatch):
        drv.set_voltage(12.0)


def test_sim_psu_identity_check():
    s = SimulatedSupply()
    s.model = "SPE6103"
    drv = SimPsuDriver({"reply_timeout": 0.05}, supply=s)
    drv.open()
    with pytest.raises(WrongDevice):
        drv.identify()
    assert s.log == ["*IDN?"]


def test_sim_psu_shares_one_supply_across_instances():
    a, b = SimPsuDriver(), SimPsuDriver()
    assert a.supply is b.supply


def check_sensor_contract(drv: SensorDriver) -> None:
    drv.open()
    assert isinstance(drv.identify(), Identity)
    chans = drv.channels()
    assert chans and all(isinstance(c, str) for c in chans)
    values = drv.read()
    assert set(values) <= set(chans)
    assert all(v is None or isinstance(v, float) for v in values.values())
    drv.close()


def test_sim_temp_meets_the_contract():
    check_sensor_contract(SimTempDriver({}, thermometer=SimThermometer()))


def test_sim_temp_reports_none_never_a_made_up_value():
    t = SimThermometer({"internal": 21.0, "probe": None})
    d = SimTempDriver({}, thermometer=t)
    d.open()
    assert d.read() == {"internal": 21.0, "probe": None}
    t.fail = True
    with pytest.raises(LinkLost):
        d.read()


def test_registry_names_and_errors():
    assert registry.psu_class("owon-scpi").NAME == "owon-scpi"
    assert registry.psu_class("sim") is SimPsuDriver
    assert registry.sensor_class("temper").NAME == "temper"
    assert registry.sensor_class("sim-temp") is SimTempDriver
    assert registry.psu_class("ai_bench_psu.drivers.psu.sim:SimPsuDriver") is SimPsuDriver
    with pytest.raises(ValueError, match="unknown PSU driver"):
        registry.psu_class("nope")
    with pytest.raises(ValueError, match="cannot be loaded"):
        registry.psu_class("no.such.module:Driver")
    with pytest.raises(ValueError, match="is not a PsuDriver"):
        registry.psu_class("ai_bench_psu.drivers.sensor.sim:SimTempDriver")
    drv = registry.make_psu(PsuConfig("sim", {"reply_timeout": 0.1}))
    assert drv.options["reply_timeout"] == 0.1 and drv.options["device"] == "sim"
    sensor = registry.make_sensor(SensorConfig("t", "sim-temp", options={"channels": ["a"]}))
    assert sensor.channels() == ["a"]


def test_options_are_typed():
    spec = {"a": (float, 1.0), "b": (str, "x"), "c": (bool, False)}
    assert parse_options(spec, {"a": 2}, "t") == {"a": 2.0, "b": "x", "c": False}
    for bad in ({"a": "2"}, {"a": True}, {"c": 1}, {"z": 1}):
        with pytest.raises(ValueError):
            parse_options(spec, bad, "t")
