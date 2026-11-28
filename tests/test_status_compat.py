# SPDX-License-Identifier: Apache-2.0
"""/api/status keeps every key bench-psu 0.2.0 had: pack-recovery scripts, the CLI and
the display read them. The reference is a status document read from a 0.2.0 daemon
(serial number replaced)."""
import json
from pathlib import Path

from ai_bench_psu import cli
from ai_bench_psu.drivers.psu.owon_scpi.simulator import SimulatedSupply

REFERENCE = json.loads((Path(__file__).parent / "fixtures" / "status-0.2.0.json").read_text())


def key_paths(doc, prefix=()):
    out = set()
    if isinstance(doc, dict):
        for k, v in doc.items():
            out.add(prefix + (k,))
            out |= key_paths(v, prefix + (k,))
    return out


def types(doc, prefix=()):
    """Path -> JSON type name of every leaf that is not null."""
    out = {}
    if isinstance(doc, dict):
        for k, v in doc.items():
            out.update(types(v, prefix + (k,)))
    elif doc is not None:
        out[prefix] = "number" if isinstance(doc, (int, float)) and not isinstance(doc, bool) else type(doc).__name__
    return out


def test_every_0_2_0_key_is_still_there(make_daemon):
    r = make_daemon(SimulatedSupply(output=True, voltage=8.3, current=1.0, load_ohms=14.0))
    _, st = r.req("GET", "/api/status")
    missing = key_paths(REFERENCE) - key_paths(st)
    assert not missing, sorted(missing)
    # same JSON types where both have a value
    old, new = types(REFERENCE), types(st)
    changed = {p: (old[p], new[p]) for p in old.keys() & new.keys() if old[p] != new[p]}
    assert not changed, changed
    assert {"temperatures", "sensors", "interlocks"} <= st.keys()


def test_reference_has_no_real_serial():
    assert REFERENCE["identity"]["serial"] == "SIM00001"


def test_cli_json_status_keeps_the_keys(make_daemon, capsys):
    """What pack-recovery reads from `kiprim --json status`."""
    r = make_daemon(SimulatedSupply(output=True))
    assert cli.main(["--url", r.base, "--json", "status"], prog="kiprim") == 0
    out = capsys.readouterr().out  # the daemon in this process logs to stdout too
    st = json.loads("\n".join(l for l in out.splitlines() if not l.startswith('{"ts":')))
    for path in (("output",), ("mode",), ("measured", "voltage"), ("measured", "current"),
                 ("energy", "ah"), ("energy", "wh"), ("link", "ok"), ("protection", "ovp_tripped"),
                 ("protection", "ocp_tripped"), ("protection", "otp_tripped"), ("protection", "ovp_limit"),
                 ("protection", "ocp_limit"), ("setpoints", "voltage"), ("setpoints", "current"), ("time",)):
        node = st
        for k in path:
            node = node[k]
