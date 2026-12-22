"""CPU planning and write safety for ./arber init. No Docker daemon required."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import arber_setup as setup
from arber_cpu import cpu_list, topology


def mask(value):
    return cpu_list(value, "test mask", 1024)


def host(n, group_size):
    siblings = {i: {i % n, i % n + n} for i in range(2 * n)}
    cache = {i: (i % n) // group_size for i in siblings}
    return siblings, cache, set(siblings)


class PlanTests(unittest.TestCase):
    def test_unrestricted_validator_has_one_advisory_for_all_48_cpus(self):
        siblings, cache, online = host(24, 3)
        with patch.object(setup, "topology", return_value=(online, siblings, cache, [])), \
                patch.object(setup.os, "sched_getaffinity", create=True, return_value=online), \
                patch.object(setup, "read", return_value=""), \
                patch.object(setup, "validator_masks", return_value={"42": online}), \
                redirect_stdout(io.StringIO()) as output, \
                self.assertRaisesRegex(ValueError, "all 48 CPUs. Placement unchanged. See ./arber cpus"):
            setup.inspect_host()
        self.assertEqual(output.getvalue(), "")

    def test_setup_status_respects_terminal_and_no_color(self):
        for is_tty, env, color in ((True, {}, True), (False, {}, False), (True, {"NO_COLOR": "1"}, False),
                                  (True, {"TERM": "dumb"}, False)):
            output = io.StringIO()
            with patch.dict(os.environ, env, clear=True), redirect_stdout(output), \
                    patch.object(output, "isatty", return_value=is_tty):
                for label in ("OK", "WARNING", "ERROR"):
                    setup.status(label, "example")
            for label, code in (("OK", 32), ("WARNING", 33), ("ERROR", 31)):
                self.assertEqual(f"\033[{code}m{label}\033[0m" in output.getvalue(), color)

    def test_hot_workers_share_cache_and_update_core_is_exclusive(self):
        siblings, cache, online = host(16, 4)
        plan = setup.recommend(siblings, cache, online, {0, 1, 2, 3, 4, 5, 6})
        general, quotes = mask(plan[setup.APP]), mask(plan[setup.QUOTE])
        update = int(plan[setup.UPDATE])
        allowed = mask(plan[setup.ALLOWED])
        self.assertEqual(len(quotes), 8)
        self.assertEqual(len({cache[i] for i in quotes}), 1)
        self.assertEqual(plan[setup.WORKERS], "8")
        self.assertTrue(general.isdisjoint(quotes))
        self.assertTrue((general | quotes).isdisjoint(siblings[update]))
        self.assertEqual(allowed, general | quotes | {update})
        self.assertTrue(all(i % 16 >= 7 for i in allowed))
        self.assertEqual(plan, setup.recommend(siblings, cache, online, set(range(7))))

    def test_sparse_ids_host_limits_and_partial_siblings(self):
        siblings = {i: {i} for i in (0, 5, 9, 17, 61, 96, 1024)}
        siblings.update({4: {4, 14}, 14: {4, 14}})
        plan = setup.recommend(siblings, {}, set(siblings) - {14, 96}, {5})
        self.assertEqual(mask(plan[setup.ALLOWED]), {9, 17, 61})
        self.assertEqual(plan[setup.WORKERS], "1")

    def test_no_guessing_on_shared_or_undersized_hosts(self):
        siblings, cache, online = host(8, 4)
        for reserved in (online, set(range(6)), set(range(8, 16))):
            with self.assertRaisesRegex(ValueError, "at least three"):
                setup.recommend(siblings, cache, online, reserved)

    def test_all_threads_and_all_visible_validators_are_excluded(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for pid, name in (("9", "agave-validator"), ("14", "custom"),
                              ("19", "solana-validato"), ("20", "agave-validator")):
                proc = root / pid
                for tid, cpus in (("1", "1-2"), ("2", pid)):
                    thread = proc / "task" / tid
                    thread.mkdir(parents=True)
                    (thread / "status").write_text(f"Cpus_allowed_list:\t{cpus}\n")
                (proc / "comm").write_text(name)
            (root / "20/status").write_text("State:\tZ (zombie)\n")
            self.assertEqual(setup.validator_masks(root, "14"),
                             {"9": {1, 2, 9}, "14": {1, 2, 14}, "19": {1, 2, 19}})
            with self.assertRaisesRegex(ValueError, "No visible validator"):
                setup.validator_masks(root, "555")
            status = root / "9/task/2/status"
            status.write_text("")
            with self.assertRaisesRegex(ValueError, "Incomplete affinity"):
                setup.validator_masks(root, None)
            status.unlink()
            with self.assertRaisesRegex(ValueError, "Incomplete affinity"):
                setup.validator_masks(root, None)

    def test_system_and_installer_limits_exclude_whole_cores(self):
        siblings, cache, online = host(8, 4)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "isolated").write_text("10")
            (root / "nohz_full").write_text("3")
            with patch.object(setup, "SYS", root), \
                    patch.object(setup, "topology", return_value=(online, siblings, cache, [])), \
                    patch.object(setup.os, "sched_getaffinity", create=True, return_value=online - {12}), \
                    patch.object(setup, "validator_masks", return_value={"42": {8, 1}}):
                plan, _ = setup.inspect_host(show=False)
            self.assertEqual({cpu % 8 for cpu in mask(plan[setup.ALLOWED])}, {5, 6, 7})

    def test_strict_topology_rejects_missing_or_asymmetric_sibling_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "online").write_text("0,1")
            with self.assertRaisesRegex(ValueError, "SMT"):
                topology(root, strict=True)
            for i, raw in enumerate(("0,1", "1")):
                topo = root / f"cpu{i}/topology"
                topo.mkdir(parents=True)
                (topo / "thread_siblings_list").write_text(raw)
            with self.assertRaisesRegex(ValueError, "SMT"):
                topology(root, strict=True)


class ConfigureTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.node = Path(tmp.name)
        self.env = self.node / ".env"
        self.original = b"# existing comment\r\nARBER_MAX_POOLS=122\r\nSECRET=sensitive\r\n"
        self.env.write_bytes(self.original)
        (self.node / "compose.yaml").touch()
        self.image = "sha256:" + "a" * 64
        (self.node / ".image-id").write_text(self.image + "\n")
        self.plan = setup.recommend(*host(8, 4), {0})
        self.snapshot = self.plan, {"42": {0}}
        self.calls = []
        self.output = io.StringIO()
        for ctx in (patch.object(setup, "NODE", self.node), redirect_stdout(self.output),
                    patch.object(setup, "inspect_host", return_value=self.snapshot),
                    patch.object(setup, "docker", side_effect=self.docker)):
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)

    def docker(self, *args):
        self.calls.append(args)
        self.assertEqual(self.env.read_bytes(), self.original)
        if args[0] == "compose":
            self.assertNotEqual(Path(args[2]), self.env)
            self.assertIn("ARBER_RAYON_THREADS=", Path(args[2]).read_text())
            return json.dumps({"services": {"arber": {"cpuset": self.plan[setup.ALLOWED],
                               "environment": self.plan, "image": "arber:1.2.3"}}})
        if args[0] == "image":
            return self.image
        self.assertEqual(args[0], "run")
        self.assertIn("--cpuset-cpus", args)
        self.assertEqual(args[args.index("--network") + 1], "none")
        self.assertIn(self.image, args)
        self.assertNotIn("--mount", args)
        self.assertNotIn("42", args)
        return ""

    def test_approved_save_verified_backed_up_and_idempotent(self):
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="yes"):
            setup.configure(False)
        saved = self.env.read_bytes()
        self.assertTrue(saved.startswith(self.original))
        self.assertEqual(self.env.stat().st_mode & 0o777, 0o600)
        for key in setup.KEYS:
            self.assertEqual(saved.count((key + "=").encode()), 1)
        backup, = self.node.glob(".env.before-cpu-*")
        self.assertEqual(backup.read_bytes(), self.original)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        setup.configure(False)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(saved, self.env.read_bytes())
        self.assertNotIn("sensitive", self.output.getvalue())

    def test_declined_or_unattended_preserves_custom_settings(self):
        old = self.original + b"ARBER_APP_CPUS=1-3\n"
        self.env.write_bytes(old)
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="no"):
            self.assertEqual(setup.configure(False), 0)
        with patch("sys.stdin.isatty", return_value=False):
            for yes in (True, False):
                self.assertEqual(setup.configure(yes), 2)
        self.assertEqual(self.env.read_bytes(), old)
        self.assertFalse(self.calls)

    def test_reject_duplicate_and_nonliteral_cpu_values(self):
        for raw in ("ARBER_APP_CPUS=1\nARBER_APP_CPUS=2", "export ARBER_APP_CPUS=2",
                    "ARBER_APP_CPUS=" + "$OTHER", "ARBER_APP_CPUS: 4"):
            with self.assertRaises(ValueError):
                setup.update_env(raw, self.plan)

    def test_unattended_approval_never_overwrites_or_prompts_for_custom_pins(self):
        original = self.original + b"ARBER_PIN_UPDATE_THREAD=3\n"
        self.env.write_bytes(original)
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input") as prompt:
            self.assertEqual(setup.configure(True), 2)
            prompt.assert_not_called()
        self.assertEqual(self.env.read_bytes(), original)
        self.assertFalse(self.calls)

    def test_custom_rayon_worker_count_is_not_silently_overridden(self):
        original = self.original + b"RAYON_NUM_THREADS=7\n"
        self.env.write_bytes(original)
        with self.assertRaisesRegex(ValueError, "RAYON_NUM_THREADS"):
            setup.configure(True)
        self.assertEqual(self.env.read_bytes(), original)
        self.assertFalse(self.calls)

    def test_refused_probe_image_drift_or_changed_host_never_writes(self):
        with patch.object(setup, "docker", side_effect=RuntimeError("refused")):
            with self.assertRaisesRegex(RuntimeError, "refused"):
                setup.configure(True)
        (self.node / ".image-id").write_text("changed")
        with self.assertRaisesRegex(RuntimeError, "identity"):
            setup.configure(True)
        (self.node / ".image-id").write_text(self.image)
        with patch.object(setup, "inspect_host", side_effect=[self.snapshot, (self.plan, {"42": {3}})]):
            with self.assertRaisesRegex(RuntimeError, "changed"):
                setup.configure(True)
        self.assertEqual(self.env.read_bytes(), self.original)
        self.assertFalse(list(self.node.glob(".env.before-cpu-*")))
