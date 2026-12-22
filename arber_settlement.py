"""Local installation of paired Vault settlement. Never read or print a secret key here."""
import http.client
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import arber_launcher
from arber_cpu import validator_processes
from arber_setup import status
from arber_status import containers, docker
from arber_validator import option, read_file, standard_index_advice

NODE = Path("node")
ENV = NODE / ".env"
PAYER = NODE / "keys/payer.json"
KEY = NODE / "validator-keys/priority-fee.json"
RECORD = NODE / ".settlement.json"
PAYMENT = "ARBER_VAULT_MEV_PRIORITY_FEE_WALLET"
CLEANUP = "ARBER_ATA_CLEANER_DESTINATION_WALLET"
ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
PROGRAM = "B6k1xRwxA9GitJxEPz7NjHFv4Q9tTPChncj7cFhxLgsE"
PROGRAM_UPGRADE = "Rebuild the validator from SolanaVault/jito-solana branch vault/v4.5.1-jito."
PROJECT = "vault-mev-arber"
FAILURES = (EOFError, OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, http.client.HTTPException)


class SetupError(ValueError):
    """Only these messages are safe for the terminal."""


class SettingsNeeded(SetupError):
    """Doctor can offer local configuration for this finding."""


class SetupPaused(SetupError):
    """A planned stop before sending any transaction."""


class FundingNeeded(SetupError):
    """The simulation could not start because the trading wallet needs more SOL."""


def confirm(message):
    if not sys.stdin.isatty():
        return False
    try:
        return input("      " + message + " [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def save(path, data, original=None):
    if path.is_symlink() or (original is not None and read_file(path) != original):
        raise SetupError("File changed during setup. Review the installation before retrying.")
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        staged.write_bytes(data)
        staged.chmod(0o600)
        os.replace(staged, path)


def encode(value):
    return (json.dumps(value, indent=2) + "\n").encode()


def backup_and_save(path, original, updated):
    fd, backup = tempfile.mkstemp(prefix=path.name + ".before-arber-", dir=path.parent)
    with os.fdopen(fd, "wb") as saved:
        saved.write(original)
    save(path, encode(updated), original)
    return shlex.quote(backup)


def saved_record():
    if RECORD.is_symlink():
        raise SetupError("Restore node/.settlement.json as a regular file before setup.")
    if not RECORD.exists():
        return {}
    try:
        record = json.loads(read_file(RECORD), object_pairs_hook=unique_object)
    except (OSError, ValueError, RecursionError) as exc:
        raise SetupError("Cannot read node/.settlement.json. Check the original settlement record.") from exc
    if (not isinstance(record, dict) or not isinstance(record.get("path"), str)
            or not Path(record["path"]).is_absolute()
            or not all(isinstance(record.get(k), str) and ADDRESS.fullmatch(record[k])
                       for k in ("payer", "payment"))
            or record.get("state") not in ("fresh", "existing", "submitted", "ready")):
        raise SetupError("Invalid node/.settlement.json. Restore the saved settlement record before retrying.")
    return record


def setting(data, name, value=None):
    # Do not source .env. Refuse ambiguous assignments and preserve unrelated bytes.
    key = name.encode()
    lines = data.splitlines(keepends=True)
    matches = [i for i, line in enumerate(lines) if
               re.match(rb"^\s*(?:export\s+)?" + key + rb"\s*(?:[=:]|$)", line)]
    if not matches:
        if value is None:
            return ""
        newline = b"\r\n" if b"\r\n" in data else b"\n"
        return data + (b"" if data.endswith(b"\n") else newline) + key + b"=" + value.encode() + newline
    if len(matches) != 1 or not lines[matches[0]].startswith(key + b"="):
        raise SetupError(f"Keep a single plain {name}= line in node/.env.")
    i = matches[0]
    old = lines[i].rstrip(b"\r\n")
    if value is None:
        return old.split(b"=", 1)[1].decode()
    lines[i] = key + b"=" + value.encode() + lines[i][len(old):]
    return b"".join(lines)


def schema(image):
    value = docker("image", "inspect", "--format", '{{index .Config.Labels "org.solanavault.arber.operator-schema"}}', image)
    if value in ("", "<no value>"):
        return 1
    if value != "2":
        raise SetupError("Unknown image requirements. Update the operator checkout before continuing.")
    return 2


def rpc(method, params=()):
    connection = http.client.HTTPConnection("127.0.0.1", 8899, timeout=3)
    try:
        connection.request("POST", "/", json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                                     "params": params}), {"Content-Type": "application/json"})
        response = connection.getresponse()
        data = response.read(65537)
        if response.status != 200 or len(data) > 65536:
            raise ValueError
        return json.loads(data)["result"]
    finally:
        connection.close()


def service_issue(service, payment):
    if not isinstance(service, dict) or not service:
        return "Cannot read getVaultMevStatus on 127.0.0.1:8899. Check local RPC and --full-rpc-api."
    if service.get("enabled") is not True:
        return "Vault MEV is disabled. Start the validator with --vault-mev-config."
    if service.get("protocolVersion") != 11:
        return "The running validator needs a Vault MEV protocol v11 build."
    if not service.get("priorityFeeWallet"):
        return "No payment signer loaded. Check --vault-mev-priority-fee-keypair."
    if service["priorityFeeWallet"] != payment:
        return "Loaded signer changed. Reconcile the validator settings before continuing."
    if service.get("settlementProgram") != PROGRAM:
        problem = "Wrong settlement program loaded." if service.get("settlementProgram") else "No settlement program loaded."
        return f"{problem}\n      {PROGRAM_UPGRADE}"
    return None


def service_matches(service, payment):
    return service_issue(service, payment) is None


def launch():
    processes = list(validator_processes(Path("/proc"), os.environ.get("ARBER_VALIDATOR_PID")))
    if len(processes) > 1:
        raise SetupError("Multiple validators. Set ARBER_VALIDATOR_PID and retry.")
    if not processes and os.environ.get("ARBER_VALIDATOR_PID"):
        raise SetupError("Cannot find ARBER_VALIDATOR_PID. Check the validator process and retry.")
    args = []
    if processes:
        if processes[0].stat().st_uid != os.getuid():
            raise SetupError("Run setup as the validator user.")
        args = os.fsdecode(read_file(processes[0] / "cmdline")).rstrip("\0").split("\0")
    config = option(args, "--vault-mev-config")
    supplied = os.environ.get("ARBER_VALIDATOR_CONFIG")
    if supplied and config and Path(supplied).resolve() != Path(config).resolve():
        raise SetupError("ARBER_VALIDATOR_CONFIG differs from the running validator. Check its launch command.")
    config = config or supplied
    if config and (not Path(config).is_absolute() or any(ord(c) < 32 for c in config)):
        raise SetupError("Use an absolute path for --vault-mev-config.")
    signer = option(args, "--vault-mev-priority-fee-keypair")
    return (Path(config) if config else None, Path(signer) if signer else None,
            processes[0] if processes else None)


def public_key(path):
    if (path.is_symlink() or not path.is_file() or path.stat().st_uid != os.getuid()
            or stat.S_IMODE(path.stat().st_mode) != 0o600):
        raise SetupError("Use a regular keypair file owned by the validator user with mode 0600.")
    try:
        pubkey = subprocess.run(["solana-keygen", "pubkey", str(path.resolve())], check=True,
                                capture_output=True, stdin=subprocess.DEVNULL, timeout=10,
                                text=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise SetupError("Install solana-keygen and check keypair validity and permissions.")
    if not ADDRESS.fullmatch(pubkey):
        raise SetupError("Cannot derive a valid public address. Check the keypair.")
    return pubkey


def check_path(path, data):
    if setting(data, "ARBER_PRIORITY_FEE_KEYPAIR"):
        raise SetupError("Remove ARBER_PRIORITY_FEE_KEYPAIR from node/.env. Use it only on the host.")
    if not path.is_absolute() or path.is_symlink() or any(ord(c) < 32 for c in str(path)):
        raise SetupError("Use an absolute, regular validator-only payment keypair path.")
    state = Path(setting(data, "ARBER_DATA_DIR") or "./data")
    config = json.loads(docker("compose", "--env-file", str(ENV), "-p", PROJECT, "-f",
                               str(NODE / "compose.yaml"), "config", "--format", "json"))
    service = config["services"]["arber"]
    mounts = [NODE / "keys", NODE / state, Path("/run/arber-ipc")]
    payer_mount = False
    for volume in service["volumes"]:
        if volume["type"] == "bind":
            source = Path(volume["source"]).resolve()
            mounts.append(source)
            if volume.get("target") == "/run/secrets/arber" and volume.get("read_only") is True:
                payer_mount = source == PAYER.parent.resolve()
    for mount in mounts:
        if mount.resolve() == path.resolve() or mount.resolve() in path.resolve().parents:
            raise SetupError("Keep the payment keypair outside every Docker mount.")
    if path.exists() and path.stat().st_nlink != 1:
        raise SetupError("Use a payment keypair with no hard links outside its private directory.")
    if not payer_mount:
        raise SetupError("Restore the read-only node/keys mount in node/compose.yaml.")
    installed = setting(ENV.read_bytes(), PAYMENT)
    if installed and installed != service.get("environment", {}).get(PAYMENT):
        raise SetupError("Ensure Compose uses the payment public address from node/.env.")


def generate(path):
    if path.parent.is_symlink() or path.is_symlink() or path.exists():
        raise SetupError("Check the keypair path. Existing keys will never be replaced.")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.stat().st_uid != os.getuid() or path.parent.stat().st_mode & 0o077:
        raise SetupError(f"Set {path.parent} permissions to 0700.")
    # link() cannot replace a concurrently installed key. Never capture a seed phrase.
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        candidate = Path(tmp) / "signer.json"
        subprocess.run(["solana-keygen", "new", "--silent", "--no-bip39-passphrase", "--outfile",
                        str(candidate)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       stdin=subprocess.DEVNULL, timeout=15)
        candidate.chmod(0o600)
        public_key(candidate)
        os.link(candidate, path)
    status("OK", f"Created {path}. Back it up securely.", "      ")


def trading_payer(data, migrating):
    if not PAYER.exists():
        if migrating or RECORD.exists() or RECORD.is_symlink() or setting(data, PAYMENT):
            raise SetupError("Restore the existing trading key at node/keys/payer.json with mode 0600.")
        if not confirm("No trading payer. Generate a dedicated trading key at node/keys/payer.json?"):
            raise SetupError("Install a dedicated trading key at node/keys/payer.json with mode 0600 and retry.")
        generate(PAYER)
    return public_key(PAYER)


def keypair(payer, data, running_key, active, *, allow_change=False):
    previous = saved_record()
    configured = setting(data, PAYMENT)
    paths = [p for p in (running_key, Path(os.environ["ARBER_PRIORITY_FEE_KEYPAIR"])
                         if os.environ.get("ARBER_PRIORITY_FEE_KEYPAIR") else None,
                         Path(previous["path"]) if previous else None,
                         KEY.absolute() if KEY.exists() or KEY.is_symlink() else None) if p]
    path = paths[0] if paths else KEY.absolute()
    check_path(path, data)
    if any(p.resolve() != path.resolve() for p in paths):
        raise SetupError("Conflicting payment keypair paths. Resolve the validator and installation settings first.")
    changing = bool(previous) and previous["payer"] != payer
    if changing and not allow_change:
        raise SetupError("Trading wallet changed. Stop Arber and run ./arber init to review the change.")
    if not previous and (configured or active) and not paths:
        raise SetupError("Restore the existing signer and supply ARBER_PRIORITY_FEE_KEYPAIR on the host.")
    fresh = False
    if not path.exists():
        if paths or configured or active:
            raise SetupError("Payment key missing. Restore the existing signer. No replacement was generated.")
        print("      The validator needs its own payment signer outside Docker.")
        print("      Setup can fund it from the trading wallet to exactly the cluster rent minimum.")
        print("      Never send working SOL to the payment address.")
        if not confirm("Generate a dedicated payment keypair on this host?"):
            raise SetupPaused("Approve payment key creation interactively or supply ARBER_PRIORITY_FEE_KEYPAIR on the host.")
        generate(path)
        fresh = True
    payment = public_key(path)
    if payment in (payer, setting(data, CLEANUP)):
        raise SetupError("Use different trading, cleanup and payment addresses.")
    if active and active != payment:
        raise SetupError("Validator loaded a different payment signer. Check --vault-mev-priority-fee-keypair.")
    if any(value and value != payment for value in (previous.get("payment"), configured)):
        raise SetupError("Local keypair and saved payment address differ. Reconcile before continuing.")
    if changing:
        # Keep the original record until the operator approves both the payer
        # and any edits required by the validator config.
        return previous
    record = dict(previous, path=str(path), payer=payer, payment=payment,
                  state="fresh" if fresh else previous.get("state", "existing"))
    if record != previous:
        save(RECORD, encode(record))
    return record


def confirm_payer_change(record, payer):
    if record["state"] == "submitted":
        raise SetupError("Previous setup transaction unconfirmed. Restore the previous trading wallet and "
                         "reconcile its transaction history with ./arber init before changing payers.")
    raw = read_file(RECORD)
    if json.loads(raw, object_pairs_hook=unique_object) != record:
        raise SetupError("Settlement record changed. Rerun ./arber init.")
    status("WARNING", "Trading wallet changed", "      ")
    print("      Saved payer     ", record["payer"])
    print("      Current payer   ", payer)
    print("      Payment signer and funding history will be preserved.")
    if not confirm("Back up the settlement record and switch Arber to the current payer?"):
        raise SetupError("Saved payer unchanged. Restore the original key or confirm the switch in a terminal.")
    return raw


def switch_payer(record, payer, raw):
    if public_key(PAYER) != payer or public_key(Path(record["path"])) != record["payment"]:
        raise SetupError("Wallet changed during setup. Rerun ./arber init before continuing.")
    # The snapshot and WSOL account belong to the payer. Only a genuinely
    # new, never-funded payment key may still be eligible for initial funding.
    updated = dict(record, payer=payer, state="fresh" if record["state"] == "fresh" else "existing")
    backup = backup_and_save(RECORD, raw, updated)
    status("OK", "Trading wallet updated. Backup " + backup, "      ")
    return updated


def invoke(image, payer, action, data=None, fresh=False, approval=None):
    args = ["run", "--rm", "--pull", "never", "--platform", "linux/amd64", "--network",
            "none" if action == "profile" else "host", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--user", f"{os.getuid()}:{os.getgid()}"]
    if data is not None:
        for name in (CLEANUP, PAYMENT, "ARBER_MAX_POOLS"):
            args.extend(["-e", name + "=" + setting(data, name)])
    if action == "apply":
        if not approval or not ADDRESS.fullmatch(approval):
            raise SetupError("Review a fresh simulation before approving setup.")
        args.extend(["--mount", f"type=bind,src={PAYER.resolve()},dst=/run/secrets/arber/payer.json,readonly"])
    args.extend([image, "--operator", action, "--payer-pubkey", payer])
    if fresh:
        args.append("--fund-new")
    if approval:
        args.extend(["--approval", approval])
    try:
        result = subprocess.run(["docker", *args], capture_output=True, check=True, stdin=subprocess.DEVNULL,
                                timeout=120 if approval else 35, text=True)
        return json.loads(result.stdout)
    except subprocess.CalledProcessError as err:
        # Only known hints. Do not copy Docker, RPC or application output to the terminal.
        if action == "prepare" and any(marker in err.stderr for marker in (
                "Fund the trading wallet first", "Trading wallet needs SOL", "Leave trading SOL",
                "Insufficient trading wallet balance")):
            raise FundingNeeded("Add SOL to the trading wallet for rent, fees and working funds.")
        for marker, hint in (
            ("off rent", "Stop Arber and reconcile the payment reserve after outstanding blockhashes expire."),
            ("system account", "Check account ownership. The payment wallet must be a plain system account."),
            ("trading wallet", "Check trading SOL for rent and fees, payer permissions and the WSOL account."),
            ("snapshot", "Check the payer snapshot. Run ./arber init to prepare missing accounts."),
            ("Simulation failed", "Check trading SOL and the deployed swapper and SPL Token unwrap instructions."),
            ("Swapper program unavailable", "Check the local RPC cluster and deploy the matching swapper."),
            ("different trading", "Use separate validator, trading, cleanup and payment addresses."),
            ("compatible Vault", "Enable the Vault v11 service with --vault-mev-config and restart the validator."),
            ("changed since approval", "Transaction changed. Reconcile accounts and review a new simulation."),
            ("getVaultMevProgramAccountsStatus", "Enable the Vault program account index and full RPC."),
            ("arber_program_index", "Missing Vault index coverage. Apply the generated rules and restart the validator."),
            ("getVaultMevStatus", "Upgrade the validator to a v11 build with getVaultMevStatus and enable full RPC."),
            # Older images referred to an environment variable in this error.
            ("VAULT_MEV_PROGRAM_ID", PROGRAM_UPGRADE + " Restart manually during maintenance."),
            ("Validator settlement program mismatch", PROGRAM_UPGRADE + " Restart manually during maintenance."),
            ("priority-fee-keypair", "Check --vault-mev-priority-fee-keypair and restart the validator."),
        ):
            if marker in err.stderr:
                if marker in ("compatible Vault", "arber_program_index", "priority-fee-keypair"):
                    raise SettingsNeeded(hint)
                raise SetupError(hint)
        raise SetupError("Image check failed. Check local RPC, payer, wallet addresses and validator coverage.")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def index_mode(live, *, migrating=False):
    # The running binary and the one that will read this file may differ.
    override = os.environ.get("ARBER_VALIDATOR_INDEX_CONFIG")
    mode = override or live.get("indexConfig")
    if mode not in (None, "program_accounts", "arber_program_index"):
        raise SetupError("Unknown index format. Check ARBER_VALIDATOR_INDEX_CONFIG and the validator version.")
    if mode == "program_accounts" and not override:
        status("WARNING", "The running validator requires explicit program_accounts.", "      ")
        if confirm("Prepare compact settings for an upgrade to a validator with arber_program_index support?"):
            mode = "arber_program_index"
    if not migrating and mode != "program_accounts" and live.get("indexConfig") != "arber_program_index":
        status("WARNING", "Compact index selected. For older validator binaries see README.md.", "      ")
    return mode or "arber_program_index"


def compact_index(profile):
    # These groups default off. v0.3.13 still checks Kamino and Marginfi
    # queries at startup, even without an operator liquidation setting.
    owners = {rule["program"] for rule in profile["program_accounts"]}
    groups = {
        "kamino": "KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD",
        "marginfi": "MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA",
        "save": "So1endDq2YkqhipRh3WViPa8hdiSpxWy6z3Z6tMCpAo",
    }
    index = {"enabled": True, "payer": profile["payer"]}
    selected = {name: True for name, program in groups.items() if program in owners}
    if selected:
        index["liquidation"] = selected
    return index


def merge(existing, generated, required_rules=(), *, previous_payer=None):
    result = dict(existing)
    result["ipc_control_path"] = generated["ipc_control_path"]
    result["get_account_socket"] = {**existing.get("get_account_socket", {}), **generated["get_account_socket"]}
    rules = result.get("program_accounts", [])
    if not isinstance(rules, list) or not all(isinstance(rule, dict) for rule in rules):
        raise SetupError("Expected an array of program_accounts rules.")
    for required in generated.get("program_accounts", required_rules):
        for previous in rules:
            if previous.get("program") == required["program"] and (
                    previous.get("partition_pubkey_offset") != required.get("partition_pubkey_offset")):
                raise SetupError("Conflicting program index partition. Review the existing rules.")
    if "program_accounts" in generated:
        if "arber_program_index" in result:
            raise SetupError("Compact settings already exist. Check the target validator version before downgrading.")
        rules = [dict(rule) for rule in rules]
        for required in generated["program_accounts"]:
            key = {k: v for k, v in required.items() if k != "protected" and v not in (None, [])}
            for previous in rules:
                if {k: v for k, v in previous.items() if k != "protected" and v not in (None, [])} == key:
                    if required["protected"]:
                        previous["protected"] = True
                    break
            else:
                rules.append(required)
        result["program_accounts"] = rules
    else:
        # Only remove exact image exports. Keep custom filters, protection,
        # additional payers and unknown settings intact.
        current = result.get("arber_program_index", {})
        # A manually disabled group may rely on explicit rules for coverage.
        # Avoid guessing which filters are redundant in that case.
        switches = ("global_alts", "pumpswap_detours", "dormant_siblings", "jupiter_venues")
        if any(current.get(key) is False for key in switches):
            custom = rules
        else:
            custom = [rule for rule in rules if rule not in required_rules]
        if custom:
            result["program_accounts"] = custom
        else:
            result.pop("program_accounts", None)
        if "max_keys" in current:
            raise SetupError("Remove obsolete arber_program_index.max_keys before upgrading.")
        if current.get("payer") and current["payer"] not in (generated["arber_program_index"]["payer"], previous_payer):
            raise SetupError("Existing index covers a different payer. Review arber_program_index.payer manually.")
        compact = generated["arber_program_index"]
        index = {**current, **compact}
        if "liquidation" in compact:
            index["liquidation"] = {**current.get("liquidation", {}), **compact["liquidation"]}
        result["arber_program_index"] = index
    return result


def configure(profile, config, mode, *, previous_payer=None):
    generated = {"ipc_control_path": "/run/arber-ipc/validator/control",
                 "get_account_socket": {"enabled": True, "socket_path": "/run/arber-ipc/validator/accounts.sock"}}
    if mode == "arber_program_index":
        generated[mode] = compact_index(profile)
    elif mode == "program_accounts":
        generated[mode] = profile[mode]
    else:
        raise SetupError("Unsupported Vault index format. Use a matching validator.")
    output = NODE / "vault-mev.generated.json"
    if output.is_symlink():
        raise SetupError("Restore the generated validator file as a regular file.")
    # An operator may have adopted the generated JSON as the active config.
    # Preserve edits there and stage a separate proposal for manual merges.
    if not config and output.exists():
        config = output.absolute()
    payload = encode(generated)
    if output.exists() and read_file(output) != payload:
        output = NODE / "vault-mev.proposed.json"
        if output.is_symlink():
            raise SetupError("Restore the proposed validator file as a regular file.")
        if output.exists() and read_file(output) != payload:
            fd, name = tempfile.mkstemp(prefix="vault-mev.proposed-", suffix=".json", dir=NODE)
            with os.fdopen(fd, "wb") as saved:
                saved.write(payload)
            output = Path(name)
    if not output.exists() and (not config or config.resolve() != output.resolve()):
        with output.open("xb") as new:
            os.fchmod(new.fileno(), 0o600)
            new.write(payload)
    if not config:
        return output.absolute(), False
    filename = shlex.quote(str(config.absolute()))
    if not config.exists() and not config.is_symlink():
        if confirm(f"Create the validator config at {filename}?"):
            with config.open("xb") as new:
                os.fchmod(new.fileno(), 0o600)
                new.write(payload)
            return config, True
        return None, False
    try:
        if (config.is_symlink() or config.stat().st_uid != os.getuid() or not config.is_file()
                or config.stat().st_nlink != 1):
            raise ValueError
        raw = read_file(config)
        parsed = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(parsed, dict):
            raise ValueError
        updated = merge(parsed, generated, profile["program_accounts"], previous_payer=previous_payer)
    except SetupError as exc:
        status("WARNING", f"{exc} Merge {output} manually.", "      ")
        return None, False
    except (OSError, ValueError, TypeError, AttributeError):
        status("WARNING", f"Merge {output} manually. Preserve unrelated validator settings.", "      ")
        return None, False
    prompt = f"Back up {filename} and apply the IPC and index settings?"
    payer_only = False
    if mode == "arber_program_index" and updated != parsed:
        kept = len(updated.get("program_accounts", []))
        removed = len(parsed.get("program_accounts", [])) - kept
        if removed:
            print(f"      Matching image rules replaced by compact settings: {removed}. Explicit rules retained: {kept}.")
        prompt = f"Back up {filename} and apply the compact Arber index and IPC settings?"
        index = parsed.get("arber_program_index", {})
        if previous_payer and index.get("payer") == previous_payer:
            payer_only = updated == dict(parsed, arber_program_index=dict(index, payer=profile["payer"]))
            prompt = f"Back up {filename} and update the validator index to the current payer?"
            if not payer_only:
                print("      This also applies the generated IPC and index settings.")
    if updated != parsed and confirm(prompt):
        backup = backup_and_save(config, raw, updated)
        status("OK", "Config updated. Backup " + backup, "      ")
        # The live coverage check can prove a payer-only edit is already loaded.
        return config, not payer_only
    if updated != parsed:
        status("WARNING", f"Merge {output} manually before the validator restart.", "      ")
        return None, False
    return config, False


def provision(image, data, record, genesis=None):
    fresh = record["state"] == "fresh"
    result = invoke(image, record["payer"], "prepare", data, fresh)
    if genesis is not None and result.get("genesis") != genesis:
        raise SetupError("RPC cluster changed. Check the validator before retrying.")
    if not result["ready"]:
        if (result["payer"] != record["payer"] or result["payment"] != record["payment"]
                or (result["funding"] and (not fresh or result["funding"] != result["reserve"]))):
            raise SetupError("Unexpected setup recipient or reserve. No SOL sent.")
        print("      Local RPC http://127.0.0.1:8899   Genesis", result["genesis"])
        print("      Trading wallet and fee payer", result["payer"])
        print("      Payment wallet", result["payment"], " funding", amount(result["funding"]))
        print("      Snapshot", result["snapshot"], " rent", result["snapshotRent"], "lamports")
        print("      WSOL account", result["wsol"], " rent", result["wsolRent"], "lamports")
        print("      Fee", amount(result["fee"]), "   Total from trading wallet", amount(result["total"]))
        if not confirm("Simulation passed. Sign and send this one setup transaction from the trading wallet?"):
            raise SetupPaused("Account setup requires your approval.")
        if not service_matches(service_status(), record["payment"]):
            raise SetupError("Validator configuration changed. No SOL sent. Recheck the signer and program.")
        # Disable funding retries before submission. A timeout is not proof of failure.
        record["state"] = "submitted"
        save(RECORD, encode(record))
        try:
            result = invoke(image, record["payer"], "apply", data, fresh, result["approval"])
        except FAILURES as exc:
            hint = str(exc) + " " if isinstance(exc, SetupError) else ""
            raise SetupError(hint + "Setup unconfirmed. Check trading wallet history before retrying. "
                             "Automatic reserve funding is disabled for this signer.")
        if not result["ready"]:
            raise SetupError("Check trading wallet history before retrying.")
        if result.get("signature"):
            status("OK", "Confirmed setup " + result["signature"], "      ")
    record["state"] = "ready"
    save(RECORD, encode(record))
    return result


def service_status():
    try:
        live = rpc("getVaultMevStatus")
    except FAILURES:
        return {}
    if not isinstance(live, dict):
        raise SetupError("Malformed validator status. Check the local RPC endpoint.")
    return live


def coverage(profile):
    # The validator may still be using its previous configuration. Query the
    # loaded rules even when the file on disk looks correct.
    rules = [{key: value for key, value in rule.items() if key != "protected"}
             for rule in profile["program_accounts"]]
    try:
        covered = rpc("getVaultMevProgramAccountsStatus", [rules])["covered"]
    except FAILURES as exc:
        raise SetupError("Check getVaultMevProgramAccountsStatus, the local RPC and --full-rpc-api.") from exc
    if not rules or not isinstance(covered, list) or len(covered) != len(rules) or not all(
            isinstance(value, bool) for value in covered):
        raise SetupError("Invalid Vault index status. Check the validator version and RPC response.")
    return covered


def validator_index_settings():
    # Process discovery, permissions and JSON5 warnings have their own doctor
    # step. Never guess a config path or treat an unreadable file as a match.
    advice = None
    try:
        config, _, process = launch()
        advice = standard_index_advice(process)
        if config:
            data = json.loads(read_file(config), object_pairs_hook=unique_object)
            index = data.get("arber_program_index", {})
            payer = index.get("payer")
            if index.get("enabled") is True and isinstance(payer, str) and ADDRESS.fullmatch(payer):
                return payer, advice
    except FAILURES + (AttributeError, RecursionError):
        pass
    return None, advice


# Identify the actual uncovered filters. A gap of three can also be unrelated
# to the wallet, for example when optional program groups are disabled.
PAYER_FILTERS = {
    ("AddressLookupTab1e1111111111111111111111111", 22): "lookup tables",
    ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", 32): "SPL Token",
    ("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb", 32): "Token-2022",
}


def payer_filter(rule):
    for offset, value in rule.get("memcmp") or ():
        name = PAYER_FILTERS.get((rule["program"], offset))
        if name and len(value) == 32:
            return name
    return None


def check_coverage(profile, *, index_payer=None, image=None, migrating=False):
    covered = coverage(profile)
    payer = profile["payer"]
    count = f"{sum(covered)}/{len(covered)} queries covered"
    if index_payer and index_payer != payer:
        raise SetupError(f"Validator index payer differs on disk. Live RPC reports {count}.\n"
                         f"      Current payer    {payer}\n      Configured payer {index_payer}\n"
                         "      Run ./arber init to review arber_program_index.payer before the next restart.")
    if all(covered):
        return len(covered)
    if migrating:
        raise SettingsNeeded(f"Only {count}. Check the generated validator index for the trading payer. "
                             "Restart manually after any changes and wait for catch-up.")
    missing = [payer_filter(rule) for rule, ok in zip(profile["program_accounts"], covered) if not ok]
    if all(missing):
        lines = [f"Only {count}.", f"Missing payer filters for {', '.join(missing)}."]
        if image:
            previous = saved_record().get("payer")
            if previous and previous != payer:
                # The RPC reports rule matches, never the active payer itself.
                # Only claim coverage of the old wallet after checking its profile.
                try:
                    old = coverage(image_profile(image, previous))
                    lines.append(f"Saved payer has {sum(old)}/{len(old)} queries covered on the running validator.")
                except FAILURES:
                    lines.append("Could not verify coverage for the saved payer.")
        if index_payer == payer:
            lines.append("The config on disk matches the current payer.")
            lines.append("Restart the validator manually during maintenance. After catch-up, rerun ./arber init.")
        else:
            lines.append("Check the validator index for the current payer with ./arber init before restarting.")
        raise SetupError("\n      ".join(lines))
    raise SettingsNeeded(f"Only {count}. Check the validator index rules with ./arber init "
                         "before restarting during maintenance.")


def readiness_issue(profile, *, index_payer=None, migrating=False):
    try:
        if rpc("getHealth") != "ok":
            return "Validator is catching up. Wait for getHealth to return ok."
    except FAILURES:
        return "Local RPC health check failed. Check getHealth on 127.0.0.1:8899 and wait for catch-up."
    try:
        check_coverage(profile, index_payer=index_payer, migrating=migrating)
    except SetupError as exc:
        return str(exc)
    return None


def wait_for_service(record, process, changed, profile, require_compact=False, announced=None):
    # A running service may still report the old settings after a successful disk edit.
    previous = None
    while True:
        live = service_status()
        issue = service_issue(live, record["payment"])
        if live.get("priorityFeeWallet") and live["priorityFeeWallet"] != record["payment"]:
            raise SetupError(issue)
        older = require_compact and live.get("indexConfig") == "program_accounts"
        if older:
            issue = "Restart during maintenance with a binary that supports arber_program_index."
        elif not issue and changed and process and process.exists():
            issue = "The running validator has not loaded the new settings."
        needs_restart = bool(issue and (live or changed))
        if not issue:
            issue = readiness_issue(profile, index_payer=profile["payer"] if require_compact else None)
        if not issue:
            status("OK", "Vault v11, payment signer and settlement program verified", "      ")
            return
        if issue != previous:
            if issue != announced:
                status("WARNING", issue, "      ")
            announced = None
            if needs_restart and not older:
                print("      Apply with a manual restart during maintenance, then wait for catch-up.")
            previous = issue
        else:
            print("      No change yet.")
        if not confirm("Recheck now?"):
            raise SetupPaused()


def amount(lamports):
    if type(lamports) is not int or not 0 <= lamports < 2**64:
        raise SetupError("Invalid lamport amount. Check local RPC before funding.")
    whole, part = divmod(lamports, 1_000_000_000)
    return f"{whole}.{part:09d} SOL ({lamports:,} lamports)"


def funding_guide(record):
    # Advisory only. The image rechecks account ownership, rent, fees and simulation.
    confirmed = {"commitment": "confirmed"}
    rent = rpc("getMinimumBalanceForRentExemption", [0, confirmed])
    genesis = rpc("getGenesisHash")
    if not isinstance(genesis, str) or not ADDRESS.fullmatch(genesis) or not rent:
        raise SetupError("Cannot verify cluster or rent. Check the validator RPC.")
    reserve = amount(rent)
    payment = rpc("getBalance", [record["payment"], confirmed])["value"]
    current = amount(payment)
    if payment == rent and record["state"] == "fresh":
        # A deposit observed outside setup must never be treated as a brand-new signer again.
        record["state"] = "existing"
        save(RECORD, encode(record))
    if payment != rent:
        if record["state"] != "fresh" or payment != 0:
            raise SetupError(f"Payment reserve off rent. Found {current}, expected {reserve}. "
                             "No automatic top-up. Check transaction history before retrying.")
        print("      Setup can fund the payment reserve of", reserve, "from the trading wallet.")
    while True:
        balance = rpc("getBalance", [record["payer"], confirmed])["value"]
        trading = amount(balance)
        if balance > rent + (rent if payment == 0 else 0):
            return genesis
        print("      Local RPC http://127.0.0.1:8899   Genesis", genesis)
        print("      Trading balance", trading)
        print("      Send SOL only to this trading address. Do not fund the payment wallet.")
        print("      " + record["payer"])
        # Current v11 snapshot and SPL Token account sizes. These estimates
        # never determine a transfer. The image simulates the actual costs.
        estimate = rent + (rent if payment == 0 else 0)
        for size in (73, 165):
            extra = rpc("getMinimumBalanceForRentExemption", [size, confirmed])
            amount(extra)
            estimate += extra
        print("      Budget", amount(estimate), "for rent if all setup accounts are new.")
        print("      Leave additional SOL for fees and trading. Existing accounts are skipped.")
        if not confirm("Recheck the trading balance now? Choose no to resume later with ./arber init."):
            raise SetupError("Funding pending. Rerun ./arber init after funding the trading wallet.")


def image_profile(image, payer):
    profile = invoke(image, payer, "profile")
    if profile["payer"] != payer or profile["program"] != PROGRAM or profile["protocol"] != 11:
        raise SetupError("Unexpected settlement program, payer or protocol. Check the release.")
    if not profile["program_accounts"]:
        raise SetupError("Empty discovery profile. Check the installed image.")
    return profile


def show_launcher_changes(issue, record, target, config, signer):
    if issue:
        status("WARNING", issue, "      ")
    if not config:
        print("      --vault-mev-config", shlex.quote(str(target)))
    if not signer:
        print("      --vault-mev-priority-fee-keypair", shlex.quote(record["path"]))
    if not issue:
        print("      Check --rpc-port 8899 and --full-rpc-api in the validator launcher.")


def check_migration(profile, process, *, running, needs_restart):
    advice = standard_index_advice(process)
    if advice:
        print("      " + advice)
    if running or needs_restart:
        steps = []
        if running:
            steps.append("Stop Arber with ./arber stop.")
        if needs_restart:
            steps.append("Use the latest SolanaVault/jito-solana vault/v4.5.1-jito with the prepared settings.")
            steps.append("Restart the validator manually and wait for catch-up.")
        raise SetupPaused("Continue during maintenance." +
                          "".join(f"\n      {i}. {step}" for i, step in enumerate(steps, 1)))
    # A v11 status alone does not prove that the loaded index covers this payer.
    # Check before asking to fund the payment signer, as well as during preflight.
    problem = readiness_issue(profile, migrating=True)
    if problem:
        raise SetupPaused(problem)
    status("OK", "Validator ready. Vault index and priority fee settings verified", "      ")


def prepare(image, data, migrating=False, running=False, *, action="init"):
    original = data
    config, signer, process = launch()
    live = service_status()
    mode = index_mode(live, migrating=migrating)
    payer = trading_payer(data, migrating)
    profile = image_profile(image, payer)
    record = keypair(payer, data, signer, live.get("priorityFeeWallet"),
                     allow_change=action == "init" and not migrating and not running)
    previous_payer = record["payer"] if record["payer"] != payer else None
    if previous_payer:
        original_record = confirm_payer_change(record, payer)
    data = setting(data, PAYMENT, record["payment"])
    cleanup = setting(data, CLEANUP)
    if (not migrating and action != "stage" and sys.stdin.isatty()
            and (not ADDRESS.fullmatch(cleanup) or cleanup in (payer, record["payment"]))):
        address = input("      Public cleanup destination (Enter to configure later) ").strip()
        if ADDRESS.fullmatch(address) and address not in (payer, record["payment"]):
            if action != "repair" or confirm(f"Save cleanup destination {address} in node/.env?"):
                data = setting(data, CLEANUP, address)
    target, changed = configure(profile, config, mode, previous_payer=previous_payer)
    if previous_payer:
        if not target:
            raise SetupError("Saved payer unchanged. Finish the validator config and rerun ./arber init.")
        if ENV.read_bytes() != original:
            raise SetupError("node/.env changed. Review the wallet settings and rerun ./arber init.")
        record = switch_payer(record, payer, original_record)
    if not migrating and data != original:
        save(ENV, data, original)
    # A missing built-in program or an unavailable RPC cannot be fixed by
    # rewriting a launcher that already has the required flags.
    issue = service_issue(live, record["payment"])
    if migrating and not live:
        # v10 does not expose getVaultMevStatus even when full RPC is healthy.
        issue = "Vault v11 status unavailable. Check the validator version and local full RPC after restart."
    # ARBER_VALIDATOR_CONFIG can identify a config file even when the running
    # process has not been started with it.
    config_flag = config
    if process and (issue or action == "repair"):
        args = os.fsdecode(read_file(process / "cmdline")).rstrip("\0").split("\0")
        config_flag = option(args, "--vault-mev-config")
        needs_launcher = not config_flag or not signer or not option(args, "--rpc-port") or "--full-rpc-api" not in args
    else:
        needs_launcher = bool(issue and (not config or not signer))
    announced = None
    if target and needs_launcher:
        show_launcher_changes(issue, record, target, config_flag, signer)
        announced = issue
        changed |= arber_launcher.configure(process, target, Path(record["path"]), confirm)
    elif issue and (migrating or action in ("stage", "repair") or not target):
        status("WARNING", issue, "      ")
    if action in ("stage", "repair"):
        # Even a healthy v11 endpoint must never enter the funding path here.
        if not target:
            raise SetupError("Finish the validator config merge manually or rerun ./arber init to approve it.")
        status("OK", "Validator config prepared at " + shlex.quote(str(target)), "      ")
        if action == "repair" and (changed or needs_launcher or issue):
            print("      Apply validator changes with a manual restart during maintenance.")
            print("      Wait for catch-up and rerun ./arber init.")
        return data
    if not ADDRESS.fullmatch(setting(data, CLEANUP)) or setting(data, CLEANUP) in (payer, record["payment"]):
        raise SetupError(f"Set {CLEANUP} to a distinct public address in node/.env and retry.")
    require_compact = bool(target) and mode == "arber_program_index"
    if migrating:
        if not target:
            raise SetupPaused("Finish the validator config merge before continuing.")
        older = require_compact and live.get("indexConfig") == "program_accounts"
        check_migration(profile, process, running=running, needs_restart=bool(changed or issue or older))
    else:
        if not target and (issue or readiness_issue(profile)):
            raise SetupError("No SOL sent. Finish validator configuration and retry.")
        wait_for_service(record, process, changed, profile, require_compact=require_compact, announced=announced)
    while True:
        genesis = funding_guide(record) if not migrating else None
        try:
            result = provision(image, data, record, genesis)
            break
        except FundingNeeded as exc:
            if migrating:
                raise SetupPaused(f"{exc}\n      Trading wallet {payer}") from exc
            if not confirm(f"{exc} Recheck after funding {payer}?"):
                raise
    if migrating:
        status("OK", f"Payment reserve {result['reserve']} lamports, snapshot and WSOL account ready", "      ")
    else:
        preflight(image, data, concise=True)
    return data


def preflight(image, data, *, concise=False):
    payer = public_key(PAYER)
    record = saved_record()
    configured = setting(data, PAYMENT)
    if not record:
        raise SettingsNeeded("Missing settlement record. Run ./arber init to verify the wallets.")
    issues = []
    if record["payer"] != payer:
        issues.extend(["Trading wallet changed", f"Saved payer      {record['payer']}",
                       f"Current payer    {payer}",
                       "If intentional, stop Arber and run ./arber init to migrate. Otherwise restore node/keys/payer.json."])
    if record["payment"] != configured:
        address = configured if ADDRESS.fullmatch(configured) else "missing or invalid"
        issues.extend(["Payment wallet mismatch", f"Saved payment    {record['payment']}",
                       f"Configured       {address}", f"Verify {PAYMENT} in node/.env against the payment signer."])
    if issues:
        error = SettingsNeeded if not configured and record["payer"] == payer else SetupError
        raise error("\n      ".join(issues))
    if record["state"] == "submitted":
        raise SetupError("Setup transaction unconfirmed. Check trading wallet history and rerun ./arber init.")
    if record["state"] != "ready":
        raise SetupError("Incomplete setup. Run ./arber init to verify the payment reserve, payer snapshot and WSOL account.")
    check_path(Path(record["path"]), data)
    if public_key(Path(record["path"])) != record["payment"]:
        raise SetupError("Restore the validator payment signer matching the saved public address.")
    result = invoke(image, payer, "preflight", data)
    if concise:
        status("OK", f"Reserve, snapshot and WSOL verified. Vault index coverage {result['rules']}/{result['rules']}", "      ")
    else:
        status("OK", "Protocol v11, signer, reserve, snapshot and unwrap simulation verified", "      ")
        status("OK", f"Vault index covers all {result['rules']} required rules", "      ")
    if not result["history"]:
        status("WARNING", "Enable RPC transaction history for historical landing reports.", "      ")


def main(action, image):
    try:
        if schema(image) == 1:
            if action in ("stage", "repair", "coverage"):
                raise SetupError("This image cannot prepare Vault v11 settings. Follow the upgrade guide.")
            return 0
        data = ENV.read_bytes()
        if action == "coverage":
            index_payer, advice = validator_index_settings()
            count = check_coverage(image_profile(image, public_key(PAYER)), index_payer=index_payer, image=image)
            print(f"All {count} image queries covered by the running validator")
            if advice:
                print("      " + advice)
        elif action in ("init", "stage", "repair"):
            if any(item["state"] not in ("created", "exited") for item in containers(PROJECT)):
                raise SetupError("Arber is active. Stop it before changing settlement settings.")
            prepare(image, data, action=action)
        else:
            preflight(image, data)
        return 0
    except SetupPaused as exc:
        if str(exc):
            status("WARNING", str(exc), "      ")
        print("      No SOL sent.")
        return 1
    except FAILURES as exc:
        message = (str(exc) if isinstance(exc, SetupError) else
                   "Check Docker, solana-keygen, local RPC and setup file permissions. Rerun ./arber init.")
        if action in ("init", "stage", "repair"):
            status("WARNING", message, "      ")
        else:
            print(message)
        return 3 if isinstance(exc, SettingsNeeded) else 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
