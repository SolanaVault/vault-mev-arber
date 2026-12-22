"""Propose and verify Arber-only CPU affinity for ./arber init."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from arber_cpu import (HOST_LIMIT, WORKER_LIMIT, cpu_list, ranges, read, thread_affinity,
                       topology, validator_processes)

ALLOWED = "ARBER_ALLOWED_CPUS"
APP = "ARBER_APP_CPUS"
QUOTE = "ARBER_QUOTE_CPUS"
UPDATE = "ARBER_PIN_UPDATE_THREAD"
WORKERS = "ARBER_RAYON_THREADS"
KEYS = (ALLOWED, APP, QUOTE, UPDATE, WORKERS)
SYS = Path("/sys/devices/system/cpu")
PROC = Path("/proc")
NODE = Path("node")


def status(label, message, indent=""):
    if sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb":
        color = {"OK": 32, "WARNING": 33, "ERROR": 31}[label]
        label = f"\033[{color}m{label}\033[0m"
    print(f"{indent}{label}  {message}")


def substep(label):
    print(f"      {label + ' ...':44}", end=" ", flush=True)


def validator_masks(proc, pid):
    processes = list(validator_processes(proc, pid))
    if not processes:
        raise ValueError("No visible validator.\n      Start it first or rerun ARBER_VALIDATOR_PID=12345 ./arber init with its actual PID.")
    # An explicit PID can identify a custom binary. Still avoid other recognized validators.
    if pid:
        processes.extend(p for p in validator_processes(proc, None) if p.name != pid)
    masks = {}
    for process in processes:
        cpus, complete = thread_affinity(process)
        if not complete:
            raise ValueError(f"Incomplete affinity for PID {process.name}. Check /proc access as the validator user and retry.")
        masks[process.name] = cpus
    return masks


def recommend(siblings, cache, eligible, reserved):
    """Use whole physical cores. The update thread runs alone on one logical CPU."""
    cores = [i for i, threads in sorted(siblings.items())
             if i == min(threads) and max(threads) < WORKER_LIMIT
             and threads <= eligible and threads.isdisjoint(reserved)]
    if len(cores) < 3:
        raise ValueError(f"Found {len(cores)} usable whole cores. Automatic placement needs at least three.\n"
                         "      No CPU changes. Review ./arber cpus before choosing manual settings in node/.env.")
    if len(cores) > 3 and 0 in cores:
        cores.remove(0)  # Leave the boot core for host work when possible.

    groups = {}
    for core in cores:
        groups.setdefault(cache.get(core), []).append(core)
    busy = {cache.get(i) for i in reserved}
    # Target up to four physical quote cores in one L3, leaving at least
    # as many cores for general work and a separate core for updates.
    target = min(4, (len(cores) - 1) // 2)
    group = max(groups, key=lambda g: (min(len(groups[g]), target), g is not None, g not in busy,
                                       -abs(len(groups[g]) - target), min(groups[g])))
    quotes = groups[group][-target:]
    remaining = [c for c in cores if c not in quotes]
    # Prefer general work off the quote cache and off validator caches.
    remaining.sort(key=lambda c: (cache.get(c) == group, cache.get(c) in busy, c))
    general = remaining[:min(8, len(remaining) - 1)]
    update = remaining[len(general)]
    app = set().union(*(siblings[i] for i in general))
    quote = set().union(*(siblings[i] for i in quotes))
    return {ALLOWED: ranges(app | quote | {update}), APP: ranges(app),
            QUOTE: ranges(quote), UPDATE: str(update), WORKERS: str(len(quote))}


def inspect_host(show=True):
    online, siblings, cache, rows = topology(SYS, strict=True)
    eligible = online & os.sched_getaffinity(0)
    for name in ("isolated", "nohz_full"):
        value = read(SYS / name)
        if value and value != "(null)":
            eligible -= cpu_list(value, name, HOST_LIMIT)
    if show:
        status("OK", f"{len(rows)} cores, {len(online)} logical CPUs, {len(set(cache.values()))} L3 groups reported")
        substep("Checking validator thread affinity")
    masks = validator_masks(PROC, os.environ.get("ARBER_VALIDATOR_PID"))
    if show:
        status("OK", " | ".join(f"PID {pid} allows {ranges(mask)}" for pid, mask in masks.items()))
        substep("Selecting separate physical cores")
    plan = recommend(siblings, cache, eligible, set().union(*masks.values()))
    if show:
        status("OK", f"Proposed Docker CPUs {plan[ALLOWED]}")
        if len(cache) < len(online):
            status("WARNING", "L3 topology incomplete. Review cache placement with ./arber cpus.", "      ")
        print(f"        General threads    {plan[APP]}")
        print(f"        Quote workers      {plan[QUOTE]}  ({plan[WORKERS]} workers)")
        print(f"        Account updates    {plan[UPDATE]}  (dedicated core)")
    return plan, masks


def update_env(original, plan):
    """Preserve comments, other settings and existing line endings. Never source the file."""
    found = {}
    output = []
    for line in original.splitlines(keepends=True):
        match = re.match(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:=|:|$)", line)
        if not match or match[1] not in KEYS:
            output.append(line)
            continue
        key = match[1]
        if key in found or not line.startswith(key + "="):
            raise ValueError(f"Keep a single plain {key}=... line in node/.env and retry.")
        value = line[len(key) + 1:].rstrip("\r\n")
        if not re.fullmatch(r"[0-9,-]*", value):
            raise ValueError(f"Use plain numeric values for {key} in node/.env and retry.")
        found[key] = value
        output.append(key + "=" + plan[key] + line[len(line.rstrip("\r\n")):])
    updated = "".join(output)
    newline = "\r\n" if "\r\n" in original else "\n"
    if updated and not updated.endswith("\n"):
        updated += newline
    for key in KEYS:
        if key not in found:
            updated += key + "=" + plan[key] + newline
    return updated, found


def docker(*args):
    try:
        return subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              stdin=subprocess.DEVNULL, check=True, timeout=30, text=True).stdout.strip()
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("Docker could not validate the CPU plan. Check Docker access, the local image "
                           "and parent CPU limits, then rerun ./arber init.") from error


def verify_plan(node, stage, plan):
    # Compose resolves both cpuset interpolation and the service's env_file.
    shutil.copyfile(node / "compose.yaml", stage / "compose.yaml")
    config = docker("compose", "--env-file", str(stage / ".env"), "-p", "vault-mev-arber",
                    "-f", str(stage / "compose.yaml"), "config", "--format", "json")
    try:
        service = json.loads(config)["services"]["arber"]
    except (ValueError, KeyError, TypeError) as error:
        raise RuntimeError("Cannot read the Compose service. Check docker compose version and node/compose.yaml.") from error
    if str(service.get("cpuset")) != plan[ALLOWED] or any(
            service["environment"].get(key) != plan[key] for key in KEYS if key != ALLOWED):
        raise RuntimeError("Compose resolved different CPU settings. Check node/compose.yaml and node/.env.")
    image_id = read(node / ".image-id")
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id) or image_id != docker(
            "image", "inspect", "--format", "{{.Id}}", service["image"]):
        raise RuntimeError("Image identity changed. Reinstall the verified release in a fresh checkout.")
    # No host mounts or networking. taskset operates only on the probe's own children.
    docker("run", "--rm", "--platform", "linux/amd64", "--network", "none", "--pull", "never",
           "--read-only", "--cap-drop", "ALL", "--user", f"{os.getuid()}:{os.getgid()}",
           "--cpuset-cpus", plan[ALLOWED], "--entrypoint", "/bin/sh", image_id, "-ec",
           r'''for cpus do
               got=$(taskset -c "$cpus" sed -n 's/^Cpus_allowed_list:[[:space:]]*//p' /proc/self/status)
               test "$got" = "$cpus"
           done''', "arber-cpu-check", plan[ALLOWED], plan[APP], plan[QUOTE], plan[UPDATE])


def save(node, original, updated, snapshot):
    plan, _ = snapshot
    env = node / ".env"
    with tempfile.TemporaryDirectory(dir=node) as tmp:
        stage = Path(tmp)
        candidate = stage / ".env"
        candidate.write_bytes(updated.encode())
        candidate.chmod(0o600)
        verify_plan(node, stage, plan)
        if inspect_host(show=False) != snapshot or env.is_symlink() or env.read_bytes() != original:
            raise RuntimeError("CPU availability or node/.env changed. Rerun ./arber init to review a fresh plan.")
        with tempfile.NamedTemporaryFile(dir=node, prefix=".env.before-cpu-", delete=False) as backup:
            backup.write(original)
        os.replace(candidate, env)
        return Path(backup.name).name


def configure(yes, *, doctor=False):
    # Doctor only needs to repeat its checks when the plan was saved.
    unchanged = 2 if doctor else 0
    snapshot = inspect_host()
    plan, _ = snapshot
    env = NODE / ".env"
    if env.is_symlink():
        raise ValueError("Review the node/.env symlink and configure CPU settings manually.")
    original = env.read_bytes()
    updated, found = update_env(original.decode(), plan)
    if WORKERS not in found and re.search(rb"^\s*(?:export\s+)?RAYON_NUM_THREADS\s*[=:]", original, re.M):
        raise ValueError(f"Existing RAYON_NUM_THREADS setting. Review it and use {WORKERS} in node/.env before retrying.")
    if found == plan:
        substep("Checking saved CPU settings")
        status("OK", "Plan already applied")
        return unchanged
    if (NODE / "client-config.example.json").exists():
        raise ValueError("File-based release. Review any extra worker pins with ./arber cpus and set CPU masks manually.")
    if found:
        print("      Current Arber settings")
        for key, value in found.items():
            print(f"        {key}={value}")
    if (yes and found) or (not yes and not sys.stdin.isatty()):
        status("WARNING", "CPU settings unchanged. Rerun ./arber init in a terminal without --yes to review this plan.", "      ")
        return 2
    if not yes:
        action = "Replace existing Arber CPU settings" if found else "Save this plan in node/.env"
        try:
            answer = input(f"      {action}? [y/N] ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("      CPU settings unchanged. Run ./arber cpus to review placement or rerun ./arber init.")
            return unchanged
    substep("Testing Docker cpuset and taskset")
    backup = save(NODE, original, updated, snapshot)
    status("OK", "Saved node/.env")
    print(f"      Previous settings saved in node/{backup}")
    print("      If Arber is running, restart it when ready to apply the new settings.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(configure("--yes" in sys.argv[1:], doctor="--doctor" in sys.argv[1:]))
    except UnicodeError:
        status("ERROR", "Check that node/.env contains UTF-8 text and rerun ./arber init.")
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit("\n      Setup interrupted. Run ./arber init to review the saved settings.")
    except ValueError as error:
        status("WARNING", error)
        sys.exit(2)
    except RuntimeError as error:
        status("ERROR", f"{error} CPU settings unchanged.")
        sys.exit(1)
    except (OSError, KeyError, TypeError, AttributeError):
        status("ERROR", "Check host CPU access, node/.env and Docker Compose settings. Rerun ./arber init.")
        sys.exit(1)
