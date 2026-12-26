import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import simulator


class SimulatorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state = Path(self.temporary.name) / "state.json"

    def test_resolve_creates_a_supported_device_and_cleanup_deletes_only_that_device(self):
        runtime = {
            "identifier": "com.apple.CoreSimulator.SimRuntime.iOS-18-6",
            "version": "18.6", "isAvailable": True,
            "supportedDeviceTypes": [{
                "productFamily": "iPhone", "identifier": "supported-iphone",
                "name": "Supported iPhone",
            }],
        }
        runtimes = [
            runtime,
            dict(runtime, identifier="com.apple.CoreSimulator.SimRuntime.iOS-26-5", version="26.5"),
            dict(runtime, identifier="com.apple.CoreSimulator.SimRuntime.iOS-18-7", version="18.7", isAvailable=False),
        ]
        for index, templates in enumerate((None, "", "/prepared/templates.json")):
            environment = Path(self.temporary.name) / f"environment-{index}"
            with self.subTest(templates=templates), patch.dict(os.environ, GITHUB_ENV=str(environment)):
                if templates is None:
                    os.environ.pop("XCODE_RUNNER_SIMULATOR_TEMPLATES", None)
                else:
                    os.environ["XCODE_RUNNER_SIMULATOR_TEMPLATES"] = templates
                with patch.object(simulator, "installed_runtimes", return_value=runtimes), \
                     patch.object(simulator.subprocess, "check_output", return_value="created-device\n") as command:
                    simulator.resolve(self.state, "18")
                prefix = (["/Applications/XcodeHomeRunner.app/Contents/Helpers/xcode-runner", "pool", "create-simulator"]
                          if templates else ["xcrun", "simctl", "create"])
                command.assert_called_once_with(prefix + ["WKViewportCoordinator CI", "supported-iphone", runtime["identifier"]],
                                                text=True)
                self.assertIn("SIMULATOR_UDID=created-device", environment.read_text())
                with patch.object(simulator, "simctl") as command:
                    simulator.prepare(self.state, "platform=iOS Simulator,id=created-device", preboot=False)
                    simulator.cleanup(self.state)
                command.assert_called_once_with("delete", "created-device")
                self.assertFalse(self.state.exists())

    def test_preparation_starts_the_selected_device_without_creating_or_waiting(self):
        with patch.object(simulator, "simctl") as command:
            simulator.prepare(self.state, "platform=iOS Simulator,id=existing", preboot=True)
        command.assert_called_once_with("boot", "existing")
        self.assertEqual(json.loads(self.state.read_text()), {"udid": "existing"})
        with patch.object(simulator, "simctl") as command:
            simulator.cleanup(self.state)
        command.assert_called_once_with("shutdown", "existing")
        self.assertFalse(self.state.exists())

    def test_deferred_startup_records_the_selected_device_for_cleanup_without_booting(self):
        with patch.object(simulator, "simctl") as command:
            simulator.prepare(self.state, "platform=iOS Simulator,id=existing", preboot=False)
        command.assert_not_called()
        self.assertEqual(json.loads(self.state.read_text()), {"udid": "existing"})
        with patch.object(simulator, "simctl") as command:
            simulator.cleanup(self.state)
        command.assert_called_once_with("shutdown", "existing")
        self.assertFalse(self.state.exists())

    def test_boot_failure_keeps_the_selected_identifier_for_cleanup(self):
        with patch.object(simulator, "simctl", side_effect=subprocess.CalledProcessError(1, "boot")):
            with self.assertRaises(subprocess.CalledProcessError):
                simulator.prepare(self.state, "platform=iOS Simulator,id=existing", preboot=True)
        with patch.object(simulator, "simctl") as command:
            simulator.cleanup(self.state)
        command.assert_called_once_with("shutdown", "existing")

    def test_cleanup_without_preparation_does_not_touch_existing_devices(self):
        with patch.object(simulator, "simctl") as command:
            simulator.cleanup(self.state)
        command.assert_not_called()

    def test_cleanup_failure_is_reported_and_keeps_the_selected_identifier(self):
        self.state.write_text(json.dumps({"udid": "owned"}))
        with patch.object(simulator, "simctl", side_effect=subprocess.CalledProcessError(1, "shutdown")):
            with self.assertRaises(subprocess.CalledProcessError):
                simulator.cleanup(self.state)
        self.assertTrue(self.state.exists())

    def test_explicit_state_cleanup_keeps_other_runtime_ownership(self):
        other = self.state.with_name("other-runtime.json")
        self.state.write_text(json.dumps({"udid": "owned-18", "created": True}))
        other.write_text(json.dumps({"udid": "owned-26", "created": True}))
        with patch.object(sys, "argv", ["simulator.py", "cleanup", "--state", str(self.state)]):
            with patch.object(simulator, "simctl") as command:
                simulator.main()
        command.assert_called_once_with("delete", "owned-18")
        self.assertFalse(self.state.exists())
        self.assertEqual(json.loads(other.read_text()), {"udid": "owned-26", "created": True})

    def test_action_output_survives_failure(self):
        fake_bin = Path(self.temporary.name) / "bin"
        fake_bin.mkdir()
        fake_xcrun = fake_bin / "xcrun"
        fake_xcrun.write_text("#!/bin/sh\nprintf 'Simulator startup failed\\n'\nexit 7\n")
        fake_xcrun.chmod(0o755)
        result = subprocess.run(
            [sys.executable, "-c", "import simulator; simulator.simctl('boot', 'existing')"],
            cwd=Path(__file__).resolve().parent,
            env=dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ["PATH"]),
            capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Simulator startup failed", result.stdout)
        self.assertIn("CalledProcessError", result.stderr)
