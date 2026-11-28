# Adding a driver

A driver is a class that implements one of the two contracts in
[`src/ai_bench_psu/model.py`](../src/ai_bench_psu/model.py) and is chosen by name with
`driver = "…"` in the config. The daemon, the controller, the HTTP API, MCP and the display only
see the contract types, so a new driver gets the safety rules, the status document, the journal
and the display for free.

## A PSU driver

Subclass `PsuDriver` and give it:

- `NAME` and `OPTIONS` (`{key: (type, default)}`): the keys it reads from the `[psu]` section.
  `driver` and `reconnect_interval` are the daemon's; everything else in `[psu]` is the driver's
  and is checked against `OPTIONS` when the config loads.
- `capabilities`: a `Capabilities` with the hardware range (`max_voltage`, `max_current`), the
  resolution (`voltage_step`, `current_step`), the protection limits it can set (`max_ovp`,
  `max_ocp`, `None` when there are none), whether it has a front-panel lock and can read it back,
  and `cycle_output_for_current_change`. The host ceilings must fit inside the range: the config
  is refused otherwise.
- `open()` / `close()`: open the link. **Send nothing that changes the device.**
- `identify()`: read the identity and raise `WrongDevice` unless it is the device the options
  name. The daemon sends nothing else until this has passed, so do not query anything else
  first.
- `poll()` → `Reading` (V, A, W, output, mode, trip flags; `None` for what the device does not
  report). The daemon calls it at 4 Hz.
- `read_settings()` → `Settings` (setpoints, OVP, OCP). Every 5 s and after each write.
- `read_output()`: optional, a cheaper output query than a full poll.
- `set_voltage`, `set_current`, `set_ovp`, `set_ocp`, `set_output`, `set_lock`: **write, read
  back, and raise `ReadbackMismatch` unless it matches**; return the read-back value. A setter
  does only what it is asked: ceilings, margins, the output cycle and the interlock gate are the
  controller's.
- `probe(level, ceilings)`: optional, a conformance table as a list of row dicts
  (`command`, `kind`, `reply`, `result`, `note`, `ms`), `PROBE_LEVELS` naming the levels.
- Raise the shared errors from `model.py` (`LinkLost`, `ReplyTimeout`, `DeviceError`,
  `WrongDevice`, `ReadbackMismatch`, `Unsupported`, `ParseError`): the daemon's link states and
  the HTTP status codes come from them.

Take a hook for the port in the constructor (`port_factory=`), so tests can run the driver over a
simulated device, the way `owon-scpi` runs over `SimPort` and `sim` wraps it.

## A sensor driver

Subclass `SensorDriver` and give it `NAME`, `OPTIONS` (the keys of its `[[sensor]]` table beyond
`name`, `driver`, `interval`, `stale_after` and `channels`), `CHANNELS` (the channel ids, when
known before `open()`; or override `channel_ids(options)`), and `open()`, `close()`,
`identify()`, `channels()`, `read()`. `read()` returns degrees Celsius per channel id and
**`None` for a channel with no valid reading; never a made-up value**. An interlock treats a
channel without a fresh reading as a trip.

## Registering it

Built-in drivers are listed in [`registry.py`](../src/ai_bench_psu/registry.py). A driver kept
outside this package is named `module:Class` in the config:

```toml
[psu]
driver = "my_bench.supply:MySupplyDriver"
device = "/dev/my-supply"
```

The installed launchers also search `/usr/local/lib/bench-psu-drivers`, which the installer never
touches, so `/usr/local/lib/bench-psu-drivers/my_bench/supply.py` works there.

## Checklist

- No house-specific values (serial numbers, addresses, host names) in the code, the tests or the
  docs.
- A `docs/drivers/<name>.md`: the protocol as you understand it, what a real unit answered, the
  quirks, and where each fact came from. Facts only from other projects; no copied code.
- Tests: run the contract checks in `tests/test_contract.py` against your driver over a simulated
  device, and decode tests from captured replies.
- If the device needs a udev rule (permissions, a stable name), add it to
  `install/70-bench-psu.rules.in` and, if it is a new device class, a `DeviceAllow=` line to
  `install/bench-psud.service`.
