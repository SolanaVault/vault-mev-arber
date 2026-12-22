import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import arber_settlement as setup
import arber_status as report

PAYER = "FVen3X669xLzsi6N2V91DoiyzHzg1uAgqiT8jZ9nS96Z"
PAY = "6x5SYnLroiN7WYq8NQYU9KHcH4YjpBbwpUfVu3EB7ieH"
CLEANUP = "So11111111111111111111111111111111111111112"
BASE = (setup.CLEANUP + "=" + CLEANUP + "\n").encode()
PROFILE = dict(payer=PAYER, program=setup.PROGRAM, protocol=11,
               program_accounts=[dict(program=CLEANUP, protected=True, partition_pubkey_offset=None)])
PLAN = dict(ready=False, genesis="cluster", payer=PAYER, payment=PAY, funding=123,
            snapshot="PDA", snapshotRent=456, wsol="ATA", wsolRent=789, fee=1234,
            total=2602, approval=PAY)


def compose(*sources):
    volumes = [dict(type="bind", source=str(path)) for path in sources]
    volumes.append(dict(type="bind", source=str(setup.PAYER.parent.resolve()), target="/run/secrets/arber",
                        read_only=True))
    return json.dumps({"services": {"arber": {"volumes": volumes, "environment": {setup.PAYMENT: PAY}}}})


class SettlementTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = stack.enter_context(tempfile.TemporaryDirectory())
        stack.callback(os.chdir, Path.cwd())
        os.chdir(root)
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.docker = stack.enter_context(patch.object(setup, "docker", return_value=compose()))
        self.ask = stack.enter_context(patch.object(setup, "confirm", return_value=True))
        setup.PAYER.parent.mkdir(parents=True)
        setup.PAYER.write_bytes(b"fixture")
        setup.PAYER.chmod(0o600)
        setup.ENV.write_bytes(BASE)
        self.record = dict(payer=PAYER, payment=PAY, path=str(setup.KEY.absolute()), state="fresh")

    def test_existing_settings_preserved_and_duplicates_rejected(self):
        env = b"# comment\r\nOTHER=1\r\n" + setup.PAYMENT.encode() + b"=\r\nLAST=2"
        result = setup.setting(env, setup.PAYMENT, PAY)
        self.assertEqual(result.replace(PAY.encode(), b""), env)
        self.assertEqual(setup.setting(result, setup.PAYMENT), PAY)
        for bad in (env + b"\r\n" + env, ("export " + setup.PAYMENT + "=").encode()):
            with self.assertRaises(setup.SetupError):
                setup.setting(bad, setup.PAYMENT, PAY)

    def test_init_creates_once_resumes_and_preserves_identity(self):
        def fake_keygen(command, **kwargs):
            self.assertEqual(command[0], "solana-keygen")
            if command[1] == "new":
                self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
                self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
                Path(command[-1]).write_bytes(b"synthetic")
            else:
                self.assertEqual(command[1], "pubkey")
                return subprocess.CompletedProcess(command, 0, PAYER if command[-1].endswith("payer.json") else PAY)

        def fake_image(image, payer, action, data=None, fresh=False, approval=None):
            if action == "profile":
                return PROFILE
            self.assertEqual(setup.setting(data, setup.PAYMENT), PAY)
            if action == "prepare":
                return PLAN if fresh else dict(ready=True, reserve=123)
            self.assertTrue(fresh)
            self.assertEqual((action, approval), ("apply", PAY))
            return dict(ready=True, signature="ok", reserve=123)

        with patch.object(setup, "launch", return_value=(None, None)), \
                patch.object(setup, "rpc", return_value={}), \
                patch.object(subprocess, "run", side_effect=fake_keygen), \
                patch.object(setup, "invoke", side_effect=fake_image) as image:
            setup.prepare("image", BASE)
            inode = setup.KEY.stat().st_ino
            setup.prepare("image", setup.ENV.read_bytes())
            self.assertEqual(setup.KEY.stat().st_ino, inode)
            self.assertEqual(stat.S_IMODE(setup.KEY.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(setup.KEY.parent.stat().st_mode), 0o700)
            self.assertEqual(json.loads(setup.RECORD.read_bytes())["state"], "ready")
            self.assertEqual(sum(call.args[2] == "apply" for call in image.call_args_list), 1)
            self.assertNotIn("synthetic", self.output.getvalue())
            setup.KEY.unlink()
            with self.assertRaisesRegex(setup.SetupError, "Restore"):
                setup.prepare("image", setup.ENV.read_bytes())

    def test_never_generate_over_existing_or_loaded_key(self):
        for configured, loaded, path in [(BASE, PAY, None), (BASE, None, Path.cwd() / "missing"),
                                          (setup.setting(BASE, setup.PAYMENT, PAY), None, None)]:
            with self.assertRaisesRegex(setup.SetupError, "Restore"):
                setup.keypair(PAYER, configured, path, loaded)
        self.ask.assert_not_called()

    def test_reject_unsafe_wallet_and_mount_paths(self):
        setup.PAYER.chmod(0o644)
        with self.assertRaises(setup.SetupError):
            setup.public_key(setup.PAYER)
        for path in (setup.PAYER.absolute(), Path.cwd() / "node/data/test.json",
                     Path("/run/arber-ipc/bot/key"), Path("relative")):
            with self.assertRaises(setup.SetupError):
                setup.check_path(path, BASE)
        self.docker.return_value = compose(Path.cwd())
        with self.assertRaisesRegex(setup.SetupError, "Docker mount"):
            setup.keypair(PAYER, BASE, None, None)
        self.ask.assert_not_called()

    def test_reject_key_mismatch_and_conflicting_paths(self):
        setup.KEY.parent.mkdir()
        setup.KEY.write_bytes(b"fixture")
        with patch.object(setup, "public_key", return_value=PAY):
            for conflict in (CLEANUP, PAYER):
                with self.assertRaises(setup.SetupError):
                    setup.keypair(PAYER, BASE, setup.KEY.absolute(), conflict)
            with self.assertRaises(setup.SetupError):
                setup.keypair(PAYER, BASE, Path.cwd() / "other", None)

    def test_declined_and_uncertain_submission_cannot_resend_reserve(self):
        self.ask.return_value = False
        with patch.object(setup, "invoke", return_value=PLAN) as image:
            with self.assertRaisesRegex(setup.SetupError, "No SOL"):
                setup.provision("image", BASE, self.record)
            self.assertEqual(image.call_count, 1)
            self.assertEqual(self.record["state"], "fresh")
        self.ask.return_value = True
        with patch.object(setup, "invoke", side_effect=[PLAN, subprocess.TimeoutExpired("docker", 1)]):
            with self.assertRaisesRegex(setup.SetupError, "unconfirmed"):
                setup.provision("image", BASE, self.record)
        saved = json.loads(setup.RECORD.read_bytes())
        self.assertEqual(saved["state"], "submitted")
        with patch.object(setup, "invoke", return_value={"ready": True}) as image:
            setup.provision("image", BASE, saved)
            image.assert_called_once_with("image", PAYER, "prepare", BASE, False)
        self.assertEqual(json.loads(setup.RECORD.read_bytes())["state"], "ready")

    def test_only_approved_apply_mounts_trading_key(self):
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}")) as run:
            for action in ("profile", "prepare", "preflight", "apply"):
                setup.invoke("image", PAYER, action, BASE, approval=PAY if action == "apply" else None)
                command = run.call_args.args[0]
                self.assertNotIn("validator-keys", " ".join(command))
                self.assertEqual("--mount" in command, action == "apply")
                if action == "apply":
                    self.assertIn("dst=/run/secrets/arber/payer.json,readonly", " ".join(command))
            with self.assertRaises(setup.SetupError):
                setup.invoke("image", PAYER, "apply", BASE)
            run.side_effect = subprocess.CalledProcessError(1, ["docker"], stderr="sensitive data")
            with self.assertRaises(setup.SetupError) as error:
                setup.invoke("image", PAYER, "prepare", BASE)
            self.assertNotIn("sensitive", str(error.exception))

    def test_validator_merge_preserves_user_fields_and_backs_up(self):
        config = Path.cwd() / "vault.json"
        existing = dict(ipc_control_path="old", metrics_port=9100, get_account_socket={"extra": True},
                        program_accounts=[dict(program=CLEANUP), dict(program=PAYER)])
        original = json.dumps(existing).encode()
        config.write_bytes(original)
        setup.configure(PROFILE, self.record, config, "program_accounts")
        self.assertEqual(next(config.parent.glob("vault.json.before-arber-*")).read_bytes(), original)
        updated = json.loads(config.read_bytes())
        self.assertTrue(updated["program_accounts"][0]["protected"])
        self.assertEqual(len(updated["program_accounts"]), 2)
        self.assertEqual(updated["metrics_port"], 9100)
        self.assertTrue(updated["get_account_socket"]["extra"])
        setup.configure(PROFILE, self.record, config, "program_accounts")
        self.ask.assert_called_once()
        generated = setup.NODE / "vault-mev.generated.json"
        generated.write_bytes(original)
        self.ask.return_value = False
        setup.configure(PROFILE, self.record, generated, "program_accounts")
        self.assertEqual(generated.read_bytes(), original)

    def test_compact_index_uses_trading_wallet(self):
        setup.configure(PROFILE, self.record, None, "arber_program_index")
        generated = json.loads((setup.NODE / "vault-mev.generated.json").read_bytes())
        self.assertEqual(generated["arber_program_index"], dict(enabled=True, payer=PAYER))
        self.assertNotIn("program_accounts", generated)
        with self.assertRaises(setup.SetupError):
            setup.merge({"program_accounts": []}, generated)

    def test_status_checks_exact_rent_without_keys(self):
        setup.PAYER.unlink()
        setup.ENV.write_bytes(setup.setting(BASE, setup.PAYMENT, PAY))
        live = dict(enabled=True, protocolVersion=11, priorityFeeWallet=PAY, settlementProgram=setup.PROGRAM)
        for amount, expected in ((99, "ERROR"), (100, "OK"), (101, "ERROR")):
            wallet = dict(owner="1" * 32, space=0, executable=False, lamports=amount)
            with patch.object(setup, "rpc", side_effect=[live, 100, dict(value=wallet)]):
                self.assertEqual([r[0] for r in report.payment_rows(setup.NODE)], ["OK", expected])
        with patch.object(setup, "rpc", side_effect=OSError):
            self.assertEqual(next(report.payment_rows(setup.NODE))[0], "WARNING")

    def test_status_separates_rooted_from_provisional_and_warns_on_capacity(self):
        metrics = {"vault_mev_payment_pending": 1, "vault_mev_payment_rooted_total": 3,
                   "vault_mev_payment_not_rooted_total": 2, "vault_mev_payment_lamports_total": 41000,
                   "vault_index_status_up": 1, "vault_index_coverage_ok": 1,
                   "vault_index_bulk_days_remaining": 3}
        data = "".join(f'{key}{{service="arber"}} {value}\n' for key, value in metrics.items())
        with patch.object(report, "get", return_value=(200, data.encode())):
            rows = list(report.metric_rows())
        self.assertIn("3 rooted, 41,000 lamports", rows[-2][2])
        self.assertIn("1 awaiting root, 2 without root", rows[-2][3])
        self.assertEqual(rows[-1][:2], ("WARNING", "Vault index"))
