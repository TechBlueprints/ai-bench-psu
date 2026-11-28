# SPDX-License-Identifier: Apache-2.0
"""``benchctl``: command line for the bench supply and its sensors.

Talks to ``bench-psud`` over HTTP (default ``http://127.0.0.1:<port>`` from
the host config). Writes send the bearer token read from the token file named
in the config, or ``$BENCH_TOKEN``. ``--direct`` opens the supply's port
itself, which only works while the daemon is stopped (the port lock refuses
otherwise).

``kiprim`` is the same program under its old name (bench-psu 0.2/0.3), kept
so scripts that call ``/usr/local/bin/kiprim`` keep working; it prints a
one-line notice on stderr and nothing else differs.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

from . import __version__, registry
from .model import ProbeAborted

EXIT_ERROR, EXIT_REFUSED = 1, 2
PROBE_LEVELS = ("queries", "setters", "output", "ocp_quirk")


def env(name: str) -> str | None:
    """``BENCH_<name>``, or the older ``KIPRIM_<name>``."""
    return os.environ.get(f"BENCH_{name}") or os.environ.get(f"KIPRIM_{name}")


class CliError(Exception):
    def __init__(self, message: str, payload: dict | None = None):
        super().__init__(message)
        self.payload = payload or {}


# ---- backends --------------------------------------------------------------
class DaemonBackend:
    def __init__(self, url: str, token: str | None, timeout: float = 70.0):
        self.url, self.token, self.timeout = url.rstrip("/"), token, timeout

    def _req(self, method: str, path: str, body: dict | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token and method == "POST":
            req.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read())
            except Exception:
                payload = {"error": exc.reason}
            raise CliError(f"HTTP {exc.code}: {payload.get('error', payload)}", payload) from None
        except urllib.error.URLError as exc:
            raise CliError(f"cannot reach bench-psud at {self.url}: {exc.reason} "
                           "(is the service running? try --direct if it is stopped)") from None

    def status(self) -> dict:
        return self._req("GET", "/api/status")

    def op(self, path: str, body: dict) -> dict:
        if not self.token:
            raise CliError("no token: run on the host as root (token file) or set BENCH_TOKEN")
        return self._req("POST", path, body)["result"]

    def probe(self, level: str) -> list[dict]:
        if not self.token:
            raise CliError("probe goes through the daemon and needs the token (or use --direct)")
        return self._req("POST", "/api/probe", {"level": level})["rows"]


class DirectBackend:
    """The supply's driver, opened in this process (the daemon must be stopped).
    Sensors are read only by the daemon, so with interlocks configured this
    backend refuses to switch the output on."""

    def __init__(self, cfg):
        from .control import Controller

        self.cfg = cfg
        self.psu = registry.make_psu(cfg.psu)
        self.psu.open()
        try:
            self.ident = self.psu.identify()
        except BaseException:
            self.psu.close()
            raise
        gate = None
        if cfg.interlocks:
            def gate():
                return ("interlocks are configured and only bench-psud reads the sensors; "
                        "--direct will not switch the output on")
        self.ctl = Controller(self.psu, cfg.ceilings, gate)

    def close(self) -> None:
        self.psu.close()

    def status(self) -> dict:
        p = self.psu
        ident = p.identify()
        r = p.poll()
        sp = p.read_settings()
        flags = r.flags() or {"ovp_tripped": None, "ocp_tripped": None, "otp_tripped": None}
        return {
            "identity": ident.as_dict(), "output": r.output, "mode": r.mode or "unknown",
            "mode_code": r.mode_code,
            "setpoints": {"voltage": sp.voltage, "current": sp.current},
            "protection": {"ovp_limit": sp.ovp, "ocp_limit": sp.ocp, **flags},
            "measured": {"voltage": r.voltage, "current": r.current, "power": r.power},
            "ceilings": {"max_voltage": self.cfg.ceilings.max_voltage,
                         "max_current": self.cfg.ceilings.max_current,
                         "ovp_margin": self.cfg.ceilings.ovp_margin,
                         "ocp_margin": self.cfg.ceilings.ocp_margin},
            "link": {"state": "direct", "device": p.options.get("device")},
            "warnings": [],
        }

    _OPS = {
        "/api/voltage": lambda c, b: c.set_voltage(b["volts"]),
        "/api/current": lambda c, b: c.set_current(b["amps"], live=b.get("live", False)),
        "/api/set": lambda c, b: c.set_both(b["volts"], b["amps"], live=b.get("live", False)),
        "/api/output": lambda c, b: c.set_output(b["on"]),
        "/api/ovp": lambda c, b: c.set_ovp(b["volts"], live=b.get("live", False)),
        "/api/ocp": lambda c, b: c.set_ocp(b["amps"], live=b.get("live", False)),
        "/api/lock": lambda c, b: c.set_lock(b["locked"]),
    }

    def op(self, path: str, body: dict) -> dict:
        if path == "/api/counters/reset":
            raise CliError("energy counters live in the daemon; there are none in --direct mode")
        if path == "/api/interlocks/reset":
            raise CliError("interlocks live in the daemon; there are none in --direct mode")
        return self._OPS[path](self.ctl, body)

    def probe(self, level: str) -> list[dict]:
        return self.psu.probe(level, self.cfg.ceilings)


# ---- output ----------------------------------------------------------------
def _n(x, unit):
    return "—" if x is None else f"{x:.3f} {unit}"


def format_temps(st: dict) -> list[str]:
    lines = []
    for name, t in (st.get("temperatures") or {}).items():
        value = f"{t['celsius']:.1f} °C" if t.get("celsius") is not None else "— (no fresh reading)"
        lines.append(f"temp     {name:<8} {value:<22} {t.get('sensor')}/{t.get('channel')}  age {t.get('age_s')} s")
    for il in st.get("interlocks") or []:
        lim = ", ".join(x for x in (f"max {il['max_c']:g} °C" if il.get("max_c") is not None else "",
                                    f"min {il['min_c']:g} °C" if il.get("min_c") is not None else "") if x)
        lines.append(f"interlock {il['name']} {il['state']} ({il['channel']}{', ' + lim if lim else ''})"
                     + (f": {il['reason']}" if il.get("reason") else ""))
    return lines


def format_status(st: dict) -> str:
    ident = st.get("identity") or {}
    p = st["protection"]
    tripped = [k[:3].upper() for k in ("ovp_tripped", "ocp_tripped", "otp_tripped") if p.get(k)]
    out = "ON" if st["output"] else ("OFF" if st["output"] is False else "?")
    lines = [
        f"{ident.get('manufacturer', '?')} {ident.get('model', '')} #{ident.get('serial', '')} "
        f"fw {ident.get('firmware', '')}  link {st['link']['state']}",
        f"output   {out:<4} mode {st['mode']}",
        f"measured {_n(st['measured']['voltage'], 'V')}  {_n(st['measured']['current'], 'A')}  "
        f"{_n(st['measured']['power'], 'W')}",
        f"setpoint {_n(st['setpoints']['voltage'], 'V')}  {_n(st['setpoints']['current'], 'A')}",
        f"limits   OVP {_n(p['ovp_limit'], 'V')}  OCP {_n(p['ocp_limit'], 'A')}  "
        f"tripped: {', '.join(tripped) or 'none'}",
        f"ceilings {st['ceilings']['max_voltage']:g} V  {st['ceilings']['max_current']:g} A (host)",
    ]
    if st.get("energy"):
        e = st["energy"]
        lines.append(f"energy   {e['wh']:.3f} Wh  {e['ah']:.3f} Ah  on {e['output_on_s']:.0f} s  since {e['since']}")
    lines += format_temps(st)
    lines += [f"warning: {w}" for w in st.get("warnings", [])]
    return "\n".join(lines)


def format_probe(rows: list[dict]) -> str:
    w = max(len(r["command"]) for r in rows)
    out = []
    for r in rows:
        ms = "" if r.get("ms") is None else f"{r['ms']:>6.1f} ms"
        out.append(f"{r['command']:<{w}}  {r['kind']:<6}  {r['result']:<10}  {ms:>9}  "
                   f"{r['reply']}{'  — ' + r['note'] if r['note'] else ''}")
    return "\n".join(out)


# ---- main ------------------------------------------------------------------
def add_top_options(s) -> None:
    s.add_argument("-i", "--interval", type=float, default=0.5, help="seconds between reads (default 0.5)")
    s.add_argument("--window", default="10m", help="chart span: 90s, 10m, 1h (default 10m; +/- change it)")
    s.add_argument("--stale-after", type=float, default=3.0,
                   help="seconds without a fresh reading before the display says STALE or NO LINK")
    s.add_argument("--timeout", type=float, default=2.0, help="HTTP timeout per read")
    s.add_argument("--once", action="store_true", help="print one frame as text and exit (1 if not fresh)")
    s.add_argument("--size", default="120x37", help="frame size for --once, COLSxROWS")
    # also accepted after the subcommand, so `benchtop --url ...` works
    s.add_argument("--url", default=argparse.SUPPRESS, help="daemon URL")
    s.add_argument("--config", default=argparse.SUPPRESS, help=argparse.SUPPRESS)


def build_parser(prog: str = "benchctl") -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=prog, description="Control the bench power supply.")
    ap.add_argument("--version", action="version", version=f"{prog} {__version__}")
    ap.add_argument("--config", default=None, help="config file (default /etc/bench-psu/config.toml)")
    ap.add_argument("--url", default=env("URL"), help="daemon URL")
    ap.add_argument("--token-file", default=None, help="file holding the bearer token")
    ap.add_argument("--direct", action="store_true", help="open the supply directly (daemon must be stopped)")
    ap.add_argument("--device", default=None, help="device for --direct (default: the config's device)")
    ap.add_argument("--json", action="store_true", help="print JSON")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("idn", help="identity")
    sub.add_parser("status", help="full state")
    s = sub.add_parser("set", help="set voltage and current limit")
    s.add_argument("volts", type=float)
    s.add_argument("amps", type=float)
    s.add_argument("--live", action="store_true", help="do not cycle the output for a current change")
    s = sub.add_parser("volt", help="set voltage only")
    s.add_argument("volts", type=float)
    s = sub.add_parser("curr", help="set current limit only")
    s.add_argument("amps", type=float)
    s.add_argument("--live", action="store_true", help="do not cycle the output")
    sub.add_parser("on", help="output on")
    sub.add_parser("off", help="output off")
    s = sub.add_parser("ovp", help="set over-voltage protection limit")
    s.add_argument("volts", type=float)
    s.add_argument("--live", action="store_true", help="do not cycle the output")
    s = sub.add_parser("ocp", help="set over-current protection limit")
    s.add_argument("amps", type=float)
    s.add_argument("--live", action="store_true", help="do not cycle the output")
    sub.add_parser("reset-counters", help="reset the daemon's Wh/Ah counters")
    sub.add_parser("lock", help="lock the front panel")
    sub.add_parser("unlock", help="unlock the front panel")
    sub.add_parser("temps", help="temperatures, sensors and interlocks")
    s = sub.add_parser("interlock", help="interlock states, or reset latched interlocks")
    s.add_argument("action", nargs="?", choices=("status", "reset"), default="status")
    s = sub.add_parser("watch", help="print measurements until Ctrl-C")
    s.add_argument("-i", "--interval", type=float, default=1.0)
    s = sub.add_parser("top", help="full-screen live display (reads the daemon only, never writes)")
    add_top_options(s)
    s = sub.add_parser("probe", help="run the driver's conformance probe and print a table")
    s.add_argument("--level", choices=PROBE_LEVELS, default="queries",
                   help="queries (default, changes nothing) < setters < output < ocp_quirk")
    s.add_argument("--markdown", action="store_true", help="print a Markdown table")
    return ap


def resolve_token(args, cfg) -> str | None:
    if env("TOKEN"):
        return env("TOKEN").strip()
    path = args.token_file or cfg.token_file
    try:
        with open(path) as f:
            return f.read().strip() or None
    except OSError:
        return None


def main(argv=None, prog: str = "benchctl") -> int:
    from .config import Config, load

    args = build_parser(prog).parse_args(argv)
    try:
        cfg = load(args.config)
    except PermissionError:
        if args.config:
            raise
        cfg = Config()  # not root/bench-psu: defaults are enough for reads
    except Exception as exc:
        print(f"{prog}: config: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if args.cmd == "top":
        if args.direct:
            print(f"{prog}: top reads the daemon's API only; it has no --direct mode", file=sys.stderr)
            return EXIT_REFUSED
        from . import top
        try:
            window = top.parse_window(args.window)
            cols, rows = (int(x) for x in args.size.lower().split("x"))
        except ValueError as exc:
            print(f"{prog}: top: {exc}", file=sys.stderr)
            return EXIT_REFUSED
        return top.run(args.url or f"http://127.0.0.1:{cfg.port}", interval=max(0.1, args.interval),
                       window=window, stale_after=args.stale_after, timeout=args.timeout,
                       once=args.once, size=(cols, rows))
    backend = None
    try:
        if args.direct:
            if args.device:
                cfg.psu.options["device"] = args.device
            backend = DirectBackend(cfg)
        else:
            url = args.url or f"http://127.0.0.1:{cfg.port}"
            backend = DaemonBackend(url, resolve_token(args, cfg))
        return run(args, backend)
    except CliError as exc:
        print(f"{prog}: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # LimitError, ConflictError, transport errors in --direct
        print(f"{prog}: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    finally:
        if isinstance(backend, DirectBackend):
            backend.close()


def run(args, backend) -> int:
    def show(obj, text=None):
        print(json.dumps(obj, indent=1) if args.json or text is None else text)

    c = args.cmd
    if c == "idn":
        st = backend.status()
        ident = st.get("identity") or {}
        show(ident, ident.get("raw", "?"))
    elif c == "status":
        st = backend.status()
        show(st, format_status(st))
    elif c in ("temps", "interlock") and getattr(args, "action", "status") == "status":
        if isinstance(backend, DirectBackend):
            raise CliError("temperatures and interlocks live in the daemon; there are none in --direct mode")
        st = backend.status()
        obj = {"temperatures": st.get("temperatures", {}), "sensors": st.get("sensors", {}),
               "interlocks": st.get("interlocks", [])}
        show(obj if c == "temps" else obj["interlocks"],
             "\n".join(format_temps(st)) or "no sensors or interlocks configured")
    elif c in ("set", "volt", "curr", "on", "off", "ovp", "ocp", "lock", "unlock", "reset-counters",
               "interlock"):
        path, body = {
            "set": lambda: ("/api/set", {"volts": args.volts, "amps": args.amps, "live": args.live}),
            "volt": lambda: ("/api/voltage", {"volts": args.volts}),
            "curr": lambda: ("/api/current", {"amps": args.amps, "live": args.live}),
            "on": lambda: ("/api/output", {"on": True}),
            "off": lambda: ("/api/output", {"on": False}),
            "ovp": lambda: ("/api/ovp", {"volts": args.volts, "live": args.live}),
            "ocp": lambda: ("/api/ocp", {"amps": args.amps, "live": args.live}),
            "reset-counters": lambda: ("/api/counters/reset", {}),
            "lock": lambda: ("/api/lock", {"locked": True}),
            "unlock": lambda: ("/api/lock", {"locked": False}),
            "interlock": lambda: ("/api/interlocks/reset", {}),
        }[c]()
        result = backend.op(path, body)
        if c == "interlock":
            show(result, "reset: " + (", ".join(result["reset"]) or "nothing was latched") + "\n"
                 + "\n".join(f"interlock {il['name']} {il['state']}" for il in result["interlocks"]))
        else:
            show(result, " ".join(f"{k}={v}" for k, v in result.items()))
    elif c == "watch":
        while True:
            st = backend.status()
            m = st["measured"]
            temps = "  ".join(f"{n} {t['celsius']:.1f}°C" if t.get("celsius") is not None else f"{n} —"
                              for n, t in (st.get("temperatures") or {}).items())
            print(f"{time.strftime('%H:%M:%S')}  {'ON ' if st['output'] else 'OFF'}  "
                  f"{st['mode']:<7}  {_n(m['voltage'], 'V')}  {_n(m['current'], 'A')}  "
                  f"{_n(m['power'], 'W')}{'  ' + temps if temps else ''}", flush=True)
            time.sleep(args.interval)
    elif c == "probe":
        try:
            rows = backend.probe(args.level)
        except CliError as exc:
            if exc.payload.get("rows"):
                print(format_probe(exc.payload["rows"]))
            raise
        except ProbeAborted as exc:
            print(format_probe(exc.rows))
            raise
        if args.json:
            show(rows)
        elif args.markdown:
            from .drivers.psu.owon_scpi.probe import markdown
            print(markdown(rows))
        else:
            print(format_probe(rows))
    return 0


def benchtop_main(argv=None) -> int:
    """``benchtop``: the live display, i.e. ``benchctl top``."""
    return main(["top", *(sys.argv[1:] if argv is None else argv)], prog="benchtop")


def kiprim_main(argv=None) -> int:
    """``kiprim``: the old name. Same subcommands, output and exit codes."""
    print("kiprim: deprecated name; use benchctl (same subcommands)", file=sys.stderr)
    return main(argv, prog="kiprim")


if __name__ == "__main__":
    sys.exit(main())
