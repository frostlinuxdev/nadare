# Packaging and release channels

Published artifacts use one version string, `0.1.0bN` from `pyproject.toml` (mirrored in
`src/nadare/__init__.py`). Git tag `v<version>`, AppImage
`Nadare-<version>-x86_64.AppImage`, checksums in `SHA256SUMS` next to it. See
[CONTRIBUTING.md](../.github/CONTRIBUTING.md#release-artifacts-and-versioning).

## Channels

| Channel | Artifact | Built by | Updates owned by |
| --- | --- | --- | --- |
| AppImage | `Nadare-<version>-x86_64.AppImage` (signed) + `.zsync` + `SHA256SUMS` + detached `.asc` signatures | `scripts/build_appimage.sh`, signed with `scripts/sign_appimage.py`, uploaded to the GitHub release | Nadare's in-app update check; AppImageUpdate-based tools read the embedded update information |
| Flatpak | signed Flatpak repository + `.flatpakref` + single-file `.flatpak` bundle | `packaging/flatpak/stage_repo.py` (stages the AppImage's files), `build_repo.sh` (export, sign, bundle), `upload.sh` | Flatpak (`flatpak update`); runtimes come from Flathub |
| Arch `nadare-bin` (no AUR entry) | the release AppImage unpacked into `/opt/nadare` | [Build instructions](../packaging/aur/nadare-bin/README.md) | local rebuild with `makepkg -si` |
| Source | this checkout | `docs/SOURCE-INSTALL.md` | the user's own `git pull` |

## AppImage signing and update information

From 0.1.0b22 on, release AppImages are signed with the Nadare release key:

- fingerprint `0F53 6F24 4C48 1212 A309  5B52 1E05 855E 99D9 18D5` (Ed25519, sign only), public key in
  [`packaging/signing/nadare-release-signing.asc`](../packaging/signing/nadare-release-signing.asc);
- the private key is kept on one offline-backed-up signing machine, never in CI or the build
  container. It is a different key from the Flatpak repository key.

Each release carries:

| File | What |
| --- | --- |
| `Nadare-<version>-x86_64.AppImage` | the AppImage, with an embedded signature (`.sha256_sig`, `.sig_key`) and update information (`.upd_info`: `gh-releases-zsync\|frostlinuxdev\|nadare\|latest\|Nadare-*-x86_64.AppImage.zsync`) |
| `Nadare-<version>-x86_64.AppImage.zsync` | block checksums, so an updater downloads only the changed parts |
| `SHA256SUMS` | sha256 of the AppImage and the `.zsync` |
| `*.asc` | detached signatures of the AppImage and of `SHA256SUMS` |

How a release is made: `scripts/build_appimage.sh` runs with `NADARE_UPDATE_INFO` set and
without any key. The unsigned image goes through the distro tests. It is then signed on the
signing machine with `scripts/sign_appimage.py sign`, which changes only the two signature
sections; `sign_appimage.py same-content UNSIGNED SIGNED` proves that, so the tested image is
the shipped image. The `.zsync`, `SHA256SUMS` and the detached signatures are made from the signed
file. The embedded signature follows `appimagetool --sign`: a text-mode detached signature of the
hex SHA-256 of the file with both signature sections read as zeros, which is what AppImageUpdate
checks.

To check a download yourself:

```sh
gpg --import nadare-release-signing.asc        # once
gpg --verify Nadare-<version>-x86_64.AppImage.asc Nadare-<version>-x86_64.AppImage
python3 scripts/sign_appimage.py verify Nadare-<version>-x86_64.AppImage \
    --fingerprint 0F536F244C481212A3095B521E05855E99D918D5
```

There is no published RPM recipe in this tree. Anything that maps the version
for RPM uses the `0.1.0~bN` spelling (hyphens are illegal in `Version`).

## Package update notices

Distro packages with their own update service set `NADARE_MANAGED_UPDATES=1` to skip
Nadare's release check and self-update.

The Flatpak sets it too and never updates itself, but it does say when a new version is ready:
the release check found one, and the repository's newest build is not the one that runs
(`core/flatpakupdate.py`). The button then points to the software store, with the `flatpak update` command to copy. A copy from
another repository (any branch other than `master`) shows nothing.

The local Arch wrapper sets `NADARE_MANAGED_UPDATES=pkgbuild`. Nadare checks for
new versions and links to the recipe so the user can rebuild. It leaves installed
files under pacman's control.

## What each build must contain

- The PyInstaller onedir bundle, including `src/nadare/assets/7zzs` (run
  `scripts/fetch_7zip.sh` first; the spec embeds whatever is in `assets/`). That script builds
  7-Zip from its pinned source **without the RAR code** (unRAR's licence is non-free) and needs
  `make` and `g++`; the build is reproducible and `core/sevenzip.py` pins the result.
- `LICENSE` under the package's licence directory.
- The desktop file, icon and (Flatpak/AppImage) the AppStream metainfo.

## SBOM and build provenance

Each release asset can carry two JSON files that describe it, both written by local
scripts from what the build already knows (no network):

```sh
python packaging/sbom.py dist/Nadare-<version>-x86_64.AppImage \
    --out dist/Nadare-<version>-x86_64.AppImage.cdx.json
python packaging/provenance.py dist/Nadare-<version>-x86_64.AppImage \
    --commit "$(git rev-parse HEAD)" --command "scripts/build_appimage.sh" \
    --out dist/Nadare-<version>-x86_64.AppImage.intoto.json
```

`packaging/sbom.py` writes a CycloneDX 1.6 SBOM: the asset and its SHA-256, Nadare's
version and licence, the pinned Python requirements with their hashes, and the bundled
native libraries that `scripts/collect_licences.py` finds. `packaging/provenance.py`
writes an unsigned in-toto v1 statement with the SLSA provenance v1 predicate: the asset
digest, the source commit, the builder `nadare-release-scripts` and the build command line.
Both outputs are deterministic; set `SOURCE_DATE_EPOCH` to pin their timestamps. Signing,
attaching the files to the release and naming them in `SHA256SUMS` is the release
scripts' job.

Pass the actual build command with `--command`; omitting it records an empty command.
Use `--requirements` for the hashed requirements used by that build and `--internal`
for its bundle directory (for example, `build/flatpak-root/files/lib/nadare/_internal`
for a staged Flatpak). The default bundle directory is `AppDir/usr/bin/_internal`
relative to the working directory; if it is absent, no native libraries are listed.
Requirement hashes describe the locked distribution archives, including conditional
requirements; they do not prove which wheel was installed in the asset.

## Maintainer timers

Runner recommendations are also maintainer data: a signed `runners.json` in the index can move
the tested pin without a Nadare release. See [RUNNER-INDEX.md](RUNNER-INDEX.md).

`packaging/systemd/nadare-index-refresh.{service,timer}` and
`nadare-pin-publisher.{service,timer}` are maintainer jobs, not part of any package. They
are installed by hand, as **system** units that run as the checkout owner (`User=` in the
unit), and they read their configuration from an environment file outside the repository
(mode 600). A `systemctl --user` unit cannot read such a file, so they are not user units.
The templates leave `User=` commented out because the account name is site-specific; set
it before installing. `%h` then expands to that account's home (without `User=`, a system
unit gets root's home), so the paths in the unit must point at the checkout owner's.

Both services are sandboxed: `NoNewPrivileges=`, `PrivateTmp=`, `ProtectSystem=strict`
and `ProtectHome=read-only`, with `ReadWritePaths=` listing everything the job writes
(the index checkout, the canary or pin state). If a path in a unit changes, change its
`ReadWritePaths=` entry too, or the job cannot write there. The first `git push` has to be
done by hand: with a read-only home, ssh cannot add a new host key to `~/.ssh/known_hosts`.
See [ARCHIVE-PINS.md](ARCHIVE-PINS.md) for the pin job.

The refresh script is a source-checkout job (it imports `scripts/*.py` and
`src/nadare`), which is why it is not part of the regular AppImage install.

## Release checks

- CI (`ci.yml`) runs the unit suite on every push to `master`/`main` and on every pull request. Weekly (or by hand) it also rebuilds
  the committed CZN PCSDK stub (the Go build) in a pinned container
  and compares it with the committed binary, and audits the lock with `pip-audit`.
  Those two jobs need a container engine or the network and have not run in CI yet.
- Flatpak: `.github/workflows/flatpak-manifest.yml` (also `.forgejo/workflows/flatpak-manifest.yml`)
  runs when packaging files change and weekly. It checks the manifest's internal consistency (the
  files it installs exist, the app id matches the metainfo, desktop entry, `stage_repo.py` and
  `build_repo.sh`), parses the manifest with
  `flatpak-builder --show-manifest`, and validates the metainfo with `appstreamcli validate --no-net`.
  It is a separate workflow so no pull request that touches nothing in `packaging/` waits for it.
- In-place updates: after building the release AppImage, record its hash in the index with
  `python scripts/release_hash.py <nadare-index checkout> <version> dist/Nadare-<version>-x86_64.AppImage`
  and push the index (`app/releases.json`). Nadare requires that index hash before downloading
  the update. It also checks the release's `SHA256SUMS` when available and refuses
  the update if the hashes disagree.
- Before publishing, the AppImage must pass `scripts/test_appimage.sh` in a
  throwaway distrobox and `appstreamcli validate` on the metainfo.
- Third-party licence texts are written by the AppImage build to
  `usr/share/licenses/nadare/third-party/THIRD-PARTY-NOTICES.txt`, together with each
  bundled package's licence texts (Python wheels from their metadata, system libraries
  from the build distro's `/usr/share/doc/<pkg>/copyright` found via `dpkg -S`, and the
  bundled 7-Zip and Inter font texts from `src/nadare/assets/`). The
  notice also points at the Qt LGPL source. The Flatpak build is deferred and does not
  do this yet (#587).

## Our own Flatpak repository

Until Nadare is on Flathub, a signed repository of our own carries it (`packaging/flatpak/`):

```sh
# Expected inputs come from the intended source cut, never from the AppDir marker.
EXPECTED_VERSION=<release-version>
EXPECTED_COMMIT=$(git rev-parse HEAD)
EXPECTED_LOCK_SHA256=$(sha256sum uv.lock | cut -d' ' -f1)
scripts/build_appimage.sh                     # produces AppDir/ and build-identity.json
python3 packaging/flatpak/stage_repo.py --appdir AppDir --out build/flatpak-root \
  --expected-version "$EXPECTED_VERSION" --expected-commit "$EXPECTED_COMMIT" \
  --expected-lock-sha256 "$EXPECTED_LOCK_SHA256"
NADARE_FLATPAK_URL=https://<repo address>/ NADARE_FLATPAK_KEY=<key fingerprint> \
  packaging/flatpak/build_repo.sh build/flatpak-root build/flatpak-repo
```

The AppImage build checks that the selected interpreter imports Nadare from this source
checkout, that source/project/installed versions agree, and that installed runtime and build
packages (including transitive dependencies and platform markers) match `uv.lock`. These checks
also apply when `PYTHON` is supplied. It snapshots the environment before bundling and rechecks it,
the source commit and the lock before emitting `AppDir/build-identity.json` after library trimming.
A verified build requires a clean Git checkout, or, where the build has no Git (the release
container builds a `git archive` export), `NADARE_SOURCE_COMMIT` set by the caller to the exact
40-hex commit it exported; in a checkout that value must match HEAD. Keep existing release
source-location and installed-version checks as additional guards.

The JSON format has `schema: 1`, `verified`, `version`, `source_commit`, `uv_lock_sha256`,
`environment` (checked package versions), `payload_sha256`, and `transformations` (the deliberate
bundling, library relocation/removal and stripping operations). The payload digest covers
`AppDir/usr/bin`: sorted relative paths, entry types, regular-file permission modes and content
SHA-256 values, and symlink targets, encoded as compact JSON records with a trailing newline.
Directory entries are included but their modes and timestamps are omitted. External symlinks and
special files are refused. This is a checked local handoff, not a signature or proof of
bit-for-bit reproducibility; it assumes a trusted builder and installed package metadata.

Staging requires all three explicit expected inputs, checks the marker and payload digest before
creating output, and checks the copied payload again before applying Flatpak transformations.
A stale AppDir is refused even if a newer `dist/nadare` bundle exists. There is no automatic
fallback. The staged `files/share/nadare/build-identity.json` preserves `input_identity`, records
`input_payload_sha256`, verification errors and Flatpak transformations (removed libraries,
pinned Proton packages and metadata generation), and records `payload_sha256` over the complete
staged `files/` tree except that identity file itself. Flatpak metadata outside `files/`, including
changes made later by `build_repo.sh`, is outside that digest.

For ad-hoc development only, `NADARE_BUILD_ALLOW_UNVERIFIED=1 scripts/build_appimage.sh` permits
dirty or unknown source identity; the marker states `source_commit: "dirty"` or `"unknown"` and
`verified: false`. It still requires matching installed packages and source location. Release
builds (`NADARE_RELEASE` set) reject this option. To stage development payloads, pass
`--allow-unverified` explicitly: missing markers, identity mismatches or digest mismatches are
recorded, a warning is printed, and the staged identity remains `verified: false`. These outputs
must not be published as verified releases. The flag does not permit unsafe symlinks or special
files. Neither option is needed for a correctly bound clean build.

The stage step also downloads the pinned Debian packages from `packaging/flatpak/proton-libs.json`
into `build/flatpak-debs` (override with `--deb-cache`), verifies their SHA-256, and unpacks the
Steam Runtime libraries Proton needs but the Freedesktop runtime lacks into
`files/lib/nadare-proton/{x86_64,i386}`. Only Proton is pointed at them via `LD_LIBRARY_PATH`;
Nadare keeps using the runtime's copies. `--no-proton-libs` skips this, and unlike the rest of the
step it needs the network on the first run.

`build_repo.sh` needs `flatpak`, `appstreamcli` (with appstream-compose) and the signing key in gpg; it
runs offline and writes `index.flatpakrepo`, `nadare.flatpakref` and `nadare.flatpak` next to the
repository. `nadare.flatpak` is a single-file bundle for stores that ignore the repository named in a
`.flatpakref` (Bazaar on Bazzite); it carries the repository address and key, so updates still come from
the repository. Re-running
against the same directory adds a commit, which users receive as an update.

Publish with `packaging/flatpak/upload.sh build/flatpak-repo` (`RCLONE` set to an rclone command that
knows the `r2:` remote). The repository is served at `https://flatpak.nadare.app/` from a Cloudflare R2
bucket; that address must never change. The upload puts objects first and the summary last, sets
`no-cache` on the files that change, uploads the bundle last (`application/vnd.flatpak`), and never
deletes anything.

The signing key and the bucket credentials are kept off this repository and off CI.

Only Nadare goes into the repository (about 72 MB per release). The runtime comes from Flathub through
`RuntimeRepo`. The manifest grants `--allow=multiarch` because Proton's WoW64 makes a 32-bit
system call when starting a 32-bit Windows program, including during prefix setup (#2486).
The Flatpak still uses only 64-bit libraries and drivers.
The NVIDIA banner offers to install a missing driver package from Flathub.
The app id must never change: user data lives in `~/.var/app/io.github.frostlinuxdev.Nadare`.

## Release maintenance

At each release, run `uv lock --upgrade --dry-run` to list outdated entries in
`uv.lock`. Once a month, group dependency updates in one pull request. Keep Qt
and the sign-in helper's matching WebEngine update in their own commit.
Regenerate `requirements.txt` and `requirements-dev.txt` from the lock using
the commands in their headers.
