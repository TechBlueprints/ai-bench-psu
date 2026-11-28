# SPDX-License-Identifier: Apache-2.0
"""``owon-scpi``: OWON SPE/SPS-family SCPI over a USB serial line.

Tested on a Kiprim DC620S (firmware V2.3.0), which speaks this dialect over a
CH340 bridge at 115200 8N1. The command table, the replies seen on the real
unit and the quirks are in ``docs/drivers/owon-scpi.md``.

Options (the ``[psu]`` section, or the ``[serial]`` section of an older config):

``device``
    The tty, by a stable udev link (default ``/dev/kiprim``, the installer's rule).
``expect_idn_prefix`` / ``expect_serial``
    ``*IDN?`` must start with the prefix (default ``KIPRIM,DC620S``) and, when
    set, carry that serial number, or nothing else is sent.
``reply_timeout``, ``setter_error_window``, ``lost_after``, ``baud``
    Line timing; see :class:`ai_bench_psu.transport.serial.Transport`.
"""

from __future__ import annotations

from ....model import (
    Capabilities, Identity, LinkLost, ProbeAborted, PsuDriver, Reading, Settings,
)
from ....transport.serial import Transport, TtyPort
from . import instrument as ins
from . import probe as probe_mod
from .instrument import Instrument, check_identity


class OwonScpiDriver(PsuDriver):
    NAME = "owon-scpi"
    OPTIONS = {
        "device": (str, "/dev/kiprim"),
        "baud": (int, 115200),
        "reply_timeout": (float, 0.5),
        "setter_error_window": (float, 0.15),
        "lost_after": (int, 3),
        "expect_idn_prefix": (str, "KIPRIM,DC620S"),
        "expect_serial": (str, ""),
    }
    # DC620S per its manual (setpoints, 10 mV / 1 mA) and the factory readback on
    # V2.3.0 (limits 63 V / 21 A). No SYST:LOCK? on this firmware.
    capabilities = Capabilities(
        max_voltage=ins.DEVICE_MAX_VOLTAGE, max_current=ins.DEVICE_MAX_CURRENT,
        voltage_step=ins.VOLT_STEP, current_step=ins.CURR_STEP,
        max_ovp=ins.DEVICE_MAX_OVP, max_ocp=ins.DEVICE_MAX_OCP,
        has_lock=True, lock_readback=False, cycle_output_for_current_change=True,
    )
    PROBE_LEVELS = probe_mod.LEVELS

    def __init__(self, options: dict | None = None, port_factory=None):
        super().__init__(options)
        o = self.options
        if not 1 <= o["lost_after"] <= 100:
            raise ValueError("[psu] lost_after must be 1-100")
        if o["reply_timeout"] <= 0 or o["setter_error_window"] < 0:
            raise ValueError("[psu] reply_timeout must be > 0 and setter_error_window >= 0")
        self._port_factory = port_factory or (lambda: TtyPort(o["device"], o["baud"]))
        self.inst: Instrument | None = None

    # ---- link --------------------------------------------------------------
    def open(self) -> None:
        o = self.options
        port = self._port_factory()
        self.inst = Instrument(Transport(port, o["reply_timeout"], o["setter_error_window"],
                                         o["lost_after"]))

    def close(self) -> None:
        if self.inst is not None:
            try:
                self.inst.t.close()
            finally:
                self.inst = None

    def _i(self) -> Instrument:
        if self.inst is None:
            raise LinkLost("the port is not open")
        return self.inst

    def link_stats(self) -> dict:
        return {} if self.inst is None else {"consecutive_timeouts": self.inst.t.consecutive_timeouts}

    # ---- reads -------------------------------------------------------------
    def identify(self) -> Identity:
        ident = self._i().idn()
        check_identity(ident, self.options["expect_idn_prefix"], self.options["expect_serial"])
        return ident

    def poll(self) -> Reading:
        i = self._i()
        info = i.measure_info()
        if info is None:  # firmware without MEAS:ALL:INFO?
            ma = i.measure_all()
            power = ma.power if ma.power is not None else i.measure_power()
            return Reading(ma.voltage, ma.current, power, i.output())
        return Reading(info.voltage, info.current, info.power, i.output(), info.mode,
                       info.mode_code, info.ovp_tripped, info.ocp_tripped, info.otp_tripped)

    def read_settings(self) -> Settings:
        sp = self._i().setpoints()
        return Settings(sp.voltage, sp.current, sp.ovp, sp.ocp)

    def read_output(self) -> bool:
        return self._i().output()

    # ---- setters (each verified by readback in Instrument) ----------------
    def set_voltage(self, volts: float) -> float:
        return self._i().set_voltage(volts)

    def set_current(self, amps: float) -> float:
        return self._i().set_current(amps)

    def set_ovp(self, volts: float) -> float:
        return self._i().set_ovp(volts)

    def set_ocp(self, amps: float) -> float:
        return self._i().set_ocp(amps)

    def set_output(self, on: bool) -> bool:
        return self._i().set_output(on)

    def set_lock(self, locked: bool) -> bool | None:
        return self._i().set_lock(locked)

    def probe(self, level: str, ceilings) -> list[dict]:
        try:
            rows = probe_mod.run(self._i(), level, ceilings)
        except ProbeAborted as exc:
            raise ProbeAborted(str(exc), probe_mod.rows_as_dicts(exc.rows)) from exc
        return probe_mod.rows_as_dicts(rows)
