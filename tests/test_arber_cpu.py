"""CPU planning tests for the Docker operator helper. No running validator needed."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import arber_cpu as cpu


class CpuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.log = io.StringIO()
        stderr = redirect_stderr(self.log)
        stderr.__enter__()
        self.addCleanup(stderr.__exit__, None, None, None)

    def put(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def check(self, allowed="", validator=None, liquidation=None, **env):
        return cpu.placement(
            {"cpuset": allowed, "environment": env}, liquidation or {},
            {0, 1, 2, 4, 5, 6}, {0: {0, 4}, 4: {0, 4}},
            {0: "0,4", 1: "1,5"}, validator or set(),
        )

    def test_sparse_topology_and_unknown_die(self):
        self.put("online", "0,4,8")
        for n in (0, 4):
            self.put(f"cpu{n}/topology/thread_siblings_list", "0,4")
        self.put("cpu0/cache/index2/level", "3")
        self.put("cpu0/cache/index2/shared_cpu_list", "0,4")
        online, siblings, cache, rows = cpu.topology(self.root)
        self.assertEqual(online, {0, 4, 8})
        self.assertEqual(siblings[4], {0, 4})
        self.assertEqual(cache[4], "0,4")
        self.assertEqual(rows, [["?", "?", "?", "0,4", "0,4"], ["?", "?", "?", "8", "?"]])

    def test_all_validator_threads_and_explicit_pid(self):
        self.put("11/comm", "agave-validator\n")
        self.put("11/task/11/status", "Cpus_allowed_list:\t0-1\n")
        self.put("11/task/12/status", "Cpus_allowed_list:\t4\n")
        self.put("22/comm", "custom")
        self.put("22/task/22/status", "Cpus_allowed_list:\t6\n")
        self.assertEqual(cpu.validator_cpus(self.root, None), {0, 1, 4})
        self.assertEqual(cpu.validator_cpus(self.root, "22"), {6})
        self.assertFalse(cpu.validator_cpus(self.root, "999"))
        self.assertIn("Overlap unknown", self.log.getvalue())

    def test_defaults_and_workers_outside_initial_taskset(self):
        self.assertEqual(self.check(), "")
        mask = self.check("4-5,0-2", ARBER_APP_CPUS="0,4", ARBER_QUOTE_CPUS="1, 5",
                          ARBER_PIN_UPDATE_THREAD="2")
        self.assertEqual(mask, "0-2,4-5")
        self.assertNotIn("Warning:", self.log.getvalue())

    def test_doctor_only_adds_explanations_to_the_doctor_mask(self):
        online = set(range(6))
        data = online, {i: {i} for i in online}, {i: "0-5" for i in online}, []
        service = {"cpuset": "1-5", "environment": {
            "ARBER_APP_CPUS": "1-2", "ARBER_QUOTE_CPUS": "3-4", "ARBER_PIN_UPDATE_THREAD": "5",
            "UNRELATED": "sensitive",
        }}
        config = json.dumps({"services": {"arber": service}})
        for mode, validator, expected in (("check", {1}, 0), ("doctor", {0}, 0), ("doctor", {1}, 3)):
            output = io.StringIO()
            with patch("sys.platform", "linux"), patch("sys.argv", ["arber_cpu.py", mode, "--configured"]), \
                    patch("sys.stdin", io.StringIO(config)), patch.object(cpu, "topology", return_value=data), \
                    patch.object(cpu, "validator_cpus", return_value=validator), patch.object(Path, "is_file", return_value=False), \
                    redirect_stdout(output):
                self.assertEqual(cpu.main(), expected)
            lines = output.getvalue().splitlines()
            self.assertEqual(lines[0], "1-5")
            self.assertNotIn("sensitive", output.getvalue())
            if mode == "doctor":
                self.assertIn("Quote workers 3-4", lines[1])
                self.assertEqual("share logical CPUs" in output.getvalue(), expected == 3)
            else:
                self.assertEqual(len(lines), 1)

    def test_doctor_distinguishes_missing_topology_from_fixable_overlap(self):
        data = {0, 1}, {0: {0}, 1: {1}}, {}, []
        config = json.dumps({"services": {"arber": {"cpuset": "1"}}})
        for validator, expected in (({0}, 4), ({1}, 3)):
            with patch("sys.platform", "linux"), patch("sys.argv", ["arber_cpu.py", "doctor", "--configured"]), \
                    patch("sys.stdin", io.StringIO(config)), patch.object(cpu, "topology", return_value=data), \
                    patch.object(cpu, "validator_cpus", return_value=validator), patch.object(Path, "is_file", return_value=False), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(cpu.main(), expected)

    def test_worker_mask_limit_and_liquidation_pins(self):
        with self.assertRaisesRegex(ValueError, "0-1023"):
            self.check(ARBER_QUOTE_CPUS="1024")
        liquidation = {"pin_core": 2, "jupiter_lend": {"enabled": True, "cpu_ids": [5]}}
        self.assertEqual(self.check(liquidation=liquidation, ARBER_APP_CPUS="0"), "0,2,5")
        with self.assertRaisesRegex(ValueError, "outside ARBER_ALLOWED_CPUS"):
            self.check("0-2", liquidation=liquidation)
        liquidation["jupiter_lend"]["enabled"] = False
        self.assertEqual(self.check("0-2", liquidation=liquidation), "0-2")

    def test_bad_assignments(self):
        for settings in [
            {"ARBER_APP_CPUS": "2-1"}, {"ARBER_QUOTE_CPUS": "1,,2"},
            {"ARBER_QUOTE_CPUS": "3"}, {"ARBER_QUOTE_CPUS": ""},
            {"ARBER_PIN_UPDATE_THREAD": "1,2"}, {"ARBER_PIN_UPDATE_THREAD": "1-1"},
            {"ARBER_QUOTE_CPUS": "0-999999"}, {"ARBER_APP_CPUS": "4"},
            {"ARBER_PIN_UPDATE_THREAD": "4"}, {"ARBER_QUOTE_CPUS": "4-5"},
            {"liquidation": {"pin_core": 4}},
        ]:
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                self.check("0-2", **settings)
        with self.assertRaises(ValueError):
            self.check("0-3")

    def test_collisions_warn_without_changing_assignments(self):
        self.assertEqual(self.check("0-2", validator={4, 2}, ARBER_APP_CPUS="2",
                                    ARBER_QUOTE_CPUS="0-1", ARBER_PIN_UPDATE_THREAD="1"), "0-2")
        log = self.log.getvalue()
        self.assertIn("SMT siblings in validator", log)
        self.assertIn("validator can share logical CPUs 2", log)
        self.assertIn("ARBER_PIN_UPDATE_THREAD can share logical CPUs 1", log)
        self.assertIn("multiple L3 groups", log)
