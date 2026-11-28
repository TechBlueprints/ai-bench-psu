# SPDX-License-Identifier: Apache-2.0
"""``sim``: the owon-scpi driver over a simulated supply instead of a tty.

The simulated supply (:mod:`.owon_scpi.simulator`) answers the way the real
DC620S did, so the simulator exercises the same driver code as the hardware.
Every ``sim`` driver in one process shares one simulated supply unless it is
given its own, so the daemon's reconnects find the state they left.
"""

from __future__ import annotations

import threading

from .owon_scpi import OwonScpiDriver
from .owon_scpi.simulator import SimPort, SimulatedSupply

_shared: SimulatedSupply | None = None
_shared_lock = threading.Lock()


def shared_supply() -> SimulatedSupply:
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = SimulatedSupply(realistic_timing=True)
        return _shared


class SimPsuDriver(OwonScpiDriver):
    NAME = "sim"
    OPTIONS = {**OwonScpiDriver.OPTIONS, "device": (str, "sim")}

    def __init__(self, options: dict | None = None, supply: SimulatedSupply | None = None,
                 port_factory=None):
        self.supply = supply or shared_supply()
        super().__init__(options, port_factory=port_factory or (lambda: SimPort(self.supply)))
