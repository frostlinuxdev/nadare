# SPDX-License-Identifier: GPL-3.0-or-later
"""#2297: a fresh GFL2 install keeps its default voice on the next Update.

``Gfl2Backend._voice_default()`` returns ``"all"`` once a version file exists so
pre-#2080 installs keep every voice pack. Recording the voice that a successful
sync used when ``gfl2_voice`` is unset distinguishes a fresh post-#2080 install
(saves ``"jp"``) from a pre-#2080 install (saves ``"all"``).
"""

from __future__ import annotations

import hashlib
import json

import pytest
from _backend_helpers import make_context
from _httpserver import Server

from nadare.backends import direct, direct_gfl2
from nadare.core import directdl as dd
from nadare.core.backends import BackendError
from nadare.core.events import Cancelled, Event

GFL2_BUILDS = [
    ("direct-gfl2", direct.Gfl2Backend, "gfl2"),
    ("direct-gfl2-haoplay", direct.Gfl2HaoplayBackend, "gfl2-haoplay"),
]


@pytest.fixture
def serve():
    made = []

    def make(objects):
        server = Server(objects)
        made.append(server)
        return server

    yield make
    for server in made:
        server.close()


def _minimal_plan(server: Server, game_tag: str, version: str = "2.7.4330") -> dd.Plan:
    body = b"client-stub"
    return dd.Plan(
        game_tag,
        version,
        files=(
            dd.RemoteFile(
                "GF2_Exilium.exe",
                server.url + "/GF2_Exilium.exe",
                len(body),
                md5=hashlib.md5(body).hexdigest(),
            ),
        ),
    )


def _saved_profile_voice(ctx) -> object:
    data = json.loads(ctx.config.path.read_text(encoding="utf-8"))
    return data["profiles"][ctx.name].get("gfl2_voice")


@pytest.mark.parametrize(("kind", "cls", "game_tag"), GFL2_BUILDS)
def test_fresh_install_saves_default_voice_and_keeps_it_on_next_update(
    serve, tmp_path, monkeypatch, kind, cls, game_tag
):
    """Real DirectBackend._sync_direct flow: version file is written after plan_kwargs()."""
    server = serve({"/GF2_Exilium.exe": b"client-stub"})
    seen_voices: list[str] = []

    def fake_resolve(fetch=None, *, voice="jp"):
        seen_voices.append(voice)
        return _minimal_plan(server, game_tag)

    monkeypatch.setattr(cls, "plan_factory", staticmethod(fake_resolve))

    install_dir = tmp_path / f"install-{game_tag}"
    ctx = make_context(tmp_path / f"cfg-{game_tag}", kind, {"install_dir": str(install_dir)})
    backend = cls(ctx)

    # Before install: no version file, default voice is Japanese.
    assert backend._read_version_file() is None
    assert backend.plan_kwargs() == {"voice": "jp"}

    backend._sync_direct()

    # The install itself planned "jp", wrote the version file, and saved "jp".
    assert seen_voices == ["jp"]
    assert backend._read_version_file() is not None
    assert ctx.profile.get("gfl2_voice") == "jp"
    assert _saved_profile_voice(ctx) == "jp"

    # Next Update / verify still plans "jp", not "all".
    assert backend.plan_kwargs() == {"voice": "jp"}


@pytest.mark.parametrize(("kind", "cls", "game_tag"), GFL2_BUILDS)
def test_pre_2080_install_keeps_and_saves_all_voices_on_sync(
    serve, tmp_path, monkeypatch, kind, cls, game_tag
):
    """An existing install with a version file and no saved voice keeps and saves 'all'."""
    server = serve({"/GF2_Exilium.exe": b"client-stub"})
    seen_voices: list[str] = []

    def fake_resolve(fetch=None, *, voice="jp"):
        seen_voices.append(voice)
        return _minimal_plan(server, game_tag)

    monkeypatch.setattr(cls, "plan_factory", staticmethod(fake_resolve))

    install_dir = tmp_path / f"legacy-{game_tag}"
    install_dir.mkdir(parents=True)
    ctx = make_context(tmp_path / f"cfg-{game_tag}", kind, {"install_dir": str(install_dir)})
    backend = cls(ctx)
    backend._write_version_file("2.6.0", game_tag)

    assert backend.plan_kwargs() == {"voice": "all"}

    backend._sync_direct()

    assert seen_voices == ["all"]
    assert ctx.profile.get("gfl2_voice") == "all"
    assert _saved_profile_voice(ctx) == "all"
    assert backend.plan_kwargs() == {"voice": "all"}


@pytest.mark.parametrize(("kind", "cls", "game_tag"), GFL2_BUILDS)
def test_saved_voice_is_never_overwritten(tmp_path, monkeypatch, kind, cls, game_tag):
    """An explicit gfl2_voice (top-level or in extra) is left untouched by _sync_direct."""
    monkeypatch.setattr(direct.DirectBackend, "_sync_direct", lambda self: {"downloaded": 0})

    ctx = make_context(tmp_path / f"top-{game_tag}", kind, {"gfl2_voice": "kr"})
    set_calls: list[tuple[str, object]] = []
    monkeypatch.setattr(ctx, "set", lambda k, v: set_calls.append((k, v)))
    backend = cls(ctx)
    monkeypatch.setattr(backend, "install_dir", lambda: tmp_path / f"dir-top-{game_tag}")

    backend._sync_direct()

    assert ctx.profile["gfl2_voice"] == "kr"
    assert set_calls == []
    assert backend.plan_kwargs() == {"voice": "kr"}

    # Also honoured when stored in profile['extra'] (no overwrite).
    extra_ctx = make_context(tmp_path / f"extra-{game_tag}", kind, {"extra": {"gfl2_voice": "cn"}})
    extra_calls: list[tuple[str, object]] = []
    monkeypatch.setattr(extra_ctx, "set", lambda k, v: extra_calls.append((k, v)))
    extra_backend = cls(extra_ctx)
    monkeypatch.setattr(extra_backend, "install_dir", lambda: tmp_path / f"dir-extra-{game_tag}")

    extra_backend._sync_direct()

    assert extra_calls == []
    assert "gfl2_voice" not in extra_ctx.profile
    assert extra_backend.plan_kwargs() == {"voice": "cn"}


@pytest.mark.parametrize("exc", [BackendError("network error"), Cancelled()])
@pytest.mark.parametrize(("kind", "cls", "game_tag"), GFL2_BUILDS)
def test_failing_sync_saves_nothing(tmp_path, monkeypatch, kind, cls, game_tag, exc):
    """A failed or cancelled sync must not persist gfl2_voice."""

    def boom(self):
        raise exc

    monkeypatch.setattr(direct.DirectBackend, "_sync_direct", boom)

    ctx = make_context(tmp_path / f"fail-{game_tag}", kind, {})
    backend = cls(ctx)
    monkeypatch.setattr(backend, "install_dir", lambda: tmp_path / f"dir-fail-{game_tag}")

    with pytest.raises(type(exc)):
        backend._sync_direct()

    assert "gfl2_voice" not in ctx.profile
    assert not ctx.config.path.exists()


def test_config_save_oserror_does_not_fail_finished_sync(tmp_path, monkeypatch):
    """An OSError from ctx.set('gfl2_voice', ...) is ignored and GameConfig.cfg is still written."""
    monkeypatch.setattr(direct.DirectBackend, "_sync_direct", lambda self: {"downloaded": 1})

    ctx = make_context(tmp_path, "direct-gfl2", {})
    events: list[Event] = []
    ctx.emit = events.append

    def read_only(key, value):
        raise OSError("read-only config")

    monkeypatch.setattr(ctx, "set", read_only)
    wrote: list[str] = []
    monkeypatch.setattr(
        direct_gfl2.gfl2,
        "write_voice_config",
        lambda install_dir, voice: wrote.append(voice) or True,
    )

    backend = direct.Gfl2Backend(ctx)
    assert backend._sync_direct() == {"downloaded": 1}
    assert wrote == ["jp"]
    assert any("voice" in e.message for e in events if e.kind == "log")
