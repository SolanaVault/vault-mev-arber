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
OLD = "9" * 43
PAY = "6x5SYnLroiN7WYq8NQYU9KHcH4YjpBbwpUfVu3EB7ieH"
CLEANUP = "So11111111111111111111111111111111111111112"
BASE = (setup.CLEANUP + "=" + CLEANUP + "\n").encode()
PROFILE = dict(payer=PAYER, program=setup.PROGRAM, protocol=11,
               program_accounts=[dict(program=CLEANUP, protected=True, partition_pubkey_offset=None)])
LIVE = dict(enabled=True, protocolVersion=11, priorityFeeWallet=PAY, settlementProgram=setup.PROGRAM)
PLAN = dict(ready=False, genesis=CLEANUP, reserve=123, payer=PAYER, payment=PAY, funding=123,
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

    def wallet_change(self, state="ready", indexed=OLD):
        self.config = Path.cwd() / "vault.json"
        self.config.write_bytes(setup.encode(dict(
            ipc_control_path="/run/arber-ipc/validator/control", metrics_port=9100,
            get_account_socket=dict(enabled=True, socket_path="/run/arber-ipc/validator/accounts.sock",
                                    max_inline_data_len=16384),
            arber_program_index=dict(enabled=True, payer=indexed, liquidation=dict(kamino=True, marginfi=True)))))
        setup.KEY.parent.mkdir()
        setup.KEY.write_bytes(b"fixture")
        setup.KEY.chmod(0o600)
        self.original = setup.encode(dict(self.record, payer=OLD, state=state, extra="preserve"))
        setup.RECORD.write_bytes(self.original)
        self.env = setup.setting(BASE, setup.PAYMENT, PAY)
        setup.ENV.write_bytes(self.env)
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(setup, "schema", return_value=2))
        stack.enter_context(patch.object(setup, "containers", return_value=[]))
        # A visible existing PID must not force a restart when live coverage
        # already proves the new payer is indexed.
        process = Path.cwd() / "validator"
        process.mkdir()
        stack.enter_context(patch.object(setup, "launch", return_value=(self.config, setup.KEY.absolute(), process)))
        self.live = stack.enter_context(patch.object(setup, "service_status",
            return_value=dict(LIVE, indexConfig="arber_program_index")))
        stack.enter_context(patch.object(setup, "public_key", side_effect=lambda path: PAYER if path == setup.PAYER else PAY))
        self.image = stack.enter_context(patch.object(setup, "invoke", return_value=PROFILE))
        self.fund = stack.enter_context(patch.object(setup, "funding_guide", return_value=CLEANUP))
        self.provision = stack.enter_context(patch.object(setup, "provision"))
        self.rpc = stack.enter_context(patch.object(setup, "rpc", side_effect=["ok", {"covered": [True]}]))
        self.check = stack.enter_context(patch.object(setup, "preflight"))

    def test_confirmed_switch_keeps_signer_and_existing_reserve_and_checks_live_index(self):
        self.wallet_change()
        self.ask.side_effect = [True, True]
        before = self.config.read_bytes()
        signer = setup.KEY.stat().st_ino
        self.assertEqual(setup.main("init", "image"), 0)
        self.assertEqual(self.ask.call_count, 2)
        self.assertIn("switch Arber", self.ask.call_args_list[0].args[0])
        self.assertIn("validator index", self.ask.call_args_list[1].args[0])
        self.assertEqual(setup.KEY.stat().st_ino, signer)
        self.assertEqual(setup.ENV.read_bytes(), self.env)
        self.assertEqual(setup.saved_record(), dict(self.record, state="existing", extra="preserve"))
        config = json.loads(before)
        config["arber_program_index"]["payer"] = PAYER
        self.assertEqual(json.loads(self.config.read_bytes()), config)
        for path, content in ((self.config, before), (setup.RECORD, self.original)):
            backup, = path.parent.glob(path.name + ".before-arber-*")
            self.assertEqual(backup.read_bytes(), content)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.fund.assert_called_once_with(setup.saved_record())
        self.provision.assert_called_once_with("image", self.env, setup.saved_record(), CLEANUP)
        self.check.assert_called_once_with("image", self.env, concise=True)
        self.assertNotIn("restart", self.output.getvalue())

    def test_switch_declined_or_config_declined_does_not_change_payer(self):
        self.wallet_change()
        before = self.config.read_bytes()
        for answers in ([False], [True, False]):
            self.ask.side_effect = answers
            self.assertEqual(setup.main("init", "image"), 1)
            self.assertEqual(setup.RECORD.read_bytes(), self.original)
            self.assertEqual(self.config.read_bytes(), before)
            self.assertFalse(list(setup.NODE.glob(".settlement.json.before-arber-*")))
            self.assertEqual(setup.ENV.read_bytes(), self.env)
            self.fund.assert_not_called()
            self.provision.assert_not_called()

    def test_switch_only_authorizes_the_recorded_index_payer(self):
        self.wallet_change(indexed=CLEANUP)
        before = self.config.read_bytes()
        self.assertEqual(setup.main("init", "image"), 1)
        self.assertIn("different payer", self.output.getvalue())
        self.assertEqual(setup.RECORD.read_bytes(), self.original)
        self.assertEqual(self.config.read_bytes(), before)
        self.fund.assert_not_called()

    def test_switch_preserves_never_funded_state_and_pauses_before_funding(self):
        self.wallet_change("fresh", indexed=PAYER)
        self.rpc.side_effect = ["ok", {"covered": [False]}]
        self.ask.side_effect = [True, False]
        self.assertEqual(setup.main("init", "image"), 1)
        self.assertEqual(setup.saved_record(), dict(self.record, extra="preserve"))
        self.assertNotIn("Config updated", self.output.getvalue())
        self.fund.assert_not_called()
        self.provision.assert_not_called()

    def test_switch_blocks_unconfirmed_setup_and_payment_conflicts(self):
        self.wallet_change("submitted")
        self.assertEqual(setup.main("init", "image"), 1)
        self.assertIn("unconfirmed", self.output.getvalue())
        self.live.return_value = dict(LIVE, indexConfig="arber_program_index", priorityFeeWallet=CLEANUP)
        self.assertEqual(setup.main("init", "image"), 1)
        self.assertIn("different payment signer", self.output.getvalue())
        self.assertEqual(setup.RECORD.read_bytes(), self.original)
        self.ask.assert_not_called()
        self.fund.assert_not_called()

    def test_switch_cannot_be_triggered_by_repair_stage_upgrade_or_running_bot(self):
        self.wallet_change()
        for action in ("repair", "stage"):
            self.assertEqual(setup.main(action, "image"), 1)
        with self.assertRaisesRegex(setup.SetupError, "Trading wallet changed"):
            setup.prepare("image", self.env, migrating=True)
        with patch.object(setup, "containers", return_value=[dict(state="running")]):
            self.assertEqual(setup.main("init", "image"), 1)
        self.ask.assert_not_called()
        self.fund.assert_not_called()
        self.assertEqual(setup.RECORD.read_bytes(), self.original)

    def test_settlement_changed_during_prompt_is_not_overwritten(self):
        self.wallet_change(indexed=PAYER)
        edited = setup.encode(dict(self.record, payer=OLD, state="submitted"))
        def edit_record(_):
            setup.RECORD.write_bytes(edited)
            return True
        self.ask.side_effect = edit_record
        self.assertEqual(setup.main("init", "image"), 1)
        self.assertEqual(setup.RECORD.read_bytes(), edited)
        self.fund.assert_not_called()

    def test_key_substitution_after_confirmation_stops_the_switch(self):
        self.wallet_change(indexed=PAYER)
        with patch.object(setup, "public_key", side_effect=[PAYER, PAY, CLEANUP]):
            self.assertEqual(setup.main("init", "image"), 1)
        self.assertIn("Wallet changed during setup", self.output.getvalue())
        self.assertEqual(setup.RECORD.read_bytes(), self.original)
        self.fund.assert_not_called()

    def test_invalid_saved_state_cannot_reenable_funding_or_print_untrusted_data(self):
        self.wallet_change()
        for raw in (b"{}", b"null", self.original.replace(b"ready", b"unknown"),
                    self.original.replace(OLD.encode(), b"sensitive"),
                    self.original.replace(b'"ready"', b'"submitted", "state": "fresh"')):
            setup.RECORD.write_bytes(raw)
            self.assertEqual(setup.main("init", "image"), 1)
            self.assertNotIn("sensitive", self.output.getvalue())
            self.assertEqual(setup.RECORD.read_bytes(), raw)
        self.ask.assert_not_called()
        self.fund.assert_not_called()

    def test_doctor_checks_config_payer_even_if_live_index_covers_all_rules(self):
        self.wallet_change()
        self.rpc.side_effect = [{"covered": [True]}]
        self.assertEqual(setup.main("coverage", "image"), 1)
        output = self.output.getvalue()
        self.assertIn("differs on disk", output)
        self.assertIn("1/1", output)
        self.assertIn(OLD, output)
        self.assertIn(PAYER, output)
        self.ask.assert_not_called()

    def test_doctor_suggests_index_cleanup_only_after_confirming_coverage(self):
        self.wallet_change(indexed=PAYER)
        cmdline = Path("validator/cmdline")
        original = b"agave-validator\0--account-index=spl-token-owner\0--account-index-include-key\0sensitive\0"
        cmdline.write_bytes(original)
        self.rpc.side_effect = [{"covered": [False]}, {"covered": [True]}]
        self.assertNotEqual(setup.main("coverage", "image"), 0)
        self.assertNotIn("--account-index", self.output.getvalue())
        self.assertEqual(setup.main("coverage", "image"), 0)
        self.assertIn("--account-index spl-token-owner", self.output.getvalue())
        self.assertIn("other RPC clients", self.output.getvalue())
        self.assertNotIn("sensitive", self.output.getvalue())
        self.assertEqual(cmdline.read_bytes(), original)
        self.ask.assert_not_called()

    def test_three_unrelated_missing_rules_do_not_imply_a_payer_mismatch(self):
        self.wallet_change(indexed=PAYER)
        self.image.return_value = dict(PROFILE, program_accounts=PROFILE["program_accounts"] * 29)
        self.rpc.side_effect = [{"covered": [True] * 26 + [False] * 3}]
        self.assertEqual(setup.main("coverage", "image"), 3)
        self.assertIn("26/29", self.output.getvalue())
        self.assertNotIn("payer filters", self.output.getvalue())
        self.assertNotIn("Saved payer", self.output.getvalue())

    def test_doctor_reports_payment_mismatch_separately_and_sanitizes_values(self):
        with patch.object(setup, "public_key", return_value=PAYER):
            for saved in (PAYER, OLD):
                setup.RECORD.write_bytes(setup.encode(dict(self.record, payer=saved)))
                with self.assertRaises(setup.SetupError) as error:
                    setup.preflight("image", setup.setting(BASE, setup.PAYMENT, "sensitive"))
                self.assertIn("Payment wallet mismatch", str(error.exception))
                self.assertEqual("Trading wallet changed" in str(error.exception), saved == OLD)
                self.assertNotIn("sensitive", str(error.exception))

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
                return PLAN if fresh else dict(ready=True, reserve=123, genesis=CLEANUP)
            if action == "preflight":
                return dict(rules=1, history=True)
            self.assertTrue(fresh)
            self.assertEqual((action, approval), ("apply", PAY))
            return dict(ready=True, signature="ok", reserve=123)

        def fake_rpc(method, params=()):
            if method == "getBalance":
                return {"value": 5000 if params[0] == PAYER else 123 if setup.RECORD.exists() and
                        json.loads(setup.RECORD.read_bytes())["state"] == "ready" else 0}
            return {"getHealth": "ok", "getVaultMevStatus": LIVE if setup.KEY.exists() else {},
                    "getMinimumBalanceForRentExemption": 123, "getGenesisHash": CLEANUP,
                    "getVaultMevProgramAccountsStatus": {"covered": [True]}}[method]

        with patch.object(setup, "launch", return_value=(None, None, None)), \
                patch.object(setup, "rpc", side_effect=fake_rpc), \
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

    def test_doctor_can_offer_missing_rpc_flags_without_provisioning_on_a_live_validator(self):
        process = Path("validator")
        process.mkdir()
        (process / "cmdline").write_bytes(b"agave-validator\0--rpc-port\08899\0")
        config = Path("vault-mev.json").absolute()
        payment = Path(self.record["path"])
        with patch.object(setup, "schema", return_value=2), \
                patch.object(setup, "containers", return_value=[]) as containers, \
                patch.object(setup, "launch", return_value=(config, payment, process)), \
                patch.object(setup, "service_status", return_value=dict(LIVE, indexConfig="arber_program_index")), \
                patch.object(setup, "trading_payer", return_value=PAYER), \
                patch.object(setup, "keypair", return_value=self.record), \
                patch.object(setup, "invoke", return_value=PROFILE) as image, \
                patch.object(setup.arber_launcher, "configure", return_value=True) as launcher, \
                patch.object(setup, "wait_for_service") as wait, \
                patch.object(setup, "funding_guide") as funding, patch.object(setup, "provision") as provision:
            self.assertEqual(setup.main("repair", "id"), 0)
            launcher.assert_called_once_with(process, config, payment, setup.confirm)
            image.assert_called_once_with("id", PAYER, "profile")
            wait.assert_not_called()
            funding.assert_not_called()
            provision.assert_not_called()
            containers.return_value = [{"state": "running"}]
            self.assertEqual(setup.main("repair", "id"), 1)
            self.assertEqual(launcher.call_count, 1)
            self.assertIn("Arber is active", self.output.getvalue())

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
            with self.assertRaisesRegex(setup.SetupPaused, "approval"):
                setup.provision("image", BASE, self.record)
            self.assertEqual(image.call_count, 1)
            self.assertEqual(self.record["state"], "fresh")
        self.ask.return_value = True
        with patch.object(setup, "invoke", side_effect=[PLAN, subprocess.TimeoutExpired("docker", 1)]), \
                patch.object(setup, "service_status", return_value=LIVE):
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

    def test_old_and_new_image_program_errors_require_a_binary_update(self):
        for error in ("Check VAULT_MEV_PROGRAM_ID and restart the validator",
                      "Validator settlement program mismatch"):
            failure = subprocess.CalledProcessError(1, ["docker"], stderr=error)
            with self.subTest(error=error), patch.object(subprocess, "run", side_effect=failure):
                with self.assertRaisesRegex(setup.SetupError, "Rebuild the validator") as raised:
                    setup.invoke("image", PAYER, "preflight", BASE)
                self.assertNotIsInstance(raised.exception, setup.SettingsNeeded)
                self.assertNotIn("VAULT_MEV_PROGRAM_ID", str(raised.exception))
        self.ask.assert_not_called()

    def test_validator_merge_preserves_user_fields_and_backs_up(self):
        config = Path.cwd() / "vault.json"
        existing = dict(ipc_control_path="old", metrics_port=9100, get_account_socket={"extra": True},
                        program_accounts=[dict(program=CLEANUP), dict(program=PAYER)])
        original = json.dumps(existing).encode()
        config.write_bytes(original)
        setup.configure(PROFILE, config, "program_accounts")
        self.assertEqual(next(config.parent.glob("vault.json.before-arber-*")).read_bytes(), original)
        updated = json.loads(config.read_bytes())
        self.assertTrue(updated["program_accounts"][0]["protected"])
        self.assertEqual(len(updated["program_accounts"]), 2)
        self.assertEqual(updated["metrics_port"], 9100)
        self.assertTrue(updated["get_account_socket"]["extra"])
        setup.configure(PROFILE, config, "program_accounts")
        self.ask.assert_called_once()
        generated = setup.NODE / "vault-mev.generated.json"
        generated.write_bytes(original)
        self.ask.return_value = False
        setup.configure(PROFILE, generated, "program_accounts")
        self.assertEqual(generated.read_bytes(), original)

    def test_compact_index_uses_trading_wallet(self):
        setup.configure(PROFILE, None, "arber_program_index")
        generated = json.loads((setup.NODE / "vault-mev.generated.json").read_bytes())
        self.assertEqual(generated["arber_program_index"], dict(enabled=True, payer=PAYER))
        self.assertNotIn("program_accounts", generated)
        self.assertEqual(setup.merge({"program_accounts": []}, generated), generated)

    def test_selects_target_format_for_new_and_older_validators(self):
        older = dict(indexConfig="program_accounts")
        current = dict(indexConfig="arber_program_index")
        self.assertEqual(setup.index_mode(current), "arber_program_index")
        self.assertEqual(setup.index_mode({}), "arber_program_index")
        self.ask.assert_not_called()
        self.assertEqual(setup.index_mode(older), "arber_program_index")
        self.ask.return_value = False
        self.assertEqual(setup.index_mode(older), "program_accounts")
        with patch.dict(os.environ, ARBER_VALIDATOR_INDEX_CONFIG="arber_program_index"):
            self.assertEqual(setup.index_mode(older), "arber_program_index")
        with patch.dict(os.environ, ARBER_VALIDATOR_INDEX_CONFIG="program_accounts"):
            self.assertEqual(setup.index_mode(current), "program_accounts")
        with self.assertRaises(setup.SetupError):
            setup.index_mode(dict(indexConfig="unknown"))

    def test_index_groups_follow_image_queries_and_preserve_optional_groups(self):
        kamino = dict(program="KLend2g3cP87fffoy8q1mQqGKjrxjC8boSyAYavgmjD")
        marginfi = dict(program="MFv2hWf31Z9kbCa1snEPYctwafyhdvnV7FZnsebVacA")
        profile = dict(PROFILE, program_accounts=[kamino, marginfi])
        index = setup.compact_index(profile)
        self.assertEqual(index, dict(enabled=True, payer=PAYER, liquidation=dict(kamino=True, marginfi=True)))
        existing = dict(arber_program_index=dict(enabled=True, payer=PAYER, global_alts=False,
                                                 liquidation=dict(save=True)))
        path = Path.cwd() / "vault.json"
        path.write_bytes(setup.encode(existing))
        setup.configure(profile, path, "arber_program_index")
        updated = json.loads(path.read_bytes())["arber_program_index"]
        self.assertEqual(updated["liquidation"], dict(save=True, kamino=True, marginfi=True))
        self.assertFalse(updated["global_alts"])

    def test_migrates_generated_rules_once_and_keeps_custom_rules_verbatim(self):
        path = setup.NODE / "vault-mev.generated.json"
        rule = PROFILE["program_accounts"][0]
        custom = [dict(rule, protected=False), dict(rule, data_size=32), dict(program=PAYER)]
        original = setup.encode(dict(metrics_port=9463, program_accounts=[rule, *custom]))
        path.write_bytes(original)
        self.ask.return_value = False
        self.assertEqual(setup.configure(PROFILE, path, "arber_program_index"), (None, False))
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(path.parent.glob("*.before-arber-*")))
        self.ask.return_value = True
        self.assertEqual(setup.configure(PROFILE, path, "arber_program_index"), (path, True))
        self.assertIn("compact settings: 1. Explicit rules retained: 3", self.output.getvalue())
        updated = json.loads(path.read_bytes())
        self.assertEqual(updated["program_accounts"], custom)
        self.assertEqual(updated["metrics_port"], 9463)
        self.assertEqual(updated["arber_program_index"], dict(enabled=True, payer=PAYER))
        self.ask.reset_mock()
        self.assertEqual(setup.configure(PROFILE, path, "arber_program_index"), (path, False))
        self.ask.assert_not_called()
        self.assertEqual([f.read_bytes() for f in path.parent.glob("*.before-arber-*")], [original])

    def test_manually_disabled_groups_keep_explicit_coverage(self):
        existing = dict(arber_program_index=dict(enabled=True, payer=PAYER, global_alts=False),
                        program_accounts=PROFILE["program_accounts"])
        path = Path.cwd() / "vault.json"
        path.write_bytes(setup.encode(existing))
        setup.configure(PROFILE, path, "arber_program_index")
        updated = json.loads(path.read_bytes())
        self.assertEqual(updated["program_accounts"], existing["program_accounts"])
        self.assertEqual(updated["arber_program_index"], existing["arber_program_index"])

    def test_previous_validator_coverage_does_not_confirm_a_staged_compact_upgrade(self):
        self.ask.return_value = False
        with patch.object(setup, "service_status", return_value=dict(LIVE, indexConfig="program_accounts")), \
                patch.object(setup, "readiness_issue", return_value=None) as ready:
            with self.assertRaises(setup.SetupPaused):
                setup.wait_for_service(self.record, None, False, PROFILE, require_compact=True)
            ready.assert_not_called()
        self.assertIn("supports arber_program_index", self.output.getvalue())

    def test_conflicts_leave_validator_file_untouched(self):
        path = Path.cwd() / "validator.json"
        for existing in (dict(arber_program_index=dict(enabled=True, payer=PAY)),
                         dict(arber_program_index=dict(enabled=True, max_keys={})),
                         dict(program_accounts=[dict(program=CLEANUP, partition_pubkey_offset=50)]),
                         dict(program_accounts=None)):
            path.write_bytes(setup.encode(existing))
            self.assertEqual(setup.configure(PROFILE, path, "arber_program_index"), (None, False))
            self.assertEqual(path.read_bytes(), setup.encode(existing))
        self.ask.assert_not_called()

    def test_doctor_checks_actual_coverage_without_a_funded_payment_key(self):
        with patch.object(setup, "schema", return_value=2), \
                patch.object(setup, "public_key", return_value=PAYER), \
                patch.object(setup, "invoke", return_value=PROFILE) as image, \
                patch.object(setup, "rpc", return_value={"covered": [True]}) as rpc:
            self.assertEqual(setup.main("coverage", "id"), 0)
            image.assert_called_once_with("id", PAYER, "profile")
            rpc.assert_called_once_with("getVaultMevProgramAccountsStatus",
                                        [[dict(program=CLEANUP, partition_pubkey_offset=None)]])
            rpc.return_value = {"covered": [False]}
            self.assertEqual(setup.main("coverage", "id"), 3)
            for bad in ([True, True], [], [1], None):
                rpc.return_value = {"covered": bad}
                self.assertEqual(setup.main("coverage", "id"), 1)
            self.assertIn("Only 0/1 queries covered", self.output.getvalue())
            rpc.side_effect = KeyError("result")
            self.assertEqual(setup.main("coverage", "id"), 1)
            self.assertIn("--full-rpc-api", self.output.getvalue())

    def test_payer_generation_never_replaces_a_missing_recorded_key(self):
        setup.PAYER.unlink()
        with patch.object(setup, "generate") as generate:
            for data, migrating in ((BASE, True), (setup.setting(BASE, setup.PAYMENT, PAY), False)):
                with self.assertRaisesRegex(setup.SetupError, "Restore"):
                    setup.trading_payer(data, migrating)
            setup.RECORD.write_bytes(setup.encode(self.record))
            with self.assertRaisesRegex(setup.SetupError, "Restore"):
                setup.trading_payer(BASE, False)
            self.ask.assert_not_called()
            generate.assert_not_called()

    def test_missing_and_partial_validator_config(self):
        target = Path.cwd() / "vault.json"
        self.ask.return_value = False
        self.assertEqual(setup.configure(PROFILE, target, "program_accounts"), (None, False))
        self.assertFalse(target.exists())
        self.ask.return_value = True
        self.assertEqual(setup.configure(PROFILE, target, "program_accounts"), (target, True))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        target.write_text('{"metrics_port": 9000}')
        self.assertEqual(setup.configure(PROFILE, target, "program_accounts"), (target, True))
        cfg = json.loads(target.read_text())
        self.assertEqual(cfg["ipc_control_path"], "/run/arber-ipc/validator/control")
        self.assertTrue(cfg["get_account_socket"]["enabled"])
        self.assertEqual(cfg["metrics_port"], 9000)
        self.assertEqual(cfg["program_accounts"], PROFILE["program_accounts"])
        target.write_text('{ /* local */ "metrics_port": 9000 }')
        self.assertEqual(setup.configure(PROFILE, target, "program_accounts"), (None, False))
        self.assertIn("/* local */", target.read_text())

    def test_recheck_waits_for_restart_health_and_index(self):
        process = Path.cwd() / "old-process"
        process.mkdir()
        def recheck(_):
            if process.exists():
                process.rmdir()
            return True

        self.ask.side_effect = recheck
        with patch.object(setup, "service_status", return_value=LIVE), \
                patch.object(setup, "rpc", side_effect=[KeyError(), "ok", {"covered": [False]},
                                                        "ok", {"covered": [True]}]) as rpc:
            setup.wait_for_service(self.record, process, True, PROFILE)
        self.assertEqual(self.ask.call_count, 3)
        method, params = rpc.call_args.args
        self.assertEqual(method, "getVaultMevProgramAccountsStatus")
        self.assertNotIn("protected", params[0][0])
        self.assertIn("health check failed", self.output.getvalue())
        self.assertIn("Only 0/1 queries covered", self.output.getvalue())

    def test_recheck_distinguishes_rpc_service_protocol_and_signer(self):
        for live, hint in [({}, "getVaultMevStatus"), ({"enabled": False}, "--vault-mev-config"),
                           (dict(LIVE, protocolVersion=10), "protocol v11"),
                           (dict(LIVE, priorityFeeWallet=None), "--vault-mev-priority-fee-keypair"),
                           (dict(LIVE, settlementProgram=None), "No settlement program"),
                           (dict(LIVE, settlementProgram=PAYER), "Wrong settlement program")]:
            with self.subTest(hint=hint):
                self.assertIn(hint, setup.service_issue(live, PAY))
                self.assertFalse(setup.service_matches(live, PAY))
        self.assertIsNone(setup.service_issue(LIVE, PAY))

    def test_recheck_after_validator_upgrade_waits_for_restart_and_then_health(self):
        process = Path.cwd() / "old-process"
        process.mkdir()
        def recheck(_):
            if process.exists():
                process.rmdir()
            return True

        self.ask.side_effect = recheck
        with patch.object(setup, "service_status", side_effect=[dict(LIVE, settlementProgram=None), LIVE, LIVE]), \
                patch.object(setup, "rpc", side_effect=["behind", "ok", {"covered": [True]}]):
            announced = setup.service_issue(dict(LIVE, settlementProgram=None), PAY)
            setup.wait_for_service(self.record, process, True, PROFILE, announced=announced)
        self.assertIn("manual restart", self.output.getvalue())
        self.assertIn("catching up", self.output.getvalue())
        self.assertNotIn("export VAULT_MEV_PROGRAM_ID", self.output.getvalue())
        self.assertEqual(self.ask.call_count, 2)

    def test_missing_program_does_not_repeat_flags_or_enter_funding(self):
        config = Path.cwd() / "vault.json"
        config.write_bytes(setup.encode(dict(ipc_control_path="/run/arber-ipc/validator/control",
            get_account_socket=dict(enabled=True, socket_path="/run/arber-ipc/validator/accounts.sock"),
            arber_program_index=dict(enabled=True, payer=PAYER))))
        signer = Path(self.record["path"])
        process = Path.cwd() / "validator"
        process.mkdir()
        args = ["agave-validator", "--vault-mev-config", str(config), "--vault-mev-priority-fee-keypair",
                str(signer), "--rpc-port", "8899", "--full-rpc-api"]
        (process / "cmdline").write_bytes("\0".join(args).encode())
        self.ask.side_effect = [True, False]
        with patch.object(setup, "schema", return_value=2), \
                patch.object(setup, "containers", return_value=[]), \
                patch.object(setup, "launch", return_value=(config, signer, process)), \
                patch.object(setup, "service_status", return_value=dict(LIVE, indexConfig="arber_program_index",
                                                                          settlementProgram=None)), \
                patch.object(setup, "trading_payer", return_value=PAYER), \
                patch.object(setup, "keypair", return_value=self.record), \
                patch.object(setup, "invoke", return_value=PROFILE) as image, \
                patch.object(setup.arber_launcher, "configure", return_value=False) as launcher, \
                patch.object(setup, "funding_guide") as funding:
            self.assertEqual(setup.main("init", "id"), 1)
            funding.assert_not_called()
            image.assert_called_once_with("id", PAYER, "profile")
            launcher.assert_not_called()
        output = self.output.getvalue()
        self.assertEqual(output.count("Rebuild the validator"), 1)
        self.assertNotIn("VAULT_MEV_PROGRAM_ID", output)
        self.assertIn("No settlement program loaded", output)
        self.assertIn("No change yet", output)
        self.assertIn("No SOL sent", output)
        for noise in ("--vault-mev-config", "--vault-mev-priority-fee-keypair", PAY, PAYER,
                      "Validator changes pending", "Required validator settings"):
            self.assertNotIn(noise, output)

    def test_wrong_program_cannot_be_overridden_by_an_environment_variable(self):
        with patch.dict(os.environ, VAULT_MEV_PROGRAM_ID=setup.PROGRAM), \
                patch.object(setup, "service_status", return_value=dict(LIVE, settlementProgram=PAYER)), \
                patch.object(setup, "rpc") as rpc:
            self.ask.return_value = False
            with self.assertRaises(setup.SetupPaused):
                setup.wait_for_service(self.record, None, False, PROFILE)
            rpc.assert_not_called()
        self.assertIn("Wrong settlement program loaded", self.output.getvalue())
        self.assertIn("Rebuild the validator", self.output.getvalue())

    def test_unavailable_status_only_prompts_for_launcher_when_flags_are_missing(self):
        process = Path.cwd() / "validator"
        process.mkdir()
        config = Path.cwd() / "vault.json"
        signer = Path(self.record["path"])
        self.ask.return_value = False
        args = ["agave-validator", "--vault-mev-config", str(config), "--vault-mev-priority-fee-keypair",
                str(signer), "--rpc-port", "8899"]
        with patch.object(setup, "launch", return_value=(config, signer, process)), \
                patch.object(setup, "service_status", return_value={}), \
                patch.object(setup, "trading_payer", return_value=PAYER), \
                patch.object(setup, "keypair", return_value=self.record), \
                patch.object(setup, "invoke", return_value=PROFILE), \
                patch.object(setup, "configure", return_value=(config, False)), \
                patch.object(setup.arber_launcher, "configure", return_value=False) as launcher, \
                patch.object(setup, "provision") as provision:
            for flags in (args + ["--full-rpc-api"], args):
                (process / "cmdline").write_bytes("\0".join(flags).encode())
                with self.assertRaises(setup.SetupPaused):
                    setup.prepare("image", setup.ENV.read_bytes())
                self.assertEqual(launcher.called, "--full-rpc-api" not in flags)
            provision.assert_not_called()
        self.assertIn("getVaultMevStatus", self.output.getvalue())
        self.assertNotIn("manual restart", self.output.getvalue())

    def test_no_funding_when_service_changes_or_simulation_is_inconsistent(self):
        with patch.object(setup, "service_status", return_value=dict(LIVE, priorityFeeWallet=PAYER)), \
                patch.object(setup, "invoke", return_value=PLAN) as image:
            with self.assertRaisesRegex(setup.SetupError, "configuration changed"):
                setup.provision("image", BASE, self.record, CLEANUP)
            self.assertEqual(image.call_count, 1)
        self.ask.reset_mock()
        for bad in (dict(PLAN, genesis=PAYER), dict(PLAN, payment=PAYER), dict(PLAN, funding=124)):
            with patch.object(setup, "invoke", return_value=bad) as image:
                with self.assertRaises(setup.SetupError):
                    setup.provision("image", BASE, self.record, CLEANUP)
                self.assertEqual(image.call_count, 1)
        self.ask.assert_not_called()

    def test_guide_rechecks_deposit_and_never_automatically_replaces_lost_reserve(self):
        with patch.object(setup, "rpc", side_effect=[100, CLEANUP, {"value": 0}, {"value": 0},
                                                     120, 130, {"value": 1000}]):
            self.assertEqual(setup.funding_guide(self.record), CLEANUP)
        self.assertIn("0.000000450 SOL", self.output.getvalue())
        with patch.object(setup, "rpc", side_effect=[100, CLEANUP, {"value": 100}, {"value": 1000}]):
            setup.funding_guide(self.record)
        self.assertEqual(json.loads(setup.RECORD.read_bytes())["state"], "existing")
        for state, balance in (("submitted", 0), ("existing", 0), ("fresh", 101), ("ready", 99)):
            with patch.object(setup, "rpc", side_effect=[100, CLEANUP, {"value": balance}]):
                with self.assertRaisesRegex(setup.SetupError, "off rent"):
                    setup.funding_guide(dict(self.record, state=state))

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
