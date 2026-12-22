"""Validator diagnostics with synthetic procfs, local socket files and stub HTTP responses."""
import io
import json
import os
import socket
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import arber_validator as doctor


class ValidatorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.proc = self.root / "proc"
        self.process = self.proc / "456"
        self.process.mkdir(parents=True)
        self.config = self.root / "vault mev.json"
        self.config.write_text(json.dumps({
            "ipc_control_path": "/run/arber-ipc/validator/control",
            "get_account_socket": {"enabled": True, "socket_path": "/run/arber-ipc/validator/accounts.sock"},
            "other": "sensitive",
        }))
        self.put("comm", "agave-validator\n")
        self.put("status", "Uid:\t999\t123\t123\t123\n")
        self.put("cmdline", f"agave-validator\0--vault-mev-config\0{self.config}\0--rpc-port=8899\0"
                            "--full-rpc-api\0--identity\0sensitive\0")

    def put(self, name, value):
        (self.process / name).write_bytes(os.fsencode(value))

    def report(self, pid=None):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            doctor.inspect_process(self.proc, pid, 123, True)
        value = output.getvalue()
        self.assertNotIn("sensitive", value)
        return value

    def test_doctor_only_offers_repairs_for_a_verified_validator_user(self):
        with patch.object(doctor, "validator_processes", return_value=[self.process]), \
                patch("os.geteuid", return_value=123), redirect_stdout(io.StringIO()):
            self.assertEqual(doctor.main("launch"), 0)
            self.put("cmdline", "agave-validator\0")
            self.assertEqual(doctor.main("launch"), 3)
            self.put("status", "Uid:\t123\t456\t456\t456\n")
            self.assertEqual(doctor.main("launch"), 4)
            (self.process / "status").unlink()
            self.assertEqual(doctor.main("launch"), 4)

    def test_account_index_advice_is_read_only_and_omits_keys_and_unrelated_flags(self):
        args = ["agave-validator", "--account-index", "program-id", "spl-token-owner",
                "--account-index=spl-token-mint", "--account-index", "program-id",
                "--account-index-include-key=sensitive", "--identity", "secret"]
        original = "\0".join(args)
        self.put("cmdline", original)
        message = doctor.standard_index_advice(self.process)
        for name in ("program-id", "spl-token-owner", "spl-token-mint"):
            self.assertEqual(message.count("--account-index " + name), 1)
        self.assertIn("--account-index-include-key", message)
        self.assertIn("other RPC clients", message)
        for value in ("sensitive", "secret", "--identity"):
            self.assertNotIn(value, message)
        self.assertEqual((self.process / "cmdline").read_text(), original)
        self.put("cmdline", "agave-validator\0--account-index=program-id\0--account-index-exclude-key\0sensitive")
        self.assertIn("--account-index-exclude-key", doctor.standard_index_advice(self.process))
        for flags in ("--account-index-include-key\0sensitive", "--account-index=some-future-index",
                      "--\0--account-index\0program-id", "--accounts-index-path\0program-id"):
            self.put("cmdline", "agave-validator\0" + flags)
            self.assertIsNone(doctor.standard_index_advice(self.process))
        self.assertIsNone(doctor.standard_index_advice(None))

    def test_running_validator(self):
        report = self.report()
        self.assertIn("PID 456", report)
        self.assertNotIn("Warning", report)
        self.assertIn("vault mev.json", report)
        self.put("environ", "TOKEN=sensitive\0TMPDIR=/tmp\0")
        self.assertEqual(self.report(), report)

    def test_reports_all_mismatches_without_dumping_values(self):
        self.put("status", "Uid:\t123\t456\t456\t456\n")
        self.put("cgroup", "0::/system.slice/validator@1.service\n")
        self.put("cmdline", f"validator\0--vault-mev-config={self.config}\0--rpc-port\09999\0"
                            "--rpc-bind-address\0sensitive\0--identity\0sensitive\0")
        self.config.write_text('{"ipc_control_path":"sensitive","get_account_socket":{"enabled":false}}')
        report = self.report()
        for hint in ("UID 456", "--rpc-port 8899",
                     "--full-rpc-api", "--rpc-bind-address", "ipc_control_path", "get_account_socket.enabled",
                     "get_account_socket.socket_path", "systemctl edit validator@1.service", "planned restart"):
            self.assertIn(hint, report)

    def test_missing_flags_bad_config_and_partial_visibility(self):
        for args in ("validator", "validator\0--vault-mev-config=relative.json"):
            self.put("cmdline", args)
            self.assertIn(doctor.CONFIG_FLAG, self.report())
        self.put("cmdline", f"validator\0--vault-mev-config={self.config}\0")
        for value in ("{sensitive:", "{/* JSON5 */}", "[]", '{"get_account_socket":null}'):
            self.config.write_text(value)
            self.assertIn("Warning", self.report())
        self.config.unlink()
        self.assertIn("Cannot read the --vault-mev-config file", self.report())
        for name in ("cmdline", "status"):
            (self.process / name).unlink()
        report = self.report()
        self.assertIn("Cannot read the validator arguments", report)
        self.assertNotIn("TMPDIR", report)
        self.assertIn("Cannot check the validator UID", report)

    def test_ambiguous_and_explicit_pid(self):
        other = self.proc / "123"
        other.mkdir()
        (other / "comm").write_text("solana-validato")
        self.assertIn("Multiple validator PIDs", self.report())
        self.put("comm", "custom")
        self.assertNotIn("Warning", self.report("456"))
        self.assertIn("No visible validator", self.report("777"))
        with self.assertRaises(ValueError):
            self.report("../456")

    def test_ipc_paths_without_connecting(self):
        ipc = self.root / "validator"
        table = self.proc / "unix"
        header = "Num RefCount Protocol Flags Type St Inode Path\n"
        table.write_text(header)
        with patch.object(doctor, "IPC", ipc):
            self.assertIn("./arber init", " ".join(doctor.ipc_errors(table)))
            ipc.mkdir()
            (self.root / "bot").mkdir()
            self.assertEqual(len(list(doctor.ipc_errors(table))), 2)
            control = ipc / "control"
            for name in ("/tmp/sensitive", f"{ipc}/../sensitive"):
                control.write_text(name)
                errors = " ".join(doctor.ipc_errors(table))
                self.assertIn("ipc_control_path", errors)
                self.assertIn("upgrade", errors)
                self.assertNotIn("TMPDIR", errors)
                self.assertNotIn("sensitive", errors)
            control.write_text(str(ipc / "socket"))
            self.assertIn("previous bot", " ".join(doctor.ipc_errors(table)))
            for path in (ipc / "socket", ipc / "accounts.sock"):
                listener = socket.socket(socket.AF_UNIX)
                self.addCleanup(listener.close)
                listener.bind(str(path))
                listener.listen(1)
                listener.setblocking(False)
            with patch("socket.socket.connect", side_effect=AssertionError):
                table.write_text(header + f"0: 2 0 00000000 0001 03 22 {ipc}/accounts.sock\n")
                self.assertEqual(len(list(doctor.ipc_errors(table))), 2)
                table.write_text(header + f"0: 2 0 00010000 0005 01 23 {ipc}/socket\n"
                                 f"0: 2 0 00010000 0001 01 24 {ipc}/accounts.sock\n")
                self.assertEqual(list(doctor.ipc_errors(table)), [])
                table.unlink()
                with redirect_stderr(io.StringIO()) as warnings:
                    self.assertEqual(list(doctor.ipc_errors(table)), [])
                self.assertIn("Cannot verify Unix listeners", warnings.getvalue())

    @patch("arber_validator.http.client.HTTPConnection")
    def test_rpc_and_websocket_handshake(self, http):
        conn = http.return_value
        response = conn.getresponse.return_value.__enter__.return_value
        response.read.return_value = b'{"jsonrpc":"2.0","id":1,"result":"ok"}'
        response.status = 200
        self.assertTrue(doctor.rpc_healthy())
        http.assert_called_with("127.0.0.1", 8899, timeout=2)
        self.assertEqual(json.loads(conn.request.call_args[0][2])["method"], "getHealth")
        response.status = 101
        response.getheader.return_value = "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="
        with patch("arber_validator.os.urandom", return_value=b"the sample nonce"):
            self.assertTrue(doctor.websocket_ready())
        http.assert_called_with("127.0.0.1", 8900, timeout=2)
        response.getheader.return_value = "bad handshake"
        self.assertFalse(doctor.websocket_ready())
        self.assertEqual(conn.close.call_count, 3)

    @patch("arber_validator.http.client.HTTPConnection")
    def test_rpc_errors_and_unhealthy_node(self, http):
        response = http.return_value.getresponse.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b'{"error":{"code":-32005,"message":"sensitive"}}'
        errors = " ".join([*doctor.rpc_errors(), *doctor.websocket_errors()])
        self.assertIn("wait for catch-up", errors)
        self.assertIn("--full-rpc-api", errors)
        self.assertNotIn("sensitive", errors)
        http.side_effect = TimeoutError("sensitive")
        errors = " ".join([*doctor.rpc_errors(), *doctor.websocket_errors()])
        self.assertIn("--rpc-port 8899", errors)
        self.assertIn("8900", errors)
        self.assertNotIn("sensitive", errors)

    def test_each_probe_reports_failures_separately(self):
        output = io.StringIO()
        with patch.object(doctor, "uses_local_rpc", return_value=True), \
                patch.object(doctor, "rpc_healthy", return_value=False), \
                patch.object(doctor, "websocket_ready", return_value=True) as websocket, redirect_stdout(output):
            self.assertEqual(doctor.main("rpc"), 1)
            self.assertIn("wait for catch-up", output.getvalue())
            websocket.assert_not_called()
            self.assertEqual(doctor.main("websocket"), 0)
            websocket.assert_called_once()

    def test_legacy_config_never_probes_custom_hosts(self):
        custom = b'{"rpc":"http://sensitive","wss":"ws://sensitive"}'
        output = io.StringIO()
        with patch.object(Path, "is_file", return_value=True), patch.object(doctor, "read_file", return_value=custom), \
                patch.object(doctor, "inspect_process") as inspect, patch.object(doctor, "ipc_errors", return_value=[]), \
                patch.object(doctor, "rpc_errors") as rpc, patch.object(doctor, "websocket_errors") as ws, \
                redirect_stderr(output), redirect_stdout(output):
            self.assertEqual(doctor.main("launch"), 0)
            self.assertEqual(doctor.main("rpc"), 3)
            self.assertEqual(doctor.main("websocket"), 3)
        self.assertFalse(inspect.call_args[0][-1])
        rpc.assert_not_called()
        ws.assert_not_called()
        self.assertNotIn("sensitive", output.getvalue())
