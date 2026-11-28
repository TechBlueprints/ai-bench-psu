# SPDX-License-Identifier: Apache-2.0
"""Linux hidraw: find a USB HID interface by vendor:product and talk to it in
fixed-size reports.

Standard library only. Devices are found through sysfs
(``/sys/class/hidraw/hidrawN/device``): the HID device's ``uevent`` carries
``HID_ID=<bus>:<vendor>:<product>``, and the USB interface above it carries
``bInterfaceNumber`` and ``bInterfaceProtocol`` (1 is a boot keyboard). The
node is opened read-write and locked with an exclusive ``flock`` so that two
processes using this module never interleave reports.
"""

from __future__ import annotations

import errno
import fcntl
import os
import select
import time
from dataclasses import dataclass
from pathlib import Path

from ..model import LinkLost, PortBusy, TransportError

SYSFS_HIDRAW = "/sys/class/hidraw"
BOOT_KEYBOARD = 1  # bInterfaceProtocol of a HID boot keyboard


@dataclass(frozen=True)
class HidrawNode:
    path: str  # /dev/hidrawN
    vendor: int
    product: int
    interface: int | None  # bInterfaceNumber, None when sysfs does not say
    protocol: int | None  # bInterfaceProtocol

    @property
    def keyboard(self) -> bool:
        return self.protocol == BOOT_KEYBOARD


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip()
    except OSError:
        return None


def _hex(text: str | None) -> int | None:
    try:
        return int(text, 16) if text is not None else None
    except ValueError:
        return None


def list_nodes(sysfs: str = SYSFS_HIDRAW, dev: str = "/dev") -> list[HidrawNode]:
    """Every hidraw node with its USB ids and interface, sorted by name."""
    out = []
    root = Path(sysfs)
    if not root.is_dir():
        return out
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        hid = entry / "device"
        vendor = product = None
        for line in (_read(hid / "uevent") or "").splitlines():
            if line.startswith("HID_ID="):
                parts = line[len("HID_ID="):].split(":")
                if len(parts) == 3:
                    vendor, product = _hex(parts[1]), _hex(parts[2])
        if vendor is None or product is None:
            continue
        try:
            usb_if = hid.resolve().parent
        except OSError:
            usb_if = hid / ".."
        out.append(HidrawNode(f"{dev}/{entry.name}", vendor, product,
                              _hex(_read(usb_if / "bInterfaceNumber")),
                              _hex(_read(usb_if / "bInterfaceProtocol"))))
    return out


def find(ids, sysfs: str = SYSFS_HIDRAW, dev: str = "/dev") -> list[HidrawNode]:
    """Nodes whose (vendor, product) is in ``ids``."""
    wanted = set(ids)
    return [n for n in list_nodes(sysfs, dev) if (n.vendor, n.product) in wanted]


class HidrawPort:
    """One hidraw node, opened non-blocking with an exclusive flock."""

    def __init__(self, path: str, report_size: int = 8):
        self.path = path
        self.report_size = report_size
        try:
            fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno == errno.EBUSY:
                raise PortBusy(f"{path} is held by another process") from exc
            raise TransportError(f"cannot open {path}: {exc.strerror}") from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise PortBusy(f"{path} is locked by another process (flock)") from exc
        self._fd: int | None = fd

    def _require_fd(self) -> int:
        if self._fd is None:
            raise LinkLost(f"{self.path} is closed")
        return self._fd

    def drain(self) -> None:
        """Drop any reports already waiting (a reply to an earlier command)."""
        fd = self._require_fd()
        while True:
            try:
                if not os.read(fd, 64):
                    return
            except BlockingIOError:
                return
            except OSError as exc:
                raise LinkLost(f"read from {self.path} failed: {exc.strerror}") from exc

    def write(self, report: bytes) -> None:
        fd = self._require_fd()
        try:
            n = os.write(fd, report)
        except OSError as exc:
            raise LinkLost(f"write to {self.path} failed: {exc.strerror}") from exc
        if n != len(report):
            raise LinkLost(f"short write to {self.path} ({n} of {len(report)} bytes)")

    def read_reports(self, gap: float, want: int | None = None, first: float = 1.0) -> bytes:
        """Read reports until ``want`` bytes have come, or no report arrives for
        ``gap`` seconds after the first (``first`` seconds for the first one)."""
        fd = self._require_fd()
        data = b""
        deadline = time.monotonic() + first
        while want is None or len(data) < want:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                break
            try:
                chunk = os.read(fd, 64)
            except BlockingIOError:
                continue
            except OSError as exc:
                raise LinkLost(f"read from {self.path} failed: {exc.strerror}") from exc
            if not chunk:
                raise LinkLost(f"{self.path} hung up")
            data += chunk
            deadline = time.monotonic() + gap
        return data

    def close(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
