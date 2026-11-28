# SPDX-License-Identifier: Apache-2.0
"""Temperature interlocks: the state machine, and the daemon acting on it with the
simulated supply and thermometer."""
import time

import pytest

from conftest import TOKEN, driver_for, wait_for

from ai_bench_psu.control import Ceilings, Controller, InterlockError
from ai_bench_psu.drivers.psu.owon_scpi.simulator import SimulatedSupply
from ai_bench_psu.drivers.sensor.sim import SimThermometer
from ai_bench_psu.interlock import Interlock, InterlockConfig

PACK = [("temper", {"internal": "air", "probe": "pack"})]


def il(**kw):
    return InterlockConfig(**{"name": "pack-temperature", "channel": "pack", "max_c": 45.0,
                              "min_c": 0.0, "stale_after": 1.0, **kw})


# ---- the state machine ---------------------------------------------------------
def test_states_and_events():
    i = Interlock(il(stale_after=5.0), started_mono=0.0)
    assert i.state == "waiting" and i.block_reason()
    assert i.evaluate(None, None, 1.0) == [] and i.state == "waiting"  # grace: no trip yet
    assert [e for e, _ in i.evaluate(25.0, 0.1, 2.0)] == ["interlock_armed"]
    assert i.state == "ok" and i.block_reason() is None
    events = i.evaluate(46.0, 0.1, 3.0)
    assert [e for e, _ in events] == ["interlock_trip"] and "above 45" in events[0][1]["reason"]
    assert i.state == "tripped"
    with pytest.raises(ValueError, match="still holds"):
        i.reset()
    assert [e for e, _ in i.evaluate(30.0, 0.1, 4.0)] == ["interlock_clear"]
    assert i.state == "latched" and "latched" in i.block_reason()
    assert i.evaluate(30.0, 0.1, 5.0) == [] and i.state == "latched"  # never clears itself
    assert i.reset() is True and i.state == "ok" and i.reason is None
    assert i.reset() is False


def test_trip_below_min():
    i = Interlock(il(), 0.0)
    i.evaluate(-1.5, 0.1, 0.5)
    assert i.state == "tripped" and "below 0" in i.reason


def test_trip_on_stale_and_never_seen():
    i = Interlock(il(stale_after=2.0), 0.0)
    assert i.evaluate(None, None, 1.9) == []
    i.evaluate(None, None, 2.1)
    assert i.state == "tripped" and "within 2 s of start" in i.reason
    j = Interlock(il(stale_after=2.0), 0.0)
    j.evaluate(25.0, 0.1, 0.5)
    j.evaluate(25.0, 2.5, 3.0)  # the last reading is too old
    assert j.state == "tripped" and "no fresh reading" in j.reason


def test_config_checks():
    with pytest.raises(ValueError, match="min_c must be below"):
        InterlockConfig("x", "pack", max_c=10.0, min_c=20.0)
    with pytest.raises(ValueError, match="stale_after"):
        InterlockConfig("x", "pack", stale_after=0.0)


def test_controller_gate_refuses_before_sending():
    s = SimulatedSupply()
    c = Controller(driver_for(s), Ceilings(15, 10), gate=lambda: "interlock x tripped")
    with pytest.raises(InterlockError):
        c.set_output(True)
    s.output = True
    with pytest.raises(InterlockError, match="cycles the output"):
        c.set_current(4.0)  # the cycle would end with output ON: refused up front
    assert s.setters_received() == []
    assert c.set_current(4.0, live=True)["cycled"] is False  # a live write does not switch on
    assert c.set_output(False) == {"output": False}  # off is always allowed


# ---- the daemon ----------------------------------------------------------------
def start(make_daemon, supply=None, thermo=None, **kw):
    thermo = thermo or SimThermometer({"internal": 21.0, "probe": 24.0})
    r = make_daemon(supply or SimulatedSupply(), thermometer=thermo, sensors=PACK,
                    interlocks=[il(**kw)])
    assert wait_for(lambda: r.d.status()["interlocks"][0]["state"] == "ok"), r.d.status()["interlocks"]
    return r, thermo


def test_status_carries_temperatures_sensors_and_interlocks(make_daemon):
    r, _ = start(make_daemon)
    st = r.req("GET", "/api/status")[1]
    assert st["temperatures"]["pack"]["celsius"] == 24.0 and st["temperatures"]["pack"]["ok"]
    assert st["temperatures"]["air"]["channel"] == "internal"
    assert st["sensors"]["temper"]["link"]["state"] == "ok"
    assert st["sensors"]["temper"]["identity"]["firmware"] == "SIMTEMP_V1.0"
    assert {k: st["interlocks"][0][k] for k in ("name", "state", "channel", "max_c", "min_c")} == {
        "name": "pack-temperature", "state": "ok", "channel": "pack", "max_c": 45.0, "min_c": 0.0}
    code, page = r.req("GET", "/")
    assert b"Temperature pack" in page and b"Interlock pack-temperature" in page


def test_trip_at_max_switches_output_off_and_refuses_on(make_daemon, events):
    s = SimulatedSupply()
    r, thermo = start(make_daemon, s)
    assert r.req("POST", "/api/output", {"on": True}, token=TOKEN)[0] == 200 and s.output
    thermo.values["probe"] = 46.0
    assert wait_for(lambda: not s.output)
    assert s.setters_received()[-1] == "OUTP OFF"
    names = [e["event"] for e in list(events)]
    assert "interlock_trip" in names and "interlock_output_off" in names
    trip = next(e for e in events if e["event"] == "interlock_trip")
    assert trip["celsius"] == 46.0 and trip["output"] is True
    code, body = r.req("POST", "/api/output", {"on": True}, token=TOKEN)
    assert code == 409 and body["kind"] == "interlock" and not s.output
    # a reset is refused while it is still hot
    code, body = r.req("POST", "/api/interlocks/reset", {}, token=TOKEN)
    assert code == 409 and "still holds" not in body["error"] and "condition holds" in body["error"]
    thermo.values["probe"] = 30.0
    assert wait_for(lambda: r.d.status()["interlocks"][0]["state"] == "latched")
    assert r.req("POST", "/api/output", {"on": True}, token=TOKEN)[0] == 409  # latched
    assert not s.output  # the daemon never switched it back on
    assert r.req("POST", "/api/interlocks/reset", {})[0] == 401  # reset needs the token
    code, body = r.req("POST", "/api/interlocks/reset", {}, token=TOKEN)
    assert code == 200 and body["result"]["reset"] == ["pack-temperature"]
    assert not s.output  # a reset does not switch anything on
    assert r.req("POST", "/api/output", {"on": True}, token=TOKEN)[0] == 200 and s.output
    assert "interlock_reset" in [e["event"] for e in list(events)]


def test_trip_at_min(make_daemon):
    s = SimulatedSupply(output=True)
    r, thermo = start(make_daemon, s)
    thermo.values["probe"] = -2.0
    assert wait_for(lambda: not s.output)
    assert "below 0" in r.d.status()["interlocks"][0]["reason"]


def test_trip_on_stale_sensor(make_daemon):
    s = SimulatedSupply(output=True)
    r, thermo = start(make_daemon, s, stale_after=0.6)
    thermo.fail = True  # the stick stops answering
    assert wait_for(lambda: not s.output, 4)
    st = r.d.status()
    assert "no fresh reading" in st["interlocks"][0]["reason"]
    assert st["temperatures"]["pack"]["celsius"] is None and st["temperatures"]["pack"]["ok"] is False
    assert st["temperatures"]["pack"]["last_celsius"] == 24.0


def test_front_panel_on_while_tripped_is_switched_off_again(make_daemon):
    s = SimulatedSupply()
    r, thermo = start(make_daemon, s)
    thermo.values["probe"] = 50.0
    assert wait_for(lambda: r.d.status()["interlocks"][0]["state"] == "tripped")
    s.output = True  # someone presses ON at the supply
    assert wait_for(lambda: not s.output)


def test_startup_grace_refuses_on_but_drops_nothing(make_daemon):
    s = SimulatedSupply(output=True)
    thermo = SimThermometer({"internal": 21.0, "probe": 24.0})
    thermo.absent = True  # the sensor is slow to come up
    r = make_daemon(s, thermometer=thermo, sensors=PACK, interlocks=[il(stale_after=1.5)])
    assert r.d.status()["interlocks"][0]["state"] == "waiting"
    code, body = r.req("POST", "/api/output", {"on": True}, token=TOKEN)
    assert code == 409 and "no reading" in body["error"]
    time.sleep(0.5)
    assert s.output is True and s.setters_received() == []  # within the grace: left alone
    thermo.absent = False
    assert wait_for(lambda: r.d.status()["interlocks"][0]["state"] == "ok", 4)
    assert s.output is True and s.setters_received() == []


def test_no_reading_after_grace_trips(make_daemon):
    s = SimulatedSupply(output=True)
    thermo = SimThermometer()
    thermo.absent = True
    r = make_daemon(s, thermometer=thermo, sensors=PACK, interlocks=[il(stale_after=0.6)])
    assert wait_for(lambda: not s.output, 4)
    assert "of start" in r.d.status()["interlocks"][0]["reason"]


def test_mcp_reset_interlocks_tool(make_daemon):
    s = SimulatedSupply()
    r, thermo = start(make_daemon, s)
    thermo.values["probe"] = 50.0
    assert wait_for(lambda: r.d.status()["interlocks"][0]["state"] == "tripped")
    thermo.values["probe"] = 20.0
    assert wait_for(lambda: r.d.status()["interlocks"][0]["state"] == "latched")
    msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert "reset_interlocks" not in [t["name"] for t in r.req("POST", "/mcp", msg)[1]["result"]["tools"]]
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "reset_interlocks", "arguments": {}}}
    assert r.req("POST", "/mcp", call)[1]["result"]["isError"] is True  # no token
    body = r.req("POST", "/mcp", call, token=TOKEN)[1]
    assert body["result"]["isError"] is False
    assert body["result"]["structuredContent"]["status"]["interlocks"][0]["state"] == "ok"


def test_sample_lines_carry_temperatures(make_daemon, events):
    s = SimulatedSupply(output=True)
    make_daemon(s, thermometer=SimThermometer({"internal": 21.0, "probe": 24.0}),
                    sensors=PACK, sample_interval_on=0.1)
    assert wait_for(lambda: any(e["event"] == "sample" and e.get("temperature", {}).get("pack") == 24.0
                                for e in list(events)))


def test_sensor_link_events(make_daemon, events):
    thermo = SimThermometer()
    r = make_daemon(SimulatedSupply(), thermometer=thermo, sensors=PACK)
    assert wait_for(lambda: r.d.status()["sensors"]["temper"]["link"]["state"] == "ok")
    thermo.fail = True
    assert wait_for(lambda: any(e["event"] == "sensor_link" and e["state"] == "lost" for e in list(events)))
    assert any("sensor temper" in w for w in r.d.status()["warnings"])
