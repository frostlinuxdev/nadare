# Build nadare-bin on Arch Linux

The recipe lives in Nadare's GitHub repository. It downloads the release AppImage,
checks its SHA-256 digest and unpacks it under `/opt/nadare`. The package installs a
desktop entry and `/usr/bin/nadare`. You can use it without FUSE.

## Install

1. Install the Arch build tools with `sudo pacman -S --needed base-devel`.
2. Download the [repository ZIP](https://github.com/frostlinuxdev/nadare/archive/refs/heads/main.zip)
   and extract it. Open a terminal in `nadare-main/packaging/aur/nadare-bin/`.
   If you already have a checkout, use that folder in the checkout.
3. Review `PKGBUILD`, including its source and checksum. Run the following as your
   regular user and approve the dependency and installation prompts.

   ```sh
   makepkg -si
   ```

4. Start Nadare from the applications menu or run `nadare`.

## Update

When Nadare reports a new release, choose **Open PKGBUILD**. Download a fresh copy
of the folder as above, or update your checkout. Check that `pkgver` matches the
version in the notice and review the changes. Close Nadare and run `makepkg -si`
again in the updated folder.

This package has no AUR entry. Nadare shows the notice, and pacman installs the
package you build. Running `pacman -Syu` alone will not fetch new versions of
`nadare-bin`.
