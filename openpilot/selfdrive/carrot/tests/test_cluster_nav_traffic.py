import json
import socket
from types import SimpleNamespace

import pytest

from openpilot.selfdrive.carrot.cluster.cluster_nav_traffic import (
    RouteTrafficReceiver, normalized, remember_peer, traffic_for_hud,
)

REPORT = {"v": 1, "total_m": 10000, "remain_m": 6500, "segs": [[0, 1], [3500, 3], [7500, 2]]}
NAV = SimpleNamespace(session_id="s", route=SimpleNamespace(total_distance_m=10000))


def test_udp_report_matches_negotiated_phone_and_session(tmp_path):
    peer = tmp_path / "peer"
    assert remember_peer("s", "127.0.0.1", peer)
    receiver = RouteTrafficReceiver(0, peer)
    try:
        assert receiver.poll("other", 9.) is None and receiver.socket is None
        assert receiver.poll("s", 10.) is None
        port = receiver.socket.getsockname()[1]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
            tx.sendto(json.dumps(dict(REPORT, dest="private")).encode(), ("127.0.0.1", port))
            item = receiver.poll("s", 10.3)
            assert item["traffic"] == REPORT
            assert traffic_for_hud((100., {"sent": 10.35, "nav_drive_traffic": item}), NAV, 100.05) == normalized(REPORT)
            assert receiver.poll("s", 16.31) is None
            tx.sendto(json.dumps(REPORT).encode(), ("127.0.0.1", port))
            assert receiver.poll("s", 16.65)
            tx.sendto(b'{"v":1,"end":1}', ("127.0.0.1", port))
            assert receiver.poll("s", 17.) is None
            assert remember_peer("s", "127.0.0.2", peer)
            tx.sendto(json.dumps(REPORT).encode(), ("127.0.0.1", port))
            assert receiver.poll("s", 18.4) is None
            assert receiver.poll("", 18.5) is None and receiver.socket is None
    finally:
        receiver.close()


@pytest.mark.parametrize("change", [{"v": 2}, {"remain_m": -1}, {"total_m": True}, {"segs": [[-1,1]]},
                                    {"segs": [[0, 2], [0, 1]]}, {"segs": [[0, 6]]}, {"segs": [[0,1]] * 401}])
def test_malformed_congestion_is_not_displayed(change):
    assert normalized(dict(REPORT, **change)) is None


def test_no_traffic_on_replacement_route_or_stale_transport():
    item = {"session": "s", "observed": 1., "traffic": REPORT}
    record = {"sent": 1.2, "nav_drive_traffic": item}
    assert traffic_for_hud((50.,record), NAV, 50.5) is None
    for nav in (SimpleNamespace(session_id="new", route=NAV.route),
                SimpleNamespace(session_id="s", route=SimpleNamespace(total_distance_m=5800))):
        assert traffic_for_hud((50.,record), nav, 50.1) is None
    assert traffic_for_hud((50.,dict(record, sent=8.)), NAV, 50.1) is None
