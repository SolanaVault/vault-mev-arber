"""Read the running Compose service and local Arber endpoints without opening validator IPC."""
import http.client
import json
import math
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# Request just the fields used below. In particular, omit environment variables,
# commands, Docker health logs and the container's error text.
INSPECT = """{
  "id": {{json .Id}},
  "state": {{json .State.Status}}, "exit": {{.State.ExitCode}}, "oom": {{.State.OOMKilled}},
  "started": {{json .State.StartedAt}}, "restarts": {{.RestartCount}},
  "health": {{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}},
  "image": {{json .Image}}, "cpus": {{json .HostConfig.CpusetCpus}},
  "version": {{json (index .Config.Labels "org.opencontainers.image.version")}},
  "oneoff": {{json (index .Config.Labels "com.docker.compose.oneoff")}},
  "directory": {{json (index .Config.Labels "com.docker.compose.project.working_dir")}}
}"""
LOGS = "Run ./arber logs to inspect startup and validator connectivity."
WAIT = "Allow startup to finish, then rerun ./arber status."
START = "Run ./arber doctor before starting. Use ./arber start only when ready for live trading."


def docker(*args, timeout=8):
    return subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL, check=True, text=True, timeout=timeout).stdout.strip()


def containers(project):
    ids = docker("container", "ls", "--all", "--quiet", "--no-trunc",
                 "--filter", f"label=com.docker.compose.project={project}",
                 "--filter", "label=com.docker.compose.service=arber").split()
    if not ids:
        return []
    if not all(re.fullmatch("[a-f0-9]{64}", cid) for cid in ids):
        raise ValueError
    lines = docker("container", "inspect", "--format", "".join(INSPECT.splitlines()), *ids)
    items = [json.loads(line) for line in lines.splitlines()]
    # A simultaneous doctor or check may have created a temporary Compose container.
    return [item for item in items if str(item["oneoff"]).lower() != "true"]


def uptime(started, now):
    # Docker uses UTC RFC3339 timestamps with up to nine fractional digits.
    start = datetime.fromisoformat(started.split(".")[0].rstrip("Z") + "+00:00")
    seconds = max(0, now - int(start.timestamp()))
    days, remaining = divmod(seconds, 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes, seconds = divmod(remaining, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m {seconds}s"


def image_row(container, node):
    version = container.get("version") or ""
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        label = "v" + version
    elif re.fullmatch(r"sha256:[0-9a-f]{64}", container["image"]):
        label = container["image"][:19]
    else:
        raise ValueError
    try:
        recorded = (node / ".image-id").read_text().strip()
    except OSError:
        return "WARNING", "Installed image", label, "Cannot verify node/.image-id. Check the release before restarting."
    if recorded != container["image"]:
        if container.get("state") in ("created", "exited"):
            return "WARNING", "Last container image", f"{label} differs from the installed image", \
                "This can happen after an upgrade. Run ./arber check before the next ./arber start."
        return "ERROR", "Installed image", f"{label} differs from node/.image-id", \
            "Check the active checkout and the upgrade instructions. Do not start a second bot."
    return "OK", "Installed image", f"{label} matches this installation"


def get(port, endpoint, limit):
    # Only fixed loopback GETs. Never follow redirects, use a proxy or print response bodies.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        conn.request("GET", endpoint)
        with conn.getresponse() as response:
            data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError
            return response.status, data
    finally:
        conn.close()


def probe(endpoint):
    try:
        code, data = get(8787, endpoint, 4096)
        body = json.loads(data)
        if isinstance(body, dict) and code == 200 and body.get("ok") is True:
            return body
        if code == 503 and isinstance(body, dict) and body.get("ok") is False:
            return False
    except (OSError, ValueError, RecursionError, http.client.HTTPException):
        pass
    return None


def api_rows(starting, now):
    severity = "WARNING" if starting else "ERROR"
    health = probe("/healthz")
    if health:
        slot, timestamp = health.get("current_slot"), health.get("current_timestamp")
        if type(slot) is int and type(timestamp) is int and 0 <= slot < 2**64 and 0 <= timestamp < 2**63:
            if slot and timestamp:
                age = now - timestamp
                clock = f"{abs(age)}s ahead" if age < 0 else f"{age}s ago"
                fresh = abs(age) <= 10
                yield ("OK" if fresh else severity), "Arber slot and Clock", \
                    f"Slot {slot:,}, Clock {clock}", "" if fresh else "Check the host clock and validator stream."
            else:
                yield severity, "Arber slot and Clock", "Waiting for the first update", WAIT if starting else LOGS
        else:
            yield severity, "Arber slot and Clock", "Unexpected /healthz response", LOGS
    else:
        yield severity, "Arber API", "No valid /healthz response", WAIT if starting else \
            "Check ./arber logs and the REST listener on 127.0.0.1:8787."

    ready = probe("/readyz")
    if ready:
        yield "OK", "Stream readiness", "Ready"
    elif ready is False:
        yield severity, "Stream readiness", "Not ready (HTTP 503)", WAIT if starting else \
            "Check ./arber logs for a stale stream, Clock or validation mirror still syncing."
    else:
        yield severity, "Stream readiness", "Cannot verify /readyz", WAIT if starting else LOGS


# Only read known series with the Arber service label. Never surface label values.
SERIES = {b"process_cpu_percent", b"process_rss_bytes", b"pools_loaded_total", b"pools_updated_total",
          b"node_replay_lag_ms", b"vault_mev_submit_result_total", b"vault_mev_payment_pending",
          b"vault_mev_payment_rooted_total", b"vault_mev_payment_lamports_total",
          b"vault_mev_payment_not_rooted_total", b"vault_mev_payment_last_rooted_seconds",
          b"vault_index_status_up", b"vault_index_coverage_ok", b"vault_index_remaining_bytes",
          b"vault_index_bulk_remaining_bytes", b"vault_index_bulk_days_remaining"}


def parse_metrics(data):
    values = {}
    for line in data.splitlines():
        name, _, rest = line.partition(b"{")
        if name not in SERIES:
            continue
        raw_labels, sep, sample = rest.rpartition(b"}")
        labels = raw_labels.split(b",")
        if not sep or b'service="arber"' not in labels:
            continue
        try:
            number = float(sample)
        except ValueError:
            continue
        if not math.isfinite(number) or not 0 <= number < 2**64:
            continue
        if name == b"pools_loaded_total" and b'type="all"' not in labels:
            continue
        if name == b"vault_mev_submit_result_total" and b'status="success"' in labels:
            values["success"] = values.get("success", 0) + int(number)
        key = name.decode("ascii")
        values[key] = values.get(key, 0) + number
    return values


def metric_rows():
    try:
        code, data = get(9464, "/metrics", 16 * 1024 * 1024)
        values = parse_metrics(data) if code == 200 else {}
    except (OSError, ValueError, http.client.HTTPException):
        values = {}
    if not values:
        yield "WARNING", "Runtime metrics", "Unavailable", \
            "Check METRICS_BIND_ADDR=127.0.0.1:9464 and ./arber logs. Metrics can take time to appear."
        return
    resources = []
    if "process_cpu_percent" in values:
        resources.append(f"CPU {values['process_cpu_percent'] / 100:.2f} cores")
    if "process_rss_bytes" in values:
        resources.append(f"RSS {values['process_rss_bytes'] / 2**20:,.0f} MiB")
    if resources:
        yield "OK", "Process usage", ", ".join(resources)
    if "node_replay_lag_ms" in values:
        lag = values["node_replay_lag_ms"]
        # Match the validator replay warning threshold. This is a sample, not the age of the Clock.
        yield ("WARNING" if lag >= 2000 else "OK"), "Last replay lag sample", f"{lag:.0f} ms", \
            "Check validator catch-up and NODE_REPLAY_LAG in ./arber logs." if lag >= 2000 else ""
    if "pools_loaded_total" in values:
        pools = int(values["pools_loaded_total"])
        updates = values.get("pools_updated_total")
        activity = "" if updates is None else f", {updates:,.0f} updates since start"
        yield ("OK" if pools else "WARNING"), "Pools", f"{pools:,} loaded{activity}", \
            "" if pools else "Check pool loading progress with ./arber logs."
    total = values.get("vault_mev_submit_result_total")
    if total is not None:
        yield "OK", "Vault MEV since start", f"{total:,.0f} results, {values.get('success', 0):,} successful"
    else:
        yield "OK", "Vault MEV since start", "No submission results reported yet"
    if any(name.startswith("vault_mev_payment_") for name in values):
        rooted = values.get("vault_mev_payment_rooted_total", 0)
        amount = values.get("vault_mev_payment_lamports_total", 0)
        pending = values.get("vault_mev_payment_pending", 0)
        lost = values.get("vault_mev_payment_not_rooted_total", 0)
        last = values.get("vault_mev_payment_last_rooted_seconds")
        age = f", last rooted {max(0, int(time.time() - last)):,}s ago" if last else ""
        yield "OK", "Priority fees since start", f"{rooted:,.0f} rooted, {amount:,.0f} lamports{age}", \
            f"{pending:,.0f} awaiting root, {lost:,.0f} without root proof. Only rooted payments count."
    if "vault_index_status_up" in values:
        if not values["vault_index_status_up"] or not values.get("vault_index_coverage_ok"):
            yield "ERROR", "Vault index", "Coverage unavailable or incomplete", \
                "Run ./arber doctor and check validator logs and index settings."
        else:
            remaining = values.get("vault_index_remaining_bytes")
            bulk = values.get("vault_index_bulk_remaining_bytes")
            days = values.get("vault_index_bulk_days_remaining")
            text = "Covered"
            if remaining is not None and bulk is not None:
                text += f", {remaining / 2**20:.1f} MiB free ({bulk / 2**20:.1f} MiB bulk)"
            if days is not None:
                text += f", estimated {days:.1f} days of bulk growth"
            low = remaining == 0 or bulk == 0 or (days is not None and days <= 7)
            yield ("WARNING" if low else "OK"), "Vault index", text, \
                "Review index capacity and plan a validator snapshot restore." if low else ""


def payment_rows(node):
    # Status is read-only and works with a stopped container. No key files or IPC connections.
    from arber_settlement import ADDRESS, FAILURES, PAYMENT, rpc, service_matches, setting
    try:
        if not (node / ".env").is_file():
            return
        data = (node / ".env").read_bytes()
        if PAYMENT.encode() not in data:
            return
        payment = setting(data, PAYMENT)
        if not ADDRESS.fullmatch(payment):
            yield "ERROR", "Payment signer", "Address missing", "Run ./arber init to finish setup."
            return
        service = rpc("getVaultMevStatus")
        if service_matches(service, payment):
            yield "OK", "Payment signer", "Vault v11, validator signer and settlement program match"
        else:
            yield "ERROR", "Payment signer", "Validator settings differ", \
                "Stop Arber and check ./arber doctor before restarting."
        commitment = {"commitment": "confirmed"}
        rent = rpc("getMinimumBalanceForRentExemption", [0, commitment])
        wallet = rpc("getAccountInfo", [payment, dict(commitment, encoding="base64")])["value"]
        if (isinstance(wallet, dict) and wallet.get("owner") == "1" * 32 and wallet.get("space") == 0
                and wallet.get("executable") is False and rent > 0 and wallet.get("lamports") == rent):
            yield "OK", "Payment reserve", f"Exactly {rent:,} lamports at confirmed commitment"
        else:
            yield "ERROR", "Payment reserve", "Missing, invalid or off rent", \
                "Stop Arber, let outstanding blockhashes expire and reconcile. Do not top up automatically."
    except FAILURES:
        yield "WARNING", "Payment checks", "Cannot verify local validator", \
            "Run ./arber doctor and check the local full RPC and Vault version."


def report(project, node=Path("node")):
    found = containers(project)
    yield from payment_rows(node)
    if not found:
        yield "WARNING", "Arber container", "No container created", START
        return
    if len(found) != 1:
        yield "ERROR", "Arber container", "Multiple service containers", \
            "Check docker ps -a. Run only one bot per validator and payer."
        return
    container = found[0]
    directory = container.get("directory")
    if directory and Path(directory).resolve() != node.resolve():
        yield "ERROR", "Arber container", "Different Compose checkout", \
            "Run ./arber status from the installation used to start the bot. Do not start a second instance."
        return
    state = container["state"]
    if state != "running":
        code = int(container["exit"])
        if container["oom"]:
            yield "ERROR", "Arber container", "Killed by the memory limit", \
                "Check available RAM, Docker limits and ARBER_MAX_POOLS before restarting."
        elif state in ("exited", "created") and code == 0:
            yield "WARNING", "Arber container", "Stopped" if state == "exited" else "Created but never started", START
        elif state == "paused":
            yield "WARNING", "Arber container", "Paused", "Review the reason for the pause before resuming the bot."
        else:
            label = state.capitalize() if state in ("exited", "restarting", "dead", "removing") else "Unavailable"
            yield "ERROR", "Arber container", f"{label} (exit code {code})", LOGS
        yield image_row(container, node)
        return

    now = int(time.time())
    cpu_set = container.get("cpus") or ""
    detail = "Docker CPUs " + cpu_set if re.fullmatch("[0-9,-]+", cpu_set) else "Docker CPU defaults"
    restarts = int(container["restarts"])
    count = "1 restart" if restarts == 1 else f"{restarts} restarts"
    yield "OK", "Arber container", f"Running for {uptime(container['started'], now)}, {count}", detail
    yield image_row(container, node)
    health = container.get("health")
    if health == "healthy":
        yield "OK", "Docker health", "Healthy"
    elif health == "starting":
        yield "WARNING", "Docker health", "Starting", WAIT
    elif health == "unhealthy":
        yield "ERROR", "Docker health", "Unhealthy", LOGS
    else:
        yield "WARNING", "Docker health", "No health check", "Check node/compose.yaml against the release."
    yield from api_rows(health == "starting", now)
    yield from metric_rows()


def main(project):
    try:
        rows = list(report(project))
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, OverflowError):
        rows = [("ERROR", "Reading Docker state", "Cannot inspect Arber",
                 "Run docker info and docker ps -a as the validator user, then retry ./arber status.")]
    for row in rows:
        print("\t".join(row))


if __name__ == "__main__":
    main(sys.argv[1])
