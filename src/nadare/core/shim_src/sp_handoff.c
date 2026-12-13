/* SPDX-License-Identifier: GPL-3.0-or-later
 * Copyright (C) 2026 Nadare contributors
 *
 * Win32 launch helper for Silver Palace (#1979).  It creates the named file
 * mapping it is handed, fills it with the text it is given, sets
 * HESDK_LAUNCHER_DIR, starts the game, and then stays alive until the game
 * exits (the mapping belongs to this process).
 *
 * It holds no secrets and does no crypto: the caller
 * (nadare.core.silverpalace_direct) passes the mapping name, the -Key argument
 * and the mapping contents ready-made.  This file only does the parts that
 * must run Windows-side and cannot be done from Linux.
 *
 * usage:
 *   sp_handoff.exe <mappingName> <keyArg> <ticketB64> <gameExe> <workDir> [extra args...]
 */
#include <windows.h>
#include <stdio.h>
#include <string.h>

#define TICKET_SIZE 2048
#define MAX_LINE 32768

static void fail(const char *what, DWORD err) {
    fprintf(stderr, "sp_handoff: %s failed (error %lu)\n", what, (unsigned long)err);
    fflush(stderr);
    ExitProcess(1);
}

/* Append one argument with a leading space, quoted only when needed.  Returns
 * the bytes written (0 when it does not fit). */
static size_t append_quoted(char *dst, size_t cap, const char *arg) {
    size_t need = 0;
    int quote = (arg[0] == '\0');
    for (const char *p = arg; *p; p++)
        if (*p == ' ' || *p == '\t' || *p == '"') quote = 1;
    size_t len = strlen(arg);
    need = 1 + len * 2 + 4; /* space, doubled escapes, quotes, nul */
    if (need > cap) return 0;

    size_t n = 0;
    dst[n++] = ' ';
    if (!quote) {
        memcpy(dst + n, arg, len);
        return n + len;
    }
    dst[n++] = '"';
    size_t bs = 0;
    for (const char *p = arg; *p; p++) {
        if (*p == '\\') {
            bs++;
            dst[n++] = *p;
        } else if (*p == '"') {
            for (size_t i = 0; i < bs; i++) dst[n++] = '\\';
            dst[n++] = '\\';
            dst[n++] = '"';
            bs = 0;
        } else {
            bs = 0;
            dst[n++] = *p;
        }
    }
    for (size_t i = 0; i < bs; i++) dst[n++] = '\\';
    dst[n++] = '"';
    return n;
}

int main(int argc, char **argv) {
    if (argc < 6) {
        fprintf(stderr,
                "usage: sp_handoff.exe <mappingName> <keyArg> <ticketB64> <gameExe> <workDir> [args...]\n");
        return 2;
    }
    const char *name    = argv[1];
    const char *key     = argv[2];
    const char *ticket  = argv[3];
    const char *game    = argv[4];
    const char *workdir = argv[5];

    size_t tlen = strlen(ticket);
    if (tlen == 0 || tlen >= TICKET_SIZE) {
        fprintf(stderr, "sp_handoff: ticket is %lu bytes, needs 1..%d\n",
                (unsigned long)tlen, TICKET_SIZE - 1);
        return 2;
    }

    /* Named mapping holding the sealed ticket text, rest zero. */
    HANDLE map = CreateFileMappingA(INVALID_HANDLE_VALUE, NULL, PAGE_READWRITE,
                                    0, TICKET_SIZE, name);
    if (!map) fail("CreateFileMapping", GetLastError());
    void *view = MapViewOfFile(map, FILE_MAP_ALL_ACCESS, 0, 0, TICKET_SIZE);
    if (!view) fail("MapViewOfFile", GetLastError());
    memset(view, 0, TICKET_SIZE);
    memcpy(view, ticket, tlen);

    /* The official launcher exports its own directory; not required by the
     * game in practice, but harmless and matches the real handoff. */
    SetEnvironmentVariableA("HESDK_LAUNCHER_DIR", workdir);

    char line[MAX_LINE];
    size_t used = 0;

    /* Quote the executable the way MSVCRT parses lpCommandLine. */
    {
        char keyarg[MAX_LINE];
        snprintf(keyarg, sizeof keyarg, "-Key=%s", key);
        const char *args[8 + 1];
        int nargs = 0;
        args[nargs++] = game;
        args[nargs++] = keyarg;
        args[nargs++] = "-ClickId=";
        for (int i = 6; i < argc && nargs < (int)(sizeof args / sizeof *args) - 1; i++)
            args[nargs++] = argv[i];
        for (int i = 0; i < nargs; i++) {
            size_t add = append_quoted(line + used, sizeof line - used, args[i]);
            if (!add || add > sizeof line - used) {
                fprintf(stderr, "sp_handoff: command line too long\n");
                return 2;
            }
            used += add;
        }
    }

    fprintf(stdout, "sp_handoff: mapping %s (%lu bytes)\n", name, (unsigned long)tlen);
    fprintf(stdout, "sp_handoff: %s\n", line);
    fflush(stdout);

    STARTUPINFOA si;
    PROCESS_INFORMATION pi;
    memset(&si, 0, sizeof si);
    si.cb = sizeof si;
    memset(&pi, 0, sizeof pi);

    if (!CreateProcessA(game, line, NULL, NULL, FALSE, 0, NULL, workdir, &si, &pi))
        fail("CreateProcess", GetLastError());

    fprintf(stdout, "sp_handoff: game started (pid %lu), holding mapping\n",
            (unsigned long)pi.dwProcessId);
    fflush(stdout);

    WaitForSingleObject(pi.hProcess, INFINITE);
    DWORD code = 0;
    GetExitCodeProcess(pi.hProcess, &code);
    fprintf(stdout, "sp_handoff: game exited (%lu)\n", (unsigned long)code);
    fflush(stdout);

    CloseHandle(pi.hThread);
    CloseHandle(pi.hProcess);
    UnmapViewOfFile(view);   /* only after the game is gone */
    CloseHandle(map);
    return 0;
}
