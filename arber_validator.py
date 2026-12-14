"""Read-only validator diagnostics for ./arber doctor. Never connect to Vault IPC."""
import base64
import hashlib
import http.client
import json
import os
import re
import stat
import sys
from pathlib import Path

from arber_cpu import read, validator_processes, warn

IPC = Path("/run/arber-ipc/validator")
RPC_FLAGS = "--rpc-port 8899 --full-rpc-api --private-rpc --rpc-bind-address 127.0.0.1"
CONFIG_FLAG = "--vault-mev-config /absolute/path/to/vault-mev.json"
TMPDIR_FIX = (f"Set Environment=TMPDIR={IPC} under [Service] in the validator systemd override, "
              f"or export TMPDIR={IPC} in its launcher.")


def read_file(path, limit=1024 * 1024):
    # A config or control path may point at a pipe. Never wait for a writer.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError
        data = source.read(limit + 1)
        if len(data) > limit:
            raise OSError
        return data


def option(args, name):
    for i, arg in enumerate(args):
        if arg.startswith(name + "="):
            return arg[len(name) + 1:]
        if arg == name and i + 1 < len(args):
            return args[i + 1]
    return None


def config_issues(filename):
    if not filename or not os.path.isabs(filename):
        yield ("Vault MEV needs an absolute config path. Merge node/vault-mev.example.json "
               f"into the validator config and add {CONFIG_FLAG} to the validator command.")
        return
    try:
        config = json.loads(read_file(filename))
    except OSError:
        yield "Cannot read the --vault-mev-config file. Check its path and permissions as the validator user."
        return
    except (ValueError, RecursionError):
        yield ("Cannot parse --vault-mev-config as standard JSON. For JSON5, compare the IPC fields "
               "with node/vault-mev.example.json manually.")
        return
    if not isinstance(config, dict):
        yield "The --vault-mev-config file must contain an object. Compare it with node/vault-mev.example.json."
        return
    print(f"Vault MEV config on disk: {ascii(filename)}", flush=True)
    if config.get("ipc_control_path") != str(IPC / "control"):
        yield f"Set ipc_control_path to {IPC}/control in the Vault MEV config."
    account = config.get("get_account_socket")
    if not isinstance(account, dict) or account.get("enabled") is not True:
        yield "Set get_account_socket.enabled to true in the Vault MEV config."
    if not isinstance(account, dict) or account.get("socket_path") != str(IPC / "accounts.sock"):
        yield f"Set get_account_socket.socket_path to {IPC}/accounts.sock in the Vault MEV config."


def launch_issues(process, uid, local_rpc):
    # Never echo the full command, environment, config contents or parser exceptions.
    match = re.search(r"^Uid:\s+\d+\s+(\d+)", read(process / "status"), re.M)
    if not match:
        yield "Cannot check the validator UID. Run ./arber doctor as the validator user."
    elif int(match[1]) != uid:
        yield (f"Validator UID {match[1]} differs from your UID {uid}. Run Arber as the validator "
               "user and check ARBER_UID in node/.env. Keep socket directories private.")
    try:
        env = read_file(process / "environ").split(b"\0")
        tmpdir = next((entry[7:] for entry in env if entry.startswith(b"TMPDIR=")), b"")
        if tmpdir.rstrip(b"/") != os.fsencode(IPC):
            yield f"The validator started with TMPDIR unset or pointing elsewhere. {TMPDIR_FIX}"
    except OSError:
        yield f"Cannot inspect the validator environment. Verify TMPDIR={IPC} in its service or launcher."
    try:
        args = os.fsdecode(read_file(process / "cmdline")).rstrip("\0").split("\0")
    except OSError:
        args = []
    if not args or not args[0]:
        yield f"Cannot read the validator arguments. Check {CONFIG_FLAG} in its service or launcher."
        return
    yield from config_issues(option(args, "--vault-mev-config"))
    if local_rpc:
        if option(args, "--rpc-port") != "8899":
            yield "Expected --rpc-port 8899 on the validator. Its WebSocket port is the next port, 8900."
        if "--full-rpc-api" not in args:
            yield ("Add --full-rpc-api for account queries and WebSocket subscriptions. "
                   "For local-only access, also use --private-rpc --rpc-bind-address 127.0.0.1.")
        bind = option(args, "--rpc-bind-address")
        if bind and bind not in ("127.0.0.1", "localhost", "0.0.0.0"):
            yield "Check --rpc-bind-address. Arber needs RPC on 127.0.0.1. Preserve access for any other clients."


def inspect_process(proc, pid, uid, local_rpc):
    processes = list(validator_processes(proc, pid))
    if not processes:
        warn("No visible validator. Check that it is running. For a custom binary, "
             "export ARBER_VALIDATOR_PID with the validator PID and rerun ./arber doctor.")
    elif len(processes) > 1:
        ids = ", ".join(p.name for p in processes)
        warn(f"Multiple validator PIDs ({ids}). Set ARBER_VALIDATOR_PID to the intended PID and rerun ./arber doctor.")
    else:
        process = processes[0]
        print(f"Checking validator PID {process.name}", flush=True)
        issues = list(launch_issues(process, uid, local_rpc))
        for issue in issues:
            warn(issue)
        if issues:
            unit = re.search(r":/system\.slice/([a-zA-Z0-9][a-zA-Z0-9_.@-]*\.service)$",
                             read(process / "cgroup"), re.M)
            if unit:
                print(f"Review the launcher for {unit[1]}. For a system override use sudo systemctl edit {unit[1]}.")
            print("Apply any validator service or config changes during a planned restart, then wait for catch-up.",
                  flush=True)
        else:
            print("Validator launch settings and Vault MEV config match the expected settings.")


def ipc_listeners(table):
    """Linux sets SO_ACCEPTCON (00010000) for listening Unix sockets."""
    try:
        with table.open(errors="replace") as rows:
            if "Flags" not in next(rows, ""):
                return None
            paths = set()
            for row in rows:
                fields = row.split(maxsplit=7)
                if len(fields) == 8 and fields[3] == "00010000" and fields[7].startswith(str(IPC) + "/"):
                    paths.add(Path(fields[7].rstrip("\n")))
            return paths
    except OSError:
        return None


def ipc_errors(table=Path("/proc/net/unix")):
    if not IPC.is_dir() or not (IPC.parent / "bot").is_dir():
        yield "Missing IPC directories. Run ./arber init as the validator user before starting the validator."
        return
    listeners = ipc_listeners(table)
    if listeners is None:
        warn("Cannot verify Unix listeners in /proc/net/unix. Checking socket files and permissions only.")
    # The control file names a one-shot socket. Opening it would take the bot's connection.
    try:
        name = os.fsdecode(read_file(IPC / "control", 4096)).rstrip("\n")
        if not name or "\0" in name:
            raise OSError
        control = Path(name)
        if ".." in control.parts or not name.startswith(str(IPC) + "/"):
            yield f"The control socket is outside the Docker mount. {TMPDIR_FIX}"
        elif not control.is_socket() or not os.access(control, os.W_OK):
            yield "Control socket unavailable. Stop any previous bot, check the validator UID and wait for a new control file."
        elif listeners is not None and control not in listeners:
            yield "No control socket listener. Check for another bot and wait for the validator to publish a fresh control file."
    except OSError:
        yield f"Cannot read {IPC}/control. Check --vault-mev-config, ipc_control_path and directory ownership."
    account = IPC / "accounts.sock"
    if not account.is_socket() or not os.access(account, os.W_OK):
        yield (f"Account socket unavailable. Set get_account_socket.enabled to true and "
               f"get_account_socket.socket_path to {account}. Check validator startup logs and UID.")
    elif listeners is not None and account not in listeners:
        yield "No listener on accounts.sock. Check get_account_socket in the validator config and inspect startup logs."


def rpc_healthy():
    # Fixed loopback only. No shell, proxies, redirects or URLs from config files.
    conn = http.client.HTTPConnection("127.0.0.1", 8899, timeout=2)
    try:
        conn.request("POST", "/", b'{"jsonrpc":"2.0","id":1,"method":"getHealth"}',
                     {"Content-Type": "application/json"})
        with conn.getresponse() as response:
            data = json.loads(response.read(4096))
            return (response.status == 200 and isinstance(data, dict) and
                    data.get("id") == 1 and data.get("result") == "ok")
    finally:
        conn.close()


def websocket_ready():
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    conn = http.client.HTTPConnection("127.0.0.1", 8900, timeout=2)
    try:
        conn.request("GET", "/", headers={"Connection": "Upgrade", "Upgrade": "websocket",
                                          "Sec-WebSocket-Key": key, "Sec-WebSocket-Version": "13"})
        with conn.getresponse() as response:
            # RFC 6455 handshake only. No subscription or application data.
            challenge = (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")
            expected = base64.b64encode(hashlib.sha1(challenge).digest()).decode("ascii")
            return response.status == 101 and response.getheader("Sec-WebSocket-Accept") == expected
    finally:
        conn.close()


def rpc_errors():
    try:
        if not rpc_healthy():
            yield "RPC getHealth on 127.0.0.1:8899 did not return ok. Check validator logs and wait for catch-up."
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        yield f"No valid RPC response on 127.0.0.1:8899. For a local-only validator RPC use {RPC_FLAGS}."
    try:
        if not websocket_ready():
            yield "WebSocket upgrade failed on 127.0.0.1:8900. Check --full-rpc-api and port conflicts."
    except (OSError, ValueError, http.client.HTTPException):
        yield "Cannot reach WebSocket on 127.0.0.1:8900. Check --rpc-port 8899, --full-rpc-api and the RPC bind address."


def main():
    local_rpc = True
    if Path("node/client-config.example.json").is_file():
        try:
            config = json.loads(read_file("node/client-config.json"))
            local_rpc = (isinstance(config, dict) and config.get("rpc") == "http://127.0.0.1:8899"
                         and config.get("wss") == "ws://127.0.0.1:8900")
        except (OSError, ValueError, RecursionError):
            local_rpc = False
    inspect_process(Path("/proc"), os.environ.get("ARBER_VALIDATOR_PID"), os.geteuid(), local_rpc)
    errors = list(ipc_errors())
    if not errors:
        print("Validator control and account socket paths are accessible.")
    if local_rpc:
        rpc = list(rpc_errors())
        if not rpc:
            print("Local RPC getHealth and WebSocket handshake passed.")
        errors.extend(rpc)
    else:
        warn("Skipping loopback probes. Check the RPC and WebSocket settings in node/client-config.json manually.")
    for error in errors:
        print(f"Error: {error}", file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ValueError:
        sys.exit("ARBER_VALIDATOR_PID must be a positive PID.")
    except OSError:
        sys.exit("Cannot inspect the validator. Check permissions and rerun ./arber doctor as the validator user.")
