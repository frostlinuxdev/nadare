# Privacy

## The short version

- **No telemetry, no analytics, no crash reporting.** Nothing about you goes to the Nadare project. Servers see your IP address. Only `nadare.app` and its subdomains receive a User-Agent that names Nadare and its version.
- **At start, and at most every 6 hours,** Nadare asks the project host for an update check and a signed held-games list. It checks notices at startup and about every 15 minutes even in the tray, reusing cache validators and waiting an hour after failure. With the update check on, it may also download a newer recommended runner from GitHub.
- **Game version checks** from the library, a game page or Play can refresh after 15 minutes when update checks are enabled.
- **Opening a game page** fetches that game's public news and art from its publisher, when it has any. These requests are not affected by the update-check setting. News is cached for 15 minutes.
- **Everything else waits for you:** install, update, sign in, or an optional patch.
- **Your files stay on your machine.** Nadare collects no passwords, and tokens are never written in plain text.

Turn them off in *Settings → Nadare (all games)*: *Check for launcher and game updates* and *Show safety and service notices* (or `NADARE_RELEASES_API=""`). The update setting also covers the game file list a direct-download page reads for its update badge.

## What you do, and who is contacted

| You... | Nadare contacts | What goes there |
|---|---|---|
| start Nadare | the project host (its release page and index), normally at most every 6 hours except notices at startup and about every 15 minutes | latest-release metadata, notices, held-games files, installer hashes and the curated cover list. |
| check game versions | the project index or the game's publisher | requests for published file lists or version information. Library, game page and Play checks can refresh after 15 minutes. Other checks normally reuse results for 6 hours. |
| open a game page | that game's publisher (list below) | its public news or art, when it has any; the game's title or Steam app id. |
| install osu! | GitHub (`api.github.com`, `github.com` and its download hosts) | a request for the release list of `ppy/osu`, then the `osu.AppImage` it names. osu! then updates itself and talks to its own servers. |
| install or update a game | the publisher (below), plus Microsoft when needed: `go.microsoft.com` (WebView2) and `aka.ms` (Visual C++ 2015-2022 x64) | the game files, or the one component put into the game's prefix. |
| sign in | the publisher (see Signing in) | the account data the official launcher sends, including a device key for CZN and Mongil. |
| get a Proton, GE or DW runner, or let Nadare set up umu-run | GitHub Releases (`github.com` and its download hosts) | a pinned, checksummed build; also fetched in the background at start when the update check is on. |
| launch with umu-run for the first time | Valve (`repo.steampowered.com`) | umu-run's download of the Steam Runtime. |
| need cover art (first view, `fetch-art`, or a newer cover for a library game at start) | the project's curated list, then publisher pages, the Steam store and CDN (`store.steampowered.com`, `steamstatic.com`), SteamGridDB (`steamgriddb.com`, with your own API key) and AniList (`anilist.co`) | the game's title or Steam app id. |
| have games in the library | Apple's App Store lookup (`itunes.apple.com`) and its picture hosts (`mzstatic.com`), or `osu.ppy.sh` for osu!, about once a week | the lookup asks about every game Nadare knows, not only yours; then the icons of your games are downloaded. |
| start the Flatpak when a new release is out | `flatpak.nadare.app` | a request for one small file that names the newest Flatpak build. |
| install a missing Flatpak graphics driver | Flathub (`flathub.org`) | the usual Flatpak install requests. |
| apply an optional translation patch (Azur Promilia: CPDD or torikushiii) | the author's GitHub release page (`github.com`), and `api.nuget.org` for `d3dcompiler_47.dll` when the game has none in its files or cache | the tool, checked against the release's checksums; the DLL is about 2 MB, checked against a pinned size and SHA-256. |
| run `nadare doctor --tls` | `we-have-a-problem.com` | two test connections a correct certificate store must reject. |

Nadare runs a patch tool only after you agree, and without network access when the Sandbox can run here. A patch tool is closed-source software by someone else; Nadare does not vouch for it.

Links Nadare only opens in your browser when you click them — the community Discord (`discord.gg`, `discord.com`), publisher pages such as `azurpromilia.jp`, and Nadare's own site `nadare.app` (for example the Azur Promilia language guide) — are not requests by Nadare.

### Publisher hosts

- **Genshin Impact, Honkai: Star Rail, Honkai Impact 3rd, Zenless Zone Zero**: `hoyoverse.com`
- **Wuthering Waves, Punishing: Gray Raven**: `kurogame.com`, `kurogame.net`, `kurogames.com`, `kurogames.net`
- **Arknights: Endfield**: `gryphline.com`
- **Neverness to Everness**: `perfectworld.com`
- **Tower of Fantasy**: `wmupd.com` (game files and the publisher's installer), `toweroffantasy-global.com`
- **Girls' Frontline 2**: `sunborngame.com` (Darkwinter), `haoplay.com` (Haoplay)
- **Aether Gazer**: `yongshigame.com`, `aethergazer.com`
- **Brown Dust 2**: `pmang.cloud`, `browndust2.com`
- **Mongil: Star Dive**: `netmarble.com`
- **Reverse: 1999**: `sl916.com`, `bluepoch.com`
- **Duet Night Abyss**: `dna-panstudio.com`
- **Strinova**: `strinova.com`
- **Snowbreak: Containment Zone**: `amazingseasuncdn.com`, `amazingseasun.com`
- **Blue Protocol: Star Resonance**: `playbpsr.com`
- **Chaos Zero Nightmare**: `onstove.com`
- **osu!**: `ppy.sh` (osu! itself, after launch; Nadare only downloads the AppImage from GitHub)
- **Heaven Burns Red (EN), Azur Promilia (JP), Arknights, Stella Sora**: `yo-star.com`, `arknights.global`, `stellasora.global`; `jimi-global.com` (Azur Promilia's cover picture)
- **NIKKE**: `nikke-en.com`, `playerinfinite.com`, `jupiterlauncher.com`
- **Silver Palace**: `elementagames.com`, `silverpalacegame.com` (the publisher's CDN: Nadare downloads the game files from there)

Nadare does not read other launchers' cookies or saved logins.

## Signing in

- Nadare collects no passwords. The one-click window (today Mongil, through Netmarble) shows the publisher's own page, so your password goes to them. A sign-in that moves to your browser comes back over `127.0.0.1`; the browser may ask to allow that.
- The window needs a web engine; where the system has none (Steam Deck, the Flatpak), Nadare offers to download one once from the project's GitHub release, pinned and checksummed.
- CZN's sign-in shows a QR code you scan with the STOVE mobile app.
- **Remember me** keeps a per-profile token in the system keyring (`nadare-launcher`, `token:<profile>`) when `keyring` and a backend exist. There is no plaintext fallback: without a usable keyring the token stays in memory for the session, and `NADARE_NO_KEYRING=1` turns remembering off.
- CZN's refresh token is keyring-only; `czn_auth.json` holds non-secret state, and `session.json` is `0600`, next to the stub, and removed when the game exits. See [docs/ACCOUNT-SAFETY.md](ACCOUNT-SAFETY.md).
- Tokens never reach the log — `core/events.py` masks them before the log file, the CLI or the GUI — and are never written to `config.json`.

## Sandbox

The Sandbox (*Settings → Game options*, or a switch on the game page) hides your real home folder and the usual drive folders (`/mnt`, `/media`) from the game. It is on by default for every game that offers it, except Chaos Zero Nightmare, Azur Promilia, Heaven Burns Red, Stella Sora and Zenless Zone Zero, which stay off until you switch it on.

It is not a network firewall: a game in the Sandbox still talks to its publisher as usual. Only a patch tool, which needs no network, runs with networking off.

If the Sandbox cannot run here (no `bubblewrap`, or it is blocked), a game that was on by default still starts without it and says so in its log; a game you switched on yourself stops instead. `nadare doctor` says whether it works.

## Files on your machine

Nadare follows the XDG base directories, under `nadare` (an unstable build uses `nadare-unstable`):

| Path | Contents |
|---|---|
| `~/.config/nadare/config.json` | Profiles and settings. Never tokens. |
| `~/.local/share/nadare/profiles/<name>/` | Game trees, Wine/Proton prefixes, the CZN stub and its session file. |
| `~/.local/share/nadare/runners/` | Downloaded Proton/GE/DW runners. |
| `~/.local/share/nadare/covers/` | Cover art for your games. |
| `~/.local/state/nadare/logs/` | Rotating log, with secrets masked. |
| `~/.local/state/nadare/` | Update receipts, run and install locks, safety-check results. |
| `~/.cache/nadare/` | Downloads and scratch data, the news cache. |

`XDG_DATA_HOME`, `XDG_CONFIG_HOME`, `XDG_STATE_HOME` and `XDG_CACHE_HOME` are respected; nothing is hard-coded to `~`. A Steam shortcut you ask Nadare to make is written into Steam's own userdata folder.

## Deleting your data

```sh
rm -rf ~/.local/share/nadare ~/.config/nadare ~/.local/state/nadare ~/.cache/nadare
```

Clear keyring tokens with `secret-tool clear service nadare-launcher token:<profile>`, or remove the `nadare-launcher` service in your credential manager. Current versions never read or write `~/.config/nadare/secrets.json`; a leftover copy from an older beta can be deleted.

Game files installed by a tool (such as the CZN game tree) belong to that tool; see Uninstall in [README.md](../README.md).

## Reporting

Never attach tokens, QR codes, `secrets.json`, `session.json`, raw sign-in traffic or full logs to an issue. Read [SECURITY.md](../.github/SECURITY.md) first.
