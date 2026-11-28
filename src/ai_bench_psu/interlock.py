# SPDX-License-Identifier: Apache-2.0
"""Temperature interlocks: opt-in, latching, output-off only.

An interlock watches one named temperature channel. It **trips** when the
channel reads above ``max_c``, below ``min_c``, or has had no fresh reading
for ``stale_after`` seconds (sensor unplugged, driver error). While it is
tripped the daemon switches the output off (and keeps it off), and refuses
output-on. When the condition clears it stays **latched**, still refusing
output-on, until someone resets it; a reset is refused while the condition
holds. The daemon never switches anything on.

At start an interlock is **waiting**: output-on is refused until its channel
has a first reading, but nothing is switched off until ``stale_after`` has
passed without one, so a restart with a load running does not drop it just
because the sensor is slow to answer.

States: ``waiting`` -> ``ok`` <-> ``tripped`` -> ``latched`` -> (reset) ``ok``.
This module is pure state; :mod:`ai_bench_psu.daemon` feeds it readings and
acts on the transitions.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass
class InterlockConfig:
    name: str
    channel: str
    max_c: float | None = None  # trip above
    min_c: float | None = None  # trip below
    stale_after: float = 5.0  # no fresh reading for this long counts as a trip

    def __post_init__(self):
        if self.max_c is not None and self.min_c is not None and self.min_c >= self.max_c:
            raise ValueError(f"interlock {self.name}: min_c must be below max_c")
        if not 0.5 <= self.stale_after <= 3600:
            raise ValueError(f"interlock {self.name}: stale_after must be 0.5-3600 s")


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


_WAIT = object()


class Interlock:
    def __init__(self, cfg: InterlockConfig, started_mono: float):
        self.cfg = cfg
        self.started = started_mono
        self.state = "waiting"
        self.since: str | None = None  # when it tripped (kept while latched)
        self.reason: str | None = None
        self.celsius: float | None = None  # the last fresh reading
        self.seen = False

    @property
    def name(self) -> str:
        return self.cfg.name

    def _condition(self, celsius, age, now):
        c = self.cfg
        if celsius is not None and age is not None and age <= c.stale_after:
            if c.max_c is not None and celsius > c.max_c:
                return f"{c.channel} {celsius:.1f} °C is above {c.max_c:g} °C"
            if c.min_c is not None and celsius < c.min_c:
                return f"{c.channel} {celsius:.1f} °C is below {c.min_c:g} °C"
            return None
        if not self.seen:
            if now - self.started < c.stale_after:
                return _WAIT
            return f"no reading from {c.channel} within {c.stale_after:g} s of start"
        return f"no fresh reading from {c.channel} for {c.stale_after:g} s"

    def evaluate(self, celsius: float | None, age: float | None, now: float) -> list[tuple[str, dict]]:
        """Feed the channel's latest value and its age in seconds (None, None
        when there is none). Returns the journal events of any transition."""
        cond = self._condition(celsius, age, now)
        if cond is _WAIT:
            return []
        if celsius is not None and age is not None and age <= self.cfg.stale_after:
            self.seen, self.celsius = True, celsius
        fields = {"name": self.name, "channel": self.cfg.channel, "celsius": celsius}
        if cond:
            if self.state != "tripped":
                previous = self.state
                self.state, self.reason, self.since = "tripped", cond, _iso()
                return [("interlock_trip", {**fields, "reason": cond, "previous": previous})]
            self.reason = cond
            return []
        if self.state == "tripped":
            self.state = "latched"
            return [("interlock_clear", {**fields, "reason": self.reason})]
        if self.state == "waiting":
            self.state = "ok"
            return [("interlock_armed", fields)]
        return []

    def reset(self) -> bool:
        """Latched -> ok. Raises ValueError while tripped; False if there was nothing to reset."""
        if self.state == "tripped":
            raise ValueError(f"interlock {self.name} still holds: {self.reason}")
        if self.state != "latched":
            return False
        self.state, self.reason, self.since = "ok", None, None
        return True

    def block_reason(self) -> str | None:
        """Why output-on is refused, or None when this interlock allows it."""
        if self.state == "ok":
            return None
        if self.state == "waiting":
            return f"interlock {self.name}: no reading from {self.cfg.channel} yet"
        if self.state == "tripped":
            return f"interlock {self.name} tripped: {self.reason}"
        return (f"interlock {self.name} is latched (tripped {self.since}: {self.reason}); reset it "
                "with `benchctl interlock reset`, POST /api/interlocks/reset or MCP reset_interlocks")

    def as_dict(self) -> dict:
        c = self.cfg
        return {"name": c.name, "state": self.state, "ok": self.state == "ok", "channel": c.channel,
                "max_c": c.max_c, "min_c": c.min_c, "stale_after": c.stale_after,
                "since": self.since, "reason": self.reason}
