"""Switch a verified release in place. Never initialize or copy operator data."""
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from arber_setup import status
from arber_status import containers, docker
import arber_settlement as settlement

NODE = Path("node")
ENV = NODE / ".env"
PIN = NODE / ".image-id"
KIT = NODE / "compose.yaml"
RECEIPT = NODE / ".upgrade-image"
FAILURES = (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, KeyboardInterrupt)


class UpgradeError(ValueError):
    """Only these messages are safe to display. Docker errors can contain settings."""


def service(project):
    items = containers(project)
    if not items:
        return None
    if len(items) != 1 or Path(items[0].get("directory") or ".").resolve() != NODE.resolve():
        raise UpgradeError("Check docker ps -a and use the checkout that owns the single Arber service.")
    return items[0]


def snapshot(project, old_id):
    item = service(project)
    if item is None:
        return None
    if item["state"] not in ("running", "created", "exited"):
        raise UpgradeError("Resolve the container state with ./arber status or ./arber stop and retry.")
    if item["state"] == "running" and item["image"] != old_id:
        raise UpgradeError("Running image differs from the installation. Check ./arber status before upgrading.")
    return {key: item[key] for key in ("state", "id", "started", "image", "cpus")}


def deployment(compose, ref):
    # Compare everything except the two occurrences of the release reference.
    # In particular, interpolation must not redirect a bind mount to a fresh directory.
    config = json.loads(docker(*compose, "config", "--format", "json", timeout=30))
    app = config["services"]["arber"]
    if app.pop("image") != ref or app.get("environment", {}).pop("ARBER_IMAGE", ref) != ref:
        raise UpgradeError("Check that node/compose.yaml uses ARBER_IMAGE from node/.env.")
    return config


def image_id(ref):
    value = docker("image", "inspect", "--format", "{{.Id}}", ref)
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
        raise UpgradeError("Cannot verify the image ID. Check docker image ls and retry.")
    return value


def replace_image(data, old, new):
    # Preserve comments, unknown settings and line endings without sourcing the file.
    lines = data.splitlines(keepends=True)
    matches = [i for i, line in enumerate(lines) if
               re.match(rb"^\s*(?:export\s+)?ARBER_IMAGE\s*(?:[=:]|$)", line)]
    expected = b"ARBER_IMAGE=" + old.encode()
    if len(matches) != 1 or lines[matches[0]].rstrip(b"\r\n") != expected:
        raise UpgradeError("Keep exactly one plain ARBER_IMAGE= line in node/.env and retry.")
    lines[matches[0]] = lines[matches[0]].replace(expected, b"ARBER_IMAGE=" + new.encode(), 1)
    return b"".join(lines)


def start(project, compose, ref, expected_id):
    if image_id(ref) != expected_id:
        raise UpgradeError("Docker image changed during upgrade. Check docker image ls.")
    try:
        docker(*compose, "up", "-d", "--no-deps", "--no-build", "--pull", "never",
               "--wait", "--wait-timeout", "180", "arber", timeout=240)
    except subprocess.SubprocessError:
        raise UpgradeError("Compose could not start a healthy Arber. Check ./arber doctor and ./arber logs.")
    item = service(project)
    if not item or (item["image"], item["state"], item["health"]) != (expected_id, "running", "healthy"):
        raise UpgradeError("The expected container did not become healthy. Check ./arber logs.")


def remember_image(old_id, new, new_id, archive_sha):
    """Keep only the verified image identity, never an archive or any settings."""
    try:
        if RECEIPT.is_symlink() or (RECEIPT.exists() and not RECEIPT.is_file()):
            raise OSError
        settlement.save(RECEIPT, f"{old_id} {new} {archive_sha} {new_id}\n".encode())
        return True
    except (OSError, settlement.SetupError):
        status("WARNING", "Cannot save the image ID for reuse. The next upgrade will download it again.", "      ")
        return False


def upgrade(number, project, old, old_id, new, new_id, archive_sha):
    def step(label):
        nonlocal number
        number += 1
        print(f"  {number:02d}  {label + ' ...':44} ", end="", flush=True)

    compose = ["compose", "--env-file", str(ENV), "-p", project, "-f", str(KIT)]
    step("Checking Arber service")
    before = snapshot(project, old_id)
    running = bool(before and before["state"] == "running")
    if image_id(new) != new_id or image_id(old) != old_id or PIN.read_text().strip() != old_id:
        raise UpgradeError("Image or installation changed during download. Rerun ./arber upgrade.")
    old_schema, new_schema = settlement.schema(old_id), settlement.schema(new_id)
    migrating = old_schema == 1 and new_schema == 2
    if new_schema < old_schema:
        raise UpgradeError("Cannot revert a paired installation to wallet settlement.")
    if migrating and running:
        status("OK", "Arber will keep running until you stop it.")
    elif running:
        if "--wait-timeout" not in docker("compose", "up", "--help"):
            raise UpgradeError("Update Docker Compose for readiness checks or stop Arber before upgrading.")
        status("OK", "Running. Live trading will resume after restart.")
    else:
        status("OK", "Stopped. Arber will stay stopped.")

    step("Checking existing settings and mounts")
    original = {path: path.read_bytes() for path in (ENV, PIN, KIT)}
    candidate = replace_image(original[ENV], old, new)
    current = deployment(compose, old)
    if running and before["cpus"] != current["services"]["arber"].get("cpuset", ""):
        raise UpgradeError("Running CPU placement differs from node/.env. Review ./arber cpus and stop Arber first.")
    status("OK", "Using the existing Compose file and CPU placement")

    remembered = False
    if new_schema == 2:
        if migrating:
            step("Preparing Vault MEV v10 → v11")
            status("OK", "Vault program index and priority fee payments")
            remembered = remember_image(old_id, new, new_id, archive_sha)
        else:
            step("Checking Vault v11 prerequisites")
            status("OK", "Using the candidate image for checks")
        try:
            if migrating:
                candidate = settlement.prepare(new_id, candidate, migrating=True, running=running)
            settlement.preflight(new_id, candidate)
        except settlement.SetupPaused as exc:
            # Keep a pause distinct from failure and never let "upgrade && start"
            # start the old image while the validator is being migrated.
            status("PAUSED", str(exc))
            print("      Installed image unchanged. No SOL sent.")
            print("      Resume with ./arber upgrade.")
            return 2
        except settlement.SetupError as exc:
            raise UpgradeError(f"{exc} Installed image unchanged. Rerun ./arber upgrade after setup.")

    with tempfile.TemporaryDirectory(dir=NODE, prefix=".upgrade-") as tmp:
        staged = Path(tmp)
        (staged / ENV.name).write_bytes(candidate)
        (staged / PIN.name).write_text(new_id + "\n")
        step("Testing new image with existing settings")
        try:
            docker("run", "--rm", "--platform", "linux/amd64", "--network", "none", "--pull", "never",
                   "--read-only", "--cap-drop", "ALL", "--user", f"{os.getuid()}:{os.getgid()}",
                   "--env-file", str(staged / ENV.name), "-e", "ARBER_APP_CPUS=", new_id,
                   "--check-config", timeout=60)
        except subprocess.SubprocessError:
            raise UpgradeError("Check node/.env and the release requirements. The installed image is unchanged.")
        status("OK", "Configuration accepted offline")

        step("Saving previous image settings")
        if (image_id(old) != old_id or image_id(new) != new_id or snapshot(project, old_id) != before
                or original[PIN].decode().strip() != old_id
                or any(p.is_symlink() or p.read_bytes() != data for p, data in original.items())):
            raise UpgradeError("Installation changed during checks. Run ./arber status and retry.")
        backup = Path(tempfile.mkdtemp(dir=NODE, prefix=".before-upgrade-"))
        for path in (ENV, PIN):
            (backup / path.name).write_bytes(original[path])
        status("OK", str(NODE / backup.name))

        restarting = False
        try:
            step("Switching installed image")
            for path in (ENV, PIN):
                os.replace(staged / path.name, path)
            proposed = deployment(compose, new)
            if migrating:
                if proposed["services"]["arber"].get("environment", {}).get(settlement.PAYMENT) != \
                        settlement.setting(candidate, settlement.PAYMENT):
                    raise UpgradeError("Compose must pass the payment public address from node/.env to Arber.")
                # Only this managed public address may be added. In particular,
                # interpolation must not change any key/data mounts or CPU masks.
                for config in (proposed, current):
                    config["services"]["arber"].get("environment", {}).pop(settlement.PAYMENT, None)
            if proposed != current:
                raise UpgradeError("Other Compose settings would change. Review node/compose.yaml and node/.env.")
            if image_id(new) != new_id or snapshot(project, old_id) != before:
                raise UpgradeError("Image or service changed during upgrade. Check ./arber status and retry.")
            status("OK", new)
            if running:
                step("Restarting Arber and waiting for readiness")
                restarting = True
                start(project, compose, new, new_id)
                status("OK", "Running and healthy")
        except FAILURES as exc:
            status("ERROR", str(exc) if isinstance(exc, UpgradeError) else
                   "Upgrade failed. Check ./arber logs and Docker access.")
            step("Restoring previous release")
            try:
                for path in (ENV, PIN):
                    os.replace(backup / path.name, path)
                backup.rmdir()
                if restarting:
                    item = service(project)
                    if item and item["image"] not in (old_id, new_id):
                        raise UpgradeError("Unexpected container")
                    start(project, compose, old, old_id)
            except FAILURES:
                raise UpgradeError("Rollback incomplete. Check ./arber status and node/.image-id before restarting. "
                                   "Follow README.md for recovery.")
            status("OK", "Previous image running and healthy" if restarting else "Previous settings restored")
            return 1
    if remembered:
        try:
            RECEIPT.unlink(missing_ok=True)
        except OSError:
            status("WARNING", "Could not clear node/.upgrade-image. Check its permissions.")
    print("\nUpgrade complete. Run ./arber status." if running else
          "\nUpgrade complete. Arber is stopped. Run ./arber doctor before ./arber start.")
    return 0


def interrupt(signum, frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupt)
    signal.signal(signal.SIGHUP, interrupt)
    try:
        sys.exit(upgrade(int(sys.argv[1]), *sys.argv[2:]))
    except FAILURES as error:
        status("ERROR", str(error) if isinstance(error, UpgradeError) else
               "Check Docker access, node/ permissions and disk space. Run ./arber doctor before retrying.")
        sys.exit(1)
