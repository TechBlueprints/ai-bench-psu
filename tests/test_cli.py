# SPDX-License-Identifier: Apache-2.0
from conftest import TOKEN, wait_for

from ai_bench_psu import cli
from ai_bench_psu.drivers.psu.owon_scpi.simulator import SimulatedSupply


def run(r, capsys, *argv, token=TOKEN):
    args = cli.build_parser().parse_args(list(argv))
    code = cli.run(args, cli.DaemonBackend(r.base, token))
    return code, capsys.readouterr().out


def test_status_and_idn(make_daemon, capsys):
    r = make_daemon(SimulatedSupply(output=True))
    code, out = run(r, capsys, "status")
    assert code == 0 and "output   ON" in out and "DC620S" in out
    code, out = run(r, capsys, "idn")
    assert out.strip() == "KIPRIM,DC620S,SIM00001,FV:V2.3.0"


def test_set_on_off(make_daemon, capsys):
    s = SimulatedSupply()
    r = make_daemon(s)
    assert run(r, capsys, "set", "13.8", "4")[0] == 0
    assert run(r, capsys, "on")[0] == 0 and s.output
    assert run(r, capsys, "off")[0] == 0 and not s.output
    assert (s.voltage, s.current) == (13.8, 4.0)


def test_write_without_token_is_refused(make_daemon, capsys):
    s = SimulatedSupply()
    r = make_daemon(s)
    args = cli.build_parser().parse_args(["on"])
    try:
        cli.run(args, cli.DaemonBackend(r.base, None))
    except cli.CliError as exc:
        assert "no token" in str(exc)
    else:
        raise AssertionError("expected CliError")
    assert not s.output


def test_probe_table(make_daemon, capsys):
    r = make_daemon()
    code, out = run(r, capsys, "probe", "--markdown")
    assert code == 0 and "| `*IDN?` | query |" in out


def test_main_unreachable(capsys):
    assert cli.main(["--url", "http://127.0.0.1:9", "status"]) == cli.EXIT_REFUSED


# ---- benchctl, benchtop, kiprim (ai-bench-psu) ---------------------------------------
import json  # noqa: E402

from ai_bench_psu.drivers.sensor.sim import SimThermometer  # noqa: E402
from ai_bench_psu.interlock import InterlockConfig  # noqa: E402


def strip_log(out):
    return "\n".join(l for l in out.splitlines() if not l.startswith('{"ts":'))


def test_kiprim_name_works_like_before(make_daemon, capsys):
    """pack-recovery runs `/usr/local/bin/kiprim [--json] status|set|volt|on|off|ovp|ocp|reset-counters`,
    parses stdout and treats a non-zero exit as failure."""
    s = SimulatedSupply(voltage=1.0, current=0.05)
    r = make_daemon(s)
    url = ["--url", r.base]
    import os
    os.environ["BENCH_TOKEN"] = TOKEN
    try:
        for argv in (["ovp", "9.0"], ["ocp", "0.8"], ["set", "2.0", "0.1"], ["reset-counters"],
                     ["on"], ["volt", "2.5"], ["off"]):
            assert cli.kiprim_main(url + argv) == 0, argv
        assert (s.ovp, s.ocp, s.voltage, s.current, s.output) == (9.0, 0.8, 2.5, 0.1, False)
        assert cli.kiprim_main(url + ["--json", "status"]) == 0
        captured = capsys.readouterr()
        assert "deprecated name; use benchctl" in captured.err
        assert cli.kiprim_main(url + ["--json", "status"]) == 0
        out = strip_log(capsys.readouterr().out)
        assert json.loads(out)["setpoints"] == {"voltage": 2.5, "current": 0.1}
        assert cli.kiprim_main(url + ["volt", "40"]) != 0  # above the ceiling: non-zero exit
        assert cli.kiprim_main(["--url", "http://127.0.0.1:9", "status"]) != 0
    finally:
        del os.environ["BENCH_TOKEN"]


def test_temps_and_interlock_reset(make_daemon, capsys):
    thermo = SimThermometer({"internal": 21.0, "probe": 50.0})
    r = make_daemon(SimulatedSupply(), thermometer=thermo,
                    sensors=[("temper", {"internal": "air", "probe": "pack"})],
                    interlocks=[InterlockConfig("pack-temperature", "pack", max_c=45.0, stale_after=1.0)])
    assert wait_for(lambda: r.d.status()["interlocks"][0]["state"] == "tripped")
    code, out = run(r, capsys, "temps")
    assert code == 0 and "pack" in out and "50.0 °C" in out and "tripped" in out
    code, out = run(r, capsys, "--json", "temps")
    assert json.loads(strip_log(out))["temperatures"]["air"]["celsius"] == 21.0
    args = cli.build_parser().parse_args(["interlock", "reset"])
    try:
        cli.run(args, cli.DaemonBackend(r.base, TOKEN))
    except cli.CliError as exc:
        assert "condition holds" in str(exc)
    else:
        raise AssertionError("reset should be refused while hot")
    thermo.values["probe"] = 30.0
    assert wait_for(lambda: r.d.status()["interlocks"][0]["state"] == "latched")
    code, out = run(r, capsys, "interlock", "reset")
    assert code == 0 and "reset: pack-temperature" in out
    code, out = run(r, capsys, "interlock")
    assert "interlock pack-temperature ok" in out


def test_benchtop_takes_url_after_the_command(make_daemon, capsys):
    r = make_daemon(SimulatedSupply(output=True))
    assert cli.benchtop_main(["--url", r.base, "--once"]) == 0
    assert "benchtop" in capsys.readouterr().out


def test_direct_refuses_output_on_when_interlocks_are_configured():
    from conftest import driver_for, make_config
    from ai_bench_psu.config import SensorConfig
    from ai_bench_psu.control import InterlockError
    s = SimulatedSupply()
    cfg = make_config()
    cfg.sensors = [SensorConfig("t", "sim-temp", channels={"probe": "pack"})]
    cfg.interlocks = [InterlockConfig("x", "pack", max_c=45.0)]
    b = cli.DirectBackend.__new__(cli.DirectBackend)
    b.cfg, b.psu = cfg, driver_for(s)
    from ai_bench_psu.control import Controller
    b.ctl = Controller(b.psu, cfg.ceilings, lambda: "interlocks are configured")
    try:
        b.op("/api/output", {"on": True})
    except InterlockError:
        pass
    else:
        raise AssertionError("expected InterlockError")
    assert s.setters_received() == []
