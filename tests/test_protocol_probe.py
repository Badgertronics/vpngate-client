"""Unit tests for protocol-aware VPN handshake probing and sorting."""
import os
import socket
import struct
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(__file__)), "app"))

from vpngate.models import VpnServer
from vpngate import netutil


def _run_tcp_server(handler):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.listen(4)

    def loop():
        try:
            conn, _ = srv.accept()
            with conn:
                handler(conn)
        except Exception:
            pass
        finally:
            srv.close()

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return port, t


def _run_udp_server(handler):
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))
    port = srv.getsockname()[1]
    srv.settimeout(3.0)

    def loop():
        try:
            data, addr = srv.recvfrom(512)
            handler(srv, data, addr)
        except Exception:
            pass
        finally:
            srv.close()

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return port, t


def test_openvpn_tcp_probe_success():
    def handle(conn):
        req = conn.recv(64)
        assert len(req) >= 16 and (req[2] >> 3) == 7
        reply = b"\x40" + os.urandom(8) + b"\x00\x00\x00\x00\x00"
        conn.sendall(struct.pack("!H", len(reply)) + reply)

    port, t = _run_tcp_server(handle)
    ok, ms, tcp_ok, detail = netutil.probe_openvpn_handshake("127.0.0.1", port, is_udp=False, timeout=2.0)
    t.join(timeout=2.0)
    assert ok is True, f"expected ok=True, got {detail}"
    assert tcp_ok is True
    assert ms >= 1


def test_openvpn_udp_probe_success():
    def handle(srv, data, addr):
        assert data and (data[0] >> 3) == 7
        reply = b"\x40" + os.urandom(8) + b"\x00\x00\x00\x00\x00"
        srv.sendto(reply, addr)

    port, t = _run_udp_server(handle)
    ok, ms, _tcp_ok, detail = netutil.probe_openvpn_handshake("127.0.0.1", port, is_udp=True, timeout=2.0)
    t.join(timeout=2.0)
    assert ok is True, f"expected UDP ok=True, got {detail}"
    assert ms >= 1


def test_dpi_reset_marks_handshake_blocked():
    # Simulates a DPI middlebox that accepts TCP SYN/ACK then immediately closes/resets TLS
    def handle(conn):
        conn.recv(256)
        conn.close()

    port, t = _run_tcp_server(handle)
    server = VpnServer(ip="127.0.0.1", hostname="dpi-test.opengw.net", ssl_vpn_port=port)
    res = netutil.probe_server_connectability(server, preferred_protocol="sslvp", timeout=2.0)
    t.join(timeout=2.0)
    assert res["reachable"] is False
    assert res["rtt_ms"] == -1
    assert res["tcp_reachable"] is True
    assert res["verified_protocols"] == []
    assert "blocked" in res["detail"].lower() or "failed" in res["detail"].lower()


def test_closed_port_not_reported_reachable():
    # Bind and close a socket to get a guaranteed refused port
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    closed_port = s.getsockname()[1]
    s.close()

    server = VpnServer(ip="127.0.0.1", hostname="closed.opengw.net", ssl_vpn_port=closed_port)
    res = netutil.probe_server_connectability(server, preferred_protocol="sslvp", timeout=1.0)
    assert res["reachable"] is False
    assert res["rtt_ms"] == -1
    assert res["tcp_reachable"] is False


def test_vpnserver_verified_fields_serialization():
    srv = VpnServer(
        ip="1.2.3.4",
        hostname="relay1",
        ssl_vpn_port=443,
        real_ping_ms=120,
        verified_protocols=["sslvp", "sstp"],
        probe_detail="Verified: SSL-VPN, MS-SSTP",
    )
    d = srv.to_dict()
    assert d["verified_protocols"] == ["sslvp", "sstp"]
    assert d["probe_detail"] == "Verified: SSL-VPN, MS-SSTP"


if __name__ == "__main__":
    test_openvpn_tcp_probe_success()
    test_openvpn_udp_probe_success()
    test_dpi_reset_marks_handshake_blocked()
    test_closed_port_not_reported_reachable()
    test_vpnserver_verified_fields_serialization()
    print("ALL PROTOCOL PROBE TESTS PASSED")
