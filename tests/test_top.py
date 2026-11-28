# SPDX-License-Identifier: Apache-2.0
import pathlib
import time

import pytest

from ai_bench_psu import cli, top
from ai_bench_psu.drivers.psu.owon_scpi.simulator import SimulatedSupply

SIZES = [(120, 37), (80, 24), (240, 75), (60, 20), (30, 10)]


def status(**over):
    st = {
        "identity": {"manufacturer": "KIPRIM", "model": "DC620S", "serial": "SIM1", "firmware": "V2.3.0"},
        "output": True, "mode": "cc",
        "setpoints": {"voltage": 2.0, "current": 0.1},
        "protection": {"ovp_limit": 9.0, "ocp_limit": 0.5, "ovp_tripped": False,
                       "ocp_tripped": False, "otp_tripped": False},
        "measured": {"voltage": 0.82, "current": 0.1, "power": 0.082},
        "energy": {"wh": 0.0024, "ah": 0.0056, "output_on_s": 243.0, "since": "2026-11-28T00:22:01+00:00"},
        "link": {"state": "ok", "ok": True, "age_s": 0.1, "poll_hz": 4.0, "reconnects": 0},
        "ceilings": {"max_voltage": 15.0, "max_current": 10.0},
        "warnings": [],
        "daemon": {"version": "0.3.0"},
    }
    st.update(over)
    return st


def frame(view, now, w=120, h=37):
    g = top.Grid(h, w)
    top.render(g.put, h, w, view, now)
    return g


def styles_with(g, text, rows=None):
    out = set()
    for y in rows if rows is not None else range(g.h):
        row = "".join(g.chars[y])
        i = row.find(text)
        if i >= 0:
            out.update(g.styles[y][i:i + len(text)])
    return out


# ---- glyphs and helpers ------------------------------------------------------
def test_glyphs_are_consistent():
    for ch, rows in top.GLYPHS.items():
        assert len(rows) == top.GLYPH_H, ch
        assert len({len(r) for r in rows}) == 1, ch
        assert set("".join(rows)) <= {".", "#"}, ch


@pytest.mark.parametrize("scale", [1, 2, 3])
def test_big_lines_width_matches_big_width(scale):
    for text in ("88.888", "0.100", "--.---", "1"):
        lines = top.big_lines(text, scale)
        assert len(lines) == top.GLYPH_H * scale
        assert {len(line) for line in lines} == {top.big_width(text, scale)}


def test_nice_max_and_window_parsing():
    assert top.nice_max(0.0, 1.0) == 1.0
    assert top.nice_max(0.82, 1.0) == 1.0
    assert top.nice_max(13.8, 1.0) == 20.0
    assert top.nice_max(0.1, 0.1) == 0.12
    assert top.parse_window("10m") == 600 and top.parse_window("2h") == 7200
    assert top.parse_window("90") == 90
    with pytest.raises(ValueError):
        top.parse_window("5s")
    assert top.fmt_hms(243) == "00:04:03" and top.fmt_dur(450) == "7m30s"


def test_history_columns_bucket_and_gap():
    h = top.History()
    now = 1000.0
    for t in range(940, 1000):  # the last minute only, 1 Hz
        h.add(float(t), 1.0, 0.5)
    cols = h.columns(now, 120.0, 12)  # 10 s per column, 2 minutes
    v, a = cols["v"], cols["a"]
    assert v[:6] == [None] * 6 and a[:6] == [None] * 6  # nothing in the first minute: a gap
    assert all(x == pytest.approx(1.0) for x in v[6:])
    assert all(x == pytest.approx(0.5) for x in a[6:])


def test_history_columns_carry_setpoints_and_mode():
    h = top.History()
    for t in range(0, 60):
        h.add(float(t), 1.0, 0.1, 2.0 if t < 30 else 2.5, 0.1, "cc" if t < 50 else "cv", True)
    cols = h.columns(60.0, 60.0, 6)
    assert cols["sv"] == [2.0, 2.0, 2.0, 2.5, 2.5, 2.5]
    assert cols["mode"] == ["cc"] * 5 + ["cv"]
    assert cols["out"] == [True] * 6


def test_shown_url_names_the_host_for_loopback(monkeypatch):
    monkeypatch.setattr(top.socket, "getfqdn", lambda: "bench.example.net")
    assert top.shown_url("http://127.0.0.1:8100") == "http://bench.example.net:8100"
    assert top.shown_url("http://localhost:8100/") == "http://bench.example.net:8100"
    assert top.shown_url("http://[::1]:8100") == "http://bench.example.net:8100"
    assert top.shown_url("http://10.1.2.3:8100") == "http://10.1.2.3:8100"
    assert top.shown_url("http://bench-psu:8100") == "http://bench-psu:8100"
    monkeypatch.setattr(top.socket, "getfqdn", lambda: "localhost")
    assert top.shown_url("http://127.0.0.1:8100") == "http://127.0.0.1:8100"


def test_history_drops_old_samples():
    h = top.History(keep_s=10)
    for t in range(100):
        h.add(float(t), 1.0, 1.0)
    assert h.samples[0][0] >= 89


# ---- trends -------------------------------------------------------------------
def feed(v, t0, seconds, volts=lambda t: 0.5 + 0.001 * t, sp=(2.0, 0.1), output=True):
    for i in range(seconds):
        t = t0 + i
        v.update(status(output=output, setpoints={"voltage": sp[0], "current": sp[1]},
                        measured={"voltage": volts(t), "current": 0.1, "power": 0.05}), None, t)
    return t0 + seconds - 1


def test_slope_and_rate_format():
    assert top.slope([(0, 0.0), (10, 1.0), (20, 2.0)]) == pytest.approx(0.1)
    assert top.slope([(0, 1.0), (1, 1.0)]) is None
    assert top.fmt_rate(0.001, "V") == "+60.0 mV/min"
    assert top.fmt_rate(-0.05, "V") == "-3.00 V/min"


def test_trend_runs_while_on_restarts_on_a_step_and_clears_when_off():
    v = top.View("http://x")
    t = feed(v, 1000.0, 10)
    tr = v.trend(t)
    assert tr["v"] is None and tr["span"] == pytest.approx(9)  # settling
    assert "trend: settling" in frame(v, t).text()
    t = feed(v, t + 1, 120)
    tr = v.trend(t)
    assert tr["v"] == pytest.approx(0.001) and tr["a"] == pytest.approx(0.0, abs=1e-12)
    text = frame(v, t).text()
    assert "▲ +60.0 mV/min" in text and "over 2m" in text
    t = feed(v, t + 1, 5, sp=(2.5, 0.1))  # a ladder step restarts the fit
    assert v.trend(t)["v"] is None
    t = feed(v, t + 1, 3, output=False)  # the supply stopped: no trend at all
    assert v.trend(t) is None
    assert "trend" not in frame(v, t).text() and "mV/min" not in frame(v, t).text()
    t = feed(v, t + 1, 40)  # on again: a fresh fit from the new start only
    assert v.trend(t)["span"] == pytest.approx(39)


def test_trend_uses_at_most_ten_minutes():
    v = top.View("http://x")
    t = feed(v, 0.0, 900, volts=lambda t: 1.0 if t < 300 else 1.0 + 0.002 * (t - 300))
    tr = v.trend(t)
    assert tr["span"] == pytest.approx(top.TREND_MAX_S, abs=1)
    assert tr["v"] == pytest.approx(0.002, rel=0.05)


def test_chart_draws_setpoints_markers_and_mode_strip():
    v = top.View("http://x", window=60)
    t = feed(v, 0.0, 30, volts=lambda t: 0.8, sp=(2.0, 0.1))
    for i in range(30):
        v.update(status(mode="cv", setpoints={"voltage": 2.5, "current": 0.1},
                        measured={"voltage": 2.5, "current": 0.05, "power": 0.1}), None, t + 1 + i)
    g = frame(v, t + 30)
    text = g.text()
    assert "┄" in text and "▼" in text
    assert styles_with(g, "▼") == {"v_set"}
    strip = next(row for row in text.split("\n") if row.lstrip().startswith("mode"))
    assert "━" in strip and strip.rstrip().endswith("CV CC")
    y = text.split("\n").index(strip)
    assert {"mode_cc", "mode_cv"} <= {st for st in g.styles[y] if st}


# ---- states ------------------------------------------------------------------
def test_fresh_frame_shows_everything():
    v = top.View("http://x:8100")
    now = time.time()
    for i in range(30):
        v.update(status(measured={"voltage": 0.5 + i / 100, "current": 0.1, "power": 0.05}), None, now - 30 + i)
    g = frame(v, now)
    text = g.text()
    assert v.alert(now) is None
    for needle in (" ON ", " CC ", "T 00:04:03", "Set", "Limit", "2.000 V", "0.100 A", "OVP 9.000 V",
                   "OCP 0.500 A", "0.0024 Wh", "0.0056 Ah", "link ok", "LINK ok 4.0 Hz", "━ volts", "━ amps"):
        assert needle in text, needle
    assert top.BLOCK in text  # big digits
    assert "v" in styles_with(g, top.BLOCK * 2)  # volts drawn in the volts colour
    assert "─" in text.split("┌", 1)[1]  # the chart has a line in it
    assert "bad" not in {s for row in g.styles for s in row}


def test_daemon_unreachable_says_no_link_and_keeps_last_reading_in_red():
    v = top.View("http://x:8100", stale_after=3.0)
    t = time.time()
    v.update(status(), None, t)
    v.update(None, "Connection refused", t + 1)
    assert v.alert(t + 1) is None  # one missed read is not yet stale
    v.update(None, "Connection refused", t + 10)
    label, detail = v.alert(t + 10)
    assert label == "NO LINK" and "unreachable" in detail and "Connection refused" in detail
    g = frame(v, t + 10)
    assert " NO LINK: bench-psud unreachable" in g.text()
    assert styles_with(g, "NO LINK") == {"bad"}
    assert "stale" in styles_with(g, top.BLOCK * 2)  # last values drawn in red


def test_never_reached_says_no_link():
    v = top.View("http://x:8100")
    v.update(None, "timed out", time.time())
    assert v.alert(time.time())[0] == "NO LINK"
    assert "NO LINK" in frame(v, time.time()).text()
    assert top.View("http://x").alert(0)[0] == "WAITING"


@pytest.mark.parametrize("link,label", [
    ({"state": "stale", "ok": False, "age_s": 9.0, "poll_hz": 0.0}, "STALE"),
    ({"state": "disconnected", "ok": False, "age_s": None, "poll_hz": 0.0, "last_error": "no such device"}, "NO LINK"),
    ({"state": "ok", "ok": True, "age_s": 7.5, "poll_hz": 4.0}, "STALE"),
])
def test_supply_link_problems(link, label):
    v = top.View("http://x:8100")
    now = time.time()
    v.update(status(link=link), None, now)
    assert v.alert(now)[0] == label
    assert not v.history.samples  # a stale reading is not charted
    assert f" {label}: " in frame(v, now).text()


def test_last_error_only_while_the_link_is_down():
    v = top.View("http://x")
    now = time.time()
    link = {"state": "ok", "ok": True, "age_s": 0.1, "poll_hz": 4.0, "reconnects": 1,
            "connected_since": "2026-11-28T00:16:16+00:00", "last_error": "*IDN? failed: old"}
    v.update(status(link=link), None, now)
    text = frame(v, now).text()
    assert "IDN" not in text and "up since 2026-11-2" in text
    v.update(status(link=dict(link, state="no-reply", ok=False)), None, now)
    assert "*IDN? failed: old" in frame(v, now).text()


def test_trip_is_red():
    v = top.View("http://x")
    now = time.time()
    prot = dict(status()["protection"], ocp_tripped=True)
    v.update(status(protection=prot, output=False, mode="standby"), None, now)
    g = frame(v, now)
    assert "OCP TRIPPED" in g.text()
    assert styles_with(g, " OCP ", rows=[1]) == {"bad"}  # the chip band
    assert styles_with(g, " OVP ", rows=[1]) == {"chip_dim"}


@pytest.mark.parametrize("w,h", SIZES)
def test_layout_stays_inside_any_size(w, h):
    v = top.View("http://x")
    now = time.time()
    v.update(status(measured={"voltage": 59.999, "current": 19.999, "power": 400.0}), None, now)
    calls = []

    def put(y, x, text, style="normal"):
        calls.append((y, x, text))

    top.render(put, h, w, v, now)
    g = frame(v, now, w, h)
    assert len(g.text().split("\n")) == h
    big = [c for c in calls if top.BLOCK in c[2]]
    assert all(0 <= y < h and x + len(t) <= w for y, x, t in big)
    if top.big_scale(w, h) == 0:
        assert "59.999 V" in g.text()


# ---- against the daemon ------------------------------------------------------
def test_once_against_the_simulated_daemon(make_daemon, capsys, events):
    r = make_daemon(SimulatedSupply(output=True))
    code = cli.main(["--url", r.base, "top", "--once", "--size", "120x37"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "KIPRIM DC620S [#SIM00001" in out and " ON " in out and "LINK ok" in out
    assert not [e for e in events if e["event"] in ("write", "refused")]  # read-only


def test_once_unreachable_exits_1(capsys):
    assert cli.main(["--url", "http://127.0.0.1:9", "top", "--once"]) == 1
    assert "NO LINK" in capsys.readouterr().out


def test_top_refuses_direct(capsys):
    assert cli.main(["--direct", "top", "--once"]) == cli.EXIT_REFUSED


def test_top_never_writes():
    src = pathlib.Path(top.__file__).read_text()
    assert "POST" not in src and "/dev/" not in src and "transport" not in src


# ---- temperatures, interlocks, fine scale (ai-bench-psu) ---------------------
def temp_status(pack=24.3, air=21.0, state="ok", ok=True, reason=None, **over):
    temps = {"pack": {"celsius": pack if ok else None, "last_celsius": pack, "sensor": "temper",
                      "channel": "probe", "age_s": 0.4, "ok": ok},
             "air": {"celsius": air, "sensor": "temper", "channel": "internal", "age_s": 0.4, "ok": True}}
    ils = [{"name": "pack-temperature", "state": state, "ok": state == "ok", "channel": "pack",
            "max_c": 45.0, "min_c": 0.0, "stale_after": 5.0, "since": None, "reason": reason}]
    return status(temperatures=temps, interlocks=ils, **over)


def test_temperature_chart_chips_and_limits():
    v = top.View("http://x")
    now = time.time()
    for i in range(60):
        v.update(temp_status(pack=24.0 + i / 20), None, now - 60 + i)
    g = frame(v, now)
    text = g.text()
    assert " PACK 26.9°C " in text and " AIR 21.0°C " in text
    assert styles_with(g, " PACK 26.9°C ", rows=[1]) == {"chip_info"}
    assert "temperature °C" in text and "━ pack" in text and "╌ interlock" in text
    assert "limit" in {s for row in g.styles for s in row}  # the 45 and 0 lines
    assert {"t1", "t2"} <= {s for row in g.styles for s in row}  # both channels drawn
    assert "Set" in text and "Limit" in text  # the bottom panel still fits


def test_temperature_chip_amber_near_max_and_red_when_stale():
    v = top.View("http://x")
    now = time.time()
    v.update(temp_status(pack=41.2), None, now)
    assert styles_with(frame(v, now), " PACK 41.2°C ", rows=[1]) == {"chip_cc"}
    v.update(temp_status(ok=False), None, now)
    g = frame(v, now)
    assert " PACK --.-°C " in g.text() and styles_with(g, " PACK --.-°C ", rows=[1]) == {"bad"}


@pytest.mark.parametrize("state,word", [("tripped", "TRIPPED"), ("latched", "LATCHED")])
def test_interlock_banner(state, word):
    v = top.View("http://x")
    now = time.time()
    v.update(temp_status(pack=46.0, state=state, reason="pack 46.0 °C is above 45 °C",
                         output=False, mode="standby"), None, now)
    g = frame(v, now)
    row2 = "".join(g.chars[2])
    assert f"INTERLOCK pack-temperature {word}" in row2 and "benchctl interlock reset" in row2
    assert styles_with(g, "INTERLOCK", rows=[2]) == {"bad"}
    assert styles_with(g, " PACK 46.0°C ", rows=[1]) == {"bad"}


@pytest.mark.parametrize("w,h", SIZES)
def test_layout_with_temperatures_stays_inside_any_size(w, h):
    v = top.View("http://x")
    now = time.time()
    for i in range(20):
        v.update(temp_status(state="tripped", reason="x" * 200), None, now - 20 + i)
    g = frame(v, now, w, h)
    assert len(g.text().split("\n")) == h


def test_no_temperature_chart_without_sensors():
    v = top.View("http://x")
    now = time.time()
    v.update(status(), None, now)
    assert "temperature" not in frame(v, now).text()


def test_axis_range_full_and_fine():
    assert top.axis_range([0.0, 13.8], [13.8], 1.0, 0.05) == (0.0, 20.0, None)  # big moves: full scale
    lo, hi, step = top.axis_range([8.300, 8.300, 8.301], [8.3], 1.0, 0.05)
    assert step is not None and lo <= 8.3 <= hi and hi - lo <= 0.2  # flat 8.3 V: zoomed in
    lo, hi, step = top.axis_range([0.482, 0.47, 0.455], [1.0], 0.1, 0.005)
    assert step is not None and lo <= 0.455 and hi >= 0.482 and hi - lo < 0.1
    assert top.axis_range([1.0], [], 1.0, 0.05)[2] is None  # one point: no zoom
    assert top.axis_range([0.001, 0.002], [], 1.0, 0.05)[0] == 0.0  # never below zero
    assert top.fine_label(8.32, 0.02) == "8.32" and top.fine_label(0.465, 0.005) == "0.465"
    assert top.fine_label(0.4825, 0.0025) == "0.4825"


def test_fine_scale_shows_small_drift():
    """A CV charge at 8.300 V with the current tapering by a few mA: both axes zoom, the
    current line uses many rows, and the 1 A limit line (far outside) is not drawn."""
    v = top.View("http://x", window=600)
    now = 10000.0
    for i in range(600):
        v.update(status(mode="cv", setpoints={"voltage": 8.3, "current": 1.0},
                        measured={"voltage": 8.3, "current": 0.50 - i * 0.00003, "power": 4.0}),
                 None, now - 600 + i)
    g = frame(v, now)
    text = g.text()
    assert "↕ fine scale V+A" in text
    a_rows = {y for y in range(g.h) for x in range(g.w) if g.styles[y][x] == "a" and g.chars[y][x] in "─┐┘└┌│"}
    assert len(a_rows) >= 8  # an 18 mA taper spread over the chart, not a flat line
    assert "a_set" not in {s for row in g.styles for s in row}  # 1.000 A limit is off the fine scale
    assert "8.30" in text  # fine voltage labels


def test_full_scale_when_values_move_a_lot():
    v = top.View("http://x", window=60)
    now = 1000.0
    for i in range(60):
        v.update(status(measured={"voltage": i / 5, "current": 0.1, "power": 0.0}), None, now - 60 + i)
    assert "↕ fine scale V" not in frame(v, now).text().replace("V+A", "")
