# SPDX-License-Identifier: GPL-3.0-or-later
from dataclasses import replace

import pytest
from _httpserver import Server
from test_lastdiff_chains_2499 import BASE, END, FIRST, MIDDLE, ROOT, SECOND, _key, _path

from nadare.core import directdl, lastdiff
from nadare.core.sources import nte, tof


@pytest.mark.parametrize("game", ["nte", "tof"])
@pytest.mark.parametrize("case", ["two", "corrupt", "whole", "space", "one"])
def test_mixed_case_chain(tmp_path, monkeypatch, game, case):
    path = tof.EXE if game == "tof" else "雪's Games/client.exe"
    xml = (
        f'<ResList version="3"><Res filename="{path}" filesize="{len(END)}" '
        f'md5="{_key(END).split(".")[0]}"/></ResList>'
    )
    first = b"big" * 60 if case == "whole" else FIRST
    diff = (
        f'<PatchList><Patch oldfile="{_key(BASE).upper()}" newfile="{_key(MIDDLE)}" '
        f'patch="{_key(first)}"/><Patch oldfile="{_key(MIDDLE).upper()}" '
        f'newfile="{_key(END).upper()}" patch="{_key(SECOND).upper()}"/></PatchList>'
    )
    if game == "nte":
        plan = nte.plan_from_xml(xml, ROOT, "3", patches=diff)
    else:
        plan = tof.plan_from_xml(xml, "3", len(END), ROOT, patches=diff)
    rows = lastdiff.rows_of(plan)
    assert len(rows) == 2
    server = Server({_path(data): data for data in (FIRST, SECOND, END)})
    try:

        def local(rf):
            return replace(rf, url=server.url + rf.url.removeprefix(ROOT))

        plan = replace(
            plan,
            files=(local(plan.files[0]),),
            extra={lastdiff.EXTRA_KEY: tuple(replace(r, patch=local(r.patch)) for r in rows)},
        )
        target = tmp_path / path
        target.parent.mkdir(parents=True)
        target.write_bytes(MIDDLE if case == "one" else BASE)
        if case == "corrupt":
            server.objects[_path(SECOND)] = b"x" * len(SECOND)
        if case == "space":
            need = lastdiff.SPARE_BYTES + len(MIDDLE) + len(SECOND) + len(END)
            monkeypatch.setattr(lastdiff.diskspace, "free_bytes", lambda _: need - 1)
        result = lastdiff.apply(plan, tmp_path)
        assert result.applied == int(case in ("one", "two"))
        if not result.applied:
            assert target.read_bytes() == BASE
        directdl.sync(plan, tmp_path)
        expected = {
            "two": [FIRST, SECOND],
            "one": [SECOND],
            "space": [END],
            "corrupt": [FIRST, SECOND, SECOND, END],
            "whole": [END],
        }
        assert server.requests == [_path(data) for data in expected[case]]
        assert target.read_bytes() == END
    finally:
        server.close()
