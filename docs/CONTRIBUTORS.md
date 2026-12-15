# Contributors

Nadare is maintained by [frostlinuxdev](https://github.com/frostlinuxdev). Thank you to everyone
who sent code, diagnoses and fixes:

| Who | What |
|---|---|
| [slowfoobar](https://github.com/slowfoobar) | The first issue (#1): diagnosed the Chaos Zero Nightmare login failure for two-step (OTP) STOVE accounts and supplied the fix, renewing through `/sign/v2.0/pc/refresh` (shipped in 0.1.0b20). |
| [KingKrab23](https://github.com/KingKrab23) | Pull request #5: range-download cleanup no longer lists the whole game folder after every file, which made installs of games with tens of thousands of files take far longer than they should. |
| [NitrogenSulfide](https://github.com/NitrogenSulfide) | Issue #7: traced the Flatpak "the game is already running" failure before Chaos Zero Nightmare updates to the launch's own run lock and suggested the fix, telling the updater that its parent holds the lock (shipped in 0.1.0b30). |

Releases reach this repository as one commit each, so contributors are credited on that commit
(`Co-authored-by`) and in the release notes rather than as merged pull requests; see
[CONTRIBUTING.md](../.github/CONTRIBUTING.md#how-pull-requests-land).
