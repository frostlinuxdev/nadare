# SPDX-License-Identifier: GPL-3.0-or-later
"""Recognise Wine's faulting instruction and the module ranges kept by #1724.

Wine also aborts a process without a faulting instruction: a call to an export a DLL does not
have (``unimplemented function win32u.NtUser…, aborting``) or a DLL that fails to load
(``loader_init "user32.dll" failed to initialize, aborting``). Those count as crashes too, so a
launch that is still waiting can report them (#2161).

An export of ``ntoskrnl.exe`` is only called by a driver in Wine's helper process. Its abort is not
the game's: some games log one at every start and run on (#2778).
"""

from __future__ import annotations

import re
from collections import deque

_CRASH = re.compile(r"^(?:wine:\s*)?Unhandled (?:page fault|exception)\b")
_ADDRESS = re.compile(
    r"\bat address\s+(?:0x)?([0-9a-fA-F]{8,16})\b"
    r"|\bin (?:32|64)-bit code\s+\(0x([0-9a-fA-F]{8,16})\)"
)
#: ``Call from … to unimplemented function dll.Export, aborting`` and the matching
#: ``Unhandled exception: unimplemented function dll.dll.Export called in …``. The DLL is
#: written with or without ``.dll``.
_UNIMPLEMENTED = re.compile(
    r"\bunimplemented function\s+([A-Za-z0-9_\-]+?)(?:\.dll)?\.([A-Za-z0-9_@?$]+)", re.IGNORECASE
)
_UNIMPLEMENTED_ABORT = re.compile(r"^(?:wine:\s*)?Call from\s+\S+\s+to unimplemented function\b")
#: ``err:module:loader_init "user32.dll" failed to initialize, aborting``
_LOADER_ABORT = re.compile(
    r'\bloader_init\s+"?([A-Za-z0-9_\-.]+\.dll)"?\s+failed to initialize,\s*aborting',
    re.IGNORECASE,
)
#: ``err:module:DelayLoadFailureHook failed to delay load shell32.dll.SHGetFolderPathW``: a
#: missing export, not by itself an abort.
_DELAY_LOAD = re.compile(
    r"\bfailed to delay load\s+([A-Za-z0-9_\-]+?)(?:\.dll)?\.([A-Za-z0-9_@?$]+)", re.IGNORECASE
)

#: Wine's Vulkan and DXVK when the graphics driver does not answer (#2778).
_NO_DRIVER = re.compile(
    r"\binit_physical_devices Failed to enumerate physical devices\b"
    r"|\bFailed to create Vulkan instance\b"
)

#: DLLs every Wine/Proton runner builds itself. A missing export in one of these means the DLLs
#: loaded are not the runner's own (a damaged runner, or stale copies in the prefix), never the
#: game's fault (#2161).
RUNNER_DLLS = frozenset(
    {
        "advapi32.dll", "combase.dll", "comctl32.dll", "gdi32.dll", "imm32.dll",
        "kernel32.dll", "kernelbase.dll", "msvcrt.dll", "ntdll.dll", "ole32.dll",
        "oleaut32.dll", "rpcrt4.dll", "sechost.dll", "shell32.dll", "shlwapi.dll",
        "ucrtbase.dll", "user32.dll", "win32u.dll", "ws2_32.dll",
    }
)

_MODULE = re.compile(
    r"^\s*(?:PE(?:-Wine)?|ELF)\s+([0-9a-fA-F]{8,16})-([0-9a-fA-F]{8,16})"
    r"\s+.+?\s+(\S+)\s*$"
)


class WineCrash:
    """Consume complete output lines, retaining only bounded module metadata.

    The process reader assembles lines across pipe reads. Module tables can precede
    or follow the exception; resolve on demand once the launch ends.
    """

    MAX_MODULES = 4096
    MAX_LINE = 4096

    def __init__(self) -> None:
        self._address: int | None = None
        self._aborted = ""  # the DLL named by an abort without a faulting instruction
        self._missing: tuple[str, str] | None = None
        #: The launch printed that Vulkan found no graphics driver; not a crash by itself.
        self.no_graphics_driver = False
        self._modules: deque[tuple[int, int, str]] = deque(maxlen=self.MAX_MODULES)

    def feed(self, line: str) -> None:
        if len(line) > self.MAX_LINE:
            return
        if _NO_DRIVER.search(line):
            self.no_graphics_driver = True
        export = _UNIMPLEMENTED.search(line)
        if export and export[1].lower() == "ntoskrnl":
            return
        if _CRASH.match(line):
            address = _ADDRESS.search(line)
            if address:
                self._address = int(address[1] or address[2], 16)
        if export and (_CRASH.match(line) or _UNIMPLEMENTED_ABORT.match(line)):
            self._missing = (export[1].lower() + ".dll", export[2])
            self._aborted = self._aborted or self._missing[0]
        loader = _LOADER_ABORT.search(line)
        if loader:
            self._aborted = self._aborted or loader[1].lower()
        delayed = _DELAY_LOAD.search(line)
        if delayed and self._missing is None:
            self._missing = (delayed[1].lower() + ".dll", delayed[2])
        module = _MODULE.match(line)
        if module:
            self._modules.append((int(module[1], 16), int(module[2], 16), module[3]))

    @property
    def detected(self) -> bool:
        return self._address is not None or bool(self._aborted)

    @property
    def missing_export(self) -> tuple[str, str] | None:
        """``(dll, function)`` Wine could not find, when Wine aborted without a fault.

        A failed delay load alone, or one before an ordinary page fault, is not the cause.
        """
        return self._missing if self._aborted else None

    @property
    def runner_damaged(self) -> bool:
        """The crash is a missing export of a DLL the runner itself provides (#2161)."""
        missing = self.missing_export
        return missing is not None and missing[0] in RUNNER_DLLS

    @property
    def module(self) -> str:
        missing = self.missing_export
        if missing is not None and self._aborted:
            # An unimplemented export names the DLL at fault; the instruction address of
            # the abort is only Wine's own stub that reports it.
            return missing[0]
        if self._aborted and self._address is None:
            return self._aborted
        if self._address is not None:
            for start, end, name in reversed(self._modules):
                if start <= self._address < end:
                    return name
        return ""
