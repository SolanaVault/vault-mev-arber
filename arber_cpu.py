"""Read-only Linux CPU planning for the Arber operator helper. Standard library only."""
import json
import os
import re
import sys
from itertools import combinations
from pathlib import Path

# Linux can report more CPUs than the worker affinity mask supports.
HOST_LIMIT = 1 << 20
WORKER_LIMIT = 1024


def warn(message):
    print(f"Warning: {message}", file=sys.stderr)


def cpu_list(raw, name, limit):
    """Bound ranges before expanding them, including on hosts with sparse CPU IDs."""
    result = set()
    for part in raw.split(","):
        if not re.fullmatch(r"[0-9]{1,6}(-[0-9]{1,6})?", part):
            raise ValueError(f"{name} needs a CPU list such as 2,4-7.")
        ids = part.split("-")
        lo, hi = int(ids[0]), int(ids[-1])
        if lo > hi or hi >= limit:
            raise ValueError(f"{name} has a reversed range or CPU outside 0-{limit - 1}.")
        result.update(range(lo, hi + 1))
    return result


def ranges(cpus):
    result = []
    for cpu in sorted(cpus):
        if cpu - 1 not in cpus:
            first = cpu
        if cpu + 1 not in cpus:
            result.append(str(cpu) if first == cpu else f"{first}-{cpu}")
    return ",".join(result)


def read(path):
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def topology(root, *, strict=False, notice=warn):
    online = cpu_list(read(root / "online"), "Linux online CPUs", HOST_LIMIT)
    siblings, cache, rows = {}, {}, []
    missing_smt = False
    for cpu in sorted(online):
        base = root / f"cpu{cpu}"
        topo = base / "topology"
        raw = read(topo / "thread_siblings_list") or read(topo / "core_cpus_list")
        missing_smt |= not raw
        threads = cpu_list(raw, "SMT siblings", HOST_LIMIT) & online if raw else {cpu}
        if strict and (not raw or cpu not in threads or
                       (cpu != min(threads) and siblings.get(cpu) != threads) or
                       any(i in siblings and siblings[i] != threads for i in threads)):
            raise ValueError("Incomplete or inconsistent SMT topology. Check /sys/devices/system/cpu and rerun ./arber cpus.")
        if cpu not in threads:
            threads = {cpu}
        if cpu != min(threads):
            continue
        shared = ""
        for index in (base / "cache").glob("index*"):
            if read(index / "level") == "3":
                shared = read(index / "shared_cpu_list")
                break
        for thread in threads:
            siblings[thread] = threads
            if shared:
                cache[thread] = shared
        ids = [read(topo / name) for name in ("physical_package_id", "die_id", "core_id")]
        rows.append([n if n and n != "-1" else "?" for n in ids] +
                    [ranges(threads), shared or "?"])
    if missing_smt:
        notice("Missing SMT topology for some CPUs. Sibling checks are incomplete.")
    return online, siblings, cache, rows


def validator_processes(proc, pid):
    """Use the same validator selection for CPU planning and host diagnostics."""
    if pid and not re.fullmatch(r"[1-9][0-9]*", pid):
        raise ValueError("ARBER_VALIDATOR_PID must be a positive PID.")
    processes = [proc / pid] if pid else proc.glob("[0-9]*")
    for process in processes:
        # Linux can truncate comm to 15 bytes. Renamed threads may need the executable name.
        if not pid and read(process / "comm") not in {"agave-validator", "solana-validato", "solana-validator"}:
            try:
                if Path(os.readlink(process / "exe")).name not in {"agave-validator", "solana-validator"}:
                    continue
            except OSError:
                continue
        if process.is_dir() and not re.search(r"^State:\s+[ZX]", read(process / "status"), re.M):
            yield process


def thread_affinity(process):
    """Return all permitted CPUs and whether every visible thread was readable."""
    cpus = set()
    complete = True
    # Enumerate thread IDs first so a missing status file counts as an incomplete read.
    for thread in (process / "task").glob("[0-9]*"):
        match = re.search(r"^Cpus_allowed_list:[ \t]*(\S+)", read(thread / "status"), re.M)
        if match:
            cpus.update(cpu_list(match[1], "validator CPU mask", HOST_LIMIT))
        else:
            complete = False
    return cpus, complete and bool(cpus)


def validator_cpus(proc, pid, *, notice=warn, summary=None):
    """Inspect allowed masks across threads, including workers that repinned themselves."""
    found = set()
    for process in validator_processes(proc, pid):
        cpus, complete = thread_affinity(process)
        if not complete:
            notice(f"Some validator threads for PID {process.name} were unreadable or exited.")
        if cpus:
            if summary is None:
                print(f"Validator PID {process.name} can run on {ranges(cpus)}", file=sys.stderr)
            else:
                summary.append(f"Validator PID {process.name} can use CPUs {ranges(cpus)}")
            found.update(cpus)
    if not found:
        notice("No readable validator affinity. Overlap unknown. Set ARBER_VALIDATOR_PID for a custom process.")
    return found


def placement(service, liquidation, online, siblings, cache, validator, *, notice=warn, summary=None):
    env = service.get("environment", {})
    allowed, app, quote, update = ("ARBER_ALLOWED_CPUS", "ARBER_APP_CPUS",
                                    "ARBER_QUOTE_CPUS", "ARBER_PIN_UPDATE_THREAD")
    masks = {}
    raw = {allowed: service.get("cpuset") or "", app: env.get(app) or ""}
    raw.update({k: env[k] for k in (quote, update) if k in env})
    if update in raw and not re.fullmatch(r"[0-9]+", raw[update] or ""):
        raise ValueError(f"{update} needs one logical CPU ID.")
    for name, value in raw.items():
        if not value and name in (allowed, app):
            continue
        if name == quote:
            value = re.sub(r"\s*([,-])\s*", r"\1", (value or "").strip())
        limit = WORKER_LIMIT if name in (quote, update) else HOST_LIMIT
        masks[name] = cpu_list(value or "", name, limit)

    # These workers can also pin themselves outside the initial taskset.
    pin = liquidation.get("pin_core")
    if pin is not None:
        if type(pin) is not int or not 0 <= pin < WORKER_LIMIT:
            raise ValueError("liquidation.pin_core needs one valid CPU ID.")
        masks["liquidation.pin_core"] = {pin}
    lend = liquidation.get("jupiter_lend", {})
    if lend.get("enabled") and lend.get("cpu_ids"):
        ids = lend["cpu_ids"]
        if not isinstance(ids, list) or any(type(c) is not int or not 0 <= c < WORKER_LIMIT for c in ids):
            raise ValueError("liquidation.jupiter_lend.cpu_ids needs a list of CPU IDs.")
        masks["liquidation.jupiter_lend.cpu_ids"] = set(ids)

    permitted = masks.get(allowed, online)
    for name, ids in masks.items():
        if ids - online:
            raise ValueError(f"{name} includes offline or missing CPUs {ranges(ids - online)}.")
        if ids - permitted:
            raise ValueError(f"{name} uses CPUs {ranges(ids - permitted)} outside {allowed}.")
    required = set().union(*masks.values())
    general = masks.get(app, permitted)
    if summary is not None:
        summary.append(f"General threads {ranges(general)}    Quote workers {ranges(masks.get(quote, general))}"
                       f"    Account updates {ranges(masks.get(update, general))}")
    elif not required:
        print("No CPU placement configured. Docker defaults apply.", file=sys.stderr)
    else:
        print(f"General threads {ranges(general)}", file=sys.stderr)
        for name, ids in masks.items():
            print(f"  {name}={ranges(ids)}", file=sys.stderr)

    groups = {"general threads": general}
    groups.update({k: v for k, v in masks.items() if k not in (allowed, app)})
    if validator:
        groups["validator"] = validator
    for (a, left), (b, right) in combinations(groups.items(), 2):
        overlap = left & right
        if overlap:
            notice(f"{a} and {b} can share logical CPUs {ranges(overlap)}.")
        adjacent = {cpu for cpu in left - right if siblings.get(cpu, set()) & right}
        if adjacent:
            notice(f"{a} CPUs {ranges(adjacent)} have SMT siblings in {b}.")
    if len({cache[c] for c in masks.get(quote, set()) if c in cache}) > 1:
        notice(f"{quote} spans multiple L3 groups. Consider keeping quote workers together.")
    return ranges(required)


def main():
    if sys.argv[1:] not in (["show"], ["show", "--configured"], ["check", "--configured"], ["doctor", "--configured"]):
        raise ValueError("Run ./arber init first, or use ./arber cpus to inspect the host.")
    if not sys.platform.startswith("linux"):
        raise ValueError("Run ./arber cpus and ./arber doctor on the Linux validator host.")
    doctor = sys.argv[1] == "doctor"
    warnings = []
    summary = [] if doctor else None
    notice = warnings.append if doctor else warn
    online, siblings, cache, rows = topology(Path("/sys/devices/system/cpu"), notice=notice)
    if sys.argv[1] == "show":
        print(f"Online logical CPUs: {ranges(online)}")
        print("Socket  Die    Core   Logical CPUs (SMT)   Shared L3 CPUs (CCD hint)")
        for row in rows:
            print("{:<7} {:<6} {:<6} {:<20} {}".format(*row))
        print("Die IDs and shared L3 groups are Linux topology hints. '?' means unknown.", flush=True)
    if not cache:
        notice("Linux did not report shared L3 cache groups.")
    validator = validator_cpus(Path("/proc"), os.environ.get("ARBER_VALIDATOR_PID"), notice=notice, summary=summary)
    if "--configured" in sys.argv:
        try:
            service = json.load(sys.stdin)["services"]["arber"]
            liquidation = {}
            if Path("node/client-config.example.json").is_file():
                liquidation = json.loads(Path("node/client-config.json").read_text()).get("liquidation", {})
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise ValueError("Cannot read the Compose service or CPU settings.") from None
        host_warnings = len(warnings)
        required = placement(service, liquidation, online, siblings, cache, validator, notice=notice, summary=summary)
        if sys.argv[1] == "check" or doctor:
            # First line is always just the taskset mask, even when it is empty.
            print(required)
        if doctor:
            print(*summary, *warnings, sep="\n")
            # A new CPU plan cannot fix missing host topology or /proc access.
            if len(warnings) > host_warnings:
                return 3
            return 4 if warnings else 0
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        sys.exit(f"CPU check failed: {error}")
    except (TypeError, AttributeError):
        sys.exit("CPU check failed. Review the CPU settings for this release.")
