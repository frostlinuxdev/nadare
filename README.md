<p align="center">
  <img src="packaging/nadare.svg" width="96" alt="Nadare">
</p>

<h1 align="center">Nadare</h1>

<p align="center">
  <b>An open-source Linux launcher for anime games.</b><br>
  Pick a game, press Install, press Play.
</p>

<p align="center">
  <a href="https://nadare.app/download/"><img src="https://img.shields.io/badge/Download-nadare.app-3b82f6?style=for-the-badge" alt="Download"></a>
  <a href="https://github.com/frostlinuxdev/nadare/releases/latest"><img src="https://img.shields.io/github/v/release/frostlinuxdev/nadare?include_prereleases&style=for-the-badge&label=release" alt="Latest release"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0-blue?style=for-the-badge" alt="GPL-3.0"></a>
</p>

![The Nadare Store](docs/screenshots/store.webp)

## Features

- **About 30 games in one place:** Genshin Impact, Honkai: Star Rail, Zenless Zone Zero, Wuthering Waves,
  Arknights: Endfield, NIKKE, Punishing: Gray Raven, Brown Dust 2, Chaos Zero Nightmare and more.
- **Straight from the publisher:** games download from the official servers and stay up to date.
- **No setup:** Nadare brings its own Proton runner and runs each game in the Steam Runtime.
- **Get new versions early:** predownload an update before it opens, in Genshin Impact, Honkai: Star Rail,
  Zenless Zone Zero, Honkai Impact 3rd, Wuthering Waves, Punishing: Gray Raven and Neverness to Everness.
- **Smaller updates:** when a publisher offers a patch, Nadare downloads that instead of the full files.
- **FPS overlay:** with MangoHud installed, turn it on per game, from a plain FPS counter to full details.
- **Sandboxed by default:** games cannot see your home folder, other drives or your keyring.
- **Sign-ins built in** for games that need them (QR, one-time codes, the game's terms).
- **Game news, repair, file checks and one-click bug reports** on every game's page.

![A game's page: Play, tools and the game's news](docs/screenshots/game-page.webp)

<details>
<summary><b>More screenshots</b></summary>

![More of the Store](docs/screenshots/store-2.webp)

<table>
  <tr>
    <td><img src="docs/screenshots/czn.webp" alt="Chaos Zero Nightmare: sign-in, install and the game's news"></td>
    <td><img src="docs/screenshots/silver-palace.webp" alt="Silver Palace: start without the launcher, graphics API"></td>
  </tr>
  <tr>
    <td><img src="docs/screenshots/wuthering-waves.webp" alt="Wuthering Waves"></td>
    <td><img src="docs/screenshots/genshin.webp" alt="Genshin Impact"></td>
  </tr>
</table>
</details>

## Install

| | How | Updates |
|---|---|---|
| **Flatpak** (recommended) | Open **[nadare.flatpakref](https://flatpak.nadare.app/nadare.flatpakref)** in your software centre. Bazzite / Bazaar: **[nadare.flatpak](https://flatpak.nadare.app/nadare.flatpak)** | Your software centre |
| **AppImage** | Download from the [latest release](https://github.com/frostlinuxdev/nadare/releases/latest), allow it to run, open it | Nadare updates itself |

Pick one. Terminal: `flatpak install --user https://flatpak.nadare.app/nadare.flatpakref`.
Step by step with pictures, requirements and checksums: **[docs/INSTALL.md](docs/INSTALL.md)**.

You need an x86_64 Linux desktop and a working Vulkan driver with 32-bit support. Everything
else comes with Nadare.

> [!WARNING]
> **Beta, unofficial, use at your own risk.** Nadare is not affiliated with any game publisher.
> It talks to game servers in place of the official launcher, which may break a game's Terms
> of Service. Use an account you can afford to lose. See [Safety](#safety).

## Supported games

**Verified** = installed through Nadare and played past the title screen.
**Experimental** = covered by tests, not yet played end to end.

| Tier | Games |
|---|---|
| Verified | Genshin Impact, Honkai: Star Rail, Zenless Zone Zero, Honkai Impact 3rd, Wuthering Waves, Punishing: Gray Raven, Arknights, Arknights: Endfield, NIKKE, Chaos Zero Nightmare, Brown Dust 2, Aether Gazer, Stella Sora, Girls' Frontline 2 (Darkwinter and Haoplay builds), Neverness to Everness, Mongil: Star Dive, Duet Night Abyss, Reverse: 1999, Azur Promilia (JP), Petit Planet, Silver Palace, osu! |
| Verified, through Steam | Epic Seven, Umamusume: Pretty Derby, Blue Archive |
| Experimental | Snowbreak: Containment Zone, Tower of Fantasy, Blue Protocol: Star Resonance, Heaven Burns Red (EN) |

How to install and play each one: **[nadare.app/games](https://nadare.app/games/)**. Technical details: [docs/CATALOG.md](docs/CATALOG.md).

## Safety

- Nadare **never touches anti-cheat** and changes nothing inside a game.
- No game files, credentials or secrets ship with Nadare. Sign-ins use **your own account**.
- **Only scan a QR code your own Nadare window shows you.**
- Get Nadare only from this repository or [nadare.app](https://nadare.app/), and never post
  tokens, QR codes or full logs in an issue.

More: [SECURITY.md](.github/SECURITY.md), [PRIVACY.md](docs/PRIVACY.md), [docs/ACCOUNT-SAFETY.md](docs/ACCOUNT-SAFETY.md).

## Help

- Something wrong? Run `nadare doctor` (see below) and read [Troubleshooting](docs/TROUBLESHOOTING.md).
- Found a bug? On the game's page press **Report a problem**, then
  [open an issue](https://github.com/frostlinuxdev/nadare/issues) with that report (tokens are masked).
- New here? The [tester guide](docs/TESTERS.md).

<details>
<summary><b>Command line</b></summary>

The GUI is the product; the command line is what shortcuts and scripts call. In the Flatpak use
`flatpak run io.github.frostlinuxdev.Nadare <command>`, from source `.venv/bin/nadare <command>`.

```sh
Nadare-*.AppImage launch -p <profile>  # what every desktop and Steam shortcut runs
Nadare-*.AppImage doctor               # check this machine
Nadare-*.AppImage report               # a redacted support report
Nadare-*.AppImage list                 # profiles
```

`install`, `update`, `repair`, `stop` and `verify` work the same way. `nadare --help` lists the rest.
Running from source: [docs/SOURCE-INSTALL.md](docs/SOURCE-INSTALL.md).
</details>

<details>
<summary><b>Project documents</b></summary>

[Tester guide](docs/TESTERS.md) · [Troubleshooting](docs/TROUBLESHOOTING.md) ·
[Source install](docs/SOURCE-INSTALL.md) · [Catalog](docs/CATALOG.md) ·
[Adding a backend](docs/BACKENDS.md) · [Coming-soon feed](docs/UPCOMING.md) ·
[Architecture](docs/ARCHITECTURE.md) · [Contributing](.github/CONTRIBUTING.md) ·
[How the code was made](docs/AI.md)
</details>

## License

[GPL-3.0-only](LICENSE). `src/nadare/backends/czn/auth.py` derives from a GPL-3.0-only project:
keep its header. Game names, trademarks and artwork belong to their owners.

Nadare builds on **czn-linux** (the native STOVE path for Chaos Zero Nightmare) and **lepton-fgo**.
