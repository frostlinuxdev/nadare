# Commands

Everything here can also be done in the window. The commands are for scripts, timers and SSH.
They use the same settings and the same games.

How to start a command:

| Installed as | Write |
|---|---|
| AppImage | `./Nadare-*.AppImage COMMAND` |
| Flatpak | `flatpak run io.github.frostlinuxdev.Nadare COMMAND` |
| From source | `nadare COMMAND` |

The examples below use `nadare`. `nadare COMMAND --help` lists every option.

## Games

`nadare list` shows the names of your games. Give one with `-p NAME`; without it, the command uses
the active game.

| Command | What it does |
|---|---|
| `nadare list` | List your games. `--json` for scripts. |
| `nadare status -p NAME` | Show whether the game is installed, up to date or running. |
| `nadare install -p NAME` | Install the game. Run it again to go on after a stop. |
| `nadare update -p NAME` | Update the game. |
| `nadare repair -p NAME` | Check every file and download damaged or missing ones again. |
| `nadare verify -p NAME` | Check the files without changing them. `--quick` compares sizes only. |
| `nadare launch -p NAME` | Start the game and show its log until it closes. |
| `nadare stop -p NAME` | Stop the running game. |

If a game has an account-safety notice you have not accepted yet, the command prints it and
stops. `--accept-account-notice` accepts it for that game.

## Finding a problem

| Command | What it does |
|---|---|
| `nadare doctor` | Check the graphics driver, Vulkan and the tools games need. |
| `nadare report -p NAME` | Write a support report with private details removed. |
| `nadare logs list` | List recorded runs. |
| `nadare logs timeline -p NAME` | Show one game's log in order. `-f` follows a running game. |
| `nadare logs bundle -p NAME` | Save the logs as one zip file, with private details removed. |
| `nadare logs path` | Print the logs folder. |

## Exit codes

| Code | Meaning |
|---|---|
| 0 | It worked. |
| 2 | A wrong option, or a notice or confirmation is missing. |
| 130 | Cancelled, for example with Ctrl+C. |
| Other | It failed. The reason is on the error output. |

`launch` ends with the game's own exit code when the game ran.

## Other commands

`nadare --help` also names a few advanced commands. They work, but their options may change
between versions, so do not build scripts on them.
