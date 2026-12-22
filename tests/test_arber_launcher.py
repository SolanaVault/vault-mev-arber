import contextlib
import io
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import Mock, patch

import arber_launcher as launcher

CONFIG = Path("/home/sol/vault.json")
SIGNER = Path("/home/sol/payment.json")
UNIT = "agave-validator.service"
COMMAND = "/usr/bin/taskset -c 2-7 /opt/agave-validator --ledger /ledger --rpc-port 8899 --full-rpc-api"
ARGS = COMMAND.split()[3:]


class LauncherTests(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.output = stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.ask = Mock(return_value=True)
        self.process = self.root / "123"
        self.process.mkdir()
        (self.process / "cmdline").write_bytes(("\0".join(ARGS) + "\0").encode())
        (self.process / "cgroup").write_text(f"0::/system.slice/{UNIT}\n")
        self.script = self.root / "start.sh"
        self.script.write_text("#!/bin/bash\nexport VAULT_MEV_PROGRAM_ID=old\nexec " +
                               COMMAND.replace(" --ledger", " \\\n   --ledger") + "\n")
        self.script.chmod(0o750)
        self.info = (UNIT, self.root / UNIT, [])
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(launcher, "SYSTEM", self.root))
        self.run = stack.enter_context(patch.object(launcher.subprocess, "run"))

    def test_detect_only_same_user_main_service(self):
        self.run.return_value.stdout = (f"MainPID=123\nFragmentPath=/system/{UNIT}\nUser={os.getuid()}\n"
                                        "DropInPaths=\nNeedDaemonReload=no\n")
        if os.getuid():
            self.assertEqual(launcher.service(self.process), (UNIT, Path("/system") / UNIT, []))
        self.run.return_value.stdout = self.run.return_value.stdout.replace("123", "124")
        self.assertIsNone(launcher.service(self.process))
        (self.process / "cgroup").write_text("0::/system.slice/../../other.service\n")
        self.assertIsNone(launcher.service(self.process))

    def test_direct_systemd_unit_preserves_affinity_and_reloads_only(self):
        with patch.object(launcher, "service", return_value=self.info), \
                patch.object(launcher, "start_command", return_value=COMMAND):
            self.assertTrue(launcher.configure(self.process, CONFIG, SIGNER, self.ask))
        write, reload = self.run.call_args_list
        self.assertEqual(write.args[0][:2], ["sudo", "install"])
        self.assertTrue(write.args[0][-1].endswith("/agave-validator.service.d/90-arber.conf"))
        content = write.kwargs["input"].decode()
        self.assertNotIn("Environment=", content)
        self.assertIn(f"ExecStart=\nExecStart={COMMAND} --vault-mev-config {CONFIG} "
                      f"--vault-mev-priority-fee-keypair {SIGNER}\n", content)
        self.assertEqual(reload.args[0], ["sudo", "systemctl", "daemon-reload"])
        self.assertNotIn("/ledger", self.output.getvalue())

    def test_declined_conflicting_or_changed_unit_is_never_written(self):
        with patch.object(launcher, "service", return_value=self.info), \
                patch.object(launcher, "start_command", return_value=COMMAND) as command:
            self.ask.return_value = False
            self.assertFalse(launcher.configure(self.process, CONFIG, SIGNER, self.ask))
            self.ask.return_value = True
            command.side_effect = [COMMAND, COMMAND + " --changed"]
            self.assertFalse(launcher.configure(self.process, CONFIG, SIGNER, self.ask))
            command.side_effect = None
            existing = self.root / (UNIT + ".d") / "90-arber.conf"
            existing.parent.mkdir()
            existing.write_text("custom")
            self.assertFalse(launcher.configure(self.process, CONFIG, SIGNER, self.ask))
            self.assertEqual(existing.read_text(), "custom")
        self.run.assert_not_called()

    def test_unit_parser_accepts_continuations_and_rejects_overrides(self):
        fragment = self.info[1]
        fragment.write_text("[Service]\nExecStart=" + COMMAND.replace(" --ledger", " \\\n  --ledger") + "\n")
        override = self.root / "local.conf"
        override.write_text("[Service]\nExecStart=/other\n")
        with patch.object(Path, "stat", return_value=Mock(st_uid=0, st_mode=stat.S_IFREG | 0o644)):
            result = launcher.start_command(fragment, [])
            self.assertEqual(result.split(), COMMAND.split())
            with self.assertRaises(ValueError):
                launcher.start_command(fragment, [override])
        with self.assertRaises(ValueError):
            launcher.drop_in(COMMAND, ARGS + ["--changed"], CONFIG, SIGNER)
        with self.assertRaises(ValueError):
            launcher.drop_in(COMMAND, ARGS, "/config%u", SIGNER)

    def test_simple_wrapper_merges_once_and_preserves_backup_and_mode(self):
        original = self.script.read_bytes()
        with patch.object(launcher, "service", return_value=self.info), \
                patch.object(launcher, "start_command", return_value=str(self.script)):
            self.assertTrue(launcher.configure(self.process, CONFIG, SIGNER, self.ask))
            self.assertFalse(launcher.configure(self.process, CONFIG, SIGNER, self.ask))
        self.ask.assert_called_once()
        backup, = self.root.glob("start.sh.before-arber-*")
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.script.stat().st_mode), 0o750)
        text = self.script.read_text()
        self.assertIn("export VAULT_MEV_PROGRAM_ID=old\n", text)
        self.assertIn("exec /usr/bin/taskset -c 2-7 /opt/agave-validator", text)
        self.assertIn(f"--vault-mev-config {CONFIG} --vault-mev-priority-fee-keypair {SIGNER}", text)
        self.assertIn("\\\n   --ledger /ledger", text)
        self.assertEqual(text.count("--rpc-port"), 1)
        self.run.assert_not_called()

    def test_complete_unit_needs_no_override_or_elevation(self):
        command = f"{COMMAND} --vault-mev-config {CONFIG} --vault-mev-priority-fee-keypair {SIGNER}"
        (self.process / "cmdline").write_bytes("\0".join(command.split()[3:]).encode())
        self.assertFalse(launcher.install_override(self.process, self.info, command, CONFIG, SIGNER, self.ask))
        self.ask.assert_not_called()
        self.run.assert_not_called()

    def test_complete_multiline_validator_command_needs_no_edits(self):
        command = (
            "exec /home/operator/.local/share/solana/install/active_release/bin/agave-validator \\\n"
            " --entrypoint example.net:8001 \\\n"
            " --rpc-port 8899 --private-rpc --full-rpc-api \\\n"
            " --experimental-poh-pinned-cpu-core 2 \\\n"
            " --block-engine-url https://example.net \\\n"
            f" --vault-mev-config {CONFIG} \\\n"
            f" --vault-mev-priority-fee-keypair {SIGNER} \\\n"
            " --xdp-cpu-cores 1 --xdp-zero-copy \\\n"
            " --block-production-method central-scheduler-packing-indexed\n"
        )
        self.script.write_text("#!/bin/bash\n" + command)
        with patch.dict(os.environ, ARBER_VALIDATOR_LAUNCHER=str(self.script)):
            self.script.chmod(0o775)
            self.assertFalse(launcher.configure(self.process, CONFIG, SIGNER, self.ask))
            self.assertIn("0775", self.output.getvalue())
            self.ask.assert_not_called()
            self.script.chmod(0o750)
            self.assertFalse(launcher.configure(self.process, CONFIG, SIGNER, self.ask))
        self.ask.assert_not_called()
        self.assertEqual(self.script.read_text(), "#!/bin/bash\n" + command)
        self.run.assert_not_called()

    def test_script_can_prepare_disabled_plugin_without_opening_public_rpc(self):
        text = "#!/bin/sh\nexec /opt/agave-validator --identity /key\n"
        updated = launcher.patch_script(text, CONFIG, SIGNER)
        self.assertNotIn("VAULT_MEV_PROGRAM_ID", updated)
        self.assertIn("--rpc-port 8899 --private-rpc --rpc-bind-address 127.0.0.1 --full-rpc-api", updated)
        for args in ("--rpc-port 1234", "--rpc-port 8899 --rpc-bind-address 0.0.0.0",
                     "--vault-mev-priority-fee-keypair=/different", "--vault-mev-config /wrong",
                     "$OPTIONS", "$(command)", "&& other", "--rpc-port 8899 --rpc-port 8899"):
            with self.subTest(args=args), self.assertRaises(ValueError):
                launcher.patch_script(text.rstrip() + " " + args + "\n", CONFIG, SIGNER)

    def test_changed_script_and_symlinks_are_not_replaced(self):
        changed = "#!/bin/bash\n# changed\n"
        def change(_):
            self.script.write_text(changed)
            return True

        link = self.root / "linked.sh"
        link.symlink_to(self.script)
        with self.assertRaises(ValueError):
            launcher.update_script(link, CONFIG, SIGNER, self.ask)
        with self.assertRaises(ValueError):
            launcher.update_script(self.script, CONFIG, SIGNER, change)
        self.assertEqual(self.script.read_text(), changed)
        self.assertFalse(launcher.configure(None, CONFIG, SIGNER, self.ask))
        self.run.assert_not_called()
