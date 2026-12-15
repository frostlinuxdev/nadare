# Install Nadare

Nadare comes as a Flatpak or as one file, an AppImage. The AppImage needs nothing installed in
the usual sense: you download the file, allow it to run once, and start it. Games are installed
from the **Store** inside Nadare.

Screenshots are from a fresh Linux Mint 22.3 Cinnamon install. GNOME (Ubuntu, Fedora) and KDE
look different, but the steps are the same.

## What you need

A Linux x86_64 desktop (Wayland or X11) and a working Vulkan driver (NVIDIA, or Mesa for AMD/Intel)
**including its 32-bit Vulkan support**. The AppImage also needs `glibc` 2.35 or newer (Ubuntu 22.04+,
Debian 12+, Fedora 36+, current Arch); the Flatpak brings its own runtime. There are no `.deb` or RPM
packages.

Nothing else is needed on most systems: Nadare downloads its own Proton runner and runs every game in
the Steam Runtime, which brings the other 32-bit libraries with it. The first game you start
downloads that runtime once (a few hundred MB). On Ubuntu 24.04 and newer, Nadare asks once for a
permission the runtime needs (one password prompt). The AppImage bundles the GL loader and the Qt
X11 platform libraries it needs. A Secret Service keyring (GNOME Keyring or KWallet) is optional and
only used for *Remember me*. If a banner says a 32-bit graphics package or system libraries are
missing, press **Install** on it.

Tested on NVIDIA + CachyOS and on AMD (RX 7900 XTX, Mesa, Debian 13); the AppImage starts on
Ubuntu 22.04 and 24.04, Debian 12, Fedora 44, Arch and Mint 22.1. Real game runs on Intel GPUs are
not verified yet.

## Flatpak (including Bazzite / Bazaar)

The Flatpak comes from our own signed repository at `https://flatpak.nadare.app/`, not from
Flathub. Anything else claiming to be the Nadare Flatpak is not ours.

1. Download [nadare.flatpakref](https://flatpak.nadare.app/nadare.flatpakref) and open it.
   Linux Mint's Software Manager and GNOME Software install it from there. Or in a terminal:

   ```sh
   flatpak install --user https://flatpak.nadare.app/nadare.flatpakref
   ```

2. Start **Nadare** from your app menu. If the graphics banner offers **Install**,
   press it to install the matching 64-bit driver from Flathub, then restart Nadare.

On **Bazzite**, Bazaar cannot add a repository from a `.flatpakref`. Download
[nadare.flatpak](https://flatpak.nadare.app/nadare.flatpak) and open it instead; updates still
come from our repository.

The Flatpak uses `~/Games`, folders on other drives, and Nadare's own folder, not your whole
home folder. If you already use the AppImage, Settings → **Move to the Flatpak…** moves your
games and settings once.

The steps below install the AppImage.

## 1. Download

Get `Nadare-<version>-x86_64.AppImage` from the
[latest release](https://github.com/frostlinuxdev/nadare/releases/latest). It lands in your
**Downloads** folder.

![The downloaded AppImage in the Downloads folder](images/install/01-downloads.webp)

**Double-clicking it now does nothing at all**, with no error. Linux does not let a downloaded
file run until you allow it. Pick one of the three ways below.

## 2a. No terminal: Gear Lever (recommended)

[Gear Lever](https://flathub.org/apps/it.mijorus.gearlever) is a free app that opens AppImages
and adds them to your app menu.

1. Open your **Software Manager** (or GNOME Software / Discover), search for **Gear Lever** and
   press **Install**. On a system that has no Flatpak apps yet this is a large first download
   (about 1.1 GB on Mint 22.3), because it brings the shared GNOME runtime with it.

   ![Gear Lever in Linux Mint's Software Manager](images/install/04-gearlever.webp)

2. Double-click the Nadare AppImage. Gear Lever opens it.

   ![Gear Lever showing Nadare with Launch and Move to the app menu](images/install/05-gearlever-open.webp)

3. Press **Move to the app menu**. Nadare is now in your menu like any other app, and the file
   is moved out of Downloads into Gear Lever's folder.

   ![Nadare in the Mint menu](images/install/06-app-menu.webp)

Gear Lever comes from Flathub. Linux Mint has Flathub ready out of the box; on other distros
(Ubuntu, for one) you may need to set it up first ([flathub.org/setup](https://flathub.org/setup)),
or use one of the other two ways.

## 2b. No terminal, no extra app: allow it to run

1. Right-click the AppImage → **Properties** → **Permissions**.
2. Tick **Allow executing file as program** (the wording differs a little on GNOME and KDE).

   ![The Permissions tab with Allow executing file as program ticked](images/install/02-permissions.webp)

3. Close the window and double-click the AppImage.

This starts Nadare, but does not add it to your menu.

## 2c. Terminal: one line

```sh
chmod +x ~/Downloads/Nadare-*-x86_64.AppImage && ~/Downloads/Nadare-*-x86_64.AppImage
```

## 3. Install a game

Nadare opens on the **Store**. Pick a game, choose where to install it and press **Install**.
Games that need a login ask for it on their page.

![The Nadare Store](images/install/03-store.webp)

## Check the download (optional)

Releases from 0.1.0b22 on are signed. If you want to make sure the file is the one we built,
download the `.asc` file next to it on the release page and run:

```sh
gpg --verify Nadare-*-x86_64.AppImage.asc Nadare-*-x86_64.AppImage
```

It must say **Good signature from "Nadare release signing"** with the key
`0F53 6F24 4C48 1212 A309  5B52 1E05 855E 99D9 18D5`. You need the key once:
[nadare-release-signing.asc](../packaging/signing/nadare-release-signing.asc)
(`gpg --import nadare-release-signing.asc`). gpg also prints a warning that the key is not
certified with a trusted signature; that is normal for a key you imported yourself.

## Something does not work?

- **Nothing happens when you double-click:** the file is not allowed to run yet; use 2a, 2b or 2c.
- **It starts and closes at once, or says something is missing:** run
  `~/Downloads/Nadare-*-x86_64.AppImage doctor` in a terminal; it prints what is missing and how
  to fix it. See also [Troubleshooting](TROUBLESHOOTING.md).
- **No FUSE** (containers, some hardened systems): add `--appimage-extract-and-run`.
