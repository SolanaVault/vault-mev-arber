"""Exercise the CLI without networking, a Docker daemon or a validator."""
import errno
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


def terminal_output(master):
    data = bytearray()
    while True:
        try:
            chunk = os.read(master, 8192)
        except OSError as exc:
            if exc.errno != errno.EIO:  # Linux signals PTY EOF with EIO.
                raise
            break
        if not chunk:
            break
        data.extend(chunk)
    return data.decode().replace("\r\n", "\n")


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("arber", "arber_cpu.py", "arber_setup.py", "arber_validator.py", "arber_status.py",
                     "arber_upgrade.py", "arber_settlement.py", "arber_launcher.py"):
            shutil.copy(Path(__file__).resolve().parents[1] / name, self.root)
        self.checksum = hashlib.sha256(b"archive").hexdigest() + "  arber.tar"
        self.stub("id", "echo 1000")
        self.stub("uname", "echo Darwin")
        self.stub("sudo", "exit 97")
        self.stub("curl", r"""
            base=https://github.com/SolanaVault/vault-mev-arber/releases
            case "${!#}" in
                "$base/latest") echo "${LATEST_URL:-$base/tag/v1.2.3}" ;;
                "$base/download/v1.2.3/arber.tar.sha256") echo "$CHECKSUM" ;;
                "$base/download/v1.2.3/arber.tar")
                    if [[ $* == *"--no-silent --progress-bar"* ]]; then
                        printf '\r#-#-#\r########        50.0%%\r' >&2
                        if [[ -n ${DOWNLOAD_FAIL:-} ]]; then echo "sensitive" >&2; exit 28; fi
                        printf '################ 100.0%%\n' >&2
                    fi
                    while [[ $1 != -o ]]; do shift; done
                    printf archive > "$2" ;;
                "$base/download/v1.2.3/image.txt") echo "$REFERENCE" ;;
                *) exit 70 ;;
            esac
        """)
        self.stub("docker", r"""
            case "$1 $2" in
                "info "*) [[ -z ${NO_DOCKER:-} ]] || exit 73 ;;
                "compose "*)
                    if [[ $* == *arber-probe* && -n ${BAD_PROBE:-} ]]; then
                        echo "Check bot IPC and data ownership."
                        echo "sensitive" >&2
                        exit 1
                    fi ;;
                "pull "*|"rm "*) ;;
                "image load") echo "Loaded image: arber:1.2.3" ;;
                "image inspect")
                    case "$4" in
                        *operator-schema*) echo "<no value>" ;;
                        *Labels*) echo "${VERSION:-1.2.3}" ;;
                        *Architecture*) echo linux/amd64 ;;
                        *Id*) echo "${IMAGE_ID:-original}" ;;
                        *) exit 71 ;;
                    esac ;;
                "run "*)
                    if [[ $* == *--check-config* ]]; then
                        echo "sensitive" >&2
                        [[ -z ${BAD_CONFIG:-} ]] || exit 1
                        echo "Live trading settings, max_pools=7500"
                    else
                        echo "Arber 1.2.3"
                    fi ;;
                "create "*) echo container ;;
                "cp "*)
                    echo ARBER_IMAGE=arber > "$3/.env.example"
                    printf 'ARBER_UID=\nARBER_GID=\n' >> "$3/.env.example"
                    echo "RUST_LOG=${IMAGE_FILTER:-info}" >> "$3/.env.example"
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

    def cli(self, *args, ok=True, stdin=subprocess.DEVNULL, terminal=False, **settings):
        env = dict(os.environ, PATH=str(self.root) + os.pathsep + os.environ["PATH"])
        env.update(CHECKSUM=self.checksum, REFERENCE="ghcr.io/solanavault/vault-mev-arber@sha256:" + "a" * 64)
        env.pop("NO_COLOR", None)
        env["TERM"] = "xterm"
        env.update(settings)
        if terminal:
            master, slave = os.openpty()
            self.addCleanup(os.close, master)
            # Drain the PTY while the child runs. A full buffer can block the CLI.
            with ThreadPoolExecutor(max_workers=1) as pool:
                output = pool.submit(terminal_output, master)
                try:
                    proc = subprocess.run(["./arber", *args], cwd=self.root, env=env, stdin=stdin,
                                          stdout=slave, stderr=slave, timeout=15)
                finally:
                    os.close(slave)
                self.output = output.result()
        else:
            proc = subprocess.run(["./arber", *args], cwd=self.root, env=env, stdin=stdin,
                                  capture_output=True, text=True, timeout=15)
            self.output = proc.stdout + proc.stderr
            self.assertNotIn("\033[", self.output)
        self.exit_code = proc.returncode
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

    def upgrade_fixture(self, ref="arber:1.2.2"):
        self.node = self.root / "node"
        self.node.mkdir()
        self.old = ref.encode()
        self.old_id = b"sha256:" + b"a" * 64 + b"\n"
        self.new_id = b"sha256:" + b"b" * 64 + b"\n"
        self.env = (b"# Keep settings\r\nARBER_IMAGE=" + self.old +
                    b"\r\nARBER_MAX_POOLS=1200\r\nARBER_ATA_CLEANER_DESTINATION_WALLET=sensitive\r\n"
                    b"ARBER_DATA_DIR=/srv/arber\r\nARBER_ALLOWED_CPUS=1-7\r\nARBER_APP_CPUS=1-3\r\n"
                    b"ARBER_PIN_UPDATE_THREAD=4\r\nARBER_QUOTE_CPUS=5-7\r\nARBER_RAYON_THREADS=3")
        (self.node / ".env").write_bytes(self.env)
        (self.node / ".image-id").write_bytes(self.old_id)
        for name in ("compose.yaml", "keys/payer.json", "data/journal", "arber-ipc.conf"):
            path = self.node / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"fixture")
        self.stub("docker", r"""
            old=sha256:$(printf 'a%.0s' {1..64})
            new=sha256:$(printf 'b%.0s' {1..64})
            ref=$(sed -n 's/^ARBER_IMAGE=//p' node/.env | tr -d '\r')
            case "$1 $2" in
                "info "*|"compose version") ;;
                "image load") echo "Loaded image: arber:1.2.3" ;;
                "image inspect")
                    case "$4" in
                        *operator-schema*)
                            if [[ -n ${PAIR:-} && $5 == "$new" ]]; then echo 2; else echo "<no value>"; fi ;;
                        *Labels*) if [[ $5 == arber:1.2.3 ]]; then echo 1.2.3; else echo "${VERSION:-1.2.2}"; fi ;;
                        *Architecture*) echo linux/amd64 ;;
                        *Id*) if [[ $5 == arber:1.2.3 ]]; then echo "$new"; else echo "$old"; fi ;;
                    esac ;;
                "run "*)
                    if [[ $* == *"--operator profile"* ]]; then
                        printf '{"payer":"%s","protocol":11,"program":"B6k1xRwxA9GitJxEPz7NjHFv4Q9tTPChncj7cFhxLgsE","program_accounts":[{"program":"So11111111111111111111111111111111111111112","protected":true}]}\n' "$TEST_PAYER"
                    elif [[ $* == *"--operator prepare"* ]]; then
                        echo '{"ready":true,"reserve":897000}'
                    elif [[ $* == *"--operator preflight"* ]]; then
                        if [[ -n ${BAD_SERVICE:-} ]]; then echo "getVaultMevStatus sensitive" >&2; exit 1; fi
                        echo '{"history":false,"rules":29}'
                    elif [[ ${!#} == --check-config ]]; then
                        echo "sensitive" >&2
                        if [[ -n ${EDIT_CFG:-} ]]; then printf '\nUSER_EDIT=1\n' >> node/.env; fi
                        [[ -z ${BAD_CONFIG:-} ]] || exit 1
                    else
                        echo "Arber 1.2.3"
                    fi ;;
                "container ls") if [[ -n ${STATE:-} ]]; then echo "${old#*:}"; fi ;;
                "container inspect")
                    id=$old
                    if [[ -f live ]]; then id=$(cat live); fi
                    printf '{"id":"c","oneoff":"False","directory":"%s","state":"%s","started":"time","cpus":"%s","image":"%s","health":"healthy"}\n' \
                        "${DIRECTORY:-$PWD/node}" "$STATE" "${MASK:-1-7}" "$id" ;;
                "compose up") echo --wait-timeout ;;
                "compose --env-file")
                    if [[ $* == *" config --format json" ]]; then
                        mask=1-7
                        if [[ -n ${DRIFT:-} && $ref == arber:1.2.3 ]]; then mask=0; fi
                        payment=$(sed -n 's/^ARBER_VAULT_MEV_PRIORITY_FEE_WALLET=//p' node/.env | tr -d '\r')
                        printf '{"services":{"arber":{"image":"%s","environment":{"ARBER_IMAGE":"%s","ARBER_VAULT_MEV_PRIORITY_FEE_WALLET":"%s"},"cpuset":"%s","volumes":[{"type":"bind","source":"%s/node/keys","target":"/run/secrets/arber","read_only":true}]}}}\n' "$ref" "$ref" "$payment" "$mask" "$PWD"
                    elif [[ $* == *" up -d "*"--wait"* ]]; then
                        cp node/.image-id live
                        if [[ $ref == arber:1.2.3 && -n ${UNHEALTHY:-} ]]; then exit 1; fi
                        [[ -z ${ROLLBACK_FAIL:-} ]] || exit 2
                    else exit 72; fi ;;
                *) exit 73 ;;
            esac
        """)

    def test_migrate_v0312_stages_before_stop_and_resumes_after_validator_upgrade(self):
        self.upgrade_fixture("arber:0.3.12")
        # Isolate this subprocess test from any real validator running on the test host.
        with (self.root / "arber_settlement.py").open("a") as helper:
            helper.write("\nlaunch = lambda: (None, None, None)\n"
                         "def rpc(method, params=()):\n"
                         "    if os.environ.get('OLD_VALIDATOR'): return {}\n"
                         "    if method == 'getHealth': return 'behind' if os.environ.get('BEHIND') else 'ok'\n"
                         "    if method == 'getVaultMevProgramAccountsStatus':\n"
                         "        return dict(covered=[not os.environ.get('GAP')])\n"
                         "    return dict(enabled=True, protocolVersion=11, settlementProgram=PROGRAM,\n"
                         "                indexConfig='arber_program_index',\n"
                         "                priorityFeeWallet=os.environ['TEST_PAY'])\n")
        self.env = self.env.replace(b"sensitive", b"So11111111111111111111111111111111111111112")
        (self.node / ".env").write_bytes(self.env)
        payment = self.root / "existing.json"
        payment.write_bytes(b"fixture")
        for key in (payment, self.node / "keys/payer.json"):
            key.chmod(0o600)
        self.stub("solana-keygen", """
            [[ $1 == pubkey ]] || exit 1
            if [[ $2 == */payer.json ]]; then echo "$TEST_PAYER"; else echo "$TEST_PAY"; fi
        """)
        settings = dict(VERSION="0.3.12", PAIR="yes", ARBER_PRIORITY_FEE_KEYPAIR=str(payment),
                        TEST_PAYER="FVen3X669xLzsi6N2V91DoiyzHzg1uAgqiT8jZ9nS96Z",
                        TEST_PAY="6x5SYnLroiN7WYq8NQYU9KHcH4YjpBbwpUfVu3EB7ieH")
        calls = self.cli("upgrade", STATE="running", OLD_VALIDATOR="1", ok=False, **settings)
        self.assertEqual(self.exit_code, 2)
        self.assertIn("PAUSED", self.output)
        self.assertNotIn("ERROR", self.output)
        self.assertIn("./arber stop", self.output)
        calls = self.cli("upgrade", STATE="exited", OLD_VALIDATOR="1", ok=False, **settings)
        self.assertIn("No SOL sent", self.output)
        self.assertIn("Reusing verified", self.output)
        self.assertNotIn("./arber stop", self.output)
        for condition, reason in (("BEHIND", "catching up"), ("GAP", "0/1 queries covered")):
            calls = self.cli("update", STATE="exited", ok=False, **{condition: "1"}, **settings)
            self.assertIn(reason, self.output)
            self.assertEqual(self.exit_code, 2)
            self.assertNotIn("ERROR", self.output)
        self.assertNotIn("--operator prepare", calls)
        generated = json.loads((self.node / "vault-mev.generated.json").read_bytes())
        self.assertEqual(generated["arber_program_index"]["payer"], settings["TEST_PAYER"])
        self.assertNotIn("program_accounts", generated)
        self.assertEqual((self.node / ".env").read_bytes(), self.env)
        self.cli("upgrade", STATE="exited", BAD_SERVICE="1", ok=False, **settings)
        self.assertEqual(self.exit_code, 1)
        self.assertIn("ERROR", self.output)
        self.assertIn("getVaultMevStatus", self.output)
        self.assertNotIn("sensitive", self.output)
        self.assertEqual((self.node / ".env").read_bytes(), self.env)
        self.assertEqual((self.node / ".image-id").read_bytes(), self.old_id)
        calls = self.cli("upgrade", STATE="exited", **settings)
        self.assertEqual(calls.count("docker image load"), 1)
        self.assertEqual(calls.count("/download/v1.2.3/arber.tar\n"), 1)
        self.assertFalse((self.node / ".upgrade-image").exists())
        self.assertIn("Vault index covers all 29", self.output)
        expected = self.env.replace(self.old, b"arber:1.2.3")
        expected += b"\r\nARBER_VAULT_MEV_PRIORITY_FEE_WALLET=" + settings["TEST_PAY"].encode() + b"\r\n"
        self.assertEqual((self.node / ".env").read_bytes(), expected)
        self.assertEqual((self.node / ".image-id").read_bytes(), self.new_id)
        self.assertEqual(next(self.node.glob(".before-upgrade-*/.env")).read_bytes(), self.env)
        self.assertNotIn("up -d", calls)
        self.assertNotIn("--operator apply", calls)
        self.assertNotIn("--fund-new", calls)
        self.assertNotIn("--mount", calls)
        for path in (payment, self.node / "keys/payer.json", self.node / "data/journal"):
            self.assertEqual(path.read_bytes(), b"fixture")

    def test_update_migrates_v0310(self):
        self.migrate_fresh_signer("0.3.10")

    def test_update_migrates_v0311(self):
        self.migrate_fresh_signer("0.3.11")

    def test_update_migrates_v0312(self):
        self.migrate_fresh_signer("0.3.12")

    def migrate_fresh_signer(self, version):
        payer, payment, cleanup, launcher = self.paired_fixture()
        self.upgrade_fixture("arber:" + version)
        original = self.env.replace(b"sensitive", cleanup.encode())
        env = self.node / ".env"
        pin = self.node / ".image-id"
        env.write_bytes(original)
        (self.node / "keys/payer.json").chmod(0o600)
        config = self.root / "vault-mev.json"
        config.write_text('{"metrics_port":9463}')
        proc = self.root / "validator-proc"
        proc.mkdir()
        args = f"--vault-mev-config {config} --rpc-port 8899 --full-rpc-api --account-index program-id"
        launcher.write_text(f"#!/bin/bash\nexec taskset -c 1-3 /opt/agave-validator {args}\n")
        (proc / "cmdline").write_bytes(("agave-validator\0" + args.replace(" ", "\0")).encode())
        settings = dict(VERSION=version, PAIR="yes", TEST_PAYER=payer, TEST_PAYMENT=payment,
                        ARBER_VALIDATOR_LAUNCHER=str(launcher), TEST_VAULT_CONFIG=str(config))

        def run(action, state, answers, ok=False):
            master, slave = os.openpty()
            try:
                os.write(master, (answers + "\n").encode())
                return self.cli(action, STATE=state, stdin=slave, terminal=True, ok=ok, **settings)
            finally:
                os.close(master)
                os.close(slave)

        run("update", "running", "yes\nyes\nyes")
        self.assertEqual(self.exit_code, 2)
        self.assertIn("\033[33mPAUSED\033[0m", self.output)
        self.assertNotIn("ERROR", self.output)
        self.assertIn("./arber stop", self.output)
        self.assertIn("vault/v4.5.1-jito", self.output)
        self.assertIn("Restart the validator manually", self.output)
        self.assertIn("./arber upgrade", self.output)
        self.assertIn("--account-index program-id", self.output)
        self.assertIn("other RPC clients", self.output)
        self.assertIn(args, launcher.read_text())
        self.assertIn("taskset -c 1-3", launcher.read_text())
        self.assertIn("--vault-mev-priority-fee-keypair", launcher.read_text())
        index = json.loads(config.read_bytes())
        self.assertEqual(index["arber_program_index"]["payer"], payer)
        self.assertEqual(index["metrics_port"], 9463)
        self.assertTrue((self.node / "validator-keys/priority-fee.json").is_file())
        self.assertFalse((self.root / "funded").exists())
        self.assertEqual(env.read_bytes(), original)
        self.assertEqual(pin.read_bytes(), self.old_id)
        self.assertEqual((self.node / ".upgrade-image").stat().st_mode & 0o777, 0o600)

        (self.root / "restarted").touch()
        run("upgrade", "exited", "no")
        self.assertEqual(self.exit_code, 2)
        self.assertIn("Simulation passed", self.output)
        self.assertNotIn("ERROR", self.output)
        self.assertFalse((self.root / "funded").exists())
        self.assertEqual(env.read_bytes(), original)
        calls = run("update", "exited", "yes", ok=True)
        self.assertIn("Upgrade complete. Arber is stopped", self.output)
        self.assertTrue((self.root / "funded").exists())
        self.assertEqual(calls.count("solana-keygen new"), 1)
        self.assertEqual(calls.count("/arber.tar.sha256"), 3)
        self.assertEqual(calls.count("/download/v1.2.3/arber.tar\n"), 1)
        self.assertEqual(calls.count("docker image load"), 1)
        self.assertNotIn(" up -d", calls)
        self.assertNotIn("systemctl restart", calls)
        self.assertFalse((self.node / ".upgrade-image").exists())
        self.assertEqual(pin.read_bytes(), self.new_id)
        self.assertEqual(env.read_bytes(), original.replace(self.old, b"arber:1.2.3") +
                         b"\r\nARBER_VAULT_MEV_PRIORITY_FEE_WALLET=" + payment.encode() + b"\r\n")
        for name in ("keys/payer.json", "data/journal", "compose.yaml"):
            self.assertEqual((self.node / name).read_bytes(), b"fixture")

    def paired_fixture(self):
        # Exercise the actual CLI and prompts using synthetic keygen, image and RPC.
        payer = "FVen3X669xLzsi6N2V91DoiyzHzg1uAgqiT8jZ9nS96Z"
        payment = "6x5SYnLroiN7WYq8NQYU9KHcH4YjpBbwpUfVu3EB7ieH"
        cleanup = "So11111111111111111111111111111111111111112"
        launcher = self.root / "validator.sh"
        launcher.write_text("#!/bin/bash\nexec taskset -c 1-3 /opt/agave-validator --ledger /ledger\n")
        launcher.chmod(0o700)
        helper = self.root / "arber_settlement.py"
        stub = """
def launch():
    config = os.environ.get("TEST_VAULT_CONFIG")
    if Path("validator-proc").exists():
        return Path(config), KEY.absolute() if Path("restarted").exists() else None, Path("validator-proc")
    if os.environ.get("TEST_MISSING_PROGRAM"):
        return (Path(config), KEY.absolute(), None)
    return (Path(config) if config else None, None, None)

def rpc(method, params=()):
    if method == 'getVaultMevStatus':
        if not Path('restarted').exists():
            if os.environ.get('TEST_VAULT_CONFIG'):
                raise KeyError('result')  # Older validator lacks getVaultMevStatus.
            return dict(enabled=False)
        return dict(enabled=True, protocolVersion=11, indexConfig="arber_program_index",
                    settlementProgram=None if os.environ.get("TEST_MISSING_PROGRAM") else PROGRAM,
                    priorityFeeWallet=os.environ['TEST_PAYMENT'])
    if method == 'getHealth':
        return 'ok'
    if method == 'getVaultMevProgramAccountsStatus':
        if os.environ.get('TEST_SWITCH'):
            rules, = params
            assert len(rules) == 29 and all('protected' not in rule for rule in rules)
            active = 1 if Path("new-index").exists() else 2
            return dict(covered=[not rule['memcmp'] or rule['memcmp'][0][1] == [active] * 32 for rule in rules])
        return dict(covered=[True])
    if method == 'getGenesisHash':
        return PROGRAM
    if method == 'getMinimumBalanceForRentExemption':
        return 100
    if method == 'getBalance':
        if params[0] == os.environ['TEST_PAYMENT']:
            return dict(value=100 if Path('funded').exists() else 0)
        return dict(value=10000 if Path('deposited').exists() else 0)
    raise AssertionError(method)

def invoke(image, payer, action, data=None, fresh=False, approval=None):
    if os.environ.get('TEST_SWITCH'):
        assert not fresh
        if action == 'profile':
            address = [1 if payer == os.environ["TEST_PAYER"] else 2] * 32
            rules = [dict(program=PROGRAM, memcmp=[], protected=True) for _ in range(26)]
            for program, offset in (("AddressLookupTab1e1111111111111111111111111", 22),
                                    ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", 32),
                                    ("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb", 32)):
                rules.append(dict(program=program, memcmp=[[offset, address]], protected=True))
            return dict(payer=payer, program=PROGRAM, protocol=11, program_accounts=rules)
        assert payer == os.environ['TEST_PAYER'] and Path('new-index').exists()
        if action == 'prepare' and not Path('provisioned').exists():
            return dict(ready=False, genesis=PROGRAM, payer=payer, payment=os.environ['TEST_PAYMENT'],
                        approval=PROGRAM, reserve=100, fee=1, total=201, snapshot='PDA',
                        wsol='ATA', snapshotRent=100, wsolRent=100, funding=0)
        if action == 'apply':
            assert approval == PROGRAM
            Path('provisioned').touch(exist_ok=False)
        if action == 'preflight':
            assert Path('provisioned').exists()
            return dict(history=True, rules=29)
        return dict(ready=True, genesis=PROGRAM, reserve=100)
    if action == 'profile':
        return dict(payer=payer, program=PROGRAM, protocol=11, program_accounts=[dict(
                    program=PROGRAM, protected=True, partition_pubkey_offset=None)])
    if action == 'prepare' and fresh:
        return dict(ready=False, genesis=PROGRAM, payer=payer, payment=os.environ['TEST_PAYMENT'],
                    approval=PROGRAM, reserve=100, fee=1, total=301, snapshot='PDA',
                    wsol='ATA', snapshotRent=100, wsolRent=100, funding=100)
    if action == 'apply':
        assert fresh and approval == PROGRAM
        Path('funded').touch(exist_ok=False)
    if action == 'preflight':
        return dict(history=True, rules=1)
    return dict(ready=True, genesis=PROGRAM, reserve=100)
"""
        helper.write_text(helper.read_text().replace('if __name__ == "__main__":', stub + '\nif __name__ == "__main__":'))
        self.stub("solana-keygen", """
            if [[ $1 == new ]]; then
                echo 'synthetic secret' > "${!#}"
                echo 'synthetic secret'
            elif [[ $2 == */keys/* ]]; then echo "$TEST_PAYER"
            else echo "$TEST_PAYMENT"; fi
        """)
        docker = self.root / "docker"
        docker.write_text(docker.read_text().replace('echo "<no value>"', 'echo 2')
                          .replace('case "$1 $2" in', r'''case "$1 $2" in
                "container ls") exit 0 ;;
                "compose --env-file")
                    if [[ $* == *"--format json"* ]]; then
                        printf '{"services":{"arber":{"environment":{"ARBER_VAULT_MEV_PRIORITY_FEE_WALLET":"%s"},"volumes":[{"type":"bind","source":"%s/node/keys","target":"/run/secrets/arber","read_only":true}]}}}\n' "$TEST_PAYMENT" "$PWD"
                    fi ;;
''').replace('echo ARBER_IMAGE=arber > "$3/.env.example"',
             'printf "ARBER_IMAGE=arber\\nARBER_VAULT_MEV_PRIORITY_FEE_WALLET=\\n" > "$3/.env.example"'))

        return payer, payment, cleanup, launcher

    def test_paired_fresh_init_pauses_resumes_and_never_restarts(self):
        payer, payment, cleanup, launcher = self.paired_fixture()

        def run(*answers):
            master, slave = os.openpty()
            try:
                os.write(master, ("\n".join(answers) + "\n").encode())
                return self.cli("init", "--skip-ipc", "--skip-cpu", stdin=slave, TEST_PAYER=payer,
                                TEST_PAYMENT=payment, ARBER_VALIDATOR_LAUNCHER=str(launcher))
            finally:
                os.close(master)
                os.close(slave)

        calls = self.cli("init", "--skip-ipc", "--skip-cpu", "--yes")
        self.assertIn("Setup paused", self.output)
        self.assertNotIn("solana-keygen new", calls)
        calls = run("yes", "yes", cleanup, "yes", "no")
        self.assertIn("manual restart", self.output)
        self.assertNotIn("synthetic secret", self.output)
        self.assertEqual(calls.count("solana-keygen new"), 2)
        self.assertIn("--vault-mev-priority-fee-keypair", launcher.read_text())
        self.assertIn("taskset -c 1-3", launcher.read_text())
        self.assertNotIn("VAULT_MEV_PROGRAM_ID", launcher.read_text())
        self.assertFalse((self.root / "funded").exists())
        (self.root / "restarted").touch()
        run("no")
        self.assertIn("Send SOL", self.output)
        self.assertIn(payer, self.output)
        self.assertIn("0.000000100 SOL", self.output)
        (self.root / "deposited").touch()
        run("no")
        self.assertIn("Simulation passed", self.output)
        self.assertFalse((self.root / "funded").exists())
        run("yes")
        self.assertTrue((self.root / "funded").exists())
        self.assertIn("Vault index coverage 1/1", self.output)
        self.assertIn("Setup finished", self.output)
        calls = run("no")
        self.assertIn("Setup finished", self.output)
        for redundant in ("Payment public address", "Trading wallet", "Required validator settings",
                          "Checking cleanup wallet setting", "Checking payer file access", "Trading balance",
                          "Current payment balance", "Genesis", "Validator changes pending"):
            self.assertNotIn(redundant, self.output)
        self.assertEqual(calls.count("solana-keygen new"), 2)
        self.assertNotIn("sudo ", calls)
        self.assertNotIn(" up -d", calls)
        self.assertEqual(calls.count("docker image load"), 1)

    def test_init_with_both_flags_and_no_program_requests_validator_upgrade(self):
        self.linux_host()
        payer, payment, cleanup, launcher = self.paired_fixture()
        self.cli("init", "--skip-cpu", "--yes")
        node = self.root / "node"
        env = node / ".env"
        env.write_text(env.read_text().replace("ARBER_ATA_CLEANER_DESTINATION_WALLET=",
                                               "ARBER_ATA_CLEANER_DESTINATION_WALLET=" + cleanup))
        for key in (node / "keys/payer.json", node / "validator-keys/priority-fee.json"):
            key.parent.mkdir(exist_ok=True)
            key.write_text("fixture")
            key.chmod(0o600)
        (self.root / "restarted").touch()
        config = self.root / "vault-mev.json"
        config.write_text(json.dumps({
            "ipc_control_path": "/run/arber-ipc/validator/control",
            "get_account_socket": {"enabled": True, "socket_path": "/run/arber-ipc/validator/accounts.sock"},
            "arber_program_index": {"enabled": True, "payer": payer},
        }))
        launcher.chmod(0o775)
        calls = self.ipc_reply("yes", "no", TEST_PAYER=payer, TEST_PAYMENT=payment,
                               TEST_VAULT_CONFIG=str(config), TEST_MISSING_PROGRAM="1",
                               ARBER_VALIDATOR_LAUNCHER=str(launcher))
        self.assertIn("No settlement program loaded", self.output)
        self.assertEqual(self.output.count("Rebuild the validator"), 1)
        self.assertIn("vault/v4.5.1-jito", self.output)
        self.assertNotIn("VAULT_MEV_PROGRAM_ID", self.output)
        self.assertEqual(self.output.count("manual restart"), 1)
        self.assertEqual(self.output.count("Setup paused"), 1)
        self.assertNotIn("0775", self.output)
        self.assertNotIn("launcher", self.output.lower())
        self.assertIn("No change yet", self.output)
        self.assertNotIn("--vault-mev-", self.output)
        self.assertNotIn("Setup finished", self.output)
        self.assertNotIn("solana-keygen new", calls)
        self.assertFalse((self.root / "funded").exists())

    def test_ipc_conflict_stages_config_for_old_validator_and_resumes(self):
        self.linux_host()
        payer, payment, cleanup, launcher = self.paired_fixture()
        config = self.root / "vault-mev.json"
        original = b'{"ipc_control_path":"/old/control","metrics_port":9463}'
        config.write_bytes(original)
        live = self.root / "run/arber-ipc/validator"
        live.mkdir(parents=True)
        control = live / "control"
        control.write_text("active")
        before = (live.stat().st_mode, control.stat().st_ino)
        settings = dict(TEST_PAYER=payer, TEST_PAYMENT=payment, TEST_VAULT_CONFIG=str(config),
                        ARBER_VALIDATOR_LAUNCHER=str(launcher), OWNER="1000:1000:755")

        def run(*answers, ok=True, resume=False):
            master, slave = os.openpty()
            try:
                os.write(master, ("\n".join(answers) + "\n").encode())
                args = ["--skip-cpu"] if resume else ["--yes"]
                return self.cli("init", *args, stdin=slave, ok=ok, **settings)
            finally:
                os.close(master)
                os.close(slave)

        calls = self.cli("init", "--yes", ok=False, **settings)
        self.assertIn("UID:GID:mode 1000:1000:755, expected 1000:1000:700", self.output)
        self.assertNotIn("sudo ", calls)
        run("no", "no", ok=False)
        self.assertIn("correct IPC directory ownership and permissions", self.output)
        self.assertIn("Prepare validator configuration only", self.output)
        self.assertEqual(config.read_bytes(), original)
        self.assertFalse((self.root / "node/.settlement.json").exists())

        calls = run("no", "yes", "yes", "yes", "yes", "yes")
        self.assertIn("Validator config prepared", self.output)
        self.assertIn("Preparing validator configuration only", self.output)
        self.assertIn("Live sockets unchanged. No SOL sent or services restarted", self.output)
        for text in ("Setup finished", "Simulation passed", "Recheck now", "Checking CPU", "Public cleanup"):
            self.assertNotIn(text, self.output)
        self.assertEqual(next(self.root.glob("vault-mev.json.before-arber-*")).read_bytes(), original)
        updated = json.loads(config.read_text())
        self.assertEqual(updated["metrics_port"], 9463)
        self.assertEqual(updated["ipc_control_path"], "/run/arber-ipc/validator/control")
        self.assertTrue(updated["get_account_socket"]["enabled"])
        self.assertEqual(updated["arber_program_index"], {"enabled": True, "payer": payer})
        self.assertNotIn("program_accounts", updated)
        self.assertIn("--vault-mev-priority-fee-keypair", launcher.read_text())
        self.assertEqual(before, (live.stat().st_mode, control.stat().st_ino))
        self.assertEqual(control.read_text(), "active")
        self.assertFalse(self.rule.exists())
        self.assertNotIn("sudo ", calls)
        self.assertFalse((self.root / "funded").exists())

        # A healthy endpoint and complete settings must still skip funding.
        env = self.root / "node/.env"
        env.write_text(env.read_text().replace("ARBER_ATA_CLEANER_DESTINATION_WALLET=",
                                                "ARBER_ATA_CLEANER_DESTINATION_WALLET=" + cleanup))
        (self.root / "restarted").touch()
        (self.root / "deposited").touch()
        settings["OWNER"] = "0:0:700"
        run("no", "yes")
        self.assertIn("UID:GID:mode 0:0:700, expected 1000:1000:700", self.output)
        self.assertNotIn("Simulation passed", self.output)
        self.assertFalse((self.root / "funded").exists())

        # Simulate the operator reconciling IPC and restarting during maintenance.
        (live.parent / "bot").mkdir()
        self.rule.write_bytes((self.root / "node/arber-ipc.conf").read_bytes())
        settings["OWNER"] = "1000:1000:700"
        calls = run("yes", resume=True)
        self.assertIn("Setup finished", self.output)
        self.assertTrue((self.root / "funded").exists())
        self.assertEqual(calls.count("docker image load"), 1)
        self.assertEqual(calls.count("solana-keygen new"), 2)
        self.assertNotIn("sudo ", calls)
        self.assertNotIn(" up -d", calls)

    def test_unsafe_ipc_paths_cannot_enter_config_staging(self):
        self.linux_host()
        self.paired_fixture()
        path = self.root / "run/arber-ipc/validator"
        path.parent.mkdir(parents=True)
        for symlink in (False, True):
            if symlink:
                path.symlink_to(self.root)
            else:
                path.touch()
            calls = self.cli("init", "--yes", ok=False)
            self.assertIn("Expected a real directory", self.output)
            self.assertNotIn("sudo ", calls)
            self.assertNotIn("solana-keygen", calls)
            path.unlink()

    def test_update_alias_checks_arguments_and_preserves_a_running_service(self):
        self.upgrade_fixture()
        calls = self.cli("update", "v1.2.3", ok=False)
        self.assertIn("Usage: ./arber upgrade", self.output)
        self.assertNotIn("curl ", calls)
        self.cli("update", STATE="running")
        self.assertIn("Running and healthy", self.output)
        self.assertEqual((self.root / "live").read_bytes(), self.new_id)
        calls = self.cli("update", STATE="running")
        self.assertIn("Already on v1.2.3", self.output)
        self.assertEqual(calls.count("docker image load"), 1)
        self.assertEqual(calls.count(" up -d"), 1)

    def test_upgrade_rechecks_digest_and_pins_both_images_before_reuse(self):
        self.upgrade_fixture()
        receipt = self.node / ".upgrade-image"
        digest = self.checksum.split()[0]
        valid = f"{self.old_id.decode().strip()} arber:1.2.3 {digest} {self.new_id.decode().strip()}\n"
        for stale in ("garbage", valid.replace("1.2.3", "1.2.2"), valid.replace(digest, "0" * 64),
                      valid.replace("a" * 64, "c" * 64), valid.replace("b" * 64, "c" * 64)):
            (self.root / "calls").write_text("")
            receipt.write_text(stale)
            calls = self.cli("upgrade", BAD_CONFIG="1", ok=False)
            self.assertNotIn("Reusing verified", self.output)
            self.assertIn("docker image load", calls)
            self.assertEqual((self.node / ".env").read_bytes(), self.env)
        receipt.write_text(valid)
        (self.root / "calls").write_text("")
        calls = self.cli("update", CHECKSUM="0" * 64 + "  arber.tar", ok=False)
        self.assertIn("SHA-256 mismatch", self.output)
        self.assertNotIn("docker image load", calls)
        self.assertNotIn("--version", calls)
        self.assertEqual((self.node / ".image-id").read_bytes(), self.old_id)
        receipt.rename(self.root / "outside")
        receipt.symlink_to(self.root / "outside")
        calls = self.cli("update", BAD_CONFIG="1", ok=False)
        self.assertIn("docker image load", calls)
        self.assertEqual((self.root / "outside").read_text(), valid)

    def test_upgrade_preserves_installation_and_stays_stopped(self):
        self.upgrade_fixture()
        existing = {p: p.stat().st_ino for p in self.node.rglob("*") if not p.name.startswith(".")}
        calls = self.cli("upgrade", STATE="exited")
        steps = re.findall(r"^  (\d+)  .+? \.\.\. +OK", self.output, re.M)
        self.assertEqual(list(map(int, steps)), list(range(1, 15)))
        self.assertIn("will stay stopped", self.output)
        self.assertNotIn("sensitive", self.output)
        self.assertIn("--check-config", calls)
        for command in (" up -d", "docker create", "docker cp", "sudo ", "docker pull"):
            self.assertNotIn(command, calls)
        self.assertEqual((self.node / ".env").read_bytes(), self.env.replace(self.old, b"arber:1.2.3"))
        self.assertEqual((self.node / ".image-id").read_bytes(), self.new_id)
        backup, = self.node.glob(".before-upgrade-*")
        self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
        self.assertEqual((backup / ".env").read_bytes(), self.env)
        self.assertEqual((backup / ".image-id").read_bytes(), self.old_id)
        for path, inode in existing.items():
            self.assertEqual(path.stat().st_ino, inode)
            if path.is_file():
                self.assertEqual(path.read_bytes(), b"fixture")
        calls = self.cli("upgrade", STATE="running")
        self.assertIn("Already on v1.2.3", self.output)
        self.assertEqual(calls.count("docker image load"), 1)
        self.assertNotIn(" up -d", calls)

    def test_upgrade_running_registry_installation(self):
        self.upgrade_fixture("ghcr.io/solanavault/vault-mev-arber@sha256:" + "c" * 64)
        calls = self.cli("upgrade", STATE="running", terminal=True)
        self.assertIn("[########        ]  50.0%", self.output)
        self.assertIn("\033[32mOK\033[0m  Running and healthy", self.output)
        self.assertEqual((self.root / "live").read_bytes(), self.new_id)
        self.assertEqual(calls.count(" up -d"), 1)
        self.assertIn("--pull never --wait --wait-timeout 180 arber", calls)

    def test_upgrade_refuses_downgrade_and_legacy_settings(self):
        self.upgrade_fixture("arber:1.2.10")
        calls = self.cli("upgrade", VERSION="1.2.10", terminal=True)
        self.assertIn("\033[33mWARNING\033[0m", self.output)
        self.assertNotIn("docker image load", calls)
        (self.node / "client-config.json").touch()
        self.cli("upgrade", ok=False)
        self.assertIn("manual migration", self.output)

    def test_upgrade_preflight_and_compose_failures_leave_previous_installation(self):
        self.upgrade_fixture()
        for options in (dict(BAD_CONFIG="1"), dict(STATE="paused"), dict(STATE="running", DIRECTORY="/elsewhere"),
                        dict(STATE="running", MASK="0-3"),
                        dict(DRIFT="1", STATE="running"), dict(CHECKSUM="0" * 64 + "  arber.tar")):
            with self.subTest(options=options):
                calls = self.cli("upgrade", ok=False, **options)
                self.assertIn("ERROR", self.output)
                self.assertNotIn("sensitive", self.output)
                self.assertNotIn(" up -d", calls)
                self.assertEqual((self.node / ".env").read_bytes(), self.env)
                self.assertEqual((self.node / ".image-id").read_bytes(), self.old_id)
        (self.node / ".image-id").write_bytes(self.new_id)
        self.cli("upgrade", ok=False)
        self.assertIn("Restore the image", self.output)

    def test_upgrade_rejects_ambiguous_or_linked_settings(self):
        self.upgrade_fixture()
        env = self.node / ".env"
        data = self.env + b"\nexport ARBER_IMAGE=another\n"
        env.write_bytes(data)
        calls = self.cli("upgrade", ok=False)
        self.assertIn("exactly one", self.output)
        self.assertNotIn("--check-config", calls)
        self.assertEqual(env.read_bytes(), data)
        env.rename(self.node / "settings")
        env.symlink_to("settings")
        self.cli("upgrade", ok=False)
        self.assertIn("regular file", self.output)
        self.assertTrue(env.is_symlink())
        self.assertEqual(env.read_bytes(), data)

    def test_upgrade_preserves_concurrent_edits(self):
        self.upgrade_fixture()
        calls = self.cli("upgrade", ok=False, STATE="running", EDIT_CFG="1")
        self.assertIn("Installation changed", self.output)
        self.assertEqual((self.node / ".env").read_bytes(), self.env + b"\nUSER_EDIT=1\n")
        self.assertEqual((self.node / ".image-id").read_bytes(), self.old_id)
        self.assertNotIn(" up -d", calls)

    def test_upgrade_rolls_back_running_bot_and_exits_nonzero(self):
        self.upgrade_fixture()
        calls = self.cli("upgrade", ok=False, STATE="running", UNHEALTHY="1", terminal=True)
        self.assertIn("\033[31mERROR\033[0m", self.output)
        self.assertIn("Previous image running and healthy", self.output)
        self.assertEqual(calls.count(" up -d"), 2)
        self.assertEqual((self.node / ".env").read_bytes(), self.env)
        self.assertEqual((self.node / ".image-id").read_bytes(), self.old_id)
        self.assertEqual((self.root / "live").read_bytes(), self.old_id)
        self.cli("upgrade", ok=False, STATE="running", UNHEALTHY="1", ROLLBACK_FAIL="1")
        self.assertIn("Rollback incomplete", self.output)
        self.assertNotIn("Upgrade complete", self.output)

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
                */bot|*/validator)
                    if [[ -f ipc-fixed ]]; then echo 1000:1000:700
                    else echo "${OWNER:-1000:1000:700}"; fi ;;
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
                    mkdir -p run/arber-ipc/{validator,bot}
                    if [[ -n ${OWNER:-} && -z ${NO_FIX:-} ]]; then touch ipc-fixed; fi ;;
                *) exit 97 ;;
            esac
        """)

    def ipc_reply(self, *answers, ok=True, **settings):
        master, slave = os.openpty()
        try:
            os.write(master, ("\n".join(answers) + "\n").encode())
            return self.cli("init", "--skip-cpu", "--yes", stdin=slave, ok=ok, **settings)
        finally:
            os.close(master)
            os.close(slave)

    def test_ipc_repair_needs_explicit_consent_and_preserves_live_files(self):
        self.linux_host()
        self.cli("init", "--skip-ipc", "--skip-cpu")
        live = self.root / "run/arber-ipc/validator"
        live.mkdir(parents=True)
        control = live / "control"
        control.write_text("active")
        before = (live.stat().st_ino, control.stat().st_ino, control.stat().st_mode)
        group = "1000:988:700"

        self.assertNotIn("sudo ", self.cli("init", "--yes", OWNER=group, ok=False))
        self.assertNotIn("sudo ", self.ipc_reply("", OWNER=group, ok=False))
        self.assertFalse(self.rule.exists())
        calls = self.ipc_reply("y", OWNER=group)
        self.assertIn("1000:988:700, expected 1000:1000:700", self.output)
        self.assertIn("correct IPC directory ownership and permissions now? [y/N]", self.output)
        self.assertIn("Correcting validator socket directories", self.output)
        self.assertIn("Ready now and at boot", self.output)
        self.assertIn("Setup finished", self.output)
        self.assertEqual(self.rule.read_bytes(), (self.root / "node/arber-ipc.conf").read_bytes())
        self.assertEqual(calls.count("sudo "), 2)
        self.assertIn("sudo systemd-tmpfiles --create ./etc/tmpfiles.d/arber-ipc.conf", calls)
        self.assertEqual((live.stat().st_ino, control.stat().st_ino, control.stat().st_mode), before)
        self.assertEqual(control.read_text(), "active")
        self.assertEqual(self.cli("init", "--skip-cpu").count("sudo "), 2)
        self.assertIn("Ready at boot", self.output)

    def test_ipc_repair_continues_paired_setup_without_approving_wallet_changes(self):
        self.linux_host()
        self.paired_fixture()
        (self.root / "run/arber-ipc/validator").mkdir(parents=True)
        calls = self.ipc_reply("yes", "no", OWNER="1000:988:700")
        self.assertIn("Ready now and at boot", self.output)
        self.assertIn("Checking installed image", self.output)
        self.assertNotIn("Prepare validator configuration only", self.output)
        self.assertIn("Generate a dedicated trading key", self.output)
        self.assertNotIn("solana-keygen new", calls)
        self.assertNotIn(" up -d", calls)
        self.assertFalse((self.root / "funded").exists())

    def test_ipc_repair_updates_only_an_exact_previous_group_rule(self):
        self.linux_host()
        self.cli("init", "--skip-ipc", "--skip-cpu")
        current = (self.root / "node/arber-ipc.conf").read_text()
        previous = current.replace("1000 1000", "1000 988")
        for conflict in (previous + "# custom\n", previous.replace("1000 988", "1001 988")):
            self.rule.write_text(conflict)
            self.assertNotIn("sudo ", self.ipc_reply("yes", ok=False))
            self.assertIn("Refusing to overwrite", self.output)
            self.assertEqual(self.rule.read_text(), conflict)
        self.rule.write_text(previous)
        self.assertNotIn("sudo ", self.cli("init", "--yes", ok=False))
        self.assertEqual(self.rule.read_text(), previous)
        self.ipc_reply("yes")
        self.assertIn("uses GID 988, expected 1000", self.output)
        self.assertEqual(self.rule.read_text(), current)

    def test_ipc_repair_requires_verified_owner_and_permissions(self):
        self.linux_host()
        self.cli("init", "--skip-ipc", "--skip-cpu")
        self.rule.write_bytes((self.root / "node/arber-ipc.conf").read_bytes())
        for directory in ("validator", "bot"):
            (self.root / "run/arber-ipc" / directory).mkdir(parents=True)
        for settings in (dict(DENIED="1"), dict(NO_FIX="1")):
            calls = self.ipc_reply("yes", OWNER="0:0:755", ok=False, **settings)
            self.assertNotIn("sudo install", calls)
            self.assertIn("ERROR", self.output)
            self.assertNotIn("Setup finished", self.output)
        self.ipc_reply("yes", OWNER="0:0:755")
        self.assertIn("/validator has UID:GID:mode 0:0:755", self.output)
        self.assertIn("/bot has UID:GID:mode 0:0:755", self.output)
        self.assertIn("Ready now and at boot", self.output)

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

    def test_download_progress_is_inline_and_archive_only(self):
        calls = self.cli("init", "--skip-ipc", "--skip-cpu", terminal=True)
        self.assertEqual(calls.count("--progress-bar"), 1)
        self.assertIn("[|]", self.output)
        self.assertRegex(self.output, r"05  Downloading Docker archive \.\.\. +\[######## {8}\] +50\.0%")
        self.assertIn("[################] 100.0%", self.output)
        self.assertRegex(self.output, r"\r\033\[K  05  Downloading Docker archive \.\.\. +\033\[32mOK\033\[0m  arber.tar\n"
                                      r"  06  Verifying archive checksum")
        self.assertEqual(calls.count("docker image load"), 1)

    def test_download_progress_quiet_for_logs_and_dumb_terminals(self):
        for terminal in (False, True):
            calls = self.cli("init", ok=False, terminal=terminal, CHECKSUM="0" * 64 + "  arber.tar",
                             TERM="dumb" if terminal else "xterm")
            self.assertNotIn("--progress-bar", calls)
            self.assertNotIn("\r", self.output)
            self.assertIn("SHA-256 mismatch", self.output)

    def test_partial_download_clears_meter_and_never_loads(self):
        calls = self.cli("init", terminal=True, ok=False, DOWNLOAD_FAIL="1")
        self.assertIn("50.0%", self.output)
        self.assertNotIn("sensitive", self.output)
        self.assertRegex(self.output, r"\r\033\[K  05  Downloading Docker archive \.\.\. +\033\[31mERROR")
        self.assertNotIn("docker image load", calls)
        self.assertFalse((self.root / "node").exists())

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

    def test_log_default_for_published_and_new_images(self):
        for level in ("info", "warn"):
            with self.subTest(level=level):
                self.cli("init", "--skip-cpu", "--skip-ipc", IMAGE_FILTER=level)
                for name in (".env", ".env.example"):
                    lines = (self.root / "node" / name).read_bytes().splitlines()
                    self.assertEqual([x for x in lines if x.startswith(b"RUST_LOG=")], [b"RUST_LOG=warn"])
                shutil.rmtree(self.root / "node")

    def test_start_migrates_inherited_log_level_once_after_preflight(self):
        self.installed_host()
        env = self.root / "node/.env"
        example = env.with_name(".env.example")
        example.write_bytes(example.read_bytes().replace(b"RUST_LOG=warn", b"RUST_LOG=info"))
        original = env.read_bytes().replace(b"RUST_LOG=warn", b"RUST_LOG=info").replace(b"\n", b"\r\n")
        original += b"# Keep this comment"
        env.write_bytes(original)
        self.assertNotIn(" up -d", self.cli("start", BAD_PROBE="1", ok=False))
        self.assertEqual(env.read_bytes(), original)
        calls = self.cli("start")
        self.assertIn(" up -d --pull never", calls)
        self.assertIn("RUST_LOG=warn", self.output)
        self.assertEqual(env.read_bytes(), original.replace(b"RUST_LOG=info", b"RUST_LOG=warn"))
        self.assertEqual(env.stat().st_mode & 0o777, 0o600)
        env.write_bytes(original)
        self.cli("start")
        self.assertEqual(env.read_bytes(), original)

    def test_start_keeps_operator_log_filters(self):
        self.installed_host()
        env = self.root / "node/.env"
        example = env.with_name(".env.example")
        base = env.read_bytes()
        for value in (b"debug", b"error,arber_client=debug", b"info # intentional", b"info\nRUST_LOG=trace"):
            with self.subTest(value=value):
                example.write_bytes(b"RUST_LOG=info\n")
                original = base.replace(b"RUST_LOG=warn", b"RUST_LOG=" + value)
                env.write_bytes(original)
                self.cli("start")
                self.assertEqual(env.read_bytes(), original)

    def test_start_supplies_missing_log_filter(self):
        self.installed_host()
        env = self.root / "node/.env"
        base = env.read_bytes().replace(b"RUST_LOG=warn\n", b"").rstrip()
        for suffix in (b"", b"\nRUST_LOG=\n"):
            env.write_bytes(base + suffix)
            self.cli("start")
            self.assertEqual(env.read_bytes(), base + b"\nRUST_LOG=warn\n")

    def installed_host(self, paired=False):
        self.linux_host()
        if paired:
            self.wallets = self.paired_fixture()
        self.stub("uname", """if [[ $1 == -sm ]]; then echo 'Linux x86_64'; else echo Linux; fi""")
        self.stub("python3", r"""
            if [[ $1 == -c || $2 == arber_setup.py || ( $2 == arber_settlement.py && -f validator.sh ) ]]; then
                exec "REAL_PYTHON" "$@"
            fi
            case "$2" in
                arber_validator.py)
                    case "$3" in
                        launch)
                            echo "Validator PID 42"
                            if [[ -n ${UNVERIFIED:-} ]]; then echo "Check validator UID."; exit 4; fi
                            if [[ -n ${LAUNCH_WARNING:-} ]]; then echo "Check --rpc-port 8899."; exit 3; fi ;;
                        ipc)
                            if [[ -n ${IPC_ERROR:-} ]]; then echo "Run ./arber init."; exit 1; fi ;;
                        rpc)
                            if [[ -n ${RPC_ERROR:-} ]]; then echo "Wait for catch-up."; exit 1; fi ;;
                        websocket) ;;
                        *) exit 98 ;;
                    esac ;;
                arber_settlement.py)
                    if [[ $3 == coverage ]]; then
                        if [[ -n ${GAP:-} ]]; then echo "Only 28/29 queries covered."; exit 3; fi
                        echo "All 29 image queries covered by the running validator"
                    elif [[ $3 == preflight ]]; then echo "Settlement ready"
                    else exit 97; fi ;;
                arber_cpu.py)
                    cat >/dev/null
                    if [[ -n ${CPU_ERROR:-} ]] && ! grep -q '^ARBER_ALLOWED_CPUS=1-3$' node/.env; then
                        echo "CPU outside allowed mask." >&2; exit 1
                    fi
                    echo "2-4,9"
                    if [[ -n ${CPU_WARNING:-} ]]; then echo "Shared SMT siblings."; exit 3; fi ;;
                *) exit 99 ;;
            esac
        """.replace("REAL_PYTHON", sys.executable))
        self.cli("init", "--skip-ipc", "--skip-cpu")
        self.rule.write_bytes((self.root / "node/arber-ipc.conf").read_bytes())
        for directory in ("validator", "bot"):
            (self.root / "run/arber-ipc" / directory).mkdir(parents=True)
        if not paired:
            (self.root / "node/keys/payer.json").write_text("placeholder")
        (self.root / "calls").write_text("")

    def doctor_reply(self, *answers, args=(), **settings):
        master, slave = os.openpty()
        try:
            os.write(master, ("\n".join(answers) + "\n").encode())
            return self.cli("doctor", *args, stdin=slave, terminal=True, **settings)
        finally:
            os.close(master)
            os.close(slave)

    def test_payer_switch_diagnoses_stale_index_and_resumes_after_manual_restart(self):
        self.installed_host(paired=True)
        payer, payment, cleanup, launcher = self.wallets
        old = "9" * 43
        node = self.root / "node"
        signer = node / "validator-keys/priority-fee.json"
        signer.parent.mkdir()
        for key in (signer, node / "keys/payer.json"):
            key.write_text("fixture")
            key.chmod(0o600)
        for marker in ("restarted", "deposited", "funded"):
            (self.root / marker).touch()
        env = node / ".env"
        env.write_text(env.read_text().replace("ARBER_ATA_CLEANER_DESTINATION_WALLET=",
                       "ARBER_ATA_CLEANER_DESTINATION_WALLET=" + cleanup)
                       .replace("ARBER_VAULT_MEV_PRIORITY_FEE_WALLET=", "ARBER_VAULT_MEV_PRIORITY_FEE_WALLET=" + payment))
        record = node / ".settlement.json"
        record.write_text(json.dumps(dict(path=str(signer), payer=old, payment=payment, state="ready")))
        config = self.root / "vault-mev.json"
        config.write_text(json.dumps({
            "ipc_control_path": "/run/arber-ipc/validator/control",
            "get_account_socket": {"enabled": True, "socket_path": "/run/arber-ipc/validator/accounts.sock",
                                   "max_inline_data_len": 16384, "max_response_bytes": 16777216},
            "arber_program_index": {"enabled": True, "payer": payer, "liquidation": {"kamino": True, "marginfi": True}},
        }))
        settings = dict(TEST_PAYER=payer, TEST_PAYMENT=payment, TEST_SWITCH="1", TEST_VAULT_CONFIG=str(config))
        keep = {p: p.read_bytes() for p in (config, env, signer, node / "keys/payer.json", launcher)}
        original = record.read_bytes()
        self.doctor_reply(args=("--check-only",), ok=False, **settings)
        for hint in ("26/29", "lookup tables", "SPL Token", "Token-2022", "Saved payer has 29/29",
                     "config on disk matches", "Trading wallet changed", old, payer, "./arber init"):
            self.assertIn(hint, self.output)
        self.assertNotIn("Optional repairs", self.output)
        self.cli("init", "--skip-cpu", "--yes", **settings)
        self.assertEqual(record.read_bytes(), original)
        self.assertFalse(list(node.glob(".settlement.json.before-arber-*")))
        self.ipc_reply("yes", "no", **settings)
        self.assertIn("Restart the validator manually", self.output)
        self.assertIn("No SOL sent", self.output)
        self.assertEqual(json.loads(record.read_bytes())["state"], "existing")
        self.assertFalse((self.root / "provisioned").exists())
        (self.root / "new-index").touch()
        self.ipc_reply("no", **settings)
        self.assertNotIn("switch Arber", self.output)
        self.assertIn("Simulation passed", self.output)
        self.assertIn("funding 0.000000000 SOL", self.output)
        self.assertFalse((self.root / "provisioned").exists())
        calls = self.ipc_reply("yes", **settings)
        self.assertIn("Setup finished", self.output)
        self.assertTrue((self.root / "provisioned").exists())
        self.assertEqual(json.loads(record.read_bytes()), dict(path=str(signer), payer=payer, payment=payment, state="ready"))
        self.cli("init", "--skip-cpu", **settings)
        self.assertIn("Setup finished", self.output)
        self.doctor_reply(args=("--check-only",), **settings)
        self.assertIn("All 29 image queries covered", self.output)
        self.assertIn("All checks passed", self.output)
        backup, = node.glob(".settlement.json.before-arber-*")
        self.assertEqual(backup.read_bytes(), original)
        for path, data in keep.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertNotIn("solana-keygen new", calls)
        self.assertNotIn("systemctl", calls)
        self.assertNotIn(" up -d", calls)

    def test_doctor_approves_ipc_repair_only_and_rechecks_once(self):
        self.installed_host()
        group = "1000:988:700"
        control = self.root / "run/arber-ipc/validator/control"
        control.write_text("active")
        inode = control.stat().st_ino
        for calls in (self.cli("doctor", OWNER=group, ok=False),
                      self.doctor_reply("yes", args=("--check-only",), OWNER=group, ok=False),
                      self.doctor_reply("yes", UNVERIFIED="1", OWNER=group, ok=False),
                      self.doctor_reply("yes", args=("--yes",), OWNER=group, ok=False)):
            self.assertNotIn("sudo ", calls)
        calls = self.doctor_reply("", OWNER=group, ok=False)
        self.assertIn("1000:988:700, expected 1000:1000:700", self.output)
        self.assertIn("IPC unchanged", self.output)
        self.assertNotIn("Rechecking", self.output)
        self.assertNotIn("sudo ", calls)
        (self.root / "calls").write_text("")
        calls = self.doctor_reply("yes", OWNER=group)
        self.assertEqual(self.output.count("correct IPC directory ownership"), 1)
        self.assertEqual(self.output.count("Rechecking"), 1)
        self.assertIn("All checks passed", self.output)
        self.assertEqual(calls.count("sudo systemd-tmpfiles"), 1)
        self.assertEqual(calls.count("arber_validator.py launch"), 2)
        self.assertEqual(calls.count("arber-probe"), 1)
        self.assertEqual(control.stat().st_ino, inode)
        self.assertEqual(control.read_text(), "active")
        self.assertNotIn("arber_setup.py", calls)
        self.assertNotIn(" up -d", calls)

    def test_doctor_checks_ipc_repair_failure_and_refuses_custom_rules(self):
        self.installed_host()
        calls = self.doctor_reply("y", OWNER="1000:988:700", DENIED="1", ok=False)
        self.assertEqual(calls.count("sudo "), 1)
        self.assertIn("Cannot configure IPC directories", self.output)
        self.assertEqual(self.output.count("Errors 1"), 2)
        self.assertNotIn("All checks passed", self.output)
        self.rule.write_text("custom rule\n")
        (self.root / "calls").write_text("")
        calls = self.doctor_reply("y", ok=False)
        self.assertIn("Refusing to overwrite", self.output)
        self.assertIn("Checking CPU placement", self.output)
        self.assertNotIn("Optional repairs", self.output)
        self.assertNotIn("sudo ", calls)
        self.assertEqual(self.rule.read_text(), "custom rule\n")

    def test_doctor_repairs_missing_boot_rule_but_keeps_live_faults_visible(self):
        self.installed_host()
        self.rule.unlink()
        calls = self.doctor_reply("y", RPC_ERROR="1", ok=False)
        self.assertIn("Missing boot rule", self.output)
        self.assertIn("sudo install ", calls)
        self.assertEqual(self.rule.read_bytes(), (self.root / "node/arber-ipc.conf").read_bytes())
        self.assertIn("Warnings 0    Errors 1", self.output)
        self.assertNotIn("All checks passed", self.output)
        calls = self.doctor_reply("yes", RPC_ERROR="1", IPC_ERROR="1", ok=False)
        self.assertNotIn("Optional repairs", self.output)
        self.assertEqual(calls.count("sudo install "), 1)

    def test_doctor_cpu_plan_needs_separate_approval_and_backs_up_settings(self):
        self.installed_host()
        helper = self.root / "arber_setup.py"
        stub = """
def inspect_host(show=True):
    return {ALLOWED:"1-3", APP:"1", QUOTE:"2", UPDATE:"3", WORKERS:"1"}, {"42":{0}}

def verify_plan(*args):
    pass
"""
        helper.write_text(helper.read_text().replace('if __name__ == "__main__":', stub + '\nif __name__ == "__main__":'))
        env = self.root / "node/.env"
        original = env.read_bytes()
        self.doctor_reply("yes", "no", OWNER="1000:988:700", CPU_ERROR="1", ok=False)
        self.assertIn("Save this plan in node/.env?", self.output)
        self.assertIn("CPU settings unchanged", self.output)
        self.assertEqual(env.read_bytes(), original)
        self.assertTrue((self.root / "ipc-fixed").exists())
        self.doctor_reply("", CPU_ERROR="1", ok=False)
        self.assertNotIn("Rechecking", self.output)
        self.assertEqual(env.read_bytes(), original)
        self.doctor_reply("yes", CPU_ERROR="1")
        self.assertIn("All checks passed", self.output)
        self.assertIn("ARBER_ALLOWED_CPUS=1-3", env.read_text())
        backup, = env.parent.glob(".env.before-cpu-*")
        self.assertEqual(backup.read_bytes(), original)

    def test_doctor_prepares_wallet_and_validator_only_with_approval(self):
        self.installed_host(paired=True)
        payer, payment, cleanup, launcher = self.wallets
        config = self.root / "vault-mev.json"
        original = b'{"ipc_control_path":"/old/control","metrics_port":9463}'
        config.write_bytes(original)
        settings = dict(TEST_PAYER=payer, TEST_PAYMENT=payment, TEST_VAULT_CONFIG=str(config),
                        ARBER_VALIDATOR_LAUNCHER=str(launcher), LAUNCH_WARNING="1", ok=False)
        env = self.root / "node/.env"
        saved = env.read_bytes()
        calls = self.doctor_reply("no", **settings)
        self.assertNotIn("arber_settlement.py repair", calls)
        self.assertNotIn("solana-keygen new", calls)
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(env.read_bytes(), saved)
        calls = self.doctor_reply("yes", "no", **settings)
        self.assertIn("Generate a dedicated trading key", self.output)
        self.assertNotIn("solana-keygen new", calls)
        calls = self.doctor_reply("yes", "yes", "yes", cleanup, "yes", "yes", "yes", **settings)
        self.assertIn("manual restart", self.output)
        self.assertIn("Incomplete setup", self.output)
        self.assertNotIn("All checks passed", self.output)
        self.assertEqual(self.output.count("Prepare local wallet"), 1)
        self.assertEqual(calls.count("solana-keygen new"), 2)
        self.assertIn(cleanup, env.read_text())
        self.assertIn(payment, env.read_text())
        self.assertIn("--vault-mev-priority-fee-keypair", launcher.read_text())
        self.assertEqual(next(self.root.glob("vault-mev.json.before-arber-*")).read_bytes(), original)
        self.assertTrue(json.loads(config.read_bytes())["get_account_socket"]["enabled"])
        self.assertNotIn("synthetic secret", self.output)
        self.assertNotIn("sudo ", calls)
        self.assertNotIn(" up -d", calls)
        self.assertFalse((self.root / "funded").exists())

    def test_doctor_checks_validator_first_and_propagates_errors(self):
        self.installed_host()
        self.assertNotIn("arber_validator.py", self.cli("check"))
        (self.root / "calls").write_text("")
        calls = self.cli("doctor", IPC_ERROR="1", RPC_ERROR="1", BAD_CONFIG="1", ok=False)
        self.assertLess(calls.index("arber_validator.py"), calls.index("--check-config"))
        self.assertNotIn("arber-probe", calls)
        for hint in ("Run ./arber init", "Wait for catch-up", "WebSocket handshake",
                     "ARBER_ATA_CLEANER_DESTINATION_WALLET", "Container test skipped", "Errors 3", "rerun ./arber doctor"):
            self.assertIn(hint, self.output)
        self.assertNotIn("sensitive", self.output)
        calls = self.cli("doctor")
        self.assertIn("arber-probe 2-4,9", calls)
        self.assertNotIn(" up -d", calls)
        self.assertNotIn("sudo ", calls)
        self.assertIn("All checks passed", self.output)
        self.assertIn("7500", self.output)
        self.assertNotIn("sensitive", self.output)
        steps = re.findall(r"^  (\d+)  .+? \.\.\. +OK  ", self.output, re.M)
        self.assertEqual(list(map(int, steps)), list(range(1, 15)))

    def test_doctor_reports_gaps_in_loaded_index(self):
        self.installed_host()
        with (self.root / "node/.env").open("a") as env:
            env.write("ARBER_VAULT_MEV_PRIORITY_FEE_WALLET=placeholder\n")
        calls = self.cli("doctor", GAP="1", ok=False)
        self.assertIn("Only 28/29 queries covered", self.output)
        self.assertNotIn("Optional repairs", self.output)
        self.assertNotIn("arber-probe", calls)
        calls = self.doctor_reply("no", GAP="1", ok=False)
        self.assertIn("Prepare local wallet and validator settings?", self.output)
        self.assertNotIn("arber_settlement.py repair", calls)
        self.assertIn("Settlement ready", self.output)
        calls = self.cli("doctor")
        self.assertIn("All 29 image queries covered", self.output)
        self.assertIn("arber-probe", calls)

    def test_doctor_warnings_remain_advisory(self):
        self.installed_host()
        calls = self.cli("doctor", LAUNCH_WARNING="1", CPU_WARNING="1")
        self.assertIn("arber-probe 2-4,9", calls)
        self.assertNotIn("SMT", calls)
        for hint in ("--rpc-port 8899", "Shared SMT siblings", "./arber cpus", "Warnings 2", "Errors 0"):
            self.assertIn(hint, self.output)
        self.assertNotIn("All checks passed", self.output)

    def test_doctor_config_and_cpu_errors_stop_the_container_probe(self):
        self.installed_host()
        for settings, hint in (({"CPU_ERROR": "1"}, "CPU outside"), ({"NO_DOCKER": "1"}, "docker info"),
                               ({"IMAGE_ID": "changed"}, "Image missing"), ({"BAD_CONFIG": "1"}, "./arber check")):
            calls = self.cli("doctor", ok=False, **settings)
            self.assertNotIn("arber-probe", calls)
            self.assertIn(hint, self.output)
            self.assertNotIn("sensitive", self.output)
        (self.root / "node/keys/payer.json").unlink()
        self.assertNotIn("arber-probe", self.cli("doctor", ok=False))
        self.assertIn("node/keys/payer.json", self.output)

    def test_doctor_reports_container_failures(self):
        self.installed_host()
        self.cli("doctor", BAD_PROBE="1", ok=False)
        self.assertIn("Check bot IPC and data ownership", self.output)
        self.assertIn("Errors 1", self.output)
        self.assertNotIn("sensitive", self.output)

    def test_status_colors_for_terminal_only(self):
        self.cli("init", terminal=True)
        self.assertIn("\033[32mOK\033[0m", self.output)
        self.assertIn("\033[33mWARNING\033[0m", self.output)
        self.cli("init", "v1.2.3", terminal=True, ok=False)
        self.assertIn("\033[31mERROR\033[0m", self.output)

    def test_doctor_terminal_colors_and_opt_out(self):
        self.installed_host()
        settings = dict(terminal=True, ok=False, LAUNCH_WARNING="1", RPC_ERROR="1")
        self.cli("doctor", **settings)
        for code, label in ((32, "OK"), (33, "WARNING"), (31, "ERROR")):
            self.assertIn(f"\033[{code}m{label}\033[0m", self.output)
        for override in ({"NO_COLOR": "1"}, {"TERM": "dumb"}):
            self.cli("doctor", **settings, **override)
            self.assertIn("WARNING", self.output)
            self.assertNotIn("\033[", self.output)

    def test_status_checks_install_and_reports_stopped_without_probing(self):
        self.assertNotIn("docker ", self.cli("status", ok=False))
        self.assertIn("./arber init", self.output)
        self.cli("init", "--skip-ipc", "--skip-cpu", IMAGE_ID="sha256:" + "a" * 64)
        (self.root / "calls").write_text("")
        self.stub("docker", r"""
            case "$1 $2" in
                "container ls") printf '%064d\n' 1 ;;
                "container inspect")
                    printf '{"state":"exited","exit":0,"oom":false,"oneoff":"False","version":"1.2.3","image":"%s"}\n' "$(cat node/.image-id)" ;;
                "image inspect") echo 1.2.3 ;;
                *) exit 99 ;;
            esac
        """)
        calls = self.cli("status")
        self.assertIn("01  Arber container", self.output)
        self.assertIn("WARNING  Stopped", self.output)
        self.assertIn("OK  v1.2.3 matches", self.output)
        self.assertIn("OK  v1.2.3 is up to date", self.output)
        self.assertIn("Checks passed 2    Warnings 1    Errors 0", self.output)
        self.assertNotIn("./arber upgrade", self.output)
        self.assertNotIn("docker run", calls)
        self.assertNotIn("docker compose", calls)
        self.cli("status", terminal=True)
        self.assertIn("\033[33mWARNING\033[0m", self.output)
        self.assertIn("\033[32mOK\033[0m", self.output)
        self.cli("status", terminal=True, NO_COLOR="1")
        self.assertNotIn("\033[", self.output)

    def test_status_suggests_only_a_newer_release_without_installing(self):
        self.upgrade_fixture()
        releases = "https://github.com/SolanaVault/vault-mev-arber/releases"
        calls = self.cli("status", VERSION="1.2.9", LATEST_URL=releases + "/tag/v1.2.10", terminal=True)
        self.assertIn("\033[33mWARNING\033[0m  v1.2.10 available (installed v1.2.9)", self.output)
        self.assertIn("Run ./arber upgrade", self.output)
        self.assertIn("--head --retry 0 --max-time 3", calls)
        self.assertIn(releases + "/latest", calls)
        self.assertEqual(calls.count("curl "), 1)
        for action in ("/download/", "docker run", "docker pull", "docker image load", "docker compose"):
            self.assertNotIn(action, calls)
        self.assertEqual((self.node / ".env").read_bytes(), self.env)
        self.assertEqual((self.node / ".image-id").read_bytes(), self.old_id)
        self.cli("status", VERSION="1.2.10")
        self.assertIn("newer than the latest release", self.output)
        self.assertNotIn("./arber upgrade", self.output)

    def test_status_uses_installed_release_after_a_stopped_upgrade(self):
        self.upgrade_fixture()
        self.cli("upgrade", STATE="exited")
        self.stub("docker", r"""
            case "$1 $2" in
                "container ls") printf '%064d\n' 1 ;;
                "container inspect") echo '{"state":"exited","exit":0,"oom":false,"oneoff":"False","version":"1.2.2","image":"old"}' ;;
                "image inspect") [[ $5 == "$(cat node/.image-id)" ]] && echo 1.2.3 ;;
                *) exit 99 ;;
            esac
        """)
        self.cli("status")
        self.assertIn("Last container image", self.output)
        self.assertIn("v1.2.3 is up to date", self.output)
        self.assertNotIn("./arber upgrade", self.output)

    def test_status_update_unavailable_is_advisory_and_sanitized(self):
        self.upgrade_fixture()
        for url in ("https://other.invalid/tag/v9.0.0",
                    "https://github.com/SolanaVault/vault-mev-arber/releases/tag/v2.0.0-rc1"):
            self.cli("status", LATEST_URL=url)
            self.assertIn("Latest release unavailable", self.output)
            self.assertNotIn("./arber upgrade", self.output)
            self.assertNotIn(url, self.output)
        self.stub("curl", 'echo "sensitive" >&2; exit 28')
        self.cli("status")
        self.assertIn("No container created", self.output)
        self.assertIn("Latest release unavailable", self.output)
        self.assertNotIn("sensitive", self.output)
        self.assertNotIn("./arber upgrade", self.output)

    def test_status_legacy_installation_needs_migration(self):
        self.upgrade_fixture()
        (self.node / "client-config.json").touch()
        self.cli("status")
        self.assertIn("manual migration", self.output)
        self.assertNotIn("./arber upgrade", self.output)

    def test_status_docker_error_is_actionable(self):
        self.cli("init", "--skip-ipc", "--skip-cpu")
        self.stub("docker", 'echo "sensitive" >&2; exit 1')
        self.cli("status", terminal=True, ok=False)
        self.assertIn("\033[31mERROR\033[0m", self.output)
        self.assertIn("docker info", self.output)
        self.assertNotIn("sensitive", self.output)

    def test_existing_file_based_release(self):
        self.cli("init", "--local", "arber:0.3.9", LEGACY="yes")
        self.assertTrue((self.root / "node/client-config.json").is_file())
        self.assertIn("dst=/app/client-config.json,readonly", self.cli("check"))
