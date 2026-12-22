"""Prepare Vault launch settings. Never execute a launcher or restart a validator."""
import os
import pwd
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from arber_setup import status
from arber_validator import option, read_file

CONFIG = "--vault-mev-config"
SIGNER = "--vault-mev-priority-fee-keypair"
VALIDATORS = {"agave-validator", "solana-validator"}
SYSTEM = Path("/etc/systemd/system")
UNIT = r"[a-zA-Z0-9][a-zA-Z0-9_.@-]*\.service"
# Literal executable paths, optionally prefixed by taskset. Never evaluate shell text.
PREFIX = r"(?:(?:/[\w./-]+/)?taskset\s+(?:-c\s+)?[\da-fA-Fx,-]+\s+)?"
COMMAND = re.compile(r"(?m)^[ \t]*(?:exec[ \t]+)?" + PREFIX +
                     r"(?:/[\w./-]+/)?(?:agave|solana)-validator(?=[ \t\\\n]|$)")


def service(process):
    """Only consider a system service running as the same non-root validator user."""
    if not process or not os.getuid() or process.stat().st_uid != os.getuid():
        return None
    match = re.search(r":/system\.slice/(" + UNIT + r")$", read_file(process / "cgroup").decode(), re.M)
    if not match:
        return None
    unit = match[1]
    result = subprocess.run(["systemctl", "show", unit, "--no-pager",
                             "--property=MainPID,User,FragmentPath,DropInPaths,NeedDaemonReload"],
                            capture_output=True, timeout=10, check=True, text=True)
    props = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    if (props.get("User") not in (str(os.getuid()), pwd.getpwuid(os.getuid()).pw_name)
            or props.get("MainPID") != process.name or props.get("NeedDaemonReload") != "no"):
        return None
    return unit, Path(props["FragmentPath"]), props.get("DropInPaths", "").split()


def start_command(fragment, overrides):
    """Skip complex units rather than guessing which command will take effect."""
    def trusted(path):
        info = path.stat()
        if not path.is_absolute() or info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
            raise ValueError
        return read_file(path).decode()

    for path in overrides:
        if re.search(r"(?m)^\s*ExecStart\s*=", trusted(Path(path))):
            raise ValueError
    text = re.sub(r"\\\n[ \t]*", " ", trusted(fragment))
    entries = re.findall(r"(?m)^[ \t]*ExecStart[ \t]*=(.*)$", text)
    if len(entries) != 1:
        raise ValueError
    return entries[0].strip()


def additions(args, config, signer):
    """Retain existing arguments and avoid enabling full RPC on non-local endpoints."""
    extra = []
    for name in (CONFIG, SIGNER, "--rpc-port", "--rpc-bind-address"):
        if (sum(arg == name or arg.startswith(name + "=") for arg in args) > 1
                or (name in args and option(args, name) is None)):
            raise ValueError
    for name, value in ((CONFIG, config), (SIGNER, signer)):
        current = option(args, name)
        if current is None:
            extra.extend((name, str(value)))
        elif current != str(value):
            raise ValueError
    if option(args, "--rpc-port") is None:
        if option(args, "--rpc-bind-address") not in (None, "127.0.0.1", "localhost"):
            raise ValueError
        extra.extend(("--rpc-port", "8899"))
        if "--private-rpc" not in args:
            extra.append("--private-rpc")
        if option(args, "--rpc-bind-address") is None:
            extra.extend(("--rpc-bind-address", "127.0.0.1"))
    if "--full-rpc-api" not in args:
        if option(args + extra, "--rpc-bind-address") not in ("127.0.0.1", "localhost"):
            raise ValueError
        extra.append("--full-rpc-api")
    if option(args + extra, "--rpc-port") != "8899":
        raise ValueError
    return extra


def patch_script(text, config, signer):
    matches = list(COMMAND.finditer(text))
    if len(matches) != 1:
        raise ValueError
    match = matches[0]
    # Accept a single literal command, including backslash continuations. Reject
    # dynamic option lists, command substitutions, pipelines and shell branches.
    tail = text[match.end():].replace("\\\n", " ").split("\n", 1)[0]
    if re.search(r"[;&|<>$#()\x60\\]", tail) or "\r" in text:
        raise ValueError
    args = shlex.split(tail)
    if any(item in ("--", "run") for item in args):
        raise ValueError
    extra = additions(args, config, signer)
    if not extra:
        return text
    return text[:match.end()] + " " + shlex.join(extra) + text[match.end():]


class LauncherError(ValueError):
    """A safe, actionable reason to leave a script untouched."""


def update_script(path, config, signer, confirm):
    if not path.is_absolute():
        raise LauncherError("Use the absolute path to the validator script.")
    info = path.lstat()
    if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise LauncherError("Use a regular script owned by the validator user without symlinks or hard links.")
    if info.st_mode & 0o7022:
        raise LauncherError(f"Script mode {stat.S_IMODE(info.st_mode):04o} prevents automatic editing. Edit it manually.")
    original = read_file(path)
    text = original.decode()
    if not re.match(r"^#![ \t]*(?:/bin/|/usr/bin/(?:env +)?)(?:ba)?sh(?:[ \t]|\n)", text):
        raise LauncherError("Automatic edits need a script starting with a Bash or sh shebang.")
    try:
        replacement = patch_script(text, config, signer).encode()
    except ValueError as exc:
        raise LauncherError("Check for dynamic arguments, multiple commands or conflicting flags.") from exc
    if replacement == original:
        status("OK", "Launcher already has the requested settings.", "      ")
        return False
    if not confirm(f"Back up {ascii(str(path))} and add missing Vault or RPC flags?"):
        return False
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / "launcher"
        staged.write_bytes(replacement)
        staged.chmod(stat.S_IMODE(info.st_mode))
        fd, backup = tempfile.mkstemp(prefix=path.name + ".before-arber-", dir=path.parent)
        with os.fdopen(fd, "wb") as saved:
            saved.write(original)
        current = path.lstat()
        if (current.st_ino != info.st_ino or current.st_ctime_ns != info.st_ctime_ns
                or read_file(path) != original):
            raise ValueError
        os.replace(staged, path)
    status("OK", f"Launcher updated. Backup {ascii(backup)}", "      ")
    return True


def drop_in(command, args, config, signer):
    # A reset of ExecStart must retain the exact original invocation, including
    # CPU placement. Do not copy expanded environment, credentials or shell code.
    if not re.fullmatch(r"[/a-zA-Z0-9_.,=:@+ \t-]+", command):
        raise ValueError
    direct = COMMAND.match(command)
    if not direct or not command.startswith("/") or "--" in args or "run" in args:
        raise ValueError
    parts = command[direct.end():].split()
    if parts != args[1:] or Path(args[0]).name not in VALIDATORS:
        raise ValueError
    extra = additions(parts, config, signer)
    if not all(re.fullmatch(r"[/a-zA-Z0-9_.@+-]+", field) for field in extra):
        raise ValueError
    if not extra:
        return None
    return "[Service]\nExecStart=\nExecStart=" + command + " " + " ".join(extra) + "\n"


def install_override(process, info, command, config, signer, confirm):
    unit, fragment, overrides = info
    dest = SYSTEM / (unit + ".d") / "90-arber.conf"
    if dest.exists() or dest.is_symlink():
        status("WARNING", f"Existing {dest} kept. Check its settings before restarting.", "      ")
        return False
    args = os.fsdecode(read_file(process / "cmdline")).rstrip("\0").split("\0")
    content = drop_in(command, args, config, signer)
    if not content:
        return False
    print("      This systemd drop-in keeps the current command and adds missing options.")
    print("      Review it when changing the base service command in the future.")
    if not confirm(f"Use sudo to add {dest} for Vault and local RPC and reload systemd? No restart."):
        return False
    if dest.parent.exists() and (dest.parent.stat().st_uid or dest.parent.stat().st_mode & 0o022):
        raise ValueError
    if (service(process) != info or start_command(fragment, overrides) != command
            or dest.exists() or dest.is_symlink() or dest.parent.is_symlink()):
        raise ValueError
    subprocess.run(["sudo", "install", "-D", "-T", "-m", "0600", "-o", "root", "-g", "root",
                    "/dev/stdin", str(dest)], input=content.encode(), check=True)
    status("OK", f"Installed {dest}. Remove this drop-in to undo the launch changes.", "      ")
    subprocess.run(["sudo", "systemctl", "daemon-reload"], check=True)
    return True


def configure(process, config, signer, confirm):
    """Offer an edit only for an unambiguous launcher. Never print its contents."""
    try:
        path = os.environ.get("ARBER_VALIDATOR_LAUNCHER")
        if not path and process:
            info = service(process)
            if info:
                command = start_command(*info[1:])
                if COMMAND.match(command):
                    return install_override(process, info, command, config, signer, confirm)
                parts = shlex.split(command)
                if len(parts) == 1:
                    path = parts[0]
                elif len(parts) == 2 and parts[0] in ("/bin/sh", "/bin/bash", "/usr/bin/bash"):
                    path = parts[1]
        if not path and sys.stdin.isatty():
            path = input("      Absolute validator launch script path (Enter for manual setup) ").strip()
        if path:
            return update_script(Path(path), config, signer, confirm)
    except LauncherError as exc:
        status("WARNING", str(exc), "      ")
    except (OSError, EOFError, ValueError, KeyError, subprocess.SubprocessError):
        status("WARNING", "Check service access or set ARBER_VALIDATOR_LAUNCHER to the absolute script path.", "      ")
    return False
