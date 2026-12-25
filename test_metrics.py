#!/usr/bin/env python3
"""Check metrics.render() output and serve one scrape from metrics.Server on localhost."""

import re
import socket
import threading
import time

import metrics

# Prometheus text format: comments, or name{labels} value.
SAMPLE = re.compile(r'^[a-z_]+(\{[a-z_]+="[^"]*"\})? -?[0-9.]+$')


def parse(text):
    assert text.endswith("\n")
    got = {}
    for line in text.splitlines():
        if line.startswith("# "):
            assert re.match(r"^# (HELP|TYPE) [a-z_]+ .+$", line), line
            continue
        assert SAMPLE.match(line), line
        name, value = line.rsplit(" ", 1)
        got[name] = float(value)
    return got


# Before the first sync: no RTT, drift or RSSI samples yet.
fresh = parse(metrics.render())
assert "wwvb_ntp_rtt_seconds" not in fresh and "wwvb_wifi_rssi_dbm" not in fresh
assert fresh['wwvb_ntp_syncs_total{result="ok"}'] == 0
assert fresh['wwvb_reset_cause{cause="unknown"}'] == 1

s = dict(metrics.state, transmitting=1, sync_ok=1, last_sync=1798149600, rtt_s=0.0041,
         drift_s=-0.0314, rssi=-52, uptime_s=570000, syncs_ok=150, syncs_failed=2,
         transmit_errors=0, restarts=1, reset_cause="power")
got = parse(metrics.render(s))
assert got == {
    "wwvb_transmitting": 1, "wwvb_sync_ok": 1, "wwvb_last_sync_timestamp_seconds": 1798149600,
    "wwvb_ntp_rtt_seconds": 0.0041, "wwvb_drift_correction_seconds": -0.0314,
    "wwvb_wifi_rssi_dbm": -52, "wwvb_uptime_seconds": 570000,
    "wwvb_transmit_errors_total": 0, "wwvb_restarts_total": 1, "wwvb_scrape_errors_total": 0,
    'wwvb_ntp_syncs_total{result="ok"}': 150, 'wwvb_ntp_syncs_total{result="failed"}': 2,
    'wwvb_reset_cause{cause="power"}': 1,
}, got
assert "1798149600\n" in metrics.render(s)  # not 1.7981496e+09

# The minute being sent: 60 symbols that spell the time, decoded back.
import timecode
epoch = 1798149180  # 2026-12-24 21:53:00 UTC
f = parse(metrics.render(dict(s, frame=(epoch, timecode.frame(epoch)))))
syms = "".join("01M"[int(f['wwvb_frame_symbol{second="%02d"}' % i])] for i in range(60))
assert syms.startswith("M10100011M"), syms  # minute 53 = 40 + 10 + 2 + 1
assert [i for i, c in enumerate(syms) if c == "M"] == list(timecode.MARKERS)
assert f["wwvb_frame_start_timestamp_seconds"] == epoch
assert f["wwvb_frame_decoded_timestamp_seconds"] == epoch
assert not any(k.startswith("wwvb_frame") for k in parse(metrics.render(s)))  # not transmitting


def request(server, path):
    c = socket.create_connection(("127.0.0.1", server.sock.getsockname()[1]), timeout=5)
    c.sendall(b"GET " + path + b" HTTP/1.1\r\nHost: pico\r\nUser-Agent: test\r\n\r\n")
    server.wait(1000)
    reply = b""
    while True:
        chunk = c.recv(4096)
        if not chunk:
            break
        reply += chunk
    c.close()
    head, body = reply.split(b"\r\n\r\n", 1)
    assert b"Content-Length: %d" % len(body) in head
    return head.split(b"\r\n")[0], body.decode()


refreshed = []
server = metrics.Server(0, lambda: refreshed.append(1), host="127.0.0.1")
server.wait(10)  # opens the socket; nothing to answer
status, body = request(server, b"/metrics")
assert status == b"HTTP/1.0 200 OK", status
assert parse(body) == parse(metrics.render()) and refreshed == [1]
status, _ = request(server, b"/")
assert status == b"HTTP/1.0 404 Not Found", status
assert refreshed == [1]

# An error while building the reply is counted, not raised into main()'s loop.
def broken():
    raise MemoryError
server.refresh = broken
c = socket.create_connection(("127.0.0.1", server.sock.getsockname()[1]), timeout=5)
c.sendall(b"GET /metrics HTTP/1.1\r\n\r\n")
server.wait(1000)  # must not raise
c.close()
assert metrics.state["scrape_errors"] == 1
server.refresh = lambda: refreshed.append(1)
status, _ = request(server, b"/metrics")  # still serving
assert status == b"HTTP/1.0 200 OK", status

# A client that trickles its request is cut off after REQUEST_S in total, not per recv().
def trickle(port, stop):
    c = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        while not stop.is_set():
            c.sendall(b"G")
            time.sleep(0.5)
    except OSError:
        pass
    c.close()
stop = threading.Event()
t = threading.Thread(target=trickle, args=(server.sock.getsockname()[1], stop))
t.start()
start = time.monotonic()
server.wait(1000)
took = time.monotonic() - start
stop.set()
t.join()
assert took < metrics.REQUEST_S + 0.5, took
assert metrics.state["scrape_errors"] == 1  # a timeout is a network error, not counted
server.close()

print("OK: metrics render and serve")
