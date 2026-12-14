"""Exercise the CLI without networking, a Docker daemon or a validator."""
import hashlib
import os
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
        shutil.copy(Path(__file__).resolve().parents[1] / "arber", self.root)
        self.checksum = hashlib.sha256(b"archive").hexdigest() + "  arber.tar"
        self.stub("id", "echo 1000")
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

    def cli(self, *args, ok=True, **settings):
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.update(CHECKSUM=self.checksum, REFERENCE="ghcr.io/solanavault/vault-mev-arber@sha256:" + "a" * 64)
        env.update(settings)
        proc = subprocess.run(["./arber", *args], cwd=self.root, env=env,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode == 0, ok, proc.stderr)
        self.assertFalse(list(self.root.glob(".arber-init.*")))
        return (self.root / "calls").read_text()

    def test_latest_archive_and_changed_tag(self):
        calls = self.cli("init")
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
        self.cli("init", ok=False)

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

    def test_existing_file_based_release(self):
        self.cli("init", "--local", "arber:0.3.9", LEGACY="yes")
        self.assertTrue((self.root / "node/client-config.json").is_file())
        self.assertIn("dst=/app/client-config.json,readonly", self.cli("check"))
