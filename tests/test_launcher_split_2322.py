# SPDX-License-Identifier: GPL-3.0-or-later
"""NIKKE remains accessible through the launcher backend imports (#2322)."""


def test_nikke_keeps_its_registration_and_base():
    from nadare.backends import launcher
    from nadare.backends.launcher_parts import nikke_backend
    from nadare.core import backends

    assert launcher.NikkeBackend is nikke_backend.NikkeBackend
    assert issubclass(nikke_backend.NikkeBackend, launcher.LauncherBackend)
    assert backends.get("launcher-nikke") is nikke_backend.NikkeBackend
    assert nikke_backend.NikkeBackend.__module__ == nikke_backend.__name__
