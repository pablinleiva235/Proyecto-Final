import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PyQt5.QtCore import QCoreApplication

from logic.shutdown_sequence import ShutdownSequence
from logic.vent_sequence import VentSequence, VentState
from services import shutdown_log as shutdown_log_module


class ShutdownHardware:
    def __init__(self, atm_active, disable_driver_after_shutdown=False):
        self.states = {
            "DRIVER_ENABLE": True,
            "FILAMENT_ENABLE": True,
            "ATM_SWITCH": atm_active,
            "VENT_VALVE_CONTROL": False,
        }
        self.disable_driver_after_shutdown = disable_driver_after_shutdown
        self.safe_state_calls = 0
        self.operations = []

    def digital_read(self, name):
        self.operations.append(("read", name))
        return self.states[name]

    def digital_set(self, name, active):
        self.operations.append(("set", name, active))
        self.states[name] = active

    def shutdown_state(
        self,
        result_callback=None,
        preserve_driver_enabled=False,
        preserve_filament_enabled=False,
    ):
        self.safe_state_calls += 1
        self.operations.append(("safe_state", self.safe_state_calls))
        self.states["VENT_VALVE_CONTROL"] = False
        if preserve_driver_enabled:
            self.states["DRIVER_ENABLE"] = True
        if preserve_filament_enabled:
            self.states["FILAMENT_ENABLE"] = True
        if self.disable_driver_after_shutdown and self.safe_state_calls == 1:
            self.states["DRIVER_ENABLE"] = False
        if result_callback:
            result_callback("TEST_OUTPUT", True, "lectura simulada=0")
        return []


class NoOpSequence:
    def shutdown(self):
        pass


class ShutdownSequenceVentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def _create_sequence(self, hardware, preserve_driver_enabled=False):
        vent = VentSequence(hardware)
        sequence = ShutdownSequence(
            hardware=hardware,
            soft_vacuum_sequence=NoOpSequence(),
            main_vacuum_sequence=NoOpSequence(),
            vent_sequence=vent,
            preserve_driver_enabled=preserve_driver_enabled,
        )
        completed = []
        errors = []
        sequence.sequence_completed.connect(lambda: completed.append(True))
        sequence.sequence_error.connect(errors.append)
        return sequence, vent, completed, errors

    def _start_with_log(self, sequence, directory):
        log_path = Path(directory) / "shutdown_1.log"
        with patch.object(shutdown_log_module, "SHUTDOWN_LOG_PATH", log_path):
            sequence.start()
        return log_path

    def test_vacuum_starts_vent_and_waits_for_atmosphere(self):
        hardware = ShutdownHardware(atm_active=False)
        sequence, vent, completed, errors = self._create_sequence(hardware)

        with TemporaryDirectory() as directory:
            log_path = self._start_with_log(sequence, directory)
            self.assertEqual(vent.state, VentState.RUNNING)
            self.assertEqual(completed, [])
            self.assertEqual(hardware.safe_state_calls, 1)
            vent.vent_completed.emit()
            self.assertEqual(completed, [True])
            self.assertEqual(hardware.safe_state_calls, 2)
            log_content = log_path.read_text(encoding="utf-8")

        self.assertEqual(errors, [])
        self.assertIn("Lectura ATM_SWITCH: OK", log_content)
        self.assertIn("Estado seguro global posterior al venteo", log_content)

    def test_driver_is_reenabled_if_inactive_when_vent_is_needed(self):
        hardware = ShutdownHardware(
            atm_active=False,
            disable_driver_after_shutdown=True,
        )
        sequence, vent, completed, errors = self._create_sequence(hardware)

        with TemporaryDirectory() as directory:
            log_path = self._start_with_log(sequence, directory)
            self.assertTrue(hardware.states["DRIVER_ENABLE"])
            self.assertEqual(vent.state, VentState.RUNNING)
            vent.vent_completed.emit()
            log_content = log_path.read_text(encoding="utf-8")

        self.assertEqual(completed, [True])
        self.assertEqual(errors, [])
        self.assertIn("DRIVER_ENABLE para venteo: OK", log_content)

    def test_atmospheric_chamber_does_not_start_vent(self):
        hardware = ShutdownHardware(atm_active=True)
        sequence, vent, completed, errors = self._create_sequence(hardware)

        with TemporaryDirectory() as directory:
            log_path = self._start_with_log(sequence, directory)
            log_content = log_path.read_text(encoding="utf-8")

        self.assertEqual(vent.state, VentState.IDLE)
        self.assertEqual(completed, [True])
        self.assertEqual(hardware.safe_state_calls, 1)
        self.assertEqual(errors, [])
        self.assertIn("no se requiere venteo", log_content)

    def test_maintenance_shutdown_preserves_driver_when_no_vent_is_needed(self):
        hardware = ShutdownHardware(atm_active=True)
        sequence, vent, completed, errors = self._create_sequence(
            hardware,
            preserve_driver_enabled=True,
        )

        with TemporaryDirectory() as directory:
            self._start_with_log(sequence, directory)

        self.assertTrue(hardware.states["DRIVER_ENABLE"])
        self.assertEqual(vent.state, VentState.IDLE)
        self.assertEqual(completed, [True])
        self.assertEqual(errors, [])

    def test_driver_enable_failure_skips_vent_and_completes_with_error(self):
        hardware = ShutdownHardware(
            atm_active=False,
            disable_driver_after_shutdown=True,
        )
        original_set = hardware.digital_set

        def fail_driver_enable(name, active):
            if name == "DRIVER_ENABLE" and active and hardware.safe_state_calls:
                raise RuntimeError("driver fault")
            original_set(name, active)

        hardware.digital_set = fail_driver_enable
        sequence, vent, completed, errors = self._create_sequence(hardware)

        with TemporaryDirectory() as directory:
            log_path = self._start_with_log(sequence, directory)
            log_content = log_path.read_text(encoding="utf-8")

        self.assertEqual(vent.state, VentState.IDLE)
        self.assertEqual(completed, [True])
        self.assertTrue(any("DRIVER_ENABLE" in error for error in errors))
        self.assertIn("DRIVER_ENABLE para venteo: ERROR", log_content)


if __name__ == "__main__":
    unittest.main()
