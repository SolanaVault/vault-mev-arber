# Vault MEV Arber

## Quickstart

On your Linux AMD64 validator host, run [SolanaVault/jito-solana `vault/v4.5.1-jito`](https://github.com/SolanaVault/jito-solana/tree/vault/v4.5.1-jito)
or a compatible Vault MEV v11 build. Install [Docker Engine](https://docs.docker.com/engine/install/)
with Compose v2, Git, Python 3.8+, curl, `sha256sum` and `solana-keygen`.

Use the **validator user** with Docker access. Run without `sudo`.

```sh
git clone https://github.com/SolanaVault/vault-mev-arber.git
cd vault-mev-arber
./arber init
```

Review the CPU settings and provide a separate public address for token cleanup.
**Fund only the trading wallet.** With your approval, `init` funds the new payment
wallet to the rent minimum. Back up both keys.

### Validator launch flags

If `./arber init` finds a supported shell script that launches your validator,
it offers to back it up and add the settings below. If detection fails, enter
the script’s absolute path when prompted or add the settings manually.

Append any missing flags to that command using the **absolute paths printed by `init`**.

```text
--vault-mev-config /path/to/vault-mev.json \
--vault-mev-priority-fee-keypair /path/to/priority-fee.json \
--rpc-port 8899 \
--full-rpc-api
```

For local-only RPC, also add `--private-rpc --rpc-bind-address 127.0.0.1`.
For shared RPC, keep existing clients connected and allow local access on ports 8899 and 8900.

### Start Arber

If settings changed, **restart the validator manually**, wait for catch-up and rerun
`./arber init`. Run `./arber doctor` and resolve any errors before starting.
It offers to fix socket directories, CPU placement and validator or wallet settings
with your approval, then rechecks. Use `./arber doctor --check-only` to skip prompts.

**Starting Arber enables live trading** and pays net arbitrage gains as priority fees.

```sh
./arber start
./arber status
```

## Operations

Use `./arber status` for health and updates, `./arber logs` for live logs and `./arber stop` to stop trading.
`./arber upgrade` preserves settings, keys and data. A running bot resumes trading automatically.

To change `ARBER_MAX_POOLS` or `ARBER_ATA_CLEANER_DESTINATION_WALLET`, edit `node/.env` and restart Arber.

### Switch to another trading wallet

1. Stop Arber with `./arber stop`. Back up your current trading key securely.
   Put the replacement key at `node/keys/payer.json`, owned by the validator
   user with mode `0600`. Keep your validator payment key and `node/.settlement.json`.
2. Run `./arber init` in a terminal. Compare the saved and current public
   addresses before confirming. Even with `--yes`, switching requires your approval.
   Arber backs up the settlement record and keeps the payment signer and funding history.
3. If the validator config still names the saved payer, review the separate
   prompt to back it up and update the index. If the file already names the
   new payer, `init` checks the running validator. Restart manually during
   maintenance only when needed, wait for catch-up and rerun `./arber init`.
4. Review any simulated setup transaction for the new payer's balance snapshot
   and wrapped SOL account. Signing requires separate approval. Run
   `./arber doctor --check-only` before restarting Arber.

If a wallet change was unexpected, decline and restore the original trading key.
`./arber doctor` distinguishes the saved payer, the key on disk and the validator's
index coverage. It cannot approve a wallet switch.

<details>
<summary>Manual socket setup, older installations and recovery</summary>

**Validator setup paused.** Check the settings loaded by the running validator.

```sh
curl -sS http://127.0.0.1:8899 -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"getVaultMevStatus","params":[]}'
```

The validator has a built-in settlement program. If `settlementProgram` is null
or differs from `B6k1xRwxA9GitJxEPz7NjHFv4Q9tTPChncj7cFhxLgsE`, rebuild
and install the latest [SolanaVault validator](https://github.com/SolanaVault/jito-solana/tree/vault/v4.5.1-jito).
Keep your existing config and keys. If `priorityFeeWallet` is null, check
`--vault-mev-priority-fee-keypair`. Restart the validator manually during
maintenance, wait for catch-up and rerun `./arber init`.

**Older validators.** If the target binary only accepts explicit index rules,
use `ARBER_VALIDATOR_INDEX_CONFIG=program_accounts ./arber init` before migrating.
When preparing for an upgrade, choose the compact `arber_program_index` format.

**CPU placement unchanged.** Setup can continue when the validator can use
every CPU. Run `./arber cpus` to review placement. The installer leaves
validator affinity unchanged.

**Socket directories.** If ownership or permissions differ, `./arber init` offers
to fix the directories and boot rule with `sudo`. It leaves live sockets untouched.
Decline to prepare the validator config only. For manual setup, stop the validator
and review `node/arber-ipc.conf` before running these commands.

```sh
sudo install -D -T -o root -g root -m 0644 node/arber-ipc.conf /etc/tmpfiles.d/arber-ipc.conf
sudo systemd-tmpfiles --create /etc/tmpfiles.d/arber-ipc.conf
```

- **v0.3.12.** Run `git pull --ff-only` and `./arber upgrade`. When prompted,
  stop Arber, restart the updated validator, wait for catch-up and rerun `./arber upgrade`.
- **Legacy `client-config.json`.** Back up `node/`, stop Arber and run `./arber init`
  in a fresh checkout. Reuse your trading key, data and settings before starting.
- **Failed rollback.** Stop Arber. Restore `.env` and `.image-id` together from
  the same `node/.before-upgrade-*` backup. Run `./arber doctor` before restarting.

</details>
