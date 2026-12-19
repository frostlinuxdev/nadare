# The notices feed

For the Store's optional `catalog/upcoming.json` feed, see [The coming-soon feed](UPCOMING.md).

Nadare reads `<index base>/notices.json` at startup and about every 15 minutes,
including in the tray. It checks again when shown or after wake if due. It sends
ETag and Last-Modified validators when available. On failure it silently uses
the last good copy and waits an hour before retrying (turned off by *Show safety and service notices*, which is separate from update checks). It exists so a broken game or a
needed update can be announced without a release, including to builds that cannot be changed.

```json
{
  "notices": [
    {
      "id": "endfield-2026-10",
      "text": "Arknights: Endfield installs are failing right now; a fix is coming.",
      "severity": "warn",
      "above": "0.1.0b34",
      "below": "0.1.0b40",
      "packaging": ["flatpak"],
      "requires": ["above", "packaging"],
      "kinds": ["direct-endfield"],
      "link": "https://github.com/frostlinuxdev/nadare/issues/1"
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `id` | Required, `[A-Za-z0-9._-]`, up to 64 characters. Dismissing a notice remembers its id, so change the id to show a changed message again. |
| `text` | Required, plain text, up to 280 characters (control characters are stripped). |
| `severity` | `info` (default), `warn` or `block`. The most severe applicable notice is shown; `block` has no Later button. It is only a banner: nothing is ever disabled. |
| `below` | Optional version. The notice applies only to Nadare builds older than this. |
| `above` | Minimum Nadare version, inclusive. |
| `packaging` | Optional list containing `flatpak`, `appimage` or both. Only matching installations receive the notice. |
| `requires` | List every new filter used, including `above` and `packaging`. Nadare skips a notice if it does not support a listed filter. Older builds that predate `requires` may show it more widely, so name the affected builds in the text too. |
| `kinds` | Optional list of game kinds (for example `direct-endfield`). Applies only to users who have a profile of one of them. |
| `link` | Optional. Shown as a *Learn more* button the user must click. Only `https://github.com/...`, `https://frostlinuxdev.github.io/...` or the host the feed came from are accepted. |
| `added` | Optional date (`YYYY-MM-DD`) the entry was added to the index; `added_at` is accepted as another spelling. Shown by `nadare notices --all`. |

Limits: at most 10 notices and 64 KB; anything malformed is skipped. The feed carries text only:
no code, nothing is opened or downloaded automatically.

## Listing the notices

`nadare notices` prints the notices this install would show, using the same filter as the
banner (running version, packaging and installed game kinds). `nadare notices --all` prints every notice
the served index carries, with one line per notice showing id, severity, who it reaches (game kinds,
packaging and version range), the date the index recorded when there is one, and the text. A notice whose
`below` version is at or under the running version is marked `[stale]`, because no user of
that version would be shown it. A failed fetch prints one line and exits non-zero.

## Turning an external tool off

The same document can turn off one of the third-party translation tools offered on the
Language row (the Azur Promilia page) without a release:

```json
{
  "notices": [],
  "external_tools": {
    "cpdd-en": {"enabled": false, "reason": "Reports of a publisher ban wave; wait for news."}
  }
}
```

| Field | Meaning |
|---|---|
| key | The tool id: `cpdd-en` (CPDD) or `torikushiii-en` (torikushiii). Unknown ids are ignored. |
| `enabled` | Only a JSON `false` turns the tool off. Anything else, or a missing or malformed entry, leaves it on. |
| `reason` | Optional plain text, up to 200 characters (control characters are stripped; markup is shown as text). Without it Nadare says the tool is turned off for now. |

A tool that is turned off is greyed out in the Language list, the reason is shown under the row,
and Nadare refuses to fetch or run it. **Restore Japanese is never blocked**, so nobody is stuck
on a patched game. Nadare uses the last copy of the feed it fetched (including the copy it
keeps when the index cannot be reached); with no copy at all, every tool is on. Builds older
than this field read only `notices` and ignore it. To turn a tool back on, remove its entry or
set `"enabled": true`.

## Holds

A hold is the stronger version of a notice: it asks before a game marked dangerous starts.
The list is `<index base>/holds.json`, an envelope signed with the same release key as Nadare's
updates and the runner index:

```json
{"body": "{\"version\": 1, \"serial\": 1, \"holds\": [{\"id\": \"nikke-2026-11\", \"kinds\": [\"launcher-nikke\"], \"below\": null, \"reason\": \"Reported compromise of the publisher's launcher.\", \"link\": \"https://github.com/frostlinuxdev/nadare/issues/805\"}]}", "signature": "-----BEGIN PGP SIGNATURE-----\n...\n-----END PGP SIGNATURE-----\n"}
```

The signature covers the exact text in `body` and is checked before the body is read. A missing
or bad signature, or an unreachable index, never blocks anything: Nadare keeps the last signed
list it verified, and starts normally when there is none.

`serial` is required and must be a whole number of at least 1. Increase it with every published
change to the list. Nadare saves the highest serial it accepted, together with the hash of that
body and the signed body itself, in `$XDG_STATE_HOME/nadare/holds-serial.json`. It refuses a
list with a lower serial, and one with the same serial but a different body, so an old signed
copy cannot be replayed to switch a hold off. The saved signed body is checked again and is the
fallback when the index copy could not be saved, so an accepted hold survives a failed write. A
missing or unreadable saved value is treated as "nothing accepted yet".

Nadare reads and writes that record under a lock, so two copies of Nadare started at the same
time cannot move the saved serial backwards.

The body has three fields: `version` (must be `1`), `serial` (see above), and `holds` (a list
of entries). Each entry has:

| Field | Meaning |
|---|---|
| `id` | Required, `[A-Za-z0-9._-]`, up to 64 characters. Accepting "start anyway" remembers this id for that profile; a new id asks again. |
| `kinds` | Required list of backend kinds the hold covers, for example `launcher-nikke`. |
| `below` | Optional Nadare version. The hold applies only to Nadare builds older than this. |
| `reason` | Required plain text, up to 280 characters (control characters are stripped). |
| `link` | Optional. Only `https://github.com/...`, `https://frostlinuxdev.github.io/...` or the host the feed came from are accepted. |

Limits: at most 20 holds and 64 KB; a malformed entry is skipped without dropping the rest.

What a hold does:

- The first time a held game is started, Nadare shows the reason and link. **I understand, start
  anyway** remembers that hold id for that profile. If the list carries more than one hold for
  the same game, each is shown in turn, and Play starts once all of them are accepted.
- `nadare launch` prints the reason and link and exits with code **13** unless `--ignore-hold`
  is passed.
- *Settings → Ask before starting a game marked dangerous* (on by default) turns
  the whole check off.

What a hold does **not** do: it never disables install, update, repair, remove or Stop, never
deletes or changes files, and never stops a game that is already running. It is a speed bump,
not a kill switch. If the list cannot be checked, launches work as before.
