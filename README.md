# Vault MEV Arber

Run Arber in Docker on the same host as your Vault MEV validator. The installer
downloads a [versioned image](https://github.com/SolanaVault/vault-mev-arber/releases)
and prepares the matching deployment files. No registry login is required.

**Starting Arber enables live trading.** Installation and offline checks do
not start the bot. Use a dedicated payer and review the release before starting.

## Before you start

- Use a Linux AMD64 host with Docker Engine, Docker Compose v2 or newer, Bash, curl,
  sha256sum, Git and Python 3.8+ (standard library only). Automatic socket directory
  setup uses `sudo` and `systemd-tmpfiles`.
  Run `./arber` as the **non-root validator user** with access to the local Docker
  engine. Check that the numeric UID maps to the validator user on the host.
- The validator needs built-in Vault MEV with [stream protocol v10](https://github.com/SolanaVault/vault-mev-api/tree/cfe5973d6a150d985788adaf9c88ed60469352f1).
  Arber uses local RPC, the account socket and two-way Unix socket connections.
  An ordinary RPC endpoint alone cannot run it.
- Use a dedicated test payer first. Never mount validator identity, voting keys or the
  ledger. Only one bot can own the validator control connection at a time.

## 1. Install the release

```sh
git clone https://github.com/SolanaVault/vault-mev-arber.git
cd vault-mev-arber
./arber init
```

`./arber init` selects the latest GitHub release, downloads `arber.tar` and
verifies its SHA-256 checksum before loading it into Docker as `arber:X.Y.Z`.
To select a specific version, use `./arber init vX.Y.Z`.

The installer displays the version and creates `node/` with mode 0700, the
Compose file, your UID and GID, and an environment file. It records the local
image ID in `node/.image-id`. If the tag later points to a different image, the
checks stop startup.

Each step reports **OK**, **WARNING** or **ERROR**. A warning includes a next
step and lets setup continue. An error stops setup. Run as the validator user
and review the two prompts. Pressing Enter declines a change.

In a terminal, `init`, `doctor` and `status` show **OK** in green, **WARNING** in yellow
and **ERROR** in red. Redirected output stays plain. Use `NO_COLOR=1 ./arber doctor`
or set `NO_COLOR=1` for any of the three commands to disable color in a terminal.

1. If needed, approve using sudo to install `/etc/tmpfiles.d/arber-ipc.conf`
   and create the socket directories under `/run/arber-ipc`. Systemd recreates
   them at boot. Conflicting rules, owners or permissions stop setup for review.
2. With the validator running, review the recommended Arber CPU masks. Approve
   to test them in Docker and save them in `node/.env`. The installer never
   changes the validator's CPU affinity or starts or restarts any service.

**Already installed?** Run `./arber init` again without a version. This reuses
the image and `node/`, including keys and data. Only the CPU settings can
change in `node/.env`, after approval. Supply the cleanup wallet and payer
yourself as described in step 3.

Without a terminal, setup reports recommendations and leaves host directories
and CPU settings unchanged. Put these optional flags before a version,
`--registry` or `--local`.

| Option | Effect |
| --- | --- |
| `--skip-ipc` | Leave the host socket setup to the administrator. |
| `--skip-cpu` | Skip CPU discovery and placement. Combine with `--skip-ipc` for staging. |
| `--yes` | Approve the IPC setup and an initial CPU plan. Existing active CPU settings are preserved. Without a terminal, sudo must already be authorized. |

## CPU placement on the validator host

### Automatic placement

`./arber init` reads Linux topology and combines the CPUs allowed to all visible
validator threads, including individually pinned workers. It excludes the
entire physical core if the validator can run on any of its SMT siblings.
It also excludes offline CPUs, cores outside the installer's allowed mask and
CPUs marked isolated or `nohz_full` by Linux. For a custom validator binary,
run `ARBER_VALIDATOR_PID=12345 ./arber init` with its PID.

The recommendation is a starting point for measurement. It aims for up to
four physical cores sharing one L3 cache for quotes, up to eight cores for
general work and one core for account updates. The update thread runs on
one logical CPU and Arber leaves its sibling idle. It sets one Rayon worker
per quote CPU. Other host services may still share these cores.

If fewer than three suitable cores remain, the validator is missing, or its
affinity or SMT data is incomplete, setup leaves the masks alone. An unrestricted
validator can cover every CPU even while idle. Review `./arber cpus` and rerun
`./arber init` once the intended validator is running. Use manual placement if
you need to share CPUs.

After approval, the installer checks the Compose settings and tests the CPU
masks inside the recorded image with no networking or host mounts. It rechecks
validator affinity, saves a mode-0600 backup in `node/.env.before-cpu-*` and
replaces `node/.env` atomically. If the check fails, the original stays in place.
For an already running bot, restart Arber when ready to apply changes.

### Review or set CPUs manually

Run `./arber cpus` on the host. Before `init` it needs only Bash, Python 3 and
Linux's `/sys` and `/proc` filesystems. After `init` it also checks the settings
Compose resolves from `node/.env`. You can plan placement before supplying a payer.

Each row represents a physical core when Linux reports sibling information. The
**Logical CPUs** column lists the IDs you can assign. Two IDs on one row share a
core through simultaneous multithreading (SMT). The **Shared L3 CPUs** column shows
which IDs share cache. On AMD hosts this can help identify CCDs. Die IDs and L3
groups do not always match physical CCD boundaries. A `?` means Linux did not
expose that information.

1. Reserve whole cores for the validator first, including SMT siblings. Docker's
   CPU set limits Arber only. It does not reserve those CPUs from the validator.
2. Choose a separate group for general Arber work. Keep quote workers together in
   one L3 group when practical. Give the update thread a separate core and keep its
   sibling free of competing work.
3. Edit `node/.env` and use **logical CPU IDs** with commas and inclusive ranges,
   without spaces. Keep the CPU lines commented out to use the host defaults.

| Setting | Meaning |
| --- | --- |
| `ARBER_ALLOWED_CPUS` | Docker's outer limit. Include every application, quote, update and dedicated liquidation CPU. |
| `ARBER_APP_CPUS` | Initial `taskset -c` mask for ordinary threads. Defaults to the container's allowed CPUs. |
| `ARBER_QUOTE_CPUS` | Mask shared by the quote workers. Defaults to the initial mask. |
| `ARBER_RAYON_THREADS` | Number of quote workers. The suggested value matches the number of logical quote CPUs. |
| `ARBER_PIN_UPDATE_THREAD` | One logical CPU for account updates. Defaults to the initial mask. |

**Example for a 16-core host with 32 logical CPUs.** Assume each core's two
threads are numbered 16 apart. The validator uses CPUs 0–7 and 16–23. Arber uses
8–11 and 24–27 for general work, 12–14 and 28–30 for quotes, and 15 for updates.
CPU 31 stays free because it shares a core with CPU 15. Check your own sibling
pairs with `./arber cpus` before choosing IDs.

```dotenv
ARBER_ALLOWED_CPUS=8-15,24-30
ARBER_APP_CPUS=8-11,24-27
ARBER_QUOTE_CPUS=12-14,28-30
ARBER_RAYON_THREADS=6
ARBER_PIN_UPDATE_THREAD=15
```

Run `./arber cpus` again after editing. The helper looks for `agave-validator` and
`solana-validator` and combines the allowed CPUs of their visible threads. For
a custom executable, run `export ARBER_VALIDATOR_PID=12345` in your shell with the
actual PID before running the checks. The snapshot reports where threads *can* run.
An unrestricted thread can make the validator mask cover the entire host.

- **Errors stop startup** for malformed assignments, offline CPUs, pins outside
  the Docker CPU set, or a container that cannot apply the complete mask.
- **Warnings allow startup** for logical CPU overlap, shared SMT cores, quote
  workers spanning L3 groups, or incomplete visibility. Review the validator's
  own affinity settings if its mask overlaps. The helper never changes them.

Once the validator and payer are ready, run `./arber doctor`. It also tests
`taskset` inside a temporary container. Apply changes to a running bot with
`./arber stop` followed by `./arber start` after reviewing the startup precautions below.

## 2. Connect the local validator

If `./arber init` set up the directories, go straight to the validator settings.

**Manual directory setup** is only needed if automatic setup was skipped or
unavailable. On a systemd host, have an administrator review `node/arber-ipc.conf`
and verify the paths and numeric IDs against the validator user. Resolve any
conflict with an existing rule before installing it.

```sh
sudo install -D -T -o root -g root -m 0644 node/arber-ipc.conf /etc/tmpfiles.d/arber-ipc.conf
sudo systemd-tmpfiles --create /etc/tmpfiles.d/arber-ipc.conf
```

Without systemd, create `/run/arber-ipc` as root:root with mode 0755 and its
`validator` and `bot` directories as the validator user and group with mode 0700.
Repeat this at every boot before the validator starts.

**Validator settings** can stay as they are if they already use the paths below.
Merge the settings from `node/vault-mev.example.json` into your validator's Vault MEV
configuration. Preserve any other validator settings. For a new installation you can
use the example as a starting point. The validator takes an absolute path via
`--vault-mev-config /absolute/path/to/vault-mev.json`. Use these IPC settings.

```json
{
  "ipc_control_path": "/run/arber-ipc/validator/control",
  "get_account_socket": {
    "enabled": true,
    "socket_path": "/run/arber-ipc/validator/accounts.sock"
  }
}
```

The updated Linux validator creates its control socket in a private directory
beside the control file. No validator `TMPDIR` override is needed. If you have an
older build, upgrade the validator before removing an existing Arber-specific
override. Keep the container's temporary directory unchanged for reply sockets.

Apply changes during a planned validator restart. Wait for the validator to catch up.
Use your normal validator maintenance procedure. The helper never restarts it.

Arber also needs full JSON RPC on `127.0.0.1:8899` and WebSocket on port 8900.
For a validator serving only local RPC clients, use these launch flags.

```sh
--rpc-port 8899 --full-rpc-api --private-rpc --rpc-bind-address 127.0.0.1
```

If other clients use this validator, preserve their access and verify that the
loopback endpoints work before changing any bind address.

| Location | Purpose |
| --- | --- |
| `/run/arber-ipc/validator/control` | File naming the current control socket |
| `/run/arber-ipc/validator/accounts.sock` | Local account service socket |
| `/run/arber-ipc/bot` | Callback sockets created by Arber and opened by the validator |

The validator directory is mounted read-only and the bot directory is writable. Their
absolute paths must be identical inside and outside Docker. Give only the validator
user access to these directories (mode 0700). Do not mount the host's whole `/tmp`.

## 3. Configure and check the bot

Trading settings are built into the image. Edit `node/.env` and use plain values
without quotes or shell expressions.

| Variable | Value |
| --- | --- |
| `ARBER_ATA_CLEANER_DESTINATION_WALLET` | Required. Public address of a wallet you control, distinct from the payer. Token cleanup sends residual tokens here. |
| `ARBER_MAX_POOLS` | Optional. The pool limit defaults to 7500. Use a positive integer to set a cap. Zero removes the cap and can increase memory use. |

Keep keypairs, seed phrases and other secrets out of `node/.env`. Run the check
before supplying a payer. Restart the container after changing settings.

For **v0.3.9**, the installer instead creates `node/client-config.json`. Set
`ata_cleaner_destination_wallet` and `max_pools` there and review that release's
dry run and simulation settings before starting.

```sh
./arber check
```

Install the separate bot payer at `node/keys/payer.json` with mode 0600. Keep
`node/data/` writable by this user. Stop any previous bot before the connection test.

```sh
./arber doctor
```

`./arber check` validates configuration offline. `./arber doctor` also inspects
the running validator, CPU placement, container mounts and payer file access.
It reports validator issues first, even if you still need to configure the payer.

### Read the diagnostic report

Each numbered line shows what was checked, followed by the result. Look below
a warning or error for the cause and the next step. For example, a healthy
RPC can still have a failing WebSocket endpoint.

```text
  05  Checking local RPC health ...                OK  127.0.0.1:8899 returned ok
  06  Checking WebSocket handshake ...             ERROR  Handshake failed
      WebSocket upgrade failed on 127.0.0.1:8900. Check --full-rpc-api and port conflicts.
```

The summary counts checks. Several hints under one step count as one result.
Warnings allow the remaining checks to run and return exit code 0 if all
required checks pass. Errors return exit code 1. Doctor continues independent
checks and skips the container test if a prerequisite fails. Correct the
errors and rerun `./arber doctor`. It never starts Arber.

### Diagnose the running validator

Run `./arber doctor` on the validator host as the validator user. For a custom
executable or multiple validators, select the intended PID for this command
with `ARBER_VALIDATOR_PID=12345 ./arber doctor`, replacing `12345` with its PID.

| What doctor checks | What to do if it reports a problem |
| --- | --- |
| Effective UID and launch flags in Linux `/proc` | Check the validator service or launcher. Match its user to Arber and verify the absolute config path. |
| File passed to `--vault-mev-config` | Merge the fields from `node/vault-mev.example.json` into that file. Keep other validator settings. |
| Control and account sockets | Run `./arber init` for missing directories. If the socket is outside the mount despite the correct `ipc_control_path`, upgrade the validator. Check for another bot and review startup logs for missing listeners. |
| RPC `getHealth` and a WebSocket handshake | Check the RPC flags above. If the validator is catching up, wait and rerun `./arber doctor`. |

The config on disk may have changed since startup. For JSON5 syntax or restricted
`/proc` access, compare settings manually. After any required validator restart,
wait for catch-up and rerun the checks.

The probes use only the two loopback endpoints above. With custom endpoints in
v0.3.9, check them manually. Doctor inspects Unix socket files and Linux listener
state without taking the control connection. It never edits the validator,
starts trading, or checks funding or stream protocol compatibility.

## 4. Start explicitly

**The live image can submit trades and account maintenance transactions as soon
as it starts.** Use only the offline checks above to test setup without sending.

```sh
./arber start
./arber status
./arber logs
```

The service uses host networking. Keep REST on `127.0.0.1:8787` and metrics on
`127.0.0.1:9464`. Check `curl -fsS http://127.0.0.1:8787/readyz` after startup.
A 503 can indicate a stale stream, stale executing Clock or a validation mirror
that is still syncing. Check the logs and validator version. Restart Arber after
every validator restart using `./arber stop` and `./arber start`.

### Read the running status

Run `./arber status` from the checkout you used to start the bot. It reads
Docker and the local HTTP endpoints. It never starts or restarts a container,
reads a payer key or opens the validator's control socket.

| What to look for | How to interpret it |
| --- | --- |
| Container and image | Check uptime, restart count, Docker CPU set and whether the image ID matches this installation. A stopped container shows its exit state. |
| Docker health | Docker samples readiness periodically. Its result can trail the current readiness check. |
| Arber slot and Clock | `/healthz` reports the latest applied slot and its Clock. A difference of more than 10 seconds from host time needs review. |
| Stream readiness | `/readyz` checks the recent validator stream and Clock, plus validation sync when enabled. A running process can still be waiting for this data. |
| Process usage and pools | CPU is measured in cores and RSS is resident memory. Pool updates count changes since the process started. The last replay lag sample measures validator replay, separately from Clock age. |
| Vault MEV activity | Submission results and successful results are cumulative since process start. They can include retries. They do not measure unique profitable trades. |

During startup, wait for the first updates and check again. If readiness stays
red, look at `./arber logs`. Missing metrics on `127.0.0.1:9464` produce a warning
and leave the health checks available. A stopped instance never displays
another process's local metrics.

Errors return exit code 1. Warnings alone return 0, including during startup
or after a clean stop. For a strict readiness check use `/readyz` as shown above.
Use `./arber doctor` for installation checks before starting.

## Upgrade to the latest image

From the existing installation, run the following as the validator user.
If your checkout predates the upgrade command, switch to `main` and run
`git pull --ff-only` first.

```sh
./arber upgrade
./arber status
```

**A running bot restarts and resumes live trading automatically.** The restart
applies any saved settings you have edited since the last start. To review
the new version before trading, run `./arber stop` first. A stopped bot stays
stopped. Run `./arber doctor` before your next `./arber start`.

The command resolves the latest GitHub release once and skips the download
and restart if your version is current or newer. It checks the archive's
SHA-256, verifies the Linux AMD64 image and tests your settings offline.
This uses the release archive even if you originally installed by registry digest.

Only `ARBER_IMAGE` in `node/.env` and the ID in `node/.image-id` change. The
command keeps your Compose file, CPU placement, wallet settings, pool limit,
keys, IPC paths and data mounts. It does not rerun CPU selection or change
the validator. A stopped container can still show the previous version in
`./arber status` until the next start.

### Recovery

Keep the previous Docker image. The command saves both original files in
the owner-only `node/.before-upgrade-…/` directory printed during the upgrade.
Treat this backup as sensitive. For a running bot, Compose waits up to 180
seconds for readiness. If the restart fails, the command restores the files,
tries to bring the previous image back up and reports an error. Check
`./arber status` and `./arber logs` before retrying.

For manual rollback, stop the bot and confirm it is stopped. Restore both
`.env` and `.image-id` from the same backup into `node/`, then run
`./arber check` and `./arber doctor`. Keep the current data directory. Image
rollback cannot undo trades or changes to budgets and recovery journals.
Use `./arber start` only when ready to resume.

### Older installations with client-config.json

These settings need manual review because newer images manage configuration
internally. The upgrade command leaves this installation alone. Back up
`node/` securely, prepare a separate checkout with `./arber init`, and review
the new defaults. Transfer the cleanup destination, pool limit and CPU settings
to the new `.env`. Stop the old instance before moving keys or reusing the latest
data directory, including budgets and recovery journals. Keep the new image
reference and run the checks before starting. Never run two instances against
the same validator or payer.

## Verify an offline or registry installation

For offline installation, download `arber.tar` and `arber.tar.sha256` from the same
[release](https://github.com/SolanaVault/vault-mev-arber/releases). Check
`sha256sum -c arber.tar.sha256`, run `docker image load -i arber.tar`, then use
`./arber init --local arber:X.Y.Z` with the exact loaded tag.

If you have registry access, `./arber init --registry vX.Y.Z` pulls the digest
in the release's `image.txt`. For a registry installation, you can verify the
signature on that digest with Cosign.

```sh
cosign verify \
  --certificate-identity https://github.com/SolanaVault/vault-mev-arber/.github/workflows/release.yml@refs/heads/main \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  "$(sed -n 's/^ARBER_IMAGE=//p' node/.env)"
```

After an archive upgrade, use the release checksum and `./arber check` to verify
the installed image.
