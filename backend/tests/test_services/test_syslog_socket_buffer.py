"""Syslog UDP datagrams the kernel drops in a full receive buffer are counted."""
from __future__ import annotations

import asyncio
import logging
import os
import socket

import pytest

from services import syslog
from services.metrics import SYSLOG_MESSAGES_DROPPED

_PROC_UDP = """\
   sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref pointer drops
  120: 00000000:05EA 00000000:0000 07 00000000:00000000 00:00000000 00000000  1000        0 4242 2 0000000000000000 9652
  121: 0100007F:0035 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 17 2 0000000000000000 3
"""


def _counted() -> float:
    return SYSLOG_MESSAGES_DROPPED.labels(reason="socket_buffer")._value.get()


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.setattr(syslog, "_socket_drops_seen", 0)
    monkeypatch.setattr(syslog, "_socket_drops_total", 0)
    monkeypatch.setattr(syslog, "_socket_drops_unwarned", 0)
    monkeypatch.setattr(syslog, "_socket_drops_last_at", None)
    monkeypatch.setattr(syslog, "_socket_drops_last_warn", None)
    monkeypatch.setattr(syslog, "_udp_socket_inode", None)


def test_parse_finds_the_drops_of_the_listener_inode():
    assert syslog._parse_proc_udp_drops(_PROC_UDP, 4242) == 9652
    assert syslog._parse_proc_udp_drops(_PROC_UDP, 17) == 3


def test_parse_returns_none_for_an_unknown_inode_or_garbage():
    assert syslog._parse_proc_udp_drops(_PROC_UDP, 99) is None
    assert syslog._parse_proc_udp_drops("header\nnot a socket line\n", 4242) is None
    assert syslog._parse_proc_udp_drops("", 4242) is None


def test_only_the_increase_is_counted(caplog):
    before = _counted()
    syslog._socket_drops_seen = 100   # counter value when the listener started
    assert syslog._account_socket_drops(100) == 0
    assert syslog._account_socket_drops(130) == 30
    assert syslog._account_socket_drops(130) == 0
    assert syslog._account_socket_drops(135) == 5
    assert _counted() == before + 35
    assert syslog.socket_buffer_status()["socket_buffer_drops"] == 35
    assert syslog.socket_buffer_status()["socket_buffer_drops_recent"] is True


def test_warning_is_rate_limited_and_carries_the_count(caplog, monkeypatch):
    # A freshly booted machine: the monotonic clock is still below the quiet period.
    clock = [5.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    caplog.set_level(logging.WARNING, logger="nodeglow.syslog")
    syslog._account_socket_drops(10)
    syslog._account_socket_drops(25)
    warnings = [r.getMessage() for r in caplog.records if "socket receive buffer" in r.getMessage()]
    assert len(warnings) == 1 and warnings[0].startswith("Syslog UDP: 10 datagrams lost")
    # After the quiet period the losses since the last warning are reported.
    clock[0] += syslog._SOCKET_DROP_WARN_SECONDS
    syslog._account_socket_drops(25)
    warnings = [r.getMessage() for r in caplog.records if "socket receive buffer" in r.getMessage()]
    assert len(warnings) == 2 and warnings[1].startswith("Syslog UDP: 15 datagrams lost")


def test_no_losses_no_warning(caplog):
    caplog.set_level(logging.WARNING, logger="nodeglow.syslog")
    syslog._account_socket_drops(0)
    assert not [r for r in caplog.records if "socket receive buffer" in r.getMessage()]
    assert syslog.socket_buffer_status()["socket_buffer_drops_recent"] is False


@pytest.mark.skipif(not os.path.exists("/proc/self/net/udp"), reason="needs Linux /proc")
def test_a_burst_above_a_real_socket_buffer_is_counted(monkeypatch):
    """Nobody reads the socket: the kernel drops what does not fit, and we see it."""
    monkeypatch.setattr(syslog, "_UDP_RCVBUF", 4096)
    sock = syslog._make_udp_socket(0)
    try:
        assert syslog._udp_rcvbuf_granted is not None
        port = sock.getsockname()[1]
        inode = os.fstat(sock.fileno()).st_ino
        assert syslog._read_socket_drops(inode) == 0
        before = _counted()
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for i in range(500):
                sender.sendto(b"<13>Dec 24 10:00:00 h app: burst %d" % i, ("127.0.0.1", port))
        finally:
            sender.close()
        dropped = syslog._read_socket_drops(inode)
        assert dropped and dropped > 0
        assert syslog._account_socket_drops(dropped) == dropped
        assert _counted() == before + dropped
    finally:
        sock.close()


@pytest.mark.skipif(not os.path.exists("/proc/self/net/udp"), reason="needs Linux /proc")
async def test_listener_start_tracks_its_socket(monkeypatch):
    sock = syslog._make_udp_socket(0)
    try:
        syslog._start_socket_drop_counter(sock)
        assert syslog._udp_socket_inode == os.fstat(sock.fileno()).st_ino
        assert syslog.socket_buffer_status()["socket_buffer_drop_counted"] is True
    finally:
        task = syslog._socket_drop_task
        if task:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        syslog._socket_drop_task = None
        sock.close()


def test_requested_buffer_is_asked_for(monkeypatch):
    monkeypatch.setattr(syslog, "_UDP_RCVBUF", 65536)
    sock = syslog._make_udp_socket(0)
    try:
        # Linux grants min(request, rmem_max); the default rmem_max is >= 64 KB.
        assert syslog._udp_rcvbuf_granted > 0
    finally:
        sock.close()


@pytest.mark.skipif(not os.path.exists("/proc/sys/net/core/rmem_default"), reason="needs Linux /proc")
def test_kernel_default_is_reported_as_is(monkeypatch):
    monkeypatch.setattr(syslog, "_UDP_RCVBUF", 0)
    with open("/proc/sys/net/core/rmem_default") as f:
        default = int(f.read())
    sock = syslog._make_udp_socket(0)
    try:
        assert syslog._udp_rcvbuf_granted == default
    finally:
        sock.close()
