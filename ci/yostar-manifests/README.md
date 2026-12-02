# Yostar manifest generator

`generate.py` publishes **plain, normalized Yostar manifests** so the Nadare
client can install/update Arknights, Stella Sora, Heaven Burns Red (EN) and
Azur Promilia (JP) directly. Yostar's launcher calls need a per-game value that
is not shipped in the client: a scheduled job makes those calls and commits
plain JSON that anyone can use.

## What it produces

For every configured game tag:

- `<IndexKey>.json` — a manifest (the key equals the API tag for Arknights and
  Stella Sora; HBR uses `hbr-yostar` and Azur Promilia uses
  `azurpromilia-jp-yostar`, with `HBR_EN` / `AZUPRO_JP` inside the document):

  ```json
  {
    "game_tag": "StellaSora_EN",
    "version": "7",
    "base_url": "https://cdn.yo-star.com/game/asset",
    "backup_base_url": "https://cdn-bak.yo-star.com/game/asset",
    "generated_at": "2026-01-01T00:00:00+00:00",
    "files": [{ "path": "StellaSora.exe", "size": 687488, "crc64": 123456789 }]
  }
  ```

  `crc64` is CRC-64/XZ (reflected ECMA-182, init/xorout all-ones), stored as a
  decimal integer. Yostar sends it as decimal or hex; both are normalized.

  `backup_base_url` is optional (#2083; the value above is only an example —
  the real one comes from the launcher config, see call 4 below). It is the
  launcher's own `back_up_cdn`
  with the same asset source appended, so every file has the same relative path
  under both bases; Nadare retries a file there when the primary CDN fails. The
  key is left out entirely when the launcher config does not name a backup, so a
  client that does not know the field — or a manifest published before it —
  behaves exactly as before.

- `index.json` — a lookup for the client:

  ```json
  {
    "StellaSora_EN": {
      "version": "7",
      "url": "StellaSora_EN.json",
      "sha256": "<sha256 of the manifest file>"
    }
  }
  ```

## The launcher calls

Base: `https://api-launcher-en.yo-star.com`, except Azur Promilia (JP), whose
signed calls go to `https://api-launcher-jp.yo-star.com`.

1. `GET /api/launcher/game/config` → `data.game_latest_version`,
   `data.game_latest_file_path`.
2. `GET /api/launcher/game/config/json?version=..&file_path=..` → `data.url`.
3. `GET <data.url>` (public CDN, unsigned) → `{"source", "file": [...]}`.
4. `GET /api/launcher/advanced/game/download/cdn` → `data.primary_cdn`,
   `data.back_up_cdn` (optional, best effort: the backup becomes
   `backup_base_url`; a failure only means no backup is published).

Calls 1 and 2 carry a signed `Authorization` header, built by the publishing job from
per-game signing material that is **not in this repository**. The exact construction
lives with that job; this file documents only what a manifest consumer needs. Errors come
back as HTTP **200** with `{"code": 403, "msg": "..."}`; any response without `data` is treated as a
failure and the code/message is surfaced.

## Configuration (environment)

| Variable | Meaning |
|---|---|
| `SALT_<TAG>` | the per-game value Yostar's launcher calls need (required) |
| `VERSION_<TAG>` | launcher version string used in the signed `head` |

`<TAG>` is the game tag upper-cased with non-alphanumerics replaced by `_`, so
`StellaSora_EN` → `SALT_STELLASORA_EN`, `Arknights_EN` → `SALT_ARKNIGHTS_EN`,
`HBR_EN` → `SALT_HBR_EN`, `AZUPRO_JP` → `SALT_AZUPRO_JP`. The generator has no
version default; the workflow template defaults `VERSION_HBR_EN` to `1.4.1` and
`VERSION_AZUPRO_JP` to `1.8.1`.
Games without a salt are skipped with a warning; games without a version are
skipped too. A tag only counts as *configured* (and is expected in the index)
when **both** its salt and its version are present, so a half-rolled-out game
does not fail the job.

Run locally (offline is not possible for the real API; use a throw-away salt):

```sh
SALT_STELLASORA_EN=... VERSION_STELLASORA_EN=1.0.0 \
  python ci/yostar-manifests/generate.py --out dist/manifests
```

## Publishing (merge + keep-last-good)

`generate.py --merge-into <checkout>` writes the fresh manifests into `<out>` and
then merges them into an existing published checkout:

- every tag regenerated this run has its manifest file copied over and its
  `index.json` entry (version, url, sha256) refreshed;
- a tag that failed or was skipped this run keeps its previously published
  entry and file, so a flaky upstream can never empty the index;
- a file whose content differs only by `generated_at` is not rewritten;
- a parsable-but-empty upstream payload (missing/empty `file`) is treated as a
  generation failure, so it can never replace a good manifest with an empty one.

Exit status:

- `0` — at least one game was generated and merged. A newly added or
  bootstrap tag that could not be published only warns, so one broken game
  cannot wedge the whole job.
- `2` — no game could be generated at all (nothing to publish). The last-good
  published files are left on disk, and the workflow's `set -eu` stops the step
  before commit/push.
- `1` — a real error: the merged index would be empty, or the merge dropped a
  tag that had already been published (a fail-closed invariant check).

`scripts/publish_index.py` calls the same generator. It maps the dedicated `2`
("nothing to publish") to its own exit `3` and keeps the last-good published
files, but lets any other non-zero exit (a genuine crash or a dropped tag)
propagate so CI fails instead of silently absorbing it.

## Secrets to set in CI

The values live only in the job's CI secrets; nothing here is committed.

- `SALT_STELLASORA_EN` — per-game signing material.
- `SALT_ARKNIGHTS_EN` — per-game signing material.
- `SALT_HBR_EN` — signing material for Heaven Burns Red (EN).
- `VERSION_HBR_EN` — launcher version, supplied as a CI variable (template default `1.4.1`).
- `SALT_AZUPRO_JP` — signing material for Azur Promilia (JP).
- `VERSION_AZUPRO_JP` — launcher version, supplied as a CI variable (template default `1.8.1`).
- `MANIFESTS_REPO` — git URL of the repository that hosts the published JSON.
- `MANIFESTS_TOKEN` — an HTTPS token allowed to clone/push `MANIFESTS_REPO`
  (optional). When set it is handed to git as a credential helper via the
  environment, so it never reaches argv or `published/.git/config`. If
  `MANIFESTS_REPO` is an **SSH** URL the URL's own deploy key is used and this
  token is ignored (the workflow warns on stderr).

`workflow.yml` in this directory is a **template** for that job (hourly cron +
manual dispatch). It is not wired to any real repository. It must be copied
into (and run from) the **Nadare client repo** — `actions/checkout` takes the
repo the workflow lives in, and the step runs `ci/yostar-manifests/generate.py`,
which imports `nadare.core.yostar` from that checkout's `src/`. The published
manifests repo is cloned separately into `published/` and only written to, never
used as the workflow's own checkout. The salt and the generated `Authorization`
header are never printed or written to the outputs.
