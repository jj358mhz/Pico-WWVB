"""
metrics.py — optional read-only Prometheus endpoint, GET /metrics over Wi-Fi.
Off unless config.py sets METRICS_PORT. main.py fills in `state`.
"""

import socket
import time

import timecode

try:
    import select
except ImportError:
    import uselect as select

try:  # MicroPython: wraps around, so compare with ticks_diff
    _ms, _add, _diff = time.ticks_ms, time.ticks_add, time.ticks_diff
except AttributeError:  # CPython, for the tests
    _ms = lambda: int(time.monotonic() * 1000)
    _add = lambda a, b: a + b
    _diff = lambda a, b: a - b

REQUEST_S = 2  # most time one request may hold up the main loop

state = {
    "transmitting": 0,
    "sync_ok": 0,         # 1 if the last NTP sync worked
    "last_sync": 0,       # UTC epoch seconds of the last good sync; 0 = none yet
    "rtt_s": None,        # round trip of the last good sync
    "drift_s": None,      # last hourly correction; + = the Pico's clock ran fast
    "rssi": None,
    "uptime_s": 0,
    "syncs_ok": 0,
    "syncs_failed": 0,
    "transmit_errors": 0,
    "restarts": 0,        # clock jumps that restarted the transmitter
    "scrape_errors": 0,   # requests that failed with something other than a network error
    "reset_cause": "unknown",
    "frame": None,        # (epoch_s, frame) of the minute being sent
}

# (name, type, help, state key); samples whose value is None are left out.
_METRICS = (
    ("wwvb_transmitting", "gauge", "1 while the 60 kHz time code is being sent.", "transmitting"),
    ("wwvb_sync_ok", "gauge", "1 if the last NTP sync worked.", "sync_ok"),
    ("wwvb_last_sync_timestamp_seconds", "gauge", "UTC time of the last good NTP sync.", "last_sync"),
    ("wwvb_ntp_rtt_seconds", "gauge", "Round trip of the last good NTP sync.", "rtt_s"),
    ("wwvb_drift_correction_seconds", "gauge", "Last hourly clock correction; positive means the Pico ran fast.", "drift_s"),
    ("wwvb_wifi_rssi_dbm", "gauge", "Wi-Fi signal strength.", "rssi"),
    ("wwvb_uptime_seconds", "gauge", "Time since the Pico started.", "uptime_s"),
    ("wwvb_transmit_errors_total", "counter", "Times the transmitter stopped on an error.", "transmit_errors"),
    ("wwvb_restarts_total", "counter", "Clock jumps that restarted the transmitter.", "restarts"),
    ("wwvb_scrape_errors_total", "counter", "Scrapes that failed with an error other than a network one.", "scrape_errors"),
)


def _num(v):
    return ("%.6f" % v).rstrip("0").rstrip(".") if isinstance(v, float) else str(v)


def render(s=None):
    """The Prometheus text exposition of `s` (default: state)."""
    s = state if s is None else s
    out = []
    for name, kind, help_, key in _METRICS:
        if s[key] is not None:
            out.append("# HELP %s %s\n# TYPE %s %s\n%s %s\n" % (name, help_, name, kind, name, _num(s[key])))
    out.append("# HELP wwvb_ntp_syncs_total NTP sync attempts.\n# TYPE wwvb_ntp_syncs_total counter\n")
    out.append('wwvb_ntp_syncs_total{result="ok"} %d\nwwvb_ntp_syncs_total{result="failed"} %d\n'
               % (s["syncs_ok"], s["syncs_failed"]))
    if s["frame"]:
        out.append(_frame(*s["frame"]))
    out.append('# HELP wwvb_reset_cause Why the Pico last started. A Pico 2 reports power-on and most resets as watchdog.\n# TYPE wwvb_reset_cause gauge\n'
               'wwvb_reset_cause{cause="%s"} 1\n' % s["reset_cause"])
    return "".join(out)


def _frame(epoch, frame):
    # The minute being sent: one series per second (fixed at 60), and the
    # time read back from those bits, so a dashboard can check the encoder.
    mn, hr, day, year, _ = timecode.decode(frame)
    decoded = (timecode.days_from_civil(year, 1, 1) + day - 1) * 86400 + hr * 3600 + mn * 60
    out = ["# HELP wwvb_frame_start_timestamp_seconds UTC start of the minute being sent.\n",
           "# TYPE wwvb_frame_start_timestamp_seconds gauge\nwwvb_frame_start_timestamp_seconds %d\n" % epoch,
           "# HELP wwvb_frame_decoded_timestamp_seconds That minute, decoded from the bits being sent.\n",
           "# TYPE wwvb_frame_decoded_timestamp_seconds gauge\nwwvb_frame_decoded_timestamp_seconds %d\n" % decoded,
           "# HELP wwvb_frame_symbol Symbol sent at each second of the minute: 0, 1, or 2 for a marker.\n",
           "# TYPE wwvb_frame_symbol gauge\n"]
    for sec, ms in enumerate(frame):
        out.append('wwvb_frame_symbol{second="%02d"} %d\n' % (sec, {200: 0, 500: 1, 800: 2}[ms]))
    return "".join(out)


class Server:
    """Answers GET /metrics. Call wait() in place of a sleep; the socket is
    opened on first use and reopened after an error."""

    def __init__(self, port, refresh=None, host="0.0.0.0"):
        self.port, self.refresh, self.host = port, refresh, host
        self.sock = self.poller = None

    def _open(self):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(socket.getaddrinfo(self.host, self.port)[0][-1])
            s.listen(2)
        except OSError:
            s.close()
            raise
        p = select.poll()
        p.register(s, select.POLLIN)
        self.sock, self.poller = s, p

    def close(self):
        if self.sock:
            self.sock.close()
        self.sock = self.poller = None

    def wait(self, timeout_ms):
        """Wait up to timeout_ms; returns early after answering a request."""
        try:
            if not self.sock:
                self._open()
            events = self.poller.poll(timeout_ms)
        except OSError:
            self.close()
            time.sleep(timeout_ms / 1000)
            return
        if not events:
            return
        if events[0][1] & select.POLLIN:
            try:
                self._handle()
            except OSError:
                pass  # a client that hung up or timed out
            except Exception as e:  # e.g. MemoryError: never let a scrape stop main()'s loop
                state["scrape_errors"] += 1
                print("metrics: request failed:", repr(e))
        else:
            self.close()  # listening socket error; reopen next time

    def _handle(self):
        conn = self.sock.accept()[0]
        deadline = _add(_ms(), REQUEST_S * 1000)

        def left():  # seconds until the deadline; a slow client can't hold up the loop past it
            ms = _diff(deadline, _ms())
            if ms <= 0:
                raise OSError("request took too long")
            return ms / 1000

        try:
            req = b""
            # Read the whole request: closing with unread data can reset the reply.
            while b"\r\n\r\n" not in req and len(req) < 2048:
                conn.settimeout(left())
                chunk = conn.recv(512)
                if not chunk:
                    break
                req += chunk
            line = req.split(b"\r\n", 1)[0].split()
            if len(line) >= 2 and line[0] == b"GET" and line[1].split(b"?")[0] == b"/metrics":
                if self.refresh:
                    self.refresh()
                status, body = "200 OK", render().encode()
            else:
                status, body = "404 Not Found", b"Try /metrics\n"
            conn.settimeout(left())
            conn.sendall(("HTTP/1.0 %s\r\nContent-Type: text/plain; version=0.0.4; charset=utf-8\r\n"
                          "Content-Length: %d\r\nConnection: close\r\n\r\n" % (status, len(body))).encode() + body)
        finally:
            conn.close()
