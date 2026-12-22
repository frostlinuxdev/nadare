# SPDX-License-Identifier: GPL-3.0-or-later

import threading

from nadare.core import runlock


def test_empty_peer_then_stale_and_damaged_replies(tmp_path):
    prefix = tmp_path / '雪 "A" %command%'
    called = threading.Event()

    def empty():
        called.set()
        return False

    with runlock.guard(prefix, empty):
        request = runlock.request_stop(prefix)
        assert called.wait(3)
    assert runlock.stop_reply(prefix, request) is False
    with runlock.hold(prefix):
        second = runlock.request_stop(prefix)
        assert runlock.stop_reply(prefix, second) is None
        reply = runlock.state_path(prefix, ".reply")
        reply.write_bytes(second + b"?")
        assert runlock.stop_reply(prefix, second) is None
        reply.write_bytes(second + b"1extra")
        assert runlock.stop_reply(prefix, second) is None
