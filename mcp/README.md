<!-- mcp-name: io.github.philderks/fabricator-panel-mcp -->

# fabricator-panel-mcp

> **Beta.** Young, and the way the client is configured may change between releases.

An MCP server for the [Fabricator](https://github.com/philderks/Fabricator) Minecraft panel. It
runs on **your** machine, next to your MCP client, and talks to your panel over its HTTP API using
an API token you mint in the panel's **Settings**, under *Model Context Protocol*.

It is built for one job: working out why a modpack server is crashing. Read the log, see what is
installed, check a mod against Modrinth, remove or update it, restart.

> **This package is not a security boundary.** What a token may do is decided and enforced by the
> panel, against the token, on the server side. The tool set here is a curation layer: it is
> narrower than what the token can reach, and it stays honest about the difference.

## Connect your MCP client

Paste this into your MCP client configuration. Create the token in Fabricator's **Settings** →
*Model Context Protocol*.

```json
{
  "mcpServers": {
    "fabricator": {
      "command": "uvx",
      "args": ["fabricator-panel-mcp"],
      "env": {
        "FABRICATOR_URL": "http://YOUR-PANEL:5000",
        "FABRICATOR_TOKEN": "YOUR_API_TOKEN"
      }
    }
  }
}
```

## Requirements

- The panel, reachable from this machine, with **MCP access enabled** in *Settings* → *Model
  Context Protocol*.
- An API token. **`read` is the recommended default** — it cannot change anything. Use `manage`
  only when you want the assistant to be able to act.
- **[`uv`](https://docs.astral.sh/uv/) installed and on your `PATH`.** This is the one hard
  prerequisite, and it is not bundled with any MCP client. If `uv` is missing, your client will
  report the Fabricator server as **failing to launch or disconnecting at startup** — it looks
  like a broken server, not like a panel or token problem, because the process never starts.
  Installing `uv` fixes it.


## What the assistant can do

The token's scope decides this, and the **panel** enforces it — not this package.

| Scope | What it reaches |
|---|---|
| `read` | List servers and their status · read console output and crash logs · list/identify installed mods and audit their compatible updates · batch-check Modrinth project compatibility · list a project's missing required dependencies · inspect exact Modrinth versions and search modpacks (catalog only) · CPU and memory use · server-specific Java/runtime and install diagnostics · one-call health summary (`get_server_health`) and evidence bundle (`diagnose_server`) · bounded, read-only upgrade precheck for a target Minecraft version (`check_upgrade_readiness`) · loader and Minecraft-version discovery · backup coverage, schedules, and snapshot metadata · search Modrinth mods or plugins |
| `manage` | Everything above, plus: start / stop / restart a server · start or retry server installation using its saved configuration · install or update one mod by Modrinth project id · enable or disable a mod jar (reversible rename to `.disabled`) · delete installed mod jars |

**`read` is the documented default.** It answers every diagnostic question and cannot change
anything on your server.

Whatever the scope, a large part of the panel is refused to **every** token: the console, file
reading and writing, server settings, creating or deleting servers, Java installation, the
updater, backup creation and snapshot restore, world import, and all player administration
including the player lists. The read-only backup and snapshot metadata tools do not expose archive
paths or files. Those refusals happen in the panel, and this package surfaces them as they are
rather than hiding the tools.

### Known limitation: mods in subfolders

Only jars sitting **directly** in a server's `mods` folder are listed, and only those can be
removed. A jar inside a subfolder is invisible to the listing and cannot be deleted with
`remove_mods` — manage it through the panel UI instead. The tools say so rather than failing
opaquely.

### Known limitations in 0.2.0

- **Panel compatibility.** Some 0.2.0 tools rely on newer panel routes. The minimum versions
  below come from the panel's historical release tags:
  - `check_installed_mod_updates` uses the native bulk check from panel **1.3.4**. If the panel
    lacks that route (a route 404, a 405, or the token gate's `forbidden for token` 403), it falls
    back to read-only per-mod checks of at most 25 mods. Bad tokens, insufficient scope, a missing
    server and outages are reported as errors instead.
  - `set_mod_enabled` needs panel **1.3.5**. An older panel may answer with a version or
    permission error from its token gate; only an HTTP 405 is reported as `supported: false`.
  - `check_missing_dependencies` needs panel **1.4.0**; older panels return the panel's error.
    An empty `dependencies` list does not prove a compatible build exists — check that with
    `check_mod_compatibility`.
- **Diagnostics are evidence, not a verdict.** `get_server_health`, `diagnose_server` and
  `check_upgrade_readiness` report `healthy`/`ready` as true only when every check they ran
  succeeded. A failed check is named in `failedChecks`; an unidentified, truncated or unchecked
  mod makes `ready` false. They do not start an upgrade or change anything. A saved status such as
  `installing` or `failed` is kept even when the process metrics say `stopped`. A past failed
  upgrade still shown in the install progress does not by itself make a running server unhealthy.
- **`check_upgrade_readiness` is a bounded precheck, not the panel's migration.** It does not verify
  the target builds' dependencies, and `ready: true` does not guarantee that the files will migrate.
  Always check the upgrade plan in the panel before upgrading.
  - The target must be a numbered release newer than the current one, and a modded server installed
    from a modpack cannot be upgraded directly: switch its modpack version in the panel. If a rule
    fails, the other checks are skipped.
  - The loader must list the exact target version, and Fabric, Quilt, Forge and NeoForge must also
    list a loader build for it. An empty list counts as a failed check.
  - On those modded servers, each mod needs a **release** build for the target; a beta or alpha mod
    build does not count. This is separate from the loader's own build, which may be a beta.
  - Java is checked for the target and against the Java this server launches with now. If that one
    does not fit, the result is `server_java_unverified` and `ready` is false: a token cannot see
    whether that Java is pinned, so check the server's Java setting in the panel.
  - Mods and plugins are matched on the loaders the panel accepts for the server's current loader:
    Quilt also takes Fabric builds, and Paper, Pufferfish and Purpur also take Spigot and Bukkit
    builds. At most 25 distinct active projects are checked, and jars in subfolders of `mods` are
    not seen. A matching target build may still have to replace the current jar.
- **Other compatibility checks match one exact loader.** `check_mod_compatibility`,
  `check_mods_compatibility` and the older-panel fallback of `check_installed_mod_updates` do not
  widen the loader as above. On Quilt, for example, they miss Fabric builds, so no exact match does
  not prove that a mod cannot run.
- **No update listed is not proof that a mod is current.** The native bulk check leaves out jars
  that are current, pinned, unknown to Modrinth, or without a compatible version, and does not
  say which applies.
- **`set_mod_enabled` is not resent after an unclear result.** After a timeout, dropped connection
  or 5xx, the jar may or may not have been renamed. Check `list_installed_mods` before retrying.
- `search_modrinth` searches `mod` (the default) or `plugin` projects only.

## Security notes

> **Panel 1.2.0 through 1.9.0: upgrade to 1.10.0 or later, or revoke your `manage` tokens until
> you have upgraded.** Those panel
> versions let a `manage` token install a whole modpack through the server install route, which
> the panel intends to refuse to every token. Panel 1.10.0 refuses it. This package never calls
> that route for a modpack, but a token is a credential: anything holding it can call the panel
> directly. `read` tokens are not affected.

- **Server logs contain text written by mods and by players.** Anything that can print to the
  server console — a mod, a player's chat message, a nickname, the MOTD — ends up in what the
  assistant reads. A `manage` token lets an assistant act on what it reads there. Prefer a `read`
  token unless you specifically want it to be able to change things.
- **The token sits in plain text in your MCP client's configuration file.** Treat that file like a
  password: anyone who can read it can use the token.
- Tokens do not expire. Revoke any you no longer use, from the same Settings panel.
- Turning MCP access off in the panel makes existing tokens stop working immediately without
  deleting them.

## Configuration

Two environment variables, set by your MCP client on the process it spawns:

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `FABRICATOR_URL` | no | `http://127.0.0.1:5000` | Base URL of the panel |
| `FABRICATOR_TOKEN` | **yes** | — | The API token from the panel's Settings |

The token is **never** read from the command line. `argv` is visible to every process on the
machine and lands in shell history; a spawned process's environment is neither.

## Development

The package is a **dependency island**: its own `pyproject.toml`, its own lockfile, its own
interpreter pin, resolved and run entirely separately from the panel. The panel's
`requirements.txt` is not involved and does not change.

```bash
cd mcp
uv sync                 # create .venv from uv.lock, provisioning CPython 3.11
uv run pytest           # run this package's suite
```

CI, and anyone who wants the exact recorded environment:

```bash
cd mcp
uv sync --frozen        # fails if uv.lock has drifted from pyproject.toml
uv run pytest -q
```

Changing a dependency is the only thing that moves the recipe, and both files are committed
together:

```bash
cd mcp
uv add "mcp>=1.28"
git add pyproject.toml uv.lock
```

**The committed recipe is `pyproject.toml` + `uv.lock` + `.python-version`.** A stand without a
committed recipe is a scratchpad ghost; do not regenerate the lock as a side effect of unrelated
work.

### Isolation from the panel suite

Four independent mechanisms keep this suite and the panel's from touching each other:

1. **Separate resolution** — this `pyproject.toml` + `uv.lock`; the panel keeps
   `requirements.txt`. Neither references the other.
2. **Separate environment** — `mcp/.venv`. The panel's environment has no `mcp`/`httpx`; this one
   has no Flask.
3. **Separate pytest rootdir** — the `[tool.pytest.ini_options]` table in `pyproject.toml` stops
   pytest's upward search here, so a run in `mcp/` never loads the panel's `conftest.py`; the
   panel's `pytest.ini` sets `testpaths = tests` and `norecursedirs = mcp` so a run at the repo
   root never descends into this directory.
4. **Separate test workflow** — `.github/workflows/mcp-tests.yml` runs the locked and unlocked jobs from `mcp/`.

**Do not add a `[tool.uv.workspace]` to the repository root.** A workspace would merge the two
lockfiles and environments and destroy the island.

### Testing rules

- **No test may reach the network.** `tests/conftest.py` installs an autouse guard that turns an
  un-mocked request into a failed test. Drive the client with `httpx.MockTransport`.
- The tool-to-route mapping is a data table, and a test asserts it is a subset of the routes the
  panel permits a token. If the panel's classification moves, that test goes red on purpose.

## Licence

AGPL-3.0-only, inherited from the Fabricator repository.
