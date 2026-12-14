"""Exercise the CLI without networking, a Docker daemon or a validator."""
import hashlib
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("arber", "arber_cpu.py", "arber_setup.py"):
            shutil.copy(Path(__file__).resolve().parents[1] / name, self.root)
        self.checksum = hashlib.sha256(b"archive").hexdigest() + "  arber.tar"
        self.stub("id", "echo 1000")
        self.stub("uname", "echo Darwin")
        self.stub("sudo", "exit 97")
        self.stub("curl", r"""
            base=https://github.com/SolanaVault/vault-mev-arber/releases
            case "${!#}" in
                "$base/latest") echo "$base/tag/v1.2.3" ;;
                "$base/download/v1.2.3/arber.tar.sha256") echo "$CHECKSUM" ;;
                "$base/download/v1.2.3/arber.tar")
                    while [[ $1 != -o ]]; do shift; done
                    printf archive > "$2" ;;
                "$base/download/v1.2.3/image.txt") echo "$REFERENCE" ;;
                *) exit 70 ;;
            esac
        """)
        self.stub("docker", r"""
            case "$1 $2" in
                "info "*) [[ -z ${NO_DOCKER:-} ]] || exit 73 ;;
                "compose "*|"pull "*|"rm "*) ;;
                "image load") echo "Loaded image: arber:1.2.3" ;;
                "image inspect")
                    case "$4" in
                        *Labels*) echo "${VERSION:-1.2.3}" ;;
                        *Architecture*) echo linux/amd64 ;;
                        *Id*) echo "${IMAGE_ID:-original}" ;;
                        *) exit 71 ;;
                    esac ;;
                "run "*) echo "Arber 1.2.3" ;;
                "create "*) echo container ;;
                "cp "*)
                    echo ARBER_IMAGE=arber > "$3/.env.example"
                    printf 'ARBER_UID=\nARBER_GID=\n' >> "$3/.env.example"
                    if [[ ${LEGACY:-} == yes ]]; then
                        echo '{}' > "$3/client-config.example.json"
                    else
                        echo ARBER_ATA_CLEANER_DESTINATION_WALLET= >> "$3/.env.example"
                    fi
                    touch "$3/compose.yaml" ;;
                *) exit 72 ;;
            esac
        """)

    def stub(self, name, body):
        path = self.root / name
        path.write_text('#!/usr/bin/env bash\nset -eu\necho "' + name + ' $*" >> calls\n' + body)
        path.chmod(0o700)

    def cli(self, *args, ok=True, stdin=subprocess.DEVNULL, **settings):
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.update(CHECKSUM=self.checksum, REFERENCE="ghcr.io/solanavault/vault-mev-arber@sha256:" + "a" * 64)
        env.update(settings)
        proc = subprocess.run(["./arber", *args], cwd=self.root, env=env, stdin=stdin,
                              capture_output=True, text=True, timeout=15)
        self.output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode == 0, ok, proc.stderr)
        self.assertFalse(list(self.root.glob(".arber-init.*")))
        return (self.root / "calls").read_text()

    def test_latest_archive_and_changed_tag(self):
        calls = self.cli("init")
        steps = re.findall(r"^  (\d+)  .+? \.\.\. +(?:OK|WARNING|ERROR)", self.output, re.M)
        self.assertGreater(len(steps), 10)
        self.assertEqual(list(map(int, steps)), list(range(1, len(steps) + 1)))
        self.assertIn("/releases/latest", calls)
        self.assertIn("docker image load", calls)
        self.assertNotIn("docker pull", calls)
        self.assertIn("ARBER_IMAGE=arber:1.2.3", (self.root / "node/.env").read_text())
        self.assertFalse(list((self.root / "node").glob("client-config*.json")))
        calls = self.cli("check")
        self.assertIn("--env-file node/.env -e ARBER_APP_CPUS=", calls)
        self.assertNotIn("/app/client-config.json", calls)
        calls = self.cli("check", IMAGE_ID="changed", ok=False)
        self.assertEqual(calls.count("--check-config"), 1)
        self.assertNotIn("sudo ", calls)
        self.cli("init", "v1.2.3", ok=False)

    def linux_host(self):
        # Redirect only the test copy's system paths into the temporary checkout.
        script = self.root / "arber"
        script.write_text(script.read_text().replace("/etc/tmpfiles.d/", "./etc/tmpfiles.d/")
                          .replace("/run/arber-ipc", "./run/arber-ipc"))
        self.rule = self.root / "etc/tmpfiles.d/arber-ipc.conf"
        self.rule.parent.mkdir(parents=True)
        self.stub("uname", "echo Linux")
        self.stub("systemd-tmpfiles", "exit 98")
        self.stub("stat", r"""
            case "${!#}" in
                */arber-ipc.conf) echo 0:0:644 ;;
                */arber-ipc) echo 0:0:755 ;;
                */bot|*/validator) echo "${OWNER:-1000:1000:700}" ;;
                *) exit 99 ;;
            esac
        """)
        self.stub("sudo", r"""
            [[ -z ${DENIED:-} ]] || exit 1
            if [[ $1 == -n ]]; then shift; fi
            rule=./etc/tmpfiles.d/arber-ipc.conf
            case "$*" in
                "install -D -T -o root -g root -m 0644 /dev/stdin $rule") cat > "$rule" ;;
                "systemd-tmpfiles --create $rule")
                    test -f "$rule"
                    mkdir -p run/arber-ipc/{validator,bot} ;;
                *) exit 97 ;;
            esac
        """)

    def test_interactive_ipc_requires_approval(self):
        self.linux_host()
        for answer in (b"\n", b"no\n", b"yes\n"):
            master, slave = os.openpty()
            try:
                os.write(master, answer)
                calls = self.cli("init", "--skip-cpu", stdin=slave)
            finally:
                os.close(master)
                os.close(slave)
            self.assertIn("Set up the IPC directories now? [y/N]", self.output)
            self.assertEqual(self.rule.exists(), answer == b"yes\n")
            self.assertEqual(calls.count("sudo "), 2 if self.rule.exists() else 0)
        self.assertIn("sudo install", calls)
        self.assertEqual(calls.count("docker image load"), 1)

    def test_ipc_setup_and_repair(self):
        self.linux_host()
        calls = self.cli("init", "--yes", "--skip-cpu")
        self.assertEqual(self.rule.read_text(), "d ./run/arber-ipc 0755 root root -\n"
                         "d ./run/arber-ipc/validator 0700 1000 1000 -\n"
                         "d ./run/arber-ipc/bot 0700 1000 1000 -\n")
        self.assertEqual(calls.count("sudo "), 2)
        self.assertEqual(self.cli("init", "--skip-cpu").count("sudo "), 2)
        bot = self.root / "run/arber-ipc/bot"
        bot.rmdir()
        calls = self.cli("init", "--yes", "--skip-cpu")
        self.assertTrue(bot.is_dir())
        self.assertEqual(calls.count("sudo "), 3)
        self.assertEqual(calls.count("sudo -n install"), 1)
        self.assertEqual(calls.count("docker image load"), 1)
        self.assertEqual(self.cli("init", OWNER="0:0:700", ok=False).count("sudo "), 3)

    def test_ipc_retry_preserves_existing_install(self):
        self.linux_host()
        self.cli("init", "--yes", DENIED="yes", ok=False)
        env = self.root / "node/.env"
        settings = env.read_text() + "ARBER_MAX_POOLS=456\n"
        env.write_text(settings)
        marker = self.root / "node/data/marker"
        marker.touch()
        (self.root / "calls").write_text("")
        calls = self.cli("init", "--yes", "--skip-cpu")
        self.assertTrue(self.rule.is_file())
        self.assertEqual(env.read_text(), settings)
        self.assertTrue(marker.exists())
        self.assertNotIn("docker ", calls)
        self.assertNotIn("curl ", calls)

    def test_skip_ipc_and_refuse_conflicts(self):
        self.linux_host()
        calls = self.cli("init", "--skip-ipc", "--local", "arber:1.2.3")
        self.assertNotIn("sudo ", calls)
        self.assertFalse(self.rule.exists())
        self.rule.write_text("custom rule\n")
        self.assertNotIn("sudo ", self.cli("init", ok=False))
        self.assertEqual(self.rule.read_text(), "custom rule\n")
        self.rule.unlink()
        local = self.root / "node/arber-ipc.conf"
        self.rule.symlink_to(local)
        self.assertNotIn("sudo ", self.cli("init", ok=False))
        self.rule.unlink()
        local.write_text("custom rule\n")
        self.assertNotIn("sudo ", self.cli("init", ok=False))
        self.assertFalse(self.rule.exists())

    def test_non_interactive_never_elevates_without_consent(self):
        self.linux_host()
        calls = self.cli("init", "--skip-cpu")
        self.assertNotIn("sudo ", calls)
        self.assertNotIn(" up -d", calls)
        self.assertFalse(self.rule.exists())
        self.assertIn("WARNING  Setup required", self.output)
        self.assertIn("IPC unchanged", self.output)
        self.assertIn("SHA-256 matches", self.output)
        self.assertIn("Set ARBER_ATA_CLEANER_DESTINATION_WALLET", self.output)
        self.assertIn("node/keys/payer.json", self.output)
        self.assertIn("No services started", self.output)

    def test_docker_failure_has_actionable_error(self):
        calls = self.cli("init", NO_DOCKER="1", ok=False)
        self.assertIn("ERROR  Run docker info", self.output)
        self.assertNotIn("curl ", calls)
        self.assertNotIn("Setup finished", self.output)
        self.assertFalse((self.root / "node").exists())

    def test_ipc_rejects_mismatched_or_incomplete_install(self):
        self.linux_host()
        self.cli("init", "--skip-ipc", "--skip-cpu")
        env = self.root / "node/.env"
        original = env.read_text()
        env.write_text(original + "ARBER_UID=1001\n")
        self.assertNotIn("sudo ", self.cli("init", ok=False))
        env.write_text(original)
        (self.root / "node/compose.yaml").unlink()
        self.assertNotIn("sudo ", self.cli("init", ok=False))
        self.assertEqual(env.read_text(), original)
        self.assertFalse(self.rule.exists())

    def test_bad_checksum_never_loads(self):
        for checksum in ("0" * 64 + "  arber.tar", self.checksum + "\nextra", "invalid"):
            calls = self.cli("init", "v1.2.3", CHECKSUM=checksum, ok=False)
            self.assertNotIn("/releases/latest", calls)
            self.assertNotIn("docker image load", calls)
            self.assertFalse((self.root / "node").exists())

    def test_wrong_version_never_runs(self):
        calls = self.cli("init", "v1.2.3", VERSION="1.2.4", ok=False)
        self.assertIn("docker image load", calls)
        self.assertNotIn("docker run", calls)

    def test_registry_requires_pinned_reference(self):
        calls = self.cli("init", "--registry", "v1.2.3", REFERENCE="other/image", ok=False)
        self.assertNotIn("docker pull", calls)
        calls = self.cli("init", "--registry", "v1.2.3")
        self.assertIn("docker pull --platform linux/amd64 ghcr.io/solanavault/", calls)
        self.assertNotIn("arber.tar", calls)

    def test_offline(self):
        calls = self.cli("init", "--local", "arber:1.2.3")
        self.assertNotIn("curl ", calls)
        self.assertNotIn("docker pull", calls)

    def test_doctor_checks_validator_first_and_propagates_errors(self):
        self.linux_host()
        self.stub("uname", "echo 'Linux x86_64'")
        self.stub("python3", r"""
            case "$2" in
                arber_validator.py) exit "${VALIDATOR_STATUS:-0}" ;;
                arber_cpu.py) cat >/dev/null ;;
                *) exit 99 ;;
            esac
        """)
        self.cli("init", "--skip-ipc", "--skip-cpu")
        for directory in ("validator", "bot"):
            (self.root / "run/arber-ipc" / directory).mkdir(parents=True)
        self.assertNotIn("arber_validator.py", self.cli("check"))
        (self.root / "calls").write_text("")
        calls = self.cli("doctor", VALIDATOR_STATUS="1", ok=False)
        self.assertLess(calls.index("arber_validator.py"), calls.index("--check-config"))
        self.assertNotIn("arber-probe", calls)
        calls = self.cli("doctor")
        self.assertIn("arber-probe", calls)
        self.assertNotIn(" up -d", calls)
        self.assertNotIn("sudo ", calls)

    def test_existing_file_based_release(self):
        self.cli("init", "--local", "arber:0.3.9", LEGACY="yes")
        self.assertTrue((self.root / "node/client-config.json").is_file())
        self.assertIn("dst=/app/client-config.json,readonly", self.cli("check"))
