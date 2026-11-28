# SPDX-License-Identifier: Apache-2.0
import pytest

from ai_bench_psu import registry
from ai_bench_psu.config import Config, load


def write(tmp_path, text):
    p = tmp_path / "config.toml"
    p.write_text(text)
    return str(p)


def test_defaults_without_file(tmp_path, monkeypatch):
    monkeypatch.setattr("ai_bench_psu.config.DEFAULT_PATH", str(tmp_path / "absent.toml"))
    cfg = load()
    assert cfg == Config()
    assert (cfg.ceilings.max_voltage, cfg.ceilings.max_current) == (15.0, 10.0)
    assert cfg.output_off_on_exit is False
    assert registry.psu_options(cfg.psu)["expect_idn_prefix"] == "KIPRIM,DC620S"
    assert cfg.psu.driver == "owon-scpi" and cfg.sensors == [] and cfg.interlocks == []


def test_explicit_missing_file_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        load(str(tmp_path / "nope.toml"))


def test_shipped_template_parses():
    from pathlib import Path
    cfg = load(str(Path(__file__).parent.parent / "install" / "config.toml"))
    assert cfg.port == 8100 and registry.psu_options(cfg.psu)["device"] == "/dev/kiprim"
    assert cfg.sensors == [] and cfg.interlocks == []  # shipped commented out
    assert cfg.ceilings.ovp_margin == 0.1


def test_full_file(tmp_path):
    cfg = load(write(tmp_path, """
[serial]
device = "/dev/x"
expect_serial = "123"
[poll]
interval = 0.5
stale_after = 4
sample_interval_on = 0
[http]
port = 9000
write_allow_from = ["10.0.0.0/16"]
allowed_hosts = ["bench.lan"]
[limits]
max_voltage = 30
max_current = 5
ocp_margin = 0.2
[behaviour]
output_off_on_exit = true
"""))
    assert (cfg.psu.options["device"], cfg.psu.options["expect_serial"], cfg.poll_interval,
            cfg.stale_after) == ("/dev/x", "123", 0.5, 4.0)
    assert cfg.sample_interval_on == 0.0 and cfg.port == 9000
    assert cfg.allowed_hosts == ["bench.lan"] and len(cfg.write_networks()) == 1
    assert (cfg.ceilings.max_voltage, cfg.ceilings.max_current, cfg.ceilings.ocp_margin) == (30.0, 5.0, 0.2)
    assert cfg.output_off_on_exit is True


@pytest.mark.parametrize("text,match", [
    ("[nope]\n", "unknown section"),
    ("[http]\nprot = 1\n", "unknown key"),
    ("[http]\nport = \"8100\"\n", "must be int"),
    ("[behaviour]\noutput_off_on_exit = 1\n", "must be bool"),
    ("[limits]\nmax_voltage = true\n", "must be float"),
    ("[http]\nallowed_hosts = [1]\n", "list of strings"),
    ("[http]\nwrite_allow_from = [\"not-a-net\"]\n", "does not appear"),
    ("[limits]\nmax_voltage = 61\n", "max_voltage"),
    ("[limits]\nmax_current = 0\n", "max_current"),
    ("[poll]\ninterval = 0.01\n", "starve"),
    ("[poll]\nstale_after = 0.1\n", "stale_after"),
    ("[http]\nport = 70000\n", "port"),
])
def test_bad_values(tmp_path, text, match):
    with pytest.raises(ValueError, match=match):
        load(write(tmp_path, text))


# ---- drivers, sensors, interlocks (ai-bench-psu) -------------------------------
FIXTURES = __import__("pathlib").Path(__file__).parent / "fixtures"


def test_old_serial_config_loads_unchanged():
    """The config file bench-psu 0.2/0.3 installed ([serial]) is read as [psu] owon-scpi."""
    cfg = load(str(FIXTURES / "config-0.3.0.toml"))
    assert cfg.psu.driver == "owon-scpi"
    opts = registry.psu_options(cfg.psu)
    assert opts["device"] == "/dev/kiprim" and opts["expect_idn_prefix"] == "KIPRIM,DC620S"
    assert opts["reply_timeout"] == 0.5 and cfg.reconnect_interval == 2.0
    assert cfg.port == 8100 and cfg.ceilings.max_voltage == 15.0


SENSORS = """
[psu]
driver = "sim"
[[sensor]]
name = "temper"
driver = "temper"
interval = 2
channels = { internal = "air", probe = "pack" }
[[interlock]]
name = "pack-temperature"
channel = "pack"
max_c = 45
min_c = 0
"""


def test_psu_sensor_and_interlock_sections(tmp_path):
    cfg = load(write(tmp_path, SENSORS))
    assert cfg.psu.driver == "sim"
    (s,) = cfg.sensors
    assert (s.name, s.driver, s.interval, s.channels, s.options) == (
        "temper", "temper", 2.0, {"internal": "air", "probe": "pack"}, {})
    assert s.stale_s == 6.0
    (il,) = cfg.interlocks
    assert (il.name, il.channel, il.max_c, il.min_c, il.stale_after) == (
        "pack-temperature", "pack", 45.0, 0.0, 5.0)
    assert cfg.channel_map() == {"air": ("temper", "internal"), "pack": ("temper", "probe")}


@pytest.mark.parametrize("text,match", [
    ("[psu]\ndriver = \"nope\"\n", "unknown PSU driver"),
    ("[psu]\nbogus = 1\n", "unknown option"),
    ("[psu]\n[serial]\n", "cannot both"),
    ("[serial]\ndriver = \"sim\"\n", "no driver key"),
    ("[[interlock]]\nname = \"x\"\nchannel = \"pack\"\nmax_c = 45\n", "not provided by any"),
    ("[[sensor]]\nname = \"t\"\ndriver = \"temper\"\nchannels = { lid = \"pack\" }\n", "no channel 'lid'"),
    ("[[sensor]]\nname = \"t\"\ndriver = \"nope\"\n", "unknown sensor driver"),
    ("[[sensor]]\nname = \"T 1\"\ndriver = \"temper\"\n", "lower-case"),
    ("[[sensor]]\ndriver = \"temper\"\n", "needs name"),
    ("[[sensor]]\nname = \"t\"\ndriver = \"temper\"\nwhatever = 1\n", "unknown option"),
    ("[[sensor]]\nname = \"a\"\ndriver = \"temper\"\n[[sensor]]\nname = \"b\"\ndriver = \"temper\"\n",
     "more than one sensor channel"),
    ("[[interlock]]\nname = \"x\"\nchannel = \"internal\"\nmax_c = 1\nmin_c = 2\n"
     "[[sensor]]\nname = \"t\"\ndriver = \"temper\"\n", "min_c must be below"),
    ("[[interlock]]\nname = \"x\"\nchannel = \"internal\"\nmaxc = 1\n", "unknown key"),
])
def test_bad_sensor_and_interlock_config(tmp_path, text, match):
    with pytest.raises(ValueError, match=match):
        load(write(tmp_path, text))


def test_sensor_channels_default_to_the_driver_ids(tmp_path):
    cfg = load(write(tmp_path, "[[sensor]]\nname = \"t\"\ndriver = \"temper\"\n"))
    assert cfg.sensors[0].channels == {"internal": "internal", "probe": "probe"}
