# Sandbox

The Sandbox runs a game with your real home folder hidden from it. It was called "Secure mode"
before b21; the name changed because it does not make a game secure, it limits what the game can
read (see "What it does not do"). It is on by default for every game that offers it, except Chaos
Zero Nightmare, which is off until you switch it on. Every game that runs a publisher's
launcher (NIKKE, NTE, the GFL2 Haoplay launcher) and every game Nadare downloads itself (the
direct games) offers it, as a switch on the game's page and as "Sandbox" under Settings, Game
options; Chaos Zero Nightmare offers it too, off by default. Steam does
not yet. It needs `bubblewrap`
(the `bwrap` command); `nadare doctor` says whether it is installed. The setting is stored as
`secure_mode` in the profile (the old key, so nothing has to be migrated).

## On by default

A game you never set it for (no `secure_mode` in its profile) plays in the Sandbox, unless its
kind is off by default (Chaos Zero Nightmare). Turning the
switch off saves `secure_mode: false` and that game stays off. When the Sandbox is on only by
default and cannot run on this computer (no bubblewrap yet, or bubblewrap blocked), the game
still starts, without the Sandbox, and the game's log says why; the page then shows no "SANDBOX"
pill. When you turned it on yourself, those situations stop the launch with that message instead,
so you are never unprotected without being told.

A game whose folder is too broad to hide your home from (the home folder itself, a folder holding
it, a whole drive) never starts unsandboxed, whether the Sandbox is on by default or switched on:
the launch stops and says to move the game into a library or turn the Sandbox off for that game.
NIKKE's launcher and game live inside its Wine prefix, so the Sandbox opens only that prefix.

## Why

A Windows program under Wine can read the whole Linux home through the `Z:` drive or the
`\\?\unix\` path. Taking `Z:` away does not help: Proton puts it back on every launch, and the
unix path ignores drive letters. A mount namespace does work (measured, issue #804): the home is
replaced by an empty folder on disk, emptied and removed after each run, and only what the game
needs is put back. Because the hidden home and hidden drives are folders on disk rather than in
memory, the free space the game sees is the real disk's (and for a game stored under `/mnt`,
`/media`, or `/run/media`, that drive's own disk when writable); `/tmp` and the session runtime
stay in memory.

## What the game still sees

- its own Wine prefix and game folder (read and write), and the Proton runner (read only)
- for Chaos Zero Nightmare: the launcher stub and the one-time session file the launch hands the
  game (read only). Every process that launch starts (the stub, the game and WebView2) runs in
  the same Sandbox; its launch log is written inside the prefix so Nadare can still read it.
  With Sandbox on, a missing Visual C++ runtime needs Repair files before Play; its installer
  runs during Install or Repair, outside the Sandbox. QR sign-in uses Nadare's Python helper
  outside the Sandbox and does not start Wine
- the umu runtime (`~/.local/share/umu`, read only, with `umu.lock` and each existing runtime
  folder writable, and every top-level tool file and folder inside a runtime except `var` and
  `*_platform_*` overlaid read only). Because the umu root is read only, a game cannot create a
  new top-level runtime folder to match the AppArmor `srt-bwrap` pattern
  (`<umu>/*/pressure-vessel/libexec/steam-runtime-tools-0/srt-bwrap`); each existing runtime's
  `pressure-vessel` folder is a read-only mount point (cannot be written, renamed or replaced), and
  anything created deeper inside a runtime (`<rt>/x/pressure-vessel/...`, `<rt>/var/...`) has an
  extra path segment that `*` does not match. The runtime's platform files (`*_platform_*`) stay
  writable inside the Sandbox as before this change so pressure-vessel can hard-link `var` into
  them and lock `.ref`. A runtime folder itself is still writable, so a game could add new
  top-level files there or replace the `umu` link inside it. Every umu launch therefore checks
  each runtime folder first (#2094): `umu` must be absent or umu's own link to
  `_v2-entry-point`, and no top-level name may be missing from the folder's `mtree.txt.gz` (umu
  replaces a runtime folder whole, so a real one never has extra names). Otherwise the launch
  stops and asks you to remove the runtime in Settings > Disk space. The platform folder's files
  are checked too (#2099): every launch in the Sandbox marks them unchecked, and the next launch
  outside it verifies each file against the platform's `usr-mtree.txt.gz`, whose own hash is in
  the read-only `mtree.txt.gz` (no unlisted files, same sha256, same links; about 1-3 s). A
  launch outside the Sandbox while a sandboxed game is still running is not protected by
  this. Nadare also only starts
  `srt-bwrap` copies it recorded the first time you used the Sandbox, so a newer one a game planted
  is ignored; if umu later replaces its runtime, delete
  `~/.local/state/nadare/sandbox-runtime.json` to record the new one. The Sandbox also binds a
  cache folder of its own
  (`~/.cache/nadare/sandbox-cache`), where each game has its own `mesa`, `nvidia` and
  `vkd3d` folders under `shader-cache/games/<profile>/`. A game can write its own three and only
  read the others'; in the Flatpak it does not see the others' at all. The locales Nadare compiled for the Steam Runtime
  (`~/.cache/nadare/pv-locales`) are read-only too. By default Mesa uses up to 2 GiB per
  game and NVIDIA up to 4 GiB. Disk space shows old shared caches and leaves them alone.
  DXVK's cache stays in the game's prefix (`drive_c/users/<user>/AppData/Local/dxvk`)
- the display (X11 or Wayland) and sound (PulseAudio, PipeWire)
- its own temporary folder (`/tmp`) and its own process list. Of the host's `/tmp` it gets
  only the X11 socket folder (read only, so the display still connects) and the X authority
  file when that lives there
- the rest of the system, as today

## What it hides

- your home folder: `~/.ssh`, browser profiles, documents, `~/.config`, `~/.local/share`,
  `~/.local/state`, `~/.cache`, Nadare's own settings and logs, and other games' folders. In its
  place is a per-run empty folder on disk, emptied after each run, so its free space is the real
  disk's
- other drives: `/mnt`, `/media`, `/run/media` (likewise replaced by empty per-run folders on
  disk)
- the host's `/tmp` and the list of your other running programs and their command lines
- the session bus, the keyring and the ssh and gpg agent sockets

The game still runs umu, pressure-vessel and Wine inside its own namespace, so their
temporary trees (`/tmp/pressure-vessel-*`) and Wine's `.wine-UID` server directory are in the
same private `/tmp` and process list as the game: the server and the game always meet.

If one game cannot start with the private `/tmp` or process list, its profile can give back
that one thing without turning the Sandbox off for every game: `sandbox_host_tmp` or
`sandbox_share_pid` (see `CONFIG-ONLY-OPTIONS.md`).

## Extra paths for one game

A game that needs one more folder (a mods folder on another disk, say) can be given just that
folder, with the Sandbox still on. Each game's profile in the config file can hold four lists:

| Key | What the game gets |
|---|---|
| `sandbox_read_only` | each path, read only |
| `sandbox_bind` | each path, read and write |
| `sandbox_symlinks` | each `{"link": ..., "target": ...}` as a link inside the Sandbox |
| `sandbox_tmpfs` | each path as an empty private folder in memory, gone when the game stops |

```json
"sandbox_read_only": ["/mnt/games/mods"],
"sandbox_symlinks": [{"link": "/home/me/Mods", "target": "/mnt/games/mods"}]
```

These are checked lists, not bubblewrap options. Nadare checks every entry at each launch; an
entry that fails is left out, with one line in the game's log and in Nadare's log, and the game
still starts. Refused:

- a relative path (`~/` is fine), and any path with `..` in it
- a path to bind (read only or read and write) that does not exist
- a link where something already exists on this computer
- a link whose folder the game cannot write: a link may go in your home folder, the game's
  prefix or game folder, a `sandbox_tmpfs` folder or a `sandbox_bind` folder
- anything that would give back what the Sandbox hides: `/`, your home folder or a folder that
  holds it, all of `/mnt`, `/media` or `/run/media`, the session folder (`/run/user/<id>`: the
  session bus, the keyring and the agents), anything in `/proc`, `/sys` or `/dev`, Nadare's own
  settings, data, state and cache folders, and `~/.ssh`, `~/.gnupg`, `~/.pki` and
  `~/.local/share/keyrings`

A folder inside `/mnt` or `/media` is fine: that is what the lists are for. A path that is a link
on this computer is resolved first and checked again where it leads, so a link to your home
folder is refused too.

`nadare doctor` lists each Sandboxed game's extra paths and whether its launch uses each one.
In the Flatpak, read-only and writable paths are exposed to the game; links and private folders
are left out (Flatpak's sandbox has no way to make them).

## Sign-in buttons that open your browser

A game's "Sign in with Google" asks Wine to open a web link. The Steam Runtime normally passes it
to the Steam client or the desktop portal, both of which the Sandbox hides. Nadare stands in for
the Steam client's end: it reads the request from a private pipe and opens the link with your
system's `xdg-open`. Only plain `http://` and `https://` links are opened (never `file:` links
or `steam://run`), a link is size-limited, and the number and speed of links is capped. Nothing
extra needs installing. A sign-in that sends its result back through a custom link such as
`game://login` is not covered; a result sent to a local address such as `http://localhost:port`
is.

## In the Flatpak

Flatpak has its own sandbox, so the Flatpak version does not need bubblewrap. Nadare starts the
game with `flatpak-spawn --sandbox`: the game gets an empty home folder and no `/mnt`, and only
the folders it needs are exposed (the prefix, game folder and cache writable; the Proton runner
and files Nadare downloaded read only). The display, sound, GPU and a filtered session bus are
shared. The filtered bus reaches the desktop portals, so a "Sign in with Google" link opens in
your browser directly; Nadare's own link relay is not used there. The game stays in Nadare's
process namespace, so Stop still works and it exits when Nadare exits; its `/tmp` is the
Flatpak app's own, not the host's. `flatpak-spawn` cannot add the bubblewrap flags below to
that sub-sandbox, so the private `/tmp` and process list described here are the bubblewrap
Sandbox's. If `flatpak-spawn` is missing, `nadare doctor` says so.

## What it does not do

- It is not a full sandbox. X11 lets a program see and type into other windows, and the network
  and the GPU are shared. Wayland is safer than X11 here.
- It does not protect against kernel or graphics driver bugs.
- The game's own process list keeps other programs' command lines out of its `/proc`. In the
  Flatpak, which shares Nadare's process list so Stop can find the game, the game can read the
  command line of every program you run (`/proc/<pid>/cmdline` is public on Linux); if another
  program puts a secret in an argument, the game can read it there. Nadare itself passes a login
  token to Mongil that way, and only to Mongil. The game cannot read other programs' files or
  environment through `/proc`: reading `/proc/<pid>/root` and `environ` is denied (tested with a
  planted secret file).
- A publisher's installer (NIKKE, NTE, the Haoplay launcher) runs in the Sandbox too. Files Nadare downloads itself (the direct games) are written by Nadare, not by publisher code, so that step needs no Sandbox. A launcher that updates the game does so while it runs under Play, inside the Sandbox.
- Publisher anti-cheat may refuse to run, and a launcher may fail to update itself.
- Ubuntu 24.04 and newer restrict unprivileged user namespaces; bubblewrap may need an AppArmor
  allowance there (the same issue as `docs/TESTERS.md`).
