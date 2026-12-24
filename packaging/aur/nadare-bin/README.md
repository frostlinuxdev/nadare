# Install Nadare with paru

If you are not sure which version to pick, use the
[Flatpak](../../../README.md#install) instead.

The recipe lives in Nadare's GitHub repository. It downloads the release AppImage,
checks its SHA-256 digest and unpacks it under `/opt/nadare`. The package installs a
desktop entry and `/usr/bin/nadare`. You can use it without FUSE.

## With paru (updates with your system)

[paru](https://github.com/Morganamilo/paru) can build the recipe straight from this
repository. Add this to `~/.config/paru/paru.conf` once:

```ini
Include = /etc/paru.conf

[nadare]
Url = https://github.com/frostlinuxdev/nadare
Path = packaging/aur
```

The `Include` line keeps your system's paru settings: without it, paru ignores
`/etc/paru.conf` as soon as you have your own file. If you already have a
`~/.config/paru/paru.conf`, keep what is in it and add only the `[nadare]` part at the end.

Then install it:

```sh
paru -Sy --pkgbuilds nadare-bin
```

A normal `paru -Syu` updates Nadare from then on. Close Nadare first. The recipe is
updated shortly after each release, so a new version can appear in Nadare's notice
a little earlier than in paru.

To remove it, run `sudo pacman -R nadare-bin` and delete the `[nadare]` part from
`~/.config/paru/paru.conf`. Your games and Nadare settings stay.

## With makepkg (you update it yourself)

This needs no paru and no settings.

1. Install the build tools with `sudo pacman -S --needed base-devel`.
2. Download the [repository ZIP](https://github.com/frostlinuxdev/nadare/archive/refs/heads/main.zip)
   and extract it. Open a terminal in `nadare-main/packaging/aur/nadare-bin/`.
   If you already have a checkout, use that folder in the checkout.
3. Review `PKGBUILD`, including its source and checksum. Run the following as your
   regular user and approve the dependency and installation prompts.

   ```sh
   makepkg -si
   ```

4. Start Nadare from the applications menu or run `nadare`.

### Update

When Nadare reports a new release, choose **Open PKGBUILD**. Download a fresh copy
of the folder as above, or update your checkout. Check that `pkgver` matches the
version in the notice and review the changes. Close Nadare and run `makepkg -si`
again in the updated folder.

This package has no AUR entry. Without paru, Nadare shows the notice and you build the
new version yourself. Running `pacman -Syu` alone will not fetch new versions of
`nadare-bin`.
