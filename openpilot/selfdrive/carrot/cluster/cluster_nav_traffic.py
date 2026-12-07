"""Display-only CarrotNM route traffic received from the active navigation phone."""
from __future__ import annotations

import ipaddress
import json
import math
import os
from pathlib import Path
import socket
import tempfile

PEER = Path("/dev/shm/carrot-navi-display-peer.json")
MAX_PACKET = 24 * 1024
MAX_SECTIONS = 400
MAX_AGE = 6.0


def remember_peer(session, peer, path=PEER):
    try:
        ip = str(ipaddress.IPv4Address(peer))
        fd, name = tempfile.mkstemp(dir=path.parent)
        tmp = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                json.dump([session, ip], stream)
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
        return True
    except (ValueError, OSError):
        return False


def normalized(report):
    if not isinstance(report, dict) or type(report.get("v")) is not int or report["v"] != 1:
        return None
    total, remain, sections = (report.get(key) for key in ("total_m", "remain_m", "segs"))
    if not (type(total) is int and type(remain) is int and 0 <= remain <= total <= 10_000_000 and total > 0
            and isinstance(sections, list) and 0 < len(sections) <= MAX_SECTIONS):
        return None
    last_start = -1
    result = []
    for pair in sections:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            return None
        start, level = pair
        if not (type(start) is int and last_start < start < total and type(level) is int and 0 <= level <= 3):
            return None
        last_start = start
        if not result or result[-1][1] != level:
            result.append((start / total, level))
    if result[0][0] > 0:
        result.insert(0, (0., 0))
    return 1.0 - remain / total, tuple(result)


class RouteTrafficReceiver:
    def __init__(self, port=7793, peer_path=PEER):
        self.port, self.peer_path = port, peer_path
        self.socket = None
        self.session = self.peer = ""
        self.next_poll = self.next_peer = self.retry_at = 0.
        self.latest = None

    def close(self):
        if self.socket is not None:
            self.socket.close()
        self.socket = self.latest = None
        self.session = self.peer = ""
        self.next_peer = self.retry_at = self.next_poll = 0.

    def poll(self, session, now):
        if not session:
            self.close()
            return None
        if self.session != session:
            self.close()
            self.session = session
        if now >= self.next_peer:
            self.next_peer = now + 1.
            try:
                sid, addr = json.loads(self.peer_path.read_bytes())
                peer = str(ipaddress.IPv4Address(addr)) if sid == session else ""
            except (ValueError, TypeError, OSError):
                peer = ""
            if self.peer != peer:
                self.latest = None
                self.peer = peer
        if not self.peer:
            return None
        if self.socket is None and now >= self.retry_at:
            self.retry_at = now + 5.
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
                sock.setblocking(False)
                sock.bind(("", self.port))
                self.socket = sock
            except OSError:
                if sock is not None:
                    sock.close()
        if self.socket is not None and now >= self.next_poll:
            self.next_poll = now + .25
            for _ in range(8):
                try:
                    data, (addr, _) = self.socket.recvfrom(MAX_PACKET + 1)
                except BlockingIOError:
                    break
                except OSError:
                    self.close()
                    break
                if addr != self.peer or len(data) > MAX_PACKET:
                    continue
                try:
                    report = json.loads(data)
                except (ValueError, RecursionError):
                    continue
                if isinstance(report, dict) and report.get("v") == 1 and report.get("end") == 1:
                    self.latest = None
                elif normalized(report) is not None:
                    self.latest = (now, {k: report[k] for k in ("v", "total_m", "remain_m", "segs")})
        if self.latest and 0 <= now - self.latest[0] < MAX_AGE:
            return {"session": self.session, "observed": self.latest[0], "traffic": self.latest[1]}
        return None


def traffic_for_hud(snapshot, navi, now):
    if snapshot is None or navi is None or not navi.session_id:
        return None
    received, record = snapshot
    item = record.get("nav_drive_traffic")
    if not isinstance(item, dict) or item.get("session") != navi.session_id:
        return None
    sent, observed = record.get("sent"), item.get("observed")
    if not all(type(v) in (float, int) and math.isfinite(v) for v in (sent, observed, received)):
        return None
    if not (0 <= now - received < .5 and 0 <= sent - observed and sent - observed + now - received < MAX_AGE):
        return None
    report = item.get("traffic")
    data = normalized(report)
    if data is None:
        return None
    route = navi.route
    if route is not None and route.total_distance_m > 0:
        tolerance = max(100, .025 * route.total_distance_m)
        if abs(report["total_m"] - route.total_distance_m) > tolerance:
            return None
    return data
