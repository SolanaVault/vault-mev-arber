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

from arber_cpu import validator_processes
from arber_setup import status
from arber_status import containers, docker
from arber_validator import option, read_file

NODE = Path("node")
ENV = NODE / ".env"
PAYER = NODE / "keys/payer.json"
KEY = NODE / "validator-keys/priority-fee.json"
RECORD = NODE / ".settlement.json"
PAYMENT = "ARBER_VAULT_MEV_PRIORITY_FEE_WALLET"
CLEANUP = "ARBER_ATA_CLEANER_DESTINATION_WALLET"
ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
PROGRAM = "B6k1xRwxA9GitJxEPz7NjHFv4Q9tTPChncj7cFhxLgsE"
PROJECT = "vault-mev-arber"
FAILURES = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, http.client.HTTPException)


class SetupError(ValueError):
    """Only these messages are safe for the terminal."""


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


def service_matches(service, payment):
    return (isinstance(service, dict) and service.get("enabled") is True
            and service.get("protocolVersion") == 11 and service.get("priorityFeeWallet") == payment
            and service.get("settlementProgram") == PROGRAM)


def launch():
    processes = list(validator_processes(Path("/proc"), os.environ.get("ARBER_VALIDATOR_PID")))
    if len(processes) > 1:
        raise SetupError("Multiple validators. Set ARBER_VALIDATOR_PID and retry.")
    if not processes and os.environ.get("ARBER_VALIDATOR_PID"):
        raise SetupError("Cannot find ARBER_VALIDATOR_PID. Check the validator process and retry.")
    args = []
    if processes:
        args = os.fsdecode(read_file(processes[0] / "cmdline")).rstrip("\0").split("\0")
    config = option(args, "--vault-mev-config")
    supplied = os.environ.get("ARBER_VALIDATOR_CONFIG")
    if supplied and config and Path(supplied).resolve() != Path(config).resolve():
        raise SetupError("ARBER_VALIDATOR_CONFIG differs from the running validator. Check its launch command.")
    config = config or supplied
    if config and (not Path(config).is_absolute() or any(ord(c) < 32 for c in config)):
        raise SetupError("Use an absolute path for --vault-mev-config.")
    signer = option(args, "--vault-mev-priority-fee-keypair")
    return Path(config) if config else None, Path(signer) if signer else None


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


def keypair(payer, data, running_key, active):
    if RECORD.is_symlink():
        raise SetupError("Restore node/.settlement.json as a regular file before setup.")
    previous = json.loads(read_file(RECORD)) if RECORD.exists() else {}
    configured = setting(data, PAYMENT)
    paths = [p for p in (running_key, Path(os.environ["ARBER_PRIORITY_FEE_KEYPAIR"])
                         if os.environ.get("ARBER_PRIORITY_FEE_KEYPAIR") else None,
                         Path(previous["path"]) if previous else None,
                         KEY.absolute() if KEY.exists() or KEY.is_symlink() else None) if p]
    path = paths[0] if paths else KEY.absolute()
    check_path(path, data)
    if any(p.resolve() != path.resolve() for p in paths):
        raise SetupError("Conflicting payment keypair paths. Resolve the validator and installation settings first.")
    if previous and previous["payer"] != payer:
        raise SetupError("Trading address changed. Review payer, snapshot and validator rules before migrating.")
    if not previous and (configured or active) and not paths:
        raise SetupError("Restore the existing signer and supply ARBER_PRIORITY_FEE_KEYPAIR on the host.")
    fresh = False
    if not path.exists():
        if paths or configured or active:
            raise SetupError("Payment key missing. Restore the existing signer. No replacement was generated.")
        if path.parent.is_symlink():
            raise SetupError("Use a private validator-keys directory without symlinks.")
        if not confirm("Generate a dedicated payment keypair on this host?"):
            raise SetupError("Run ./arber init interactively or supply ARBER_PRIORITY_FEE_KEYPAIR on the host.")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if path.parent.stat().st_uid != os.getuid() or path.parent.stat().st_mode & 0o077:
            raise SetupError("Set node/validator-keys permissions to 0700.")
        # Publish only a complete file. link() cannot replace a concurrently installed key.
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            candidate = Path(tmp) / "signer.json"
            subprocess.run(["solana-keygen", "new", "--silent", "--no-bip39-passphrase", "--outfile",
                            str(candidate)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           stdin=subprocess.DEVNULL, timeout=15)
            candidate.chmod(0o600)
            public_key(candidate)
            os.link(candidate, path)
        fresh = True
    payment = public_key(path)
    if payment in (payer, setting(data, CLEANUP)):
        raise SetupError("Use different trading, cleanup and payment addresses.")
    if any(value and value != payment for value in (previous.get("payment"), active, configured)):
        raise SetupError("Loaded signer, local keypair or saved payment address differs. Reconcile before continuing.")
    record = dict(path=str(path), payer=payer, payment=payment,
                  state="fresh" if fresh else previous.get("state", "existing"))
    if record != previous:
        save(RECORD, encode(record))
    return record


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
            ("VAULT_MEV_PROGRAM_ID", "Set VAULT_MEV_PROGRAM_ID in the validator service and restart it."),
            ("priority-fee-keypair", "Check --vault-mev-priority-fee-keypair and restart the validator."),
        ):
            if marker in err.stderr:
                raise SetupError(hint)
        raise SetupError("Image check failed. Check local RPC, payer, wallet addresses and validator coverage.")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def merge(existing, generated):
    result = dict(existing)
    result["ipc_control_path"] = generated["ipc_control_path"]
    result["get_account_socket"] = {**existing.get("get_account_socket", {}), **generated["get_account_socket"]}
    if "program_accounts" in generated:
        if "arber_program_index" in result:
            raise SetupError("Conflicting index formats. Review node/vault-mev.generated.json before merging.")
        rules = [dict(rule) for rule in result.get("program_accounts", [])]
        for required in generated["program_accounts"]:
            key = {k: v for k, v in required.items() if k != "protected" and v not in (None, [])}
            for previous in rules:
                if previous.get("program") == required["program"] and (
                        previous.get("partition_pubkey_offset") != required["partition_pubkey_offset"]):
                    raise SetupError("Conflicting program index partition. Review the existing rules.")
                if {k: v for k, v in previous.items() if k != "protected" and v not in (None, [])} == key:
                    if required["protected"]:
                        previous["protected"] = True
                    break
            else:
                rules.append(required)
        result["program_accounts"] = rules
    else:
        if "program_accounts" in result:
            raise SetupError("Conflicting index formats. Review node/vault-mev.generated.json before merging.")
        current = result.get("arber_program_index", {})
        if "max_keys" in current:
            raise SetupError("Remove obsolete arber_program_index.max_keys before upgrading.")
        if current.get("payer") and current["payer"] != generated["arber_program_index"]["payer"]:
            raise SetupError("Existing index covers a different payer. Review the configuration.")
        result["arber_program_index"] = {**current, **generated["arber_program_index"]}
    return result


def configure(profile, record, config, mode):
    generated = {"ipc_control_path": "/run/arber-ipc/validator/control",
                 "get_account_socket": {"enabled": True, "socket_path": "/run/arber-ipc/validator/accounts.sock"}}
    if mode == "arber_program_index":
        generated[mode] = {"enabled": True, "payer": record["payer"]}
    elif mode == "program_accounts":
        generated[mode] = profile[mode]
    else:
        raise SetupError("Unsupported Vault index format. Use a matching validator.")
    output = NODE / "vault-mev.generated.json"
    # This file may already be the active validator config, including local edits.
    # Always merge an existing file explicitly and preserve a private backup.
    if not config and output.exists():
        config = output.absolute()
    if config and config.resolve() == output.resolve():
        output = NODE / "vault-mev.proposed.json"
    if output.is_symlink():
        raise SetupError("Restore the generated validator file as a regular file.")
    if output.exists() and read_file(output) != encode(generated):
        fd, name = tempfile.mkstemp(prefix="vault-mev.proposed-", suffix=".json", dir=NODE)
        os.close(fd)
        output = Path(name)
    if not output.exists() or not output.stat().st_size:
        save(output, encode(generated))
    print("      Validator settings (merge into the existing service)")
    print("      --vault-mev-config", shlex.quote(str((config or output).absolute())))
    print("      --vault-mev-priority-fee-keypair", shlex.quote(record["path"]))
    print("      VAULT_MEV_PROGRAM_ID=" + profile["program"])
    print("      Back up the payment signer securely. Never mount it in Docker.")
    if not config:
        return
    try:
        if config.is_symlink() or config.stat().st_uid != os.getuid() or not config.is_file():
            raise ValueError
        raw = read_file(config)
        parsed = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(parsed, dict) or "ipc_control_path" not in parsed:
            raise ValueError
        updated = merge(parsed, generated)
    except SetupError as exc:
        status("WARNING", f"{exc} Merge {output} manually.", "      ")
        return
    except (OSError, ValueError, TypeError, AttributeError):
        status("WARNING", f"Merge {output} manually. Preserve unrelated validator settings.", "      ")
        return
    if updated != parsed and confirm("Back up and merge the generated IPC and index settings into the file above?"):
        fd, backup = tempfile.mkstemp(prefix=config.name + ".before-arber-", dir=config.parent)
        with os.fdopen(fd, "wb") as saved:
            saved.write(raw)
        save(config, encode(updated), raw)
        status("OK", "Merged. Backup " + shlex.quote(backup) + ". Restart the validator during maintenance.", "      ")
    elif updated != parsed:
        status("WARNING", f"Merge {output} manually before the validator restart.", "      ")


def provision(image, data, record):
    fresh = record["state"] == "fresh"
    result = invoke(image, record["payer"], "prepare", data, fresh)
    if not result["ready"]:
        print("      Local RPC http://127.0.0.1:8899   Genesis", result["genesis"])
        print("      Trading wallet and fee payer", result["payer"])
        print("      Payment wallet", result["payment"], " funding", result["funding"], "lamports")
        print("      Snapshot", result["snapshot"], " rent", result["snapshotRent"], "lamports")
        print("      WSOL account", result["wsol"], " rent", result["wsolRent"], "lamports")
        print(f"      Fee {result['fee']} lamports. Total {result['total']} lamports in SOL.")
        if not confirm("Simulation passed. Sign and send this one setup transaction from the trading wallet?"):
            raise SetupError("No SOL sent. Rerun interactively to complete account setup.")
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


def prepare(image, data, migrating=False, running=False):
    original = data
    if not PAYER.is_file():
        raise SetupError("Install the dedicated trading key at node/keys/payer.json with mode 0600 and retry.")
    payer = public_key(PAYER)
    config, signer = launch()
    try:
        live = rpc("getVaultMevStatus")
    except FAILURES:
        live = {}
    if not isinstance(live, dict):
        raise SetupError("Malformed validator status. Check the local RPC endpoint.")
    mode = live.get("indexConfig") or os.environ.get("ARBER_VALIDATOR_INDEX_CONFIG", "program_accounts")
    profile = invoke(image, payer, "profile")
    if profile["payer"] != payer or profile["program"] != PROGRAM or profile["protocol"] != 11:
        raise SetupError("Unexpected settlement program, payer or protocol. Check the release.")
    record = keypair(payer, data, signer, live.get("priorityFeeWallet"))
    status("OK", "Payment public address " + record["payment"], "      ")
    configure(profile, record, config, mode)
    data = setting(data, PAYMENT, record["payment"])
    if not setting(data, CLEANUP) and not migrating and sys.stdin.isatty():
        address = input("      Public cleanup destination (Enter to configure later) ").strip()
        if ADDRESS.fullmatch(address) and address not in (payer, record["payment"]):
            data = setting(data, CLEANUP, address)
    if not migrating and data != original:
        save(ENV, data, original)
    if not ADDRESS.fullmatch(setting(data, CLEANUP)) or setting(data, CLEANUP) in (payer, record["payment"]):
        raise SetupError(f"Set {CLEANUP} to a distinct public address in node/.env and retry.")
    if running:
        raise SetupError("Migration prepared. Stop Arber with ./arber stop before upgrading the validator. "
                         "After restart and catch-up, rerun ./arber upgrade.")
    if migrating and not service_matches(live, record["payment"]):
        raise SetupError("No SOL sent. Upgrade the validator, apply the signer and program above, and restart. "
                         "The local getVaultMevStatus must confirm the v11 settings before migration.")
    result = provision(image, data, record)
    status("OK", f"Payment reserve {result['reserve']} lamports, snapshot and WSOL account ready", "      ")
    if not migrating:
        print("      Apply the settings above. After any validator restart and catch-up, run ./arber doctor.")
    return data


def preflight(image, data):
    payer = public_key(PAYER)
    record = json.loads(read_file(RECORD)) if RECORD.is_file() else {}
    if record.get("payer") != payer or record.get("payment") != setting(data, PAYMENT):
        raise SetupError("Run ./arber init to reconcile the trading and payment addresses.")
    if record.get("state") != "ready":
        raise SetupError("Incomplete setup. Check trading wallet history and rerun ./arber init.")
    check_path(Path(record["path"]), data)
    if public_key(Path(record["path"])) != record["payment"]:
        raise SetupError("Restore the validator payment signer matching the saved public address.")
    result = invoke(image, payer, "preflight", data)
    status("OK", "Protocol v11, signer, reserve, snapshot and unwrap simulation verified", "      ")
    status("OK", f"Vault index covers all {result['rules']} required rules", "      ")
    if not result["history"]:
        status("WARNING", "Enable RPC transaction history for historical landing reports.", "      ")


def main(action, image):
    try:
        if schema(image) == 1:
            return 0
        data = ENV.read_bytes()
        if action == "init":
            if any(item["state"] not in ("created", "exited") for item in containers(PROJECT)):
                raise SetupError("Arber is active. Stop it before changing settlement settings.")
            prepare(image, data)
        else:
            preflight(image, data)
        return 0
    except FAILURES as exc:
        print(str(exc) if isinstance(exc, SetupError) else
              "Check Docker, solana-keygen, local RPC and setup file permissions. Rerun ./arber init.")
        return 1


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
