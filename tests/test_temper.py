# SPDX-License-Identifier: Apache-2.0
"""The TEMPer driver against the published report layouts, a fake sysfs tree and a
fake hidraw port. ``REAL_*`` is a capture from our TEMPer2 (3553:a001, firmware
TEMPer2_V4.1, 2026-11-30, probe in room air); the other samples are written by
hand from the published layouts."""
import os
import struct

import pytest

from ai_bench_psu.drivers.sensor import temper
from ai_bench_psu.drivers.sensor.temper import TemperDriver, decode, layout_for
from ai_bench_psu.model import ReplyTimeout, TransportError, Unsupported
from ai_bench_psu.transport import hidraw


def be(value: float, scale: float) -> bytes:
    return struct.pack(">h", round(value * scale))


def v3_reply(internal, probe) -> bytes:
    """TEMPer2_V3.x: two 8-byte reports, internal at 2, probe at 10, hundredths."""
    a = b"\x80\x80" + (be(internal, 100) if internal is not None else b"\x4e\x20") + b"\x4e\x20\x00\x00"
    b = b"\x80\x01" + (be(probe, 100) if probe is not None else b"\x4e\x20") + b"\x4e\x20\x00\x00"
    return a + b


def m12_reply(internal, probe) -> bytes:
    """TEMPer2_M12_V1.3: one report, internal at 2, probe at 4, 1/256."""
    return b"\x80\x80" + be(internal, 256) + be(probe, 256) + b"\x00\x00"


# What our stick answered on 2026-11-30, report by report.
REAL_FIRMWARE = bytes.fromhex("54454d506572325f" "56342e3100000000")  # "TEMPer2_" "V4.1"
REAL_READING = bytes.fromhex("808009344e200000" "800108ca4e200000")


# ---- decoding --------------------------------------------------------------------
def test_real_v41_capture():
    fw = temper.firmware_name(REAL_FIRMWARE)
    assert fw == "TEMPer2_V4.1"
    lay = layout_for(fw)
    assert lay.scale == 100.0 and lay.length == 16
    assert decode(lay, REAL_READING) == {"internal": 23.56, "probe": 22.5}
    assert REAL_READING == v3_reply(23.56, 22.5)  # the same shape as the V3.x layout



@pytest.mark.parametrize("fw", ["TEMPer2_V3.7", "TEMPer2_V3.9"])
def test_v3_layout(fw):
    lay = layout_for(fw + "  ")
    assert lay.scale == 100.0 and lay.length == 16
    assert decode(lay, v3_reply(24.31, 21.5)) == {"internal": 24.31, "probe": 21.5}
    assert decode(lay, v3_reply(-5.25, 0.0)) == {"internal": -5.25, "probe": 0.0}


def test_m12_layout():
    lay = layout_for("TEMPer2_M12_V1.3")
    assert lay.scale == 256.0 and lay.length == 8
    assert decode(lay, m12_reply(24.5, 30.0)) == {"internal": 24.5, "probe": 30.0}


def test_no_sensor_and_implausible_values_are_none():
    lay = layout_for("TEMPer2_V3.7")
    assert decode(lay, v3_reply(22.0, None)) == {"internal": 22.0, "probe": None}  # 4e 20: no probe
    bad = bytearray(v3_reply(22.0, 21.0))
    bad[10:12] = struct.pack(">h", 30000)  # 300 C: a wrong decode, not a temperature
    assert decode(lay, bytes(bad))["probe"] is None
    assert decode(lay, v3_reply(22.0, 21.0)[:8]) == {"internal": 22.0, "probe": None}  # short


def test_unknown_firmware_has_no_layout():
    assert layout_for("TEMPer1F_V4.2") is None
    assert layout_for("TEMPerGold_V3.4") is None


# ---- a fake sysfs and a fake port ------------------------------------------------
def make_sysfs(root, sticks):
    """``sticks``: [(hidraw name, vid, pid, interface number, protocol)]."""
    cls = root / "class" / "hidraw"
    cls.mkdir(parents=True)
    for i, (name, vid, pid, num, proto) in enumerate(sticks):
        usb_if = root / "devices" / "usb1" / "1-1" / f"1-1:1.{num}"
        hid = usb_if / f"0003:{vid:04X}:{pid:04X}.{i:04X}"
        hid.mkdir(parents=True)
        (hid / "uevent").write_text(f"DRIVER=hid-generic\nHID_ID=0003:{vid:08X}:{pid:08X}\nHID_NAME=TEMPer\n")
        (usb_if / "bInterfaceNumber").write_text(f"{num:02x}\n")
        (usb_if / "bInterfaceProtocol").write_text(f"{proto:02x}\n")
        (cls / name).mkdir()
        os.symlink(hid, cls / name / "device")
    return str(cls)


class FakePort:
    def __init__(self, firmware: bytes, reply: bytes, split_firmware=False):
        self.firmware, self.reply = firmware, reply
        self.split_firmware = split_firmware
        self.queue = b""
        self.writes = []
        self.closed = False

    def drain(self):
        self.queue = b""

    def write(self, report):
        assert len(report) == 8
        self.writes.append(report)
        if report == temper.FIRMWARE_QUERY:
            fw = self.firmware
            if self.split_firmware:  # first try: only one report arrives
                fw, self.split_firmware = fw[:8], False
            self.queue += fw
        elif report == temper.READ_QUERY:
            self.queue += self.reply

    def read_reports(self, gap, want=None, first=1.0):
        out, self.queue = self.queue, b""
        return out

    def close(self):
        self.closed = True


STICK = [("hidraw0", 0x3553, 0xA001, 0, 1), ("hidraw1", 0x3553, 0xA001, 1, 0),
         ("hidraw2", 0x046D, 0xC52B, 0, 1)]  # plus somebody's keyboard


def test_sysfs_listing(tmp_path):
    sysfs = make_sysfs(tmp_path, STICK)
    nodes = hidraw.list_nodes(sysfs)
    assert [(n.path, n.vendor, n.product, n.interface, n.keyboard) for n in nodes] == [
        ("/dev/hidraw0", 0x3553, 0xA001, 0, True), ("/dev/hidraw1", 0x3553, 0xA001, 1, False),
        ("/dev/hidraw2", 0x046D, 0xC52B, 0, True)]
    assert [n.path for n in hidraw.find(temper.KNOWN_IDS, sysfs)] == ["/dev/hidraw0", "/dev/hidraw1"]
    assert hidraw.list_nodes(str(tmp_path / "nothing")) == []


def driver(tmp_path, sticks=STICK, port=None, **options):
    opened = []
    port = port or FakePort(b"TEMPer2_V3.7\x00\x00\x00\x00", v3_reply(24.31, 21.5))

    def factory(path):
        opened.append(path)
        return port
    d = TemperDriver(options, port_factory=factory, sysfs=make_sysfs(tmp_path, sticks))
    return d, port, opened


def test_finds_the_data_interface_and_reads(tmp_path):
    d, port, opened = driver(tmp_path)
    d.open()
    assert opened == ["/dev/hidraw1"]  # never the keyboard interface
    ident = d.identify()
    assert ident.firmware == "TEMPer2_V3.7" and ident.model == "TEMPer2"
    assert d.channels() == ["internal", "probe"]
    assert d.read() == {"internal": 24.31, "probe": 21.5}
    assert port.writes == [temper.FIRMWARE_QUERY, temper.READ_QUERY]
    d.close()
    assert port.closed


def test_real_v41_stick_end_to_end(tmp_path):
    port = FakePort(REAL_FIRMWARE, REAL_READING)
    d, _, opened = driver(tmp_path, port=port)
    d.open()
    assert opened == ["/dev/hidraw1"]
    ident = d.identify()
    assert ident.firmware == "TEMPer2_V4.1" and ident.model == "TEMPer2"
    assert d.read() == {"internal": 23.56, "probe": 22.5}


def test_firmware_query_is_retried_until_both_reports_come(tmp_path):
    port = FakePort(b"TEMPer2_V3.9\x00\x00\x00\x00", v3_reply(20.0, 20.0), split_firmware=True)
    d, _, _ = driver(tmp_path, port=port)
    d.open()
    assert d.identify().firmware == "TEMPer2_V3.9"
    assert port.writes == [temper.FIRMWARE_QUERY] * 2


def test_keyboard_only_stick_is_refused(tmp_path):
    d, port, opened = driver(tmp_path, sticks=[("hidraw0", 0x413D, 0x2107, 0, 1)])
    with pytest.raises(Unsupported, match="typing mode"):
        d.open()
    assert opened == [] and port.writes == []


def test_no_stick_and_two_sticks(tmp_path):
    d, _, _ = driver(tmp_path / "a", sticks=[("hidraw0", 0x046D, 0xC52B, 0, 1)])
    with pytest.raises(TransportError, match="no TEMPer found"):
        d.open()
    two = [("hidraw0", 0x3553, 0xA001, 1, 0), ("hidraw1", 0x413D, 0x2107, 1, 0)]
    d, _, _ = driver(tmp_path / "b", sticks=two)
    with pytest.raises(TransportError, match="set device"):
        d.open()
    d, _, opened = driver(tmp_path / "c", sticks=two, device="/dev/hidraw1")
    d.open()
    assert opened == ["/dev/hidraw1"]


def test_unsupported_firmware_is_reported_with_its_raw_reply(tmp_path):
    port = FakePort(b"TEMPerX_V9.9\x00\x00\x00\x00", b"")
    d, _, _ = driver(tmp_path, port=port)
    d.open()
    with pytest.raises(Unsupported, match=r"unsupported firmware 'TEMPerX_V9.9' \(raw 54454d50"):
        d.identify()


def test_short_reply_is_a_timeout(tmp_path):
    port = FakePort(b"TEMPer2_V3.7\x00\x00\x00\x00", v3_reply(24.0, 21.0)[:8])
    d, _, _ = driver(tmp_path, port=port)
    d.open()
    d.identify()
    with pytest.raises(ReplyTimeout, match="8 of 16 bytes"):
        d.read()


def test_options():
    with pytest.raises(ValueError, match="unknown option"):
        TemperDriver({"vid": 1})
    assert TemperDriver().options == {"device": "auto", "interface": -1, "timeout": 1.0,
                                      "firmware_retries": 5}


def test_hidraw_port_reads_reports_over_a_pipe(tmp_path):
    """HidrawPort's read loop, over a FIFO standing in for /dev/hidrawN."""
    path = tmp_path / "fifo"
    os.mkfifo(path)
    try:
        port = hidraw.HidrawPort(str(path))
    except TransportError:
        pytest.skip("this platform will not open a FIFO read-write")
    port.write(b"\x01" * 8)
    port.drain()  # what was written is now stale input: dropped
    port.write(v3_reply(1.0, 2.0)[:8])
    port.write(v3_reply(1.0, 2.0)[8:])
    assert port.read_reports(gap=0.05, want=16, first=0.5) == v3_reply(1.0, 2.0)
    assert port.read_reports(gap=0.05, first=0.05) == b""
    with pytest.raises(Exception):
        hidraw.HidrawPort(str(path))  # flocked
    port.close()
