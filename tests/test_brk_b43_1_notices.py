# SPDX-License-Identifier: GPL-3.0-or-later
import io

import pytest

from nadare.core import download, feedcache, notices

URL = "https://index.example/notices.json"


def test_validators_across_timeout_and_restart(monkeypatch):
    sent = []

    def request(url, **kwargs):
        sent.append(kwargs.get("headers"))
        if len(sent) == 1:
            response = io.BytesIO(b'{"notices":[{"id":"a","text":"Update"}]}')
            response.headers = {"ETag": '"a"', "Last-Modified": "Wed, 21 Oct 2015 07:28:00 GMT"}
            return response
        if len(sent) == 2:
            raise TimeoutError
        raise download.HTTPStatusError("unchanged", status=304)

    monkeypatch.setattr(download, "http_open", request)
    for now in (0, 1, 2, 3601):
        assert notices.load(URL, now=now, fresh_seconds=0)[0].id == "a"
    assert len(sent) == 3
    assert (
        sent[1]
        == sent[2]
        == {"If-None-Match": '"a"', "If-Modified-Since": "Wed, 21 Oct 2015 07:28:00 GMT"}
    )
    assert feedcache.read(notices.CACHE_NAME, URL)["ok_at"] == 3601


def test_old_cache_plain_then_spurious_304(monkeypatch):
    notices.load(URL, now=0, fetch=lambda *_: {"notices": []})

    def request(url, **kwargs):
        assert not kwargs.get("headers")
        raise download.HTTPStatusError("unchanged", status=304)

    monkeypatch.setattr(download, "http_open", request)
    with pytest.raises(download.HTTPStatusError):
        notices.load(URL, now=900, strict=True)
