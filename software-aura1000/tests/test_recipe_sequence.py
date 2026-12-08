import csv
import unittest
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from PyQt5.QtCore import QObject, pyqtSignal
from PyQt5.QtWidgets import QApplication

from controllers.throttle_controller import ThrottleController
from controllers.mfc_controller import MFCController
from logic.door_sequence import DoorState
from logic.main_vacuum_sequence import MainVacuumState
from logic.recipe_sequence import RecipeSequence, RecipeState
from logic.soft_vacuum_sequence import SoftVacuumState
from logic.vent_sequence import VentState
from gui.maintainer_screen import MaintainerScreen
from services.recipe_service import Recipe
from services.recipe_log import RecipeDataLog, RecipeLog
from tests.mockScripts.mock_hardware import MockHardware


class Door:
    def __init__(self):
        self.state = DoorState.CLOSED

    def open(self):
        self.state = DoorState.OPEN

    def close(self):
        self.state = DoorState.CLOSED


class Vacuum:
    def __init__(self, idle, running):
        self.state = idle
        self._idle = idle
        self._running = running

    def start(self):
        self.state = self._running

    def stop(self):
        self.state = self._idle


class Vent:
    def __init__(self):
        self.state = VentState.IDLE
        self.start_calls = 0

    def start(self):
        self.start_calls += 1
        self.state = getattr(self, "start_state", VentState.RUNNING)

    def stop(self):
        self.state = VentState.IDLE


class Mfc:
    def __init__(self):
        self.calls = []
        self.confirmation_mode = False

    def set_flow(self, name, value):
        self.calls.append(("flow", name, value))

    def set_valve(self, name, opened):
        self.calls.append(("valve", name, opened))

    def output_offset(self, name, flow=None):
        return MFCController._CONFIG[name]["offset"]

    def flow_to_voltage(self, name, value, offset=None):
        return MFCController.flow_to_voltage(name, value, offset=offset)

    def shutdown(self):
        self.calls.append(("shutdown",))

    def set_flow_confirmation_mode(self, enabled):
        self.confirmation_mode = bool(enabled)


class Pressure:
    is_active = False

    def start(self, value, **_kwargs):
        self.target = value
        self.is_active = True

    def stop(self, return_to_rest=True):
        self.is_active = False


class Temperature:
    is_active = False

    def start(self, value):
        self.target = value
        self.is_active = True

    def stop(self):
        self.is_active = False


class Process:
    def __init__(self):
        self.plasma_active = False

    def set_plasma(self, enabled):
        self.plasma_active = enabled

    def stop_all(self):
        self.plasma_active = False


class Throttle(QObject):
    safety_return_finished = pyqtSignal(bool, str)

    def __init__(self):
        super().__init__()
        self.position_steps = 400.0
        self.return_calls = 0
        self.open_calls = 0
        self.complete_return_automatically = False
        self.return_start_error = None
        self._returning_to_rest = False

    @property
    def is_at_rest_position(self):
        return self.position_steps == 400.0

    @property
    def is_returning_to_rest(self):
        return self._returning_to_rest

    def return_to_rest_for_safety(self, can_operate=None):
        self.return_calls += 1
        if self.return_start_error is not None:
            raise self.return_start_error
        if can_operate is not None and not can_operate():
            raise RuntimeError("interlocks de retorno no confirmados")
        if self.complete_return_automatically:
            self.position_steps = 400.0
            self.safety_return_finished.emit(True, "La throttle llegó a reposo.")
            return False
        self._returning_to_rest = True
        return True

    def return_to_open_for_safety(self):
        self.open_calls += 1
        self.position_steps = 0.0
        self.safety_return_finished.emit(True, "La throttle llegó al límite totalmente abierto.")
        return False

    def complete_return(self, success=True):
        self._returning_to_rest = False
        if success:
            self.position_steps = 400.0
        self.safety_return_finished.emit(
            success,
            "La throttle llegó a reposo." if success else "No se alcanzó reposo.",
        )


class RecipeSequenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.tempdir = TemporaryDirectory()
        self.log_path = Path(self.tempdir.name) / "recipe.log"
        self.data_log_path = Path(self.tempdir.name) / "recipe_data.csv"
        self.door = Door()
        self.soft = Vacuum(SoftVacuumState.IDLE, SoftVacuumState.RUNNING)
        self.main = Vacuum(MainVacuumState.IDLE, MainVacuumState.RUNNING)
        self.vent = Vent()
        self.mfc = Mfc()
        self.pressure = Pressure()
        self.temperature = Temperature()
        self.process = Process()
        self.throttle = Throttle()
        self.digital_states = {
            "DOOR_OPEN": False,
            "DOOR_CLOSE": True,
            "DRIVER_ENABLE": True,
        }
        self.digital_set_calls = []
        self.sequence = RecipeSequence(
            self.door, self.soft, self.main, self.vent, self.mfc,
            self.pressure, self.temperature, self.process,
            digital_state_getter=lambda name: self.digital_states.get(name),
            recipe_log_factory=lambda: RecipeLog(self.log_path),
            recipe_data_log_factory=lambda: RecipeDataLog(self.data_log_path),
            digital_state_setter=self._digital_set,
            digital_hardware_reader=lambda name: self.digital_states.get(name),
            throttle_controller=self.throttle,
        )
        self.recipe = Recipe("test", "test", 2, 0.2, 1, 1.5, 150)

    def _digital_set(self, name, active):
        self.digital_set_calls.append((name, active))
        self.digital_states[name] = active

    def _confirm_recipe_mfc_flows(self):
        clock = iter((0.0, 0.83, 1.91, 3.07, 3.2, 4.01, 5.22, 6.3))
        with patch("logic.recipe_sequence.time.monotonic", side_effect=lambda: next(clock)):
            for value in (self.recipe.o2_flow,) * 4:
                self.sequence.update_analog("MFC1_FLOW", value)
            for value in (self.recipe.n2_flow,) * 4:
                self.sequence.update_analog("MFC2_FLOW", value)

    def _advance_vacuum_startup_timers(self):
        self.sequence._door_closed_stable_timer.stop()
        self.sequence._door_closed_stable_timer.timeout.emit()
        self.sequence._soft_vacuum_stabilization_timer.stop()
        self.sequence._soft_vacuum_stabilization_timer.timeout.emit()

    def _finish_with_door_open(self):
        if hasattr(self.sequence.throttle, "_position_steps"):
            self.sequence.throttle._position_steps = 400.0
        else:
            self.sequence.throttle.position_steps = 400.0
        self.door.state = DoorState.CLOSED
        self.sequence.vent_completed()
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_WAFER_REMOVAL)
        self.sequence.confirm_wafer_removed(False)

    def test_recipe_logs_digital_transitions_and_unknown_readings(self):
        self.assertTrue(self.sequence.start(self.recipe))
        self.sequence.digital_sampled("RF_ON_CMD", True)
        self.sequence.digital_sampled("PLASMA_FAIL", False)
        self.sequence.digital_error("PLASMA_FAIL", "lectura no disponible")
        self.assertTrue(self.sequence._record_process_sample())

        log_text = self.log_path.read_text(encoding="utf-8")
        self.assertIn("Digitales: DRIVER_ENABLE=ACTIVO", log_text)
        self.assertIn("Cambio de estado digital: RF_ON_CMD=ACTIVO", log_text)
        self.assertIn("PLASMA_FAIL=NO DISPONIBLE", log_text)
        self.assertIn("ERROR DE LECTURA DIGITAL: PLASMA_FAIL", log_text)

        with self.data_log_path.open(encoding="utf-8", newline="") as data_file:
            rows = list(csv.DictReader(data_file))
        self.assertEqual(rows[-1]["RF_ON_CMD"], "ACTIVO")
        self.assertEqual(rows[-1]["PLASMA_FAIL"], "")
        self.sequence._finish(False, "Fin de prueba.")

    def test_start_with_door_already_open_skips_open_command_and_requests_wafer(self):
        self.door.state = DoorState.OPEN
        self.digital_states.update({"DOOR_OPEN": True, "DOOR_CLOSE": False})
        confirmations = []
        self.sequence.wafer_confirmation_requested.connect(
            lambda: confirmations.append(True)
        )

        self.assertTrue(self.sequence.start(self.recipe))
        self.assertEqual(confirmations, [True])
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_WAFER)
        self.assertEqual(self.door.state, DoorState.OPEN)
        log_text = self.log_path.read_text(encoding="utf-8")
        self.assertIn("Puerta ya abierta al iniciar", log_text)
        self.assertNotIn("ACCION: Abrir puerta para cargar la oblea", log_text)

        self.sequence.confirm_wafer_loaded(True)
        self.assertEqual(self.door.state, DoorState.CLOSED)
        self.sequence._finish(False, "Fin de prueba.")

    def test_start_with_open_door_rejects_disagreeing_digital_inputs(self):
        self.door.state = DoorState.OPEN
        self.digital_states.update({"DOOR_OPEN": False, "DOOR_CLOSE": True})
        errors = []
        self.sequence.error_raised.connect(errors.append)

        self.assertFalse(self.sequence.start(self.recipe))
        self.assertIn("no confirman la puerta abierta", errors[-1])
        self.assertEqual(self.sequence.state, RecipeState.IDLE)

    def _start_recipe_venting(self):
        self.sequence.start(self.recipe)
        self.door.state = DoorState.CLOSED
        self.digital_states.update({"DOOR_OPEN": False, "DOOR_CLOSE": True})
        self.sequence._set_state(RecipeState.VENTING)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_recipe_waits_for_throttle_rest_before_opening_door_after_vent(self):
        self.throttle.position_steps = 250.0
        self.throttle.complete_return_automatically = False
        self._start_recipe_venting()

        self.sequence.vent_completed()

        self.assertEqual(self.throttle.return_calls, 1)
        self.assertEqual(self.sequence.state, RecipeState.POSITIONING_THROTTLE_AFTER_VENT)
        self.assertEqual(self.door.state, DoorState.CLOSED)
        self.sequence.stop()
        self.assertEqual(self.sequence.state, RecipeState.POSITIONING_THROTTLE_AFTER_VENT)

        self.throttle.complete_return(success=True)

        self.assertEqual(self.throttle.position_steps, 400.0)
        self.assertEqual(self.door.state, DoorState.OPEN)
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_WAFER_REMOVAL)
        self.assertIn("Retorno de throttle a reposo después del venteo: OK", self.log_path.read_text(encoding="utf-8"))
        self.assertTrue(self.sequence.consume_throttle_return_notice_suppression())
        self.sequence.stop()

    def test_recipe_logs_failed_throttle_return_and_continues_without_error(self):
        self.throttle.position_steps = 250.0
        self.throttle.complete_return_automatically = False
        errors = []
        self.sequence.error_raised.connect(errors.append)
        self._start_recipe_venting()

        self.sequence.vent_completed()
        self.throttle.complete_return(success=False)

        self.assertEqual(self.door.state, DoorState.OPEN)
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_WAFER_REMOVAL)
        self.assertEqual(errors, [])
        self.assertIn("Retorno de throttle a reposo después del venteo: ERROR", self.log_path.read_text(encoding="utf-8"))
        self.assertTrue(self.sequence.consume_throttle_return_notice_suppression())
        self.sequence.stop()

    def test_recipe_continues_if_throttle_return_cannot_start(self):
        self.throttle.position_steps = 250.0
        self.throttle.return_start_error = RuntimeError("driver sin confirmar")
        self._start_recipe_venting()

        self.sequence.vent_completed()

        self.assertEqual(self.door.state, DoorState.OPEN)
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_WAFER_REMOVAL)
        self.assertIn("Retorno de throttle a reposo después del venteo: ERROR", self.log_path.read_text(encoding="utf-8"))
        self.sequence.stop()

    def test_recipe_skips_throttle_return_when_already_at_rest(self):
        self._start_recipe_venting()

        self.sequence.vent_completed()

        self.assertEqual(self.throttle.return_calls, 0)
        self.assertEqual(self.door.state, DoorState.OPEN)
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_WAFER_REMOVAL)
        self.sequence.stop()

    def test_recipe_waits_for_base_pressure_and_eop_below_two_volts(self):
        rf_finished = []
        self.sequence.rf_finished.connect(lambda: rf_finished.append(True))
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.assertEqual(self.sequence.state, RecipeState.PUMPING_TO_BASE)

        self.sequence.update_analog("BARATRON", 1.0)
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_MFC_FLOWS)
        clock = iter(range(12))
        with patch("logic.recipe_sequence.time.monotonic", side_effect=lambda: next(clock)):
            for value in (self.recipe.o2_flow * 1.5,) * 4:
                self.sequence.update_analog("MFC1_FLOW", value)
            self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_MFC_FLOWS)
            for value in (self.recipe.o2_flow * 1.25,) * 4:
                self.sequence.update_analog("MFC1_FLOW", value)
            self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_MFC_FLOWS)
            for value in (self.recipe.n2_flow * 0.75,) * 4:
                self.sequence.update_analog("MFC2_FLOW", value)
        self.assertEqual(self.sequence.state, RecipeState.CONTROLLING_PRESSURE)
        self.sequence.pressure_reached(1.5)
        self.assertEqual(self.temperature.target, 150)
        self.sequence.temperature_reached(150)
        self.sequence.update_analog("EOP", 0.0)
        self.assertEqual(self.sequence.state, RecipeState.RUNNING_PLASMA)
        self.sequence.update_analog("EOP", 1.99)
        self.assertEqual(self.sequence.state, RecipeState.RUNNING_PLASMA)
        self.sequence.update_analog("EOP", 8.0)
        self.assertFalse(self.sequence._eop_armed)
        self.assertEqual(self.sequence.state, RecipeState.RUNNING_PLASMA)
        self.sequence.update_analog("EOP", 8.01)
        self.assertTrue(self.sequence._eop_armed)
        self.sequence.update_analog("EOP", 2.0)
        self.assertEqual(self.sequence.state, RecipeState.RUNNING_PLASMA)
        contents = self.log_path.read_text(encoding="utf-8")
        self.assertIn("Consigna de temperatura alcanzada: 150 C", contents)
        self.assertIn("ACCION: Activar RF/plasma", contents)
        self.assertIn("Estado de receta: running_plasma", contents)
        self.sequence.update_analog("EOP", 1.99)

        self.assertEqual(rf_finished, [True])
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        reason_index = next(i for i, line in enumerate(lines) if "INICIO DE DETENCION" in line)
        stopping_index = next(i for i, line in enumerate(lines) if "Estado de receta: stopping_process" in line)
        self.assertIn("origen=Corte por EOP", lines[reason_index])
        self.assertLess(reason_index, stopping_index)

        self.assertEqual(self.sequence.state, RecipeState.VENTING)
        self.assertFalse(self.sequence._rf_timer.isActive())
        self.assertFalse(self.process.plasma_active)

        self.assertEqual(self.main.state, MainVacuumState.IDLE)
        self.assertEqual(self.soft.state, SoftVacuumState.IDLE)
        self.throttle.position_steps = 400.0
        self.sequence.vent_completed()
        self.assertEqual(self.door.state, DoorState.OPEN)
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_WAFER_REMOVAL)
        self.assertTrue(self.sequence.is_active)
        self.digital_states.update({"DOOR_OPEN": True, "DOOR_CLOSE": False})
        self.sequence.confirm_wafer_removed(True)
        self.assertEqual(self.door.state, DoorState.CLOSED)
        self.assertEqual(self.sequence.state, RecipeState.VERIFYING_DOOR_CLOSED_AFTER_RECIPE)
        self.digital_states.update({"DOOR_OPEN": False, "DOOR_CLOSE": True})
        self.sequence.digital_value("DOOR_CLOSE", True)
        self.assertEqual(self.sequence.state, RecipeState.COMPLETED)
        contents = self.log_path.read_text(encoding="utf-8")
        door_open = next(line for line in contents.splitlines() if "ACCION: Abrir puerta para cargar" in line)
        self.assertIn("DOOR_CLOSE_CMD=INACTIVO", door_open)
        self.assertIn("DOOR_OPEN_CMD=ACTIVO", door_open)
        door_close = next(line for line in contents.splitlines() if "ACCION: Cerrar puerta después" in line)
        self.assertIn("DOOR_OPEN_CMD=INACTIVO", door_close)
        self.assertIn("DOOR_CLOSE_CMD=ACTIVO", door_close)
        self.assertIn("EOP=1.99 V", contents)
        self.assertIn("ACCION: Desactivar RF/plasma", contents)
        rf_shutdown = next(
            line for line in contents.splitlines()
            if "ACCION: Desactivar RF/plasma" in line
        )
        self.assertIn("EOP=1.99 V", rf_shutdown)
        self.assertIn("FIN DE RECETA | resultado=OK", contents)
        self.assertIn("NO DISPONIBLE", contents)
        self.assertTrue(self.sequence.log_saved)
        self.assertTrue(self.sequence.data_log_saved)
        csv_text = self.data_log_path.read_text(encoding="utf-8")
        self.assertTrue(csv_text.startswith(
            "timestamp,pressure_Torr,temperature_C,MFC1_flow_SLPM,MFC2_flow_SLPM,"
            "throttle_position_steps,plasma_state"
        ))

    def test_recipe_mfc_window_matures_with_jittered_sample_intervals(self):
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 1.0)

        clock = iter((0.0, 0.1, 0.83, 0.91, 1.91, 2.01, 3.07, 3.11))
        with patch("logic.recipe_sequence.time.monotonic", side_effect=lambda: next(clock)):
            self.sequence.update_analog("MFC1_FLOW", self.recipe.o2_flow)
            self.sequence.update_analog("MFC2_FLOW", self.recipe.n2_flow)
            self.sequence.update_analog("MFC1_FLOW", self.recipe.o2_flow)
            self.sequence.update_analog("MFC2_FLOW", self.recipe.n2_flow)
            self.sequence.update_analog("MFC1_FLOW", self.recipe.o2_flow)
            self.sequence.update_analog("MFC2_FLOW", self.recipe.n2_flow)
            self.sequence.update_analog("MFC1_FLOW", self.recipe.o2_flow)
            self.sequence.update_analog("MFC2_FLOW", self.recipe.n2_flow)

        self.assertEqual(self.sequence.state, RecipeState.CONTROLLING_PRESSURE)
        self.assertEqual(self.sequence._confirmed_mfc_flows, {"MFC1", "MFC2"})
        self.sequence._finish(False, "Prueba finalizada.")

    def test_update_analog_prints_only_mfc_flow_values_and_recipe_state(self):
        output = StringIO()
        with redirect_stdout(output):
            self.sequence.update_analog("MFC1_FLOW", 1.5)
            self.sequence.update_analog("MFC2_FLOW", 0.1)
            self.sequence.update_analog("BARATRON", 1.0)

        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("MFC1_FLOW=1.5 SLPM", lines[0])
        self.assertIn("MFC2_FLOW=0.1 SLPM", lines[1])
        self.assertTrue(all("estado=idle" in line for line in lines))

    def test_every_recipe_event_logs_current_throttle_position(self):
        self.sequence.start(self.recipe)

        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines)
        self.assertTrue(
            all("Posición throttle=400 pasos" in line for line in lines)
        )
        self.sequence._finish(False, "Prueba finalizada.")

    def test_soft_vacuum_stabilization_precedes_main_vacuum(self):
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self.sequence._door_closed_stable_timer.stop()
        self.sequence._door_closed_stable_timer.timeout.emit()

        self.assertEqual(self.soft.state, SoftVacuumState.RUNNING)
        self.assertEqual(self.main.state, MainVacuumState.IDLE)
        self.assertEqual(
            self.sequence.state, RecipeState.WAITING_SOFT_VACUUM_STABILIZATION
        )
        self.assertTrue(self.sequence._soft_vacuum_stabilization_timer.isActive())

        self.sequence._soft_vacuum_stabilization_timer.stop()
        self.sequence._soft_vacuum_stabilization_timer.timeout.emit()
        self.assertEqual(self.main.state, MainVacuumState.RUNNING)
        self.sequence.stop()
        self.sequence._finish(False, "Prueba finalizada.")

    def test_stop_during_soft_vacuum_delay_cancels_main_vacuum_start(self):
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self.sequence._door_closed_stable_timer.stop()
        self.sequence._door_closed_stable_timer.timeout.emit()

        self.assertTrue(self.sequence._soft_vacuum_stabilization_timer.isActive())
        self.sequence.stop()
        self.assertFalse(self.sequence._soft_vacuum_stabilization_timer.isActive())
        self.sequence._soft_vacuum_stabilization_timer.timeout.emit()

        self.assertEqual(self.main.state, MainVacuumState.IDLE)
        self.sequence._finish(False, "Prueba finalizada.")

    def test_mfc_confirmation_timeout_aborts_before_pressure_control(self):
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 1.0)
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_MFC_FLOWS)
        self.assertTrue(self.sequence._mfc_flow_confirmation_timer.isActive())

        self.sequence._mfc_flow_confirmation_timer.stop()
        self.sequence._mfc_flow_confirmation_timer.timeout.emit()

        self.assertFalse(self.pressure.is_active)
        self.assertTrue(any(call[0] == "shutdown" for call in self.mfc.calls))
        self.assertIn("No se confirmaron los caudales MFC", self.sequence._completion_message)
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        reason_line = next(line for line in lines if "INICIO DE DETENCION" in line)
        self.assertIn("origen=Confirmación de caudales MFC", reason_line)
        self.assertIn("Pendientes:", reason_line)
        self.sequence._finish(True, self.sequence._completion_message)

    def test_controller_error_logs_component_and_cause_before_stopping(self):
        self.sequence.start(self.recipe)

        self.sequence.controller_error(
            "Temperature",
            "Falla por sobretemperatura: 200 C; umbral 170 C.",
        )

        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        reason_index = next(i for i, line in enumerate(lines) if "INICIO DE DETENCION" in line)
        stopping_index = next(i for i, line in enumerate(lines) if "Estado de receta: stopping_process" in line)
        self.assertIn("origen=Controlador Temperature", lines[reason_index])
        self.assertIn("200 C; umbral 170 C", lines[reason_index])
        self.assertLess(reason_index, stopping_index)
        self.sequence._finish(True, self.sequence._completion_message)

    def test_mfc_out_of_range_interlock_logs_measured_cause(self):
        self.sequence.start(self.recipe)

        self.sequence.interlock_lost(
            "Falla de caudal: MFC1 consigna 2 SLPM, promedio medido 0.4 SLPM."
        )

        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        reason_line = next(line for line in lines if "INICIO DE DETENCION" in line)
        self.assertIn("origen=Interlock o caudal MFC", reason_line)
        self.assertIn("MFC1 consigna 2 SLPM, promedio medido 0.4 SLPM", reason_line)
        self.sequence._finish(True, self.sequence._completion_message)

    def test_plasma_fail_alarm_records_signal_state_and_stop_origin(self):
        self.sequence.start(self.recipe)
        self.sequence.digital_sampled("PLASMA_FAIL", True)

        self.sequence.process_alarm("Falla en plasma: PLASMA_FAIL activo.")

        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        reason_line = next(line for line in lines if "INICIO DE DETENCION" in line)
        self.assertIn("origen=Señales de falla de proceso", reason_line)
        self.assertIn("PLASMA_FAIL activo", reason_line)
        self.assertIn("PLASMA_FAIL=ACTIVO", reason_line)
        self.sequence._finish(True, self.sequence._completion_message)

    def test_recipe_event_logs_unavailable_position_without_throttle(self):
        self.sequence.throttle = None

        self.sequence.start(self.recipe)

        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines)
        self.assertTrue(
            all("Posición throttle=NO DISPONIBLE" in line for line in lines)
        )
        self.sequence._finish(False, "Prueba finalizada.")

    def test_throttle_signal_and_frequency_events_are_logged_only_during_recipe(self):
        self.sequence.throttle_output_signal_changed("STEPPER_DIR", True)
        self.sequence.throttle_pulse_frequency_changed(125.0)
        self.assertFalse(self.log_path.exists())

        self.sequence.start(self.recipe)
        self.sequence.throttle_output_signal_changed("STEPPER_DIR", True)
        self.sequence.throttle_output_signal_changed("STEPPER_STEP", True)
        self.sequence.throttle_pulse_frequency_changed(125.0)
        self.sequence.throttle_pulse_frequency_changed(0.0)
        lines = self.log_path.read_text(encoding="utf-8").splitlines()

        self.assertTrue(any("Cambio de señal throttle: STEPPER_DIR=ACTIVO" in line for line in lines))
        self.assertFalse(any("Cambio de señal throttle: STEPPER_STEP=" in line for line in lines))
        self.assertTrue(any("Frecuencia de pulsos STEPPER_STEP=125 Hz" in line for line in lines))
        self.assertTrue(any("Frecuencia de pulsos STEPPER_STEP=0 Hz" in line for line in lines))
        self.assertTrue(all("Posición throttle=400 pasos" in line for line in lines))
        self.sequence._finish(False, "Prueba finalizada.")

    def test_recipe_positions_throttle_before_mfc_at_base_pressure_above_threshold(self):
        self.recipe.base_pressure = 0.09
        self.throttle.position_steps = 100.0
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()

        self.sequence.update_analog("BARATRON", 0.09)

        self.assertEqual(self.sequence.state, RecipeState.POSITIONING_THROTTLE)
        self.assertEqual(self.throttle.return_calls, 1)
        self.assertFalse(any(call[0] in ("flow", "valve") for call in self.mfc.calls))

        self.throttle.complete_return()

        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_MFC_FLOWS)
        self._confirm_recipe_mfc_flows()
        self.assertEqual(self.sequence.state, RecipeState.CONTROLLING_PRESSURE)
        self.assertTrue(any(call[0] == "flow" for call in self.mfc.calls))
        self.assertTrue(any(call[0] == "valve" for call in self.mfc.calls))
        self.sequence._finish(False, "Prueba finalizada.")

    def test_recipe_base_pressure_below_threshold_still_waits_for_throttle(self):
        self.recipe.base_pressure = 0.06
        self.throttle.position_steps = 10.0
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()

        self.sequence.update_analog("BARATRON", 0.07)
        self.assertEqual(self.sequence.state, RecipeState.PUMPING_TO_BASE)
        self.assertEqual(self.throttle.return_calls, 0)

        self.sequence.update_analog("BARATRON", 0.06)
        self.assertEqual(self.sequence.state, RecipeState.POSITIONING_THROTTLE)
        self.assertFalse(any(call[0] in ("flow", "valve") for call in self.mfc.calls))
        self.throttle.complete_return()
        self.assertTrue(any(call[0] == "flow" for call in self.mfc.calls))
        self._confirm_recipe_mfc_flows()
        self.sequence._finish(False, "Prueba finalizada.")

    def test_recipe_does_not_activate_mfc_when_throttle_return_fails(self):
        self.recipe.base_pressure = 0.09
        self.throttle.position_steps = 100.0
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 0.09)

        self.throttle.complete_return(success=False)

        self.assertFalse(any(call[0] in ("flow", "valve") for call in self.mfc.calls))
        self.assertTrue(self.sequence._failed)
        self.sequence._finish(True, "Prueba finalizada.")

    def test_rf_time_limit_runs_safe_shutdown(self):
        rf_finished = []
        self.sequence.rf_finished.connect(lambda: rf_finished.append(True))
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 1.0)
        self._confirm_recipe_mfc_flows()
        self.sequence.pressure_reached(1.5)
        self.sequence.temperature_reached(150)

        self.assertTrue(self.sequence._rf_timer.isActive())
        self.sequence._rf_time_limit_reached()

        self.assertEqual(rf_finished, [True])

        self.assertFalse(self.process.plasma_active)
        self.assertEqual(self.sequence.state, RecipeState.VENTING)
        self.assertFalse(self.sequence._rf_timer.isActive())
        self._finish_with_door_open()
        contents = self.log_path.read_text(encoding="utf-8")
        self.assertIn("tiempo_maximo_RF=90 s", contents)
        lines = contents.splitlines()
        reason_index = next(i for i, line in enumerate(lines) if "INICIO DE DETENCION" in line)
        stopping_index = next(i for i, line in enumerate(lines) if "Estado de receta: stopping_process" in line)
        self.assertIn("origen=Tiempo máximo de RF", lines[reason_index])
        self.assertLess(reason_index, stopping_index)
        self.assertIn("origen=Tiempo máximo de RF", lines[-1])
        self.assertIn("Tiempo máximo de RF alcanzado (90 s)", contents)

    def test_manual_stop_does_not_signal_rf_completion(self):
        rf_finished = []
        self.sequence.rf_finished.connect(lambda: rf_finished.append(True))
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 1.0)
        self._confirm_recipe_mfc_flows()
        self.sequence.pressure_reached(1.5)
        self.sequence.temperature_reached(150)

        self.sequence.stop()

        self.assertEqual(rf_finished, [])
        self.assertEqual(self.sequence.state, RecipeState.VENTING)
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        reason_index = next(i for i, line in enumerate(lines) if "INICIO DE DETENCION" in line)
        stopping_index = next(i for i, line in enumerate(lines) if "Estado de receta: stopping_process" in line)
        self.assertIn("origen=Usuario", lines[reason_index])
        self.assertIn("Receta detenida por el usuario", lines[reason_index])
        self.assertLess(reason_index, stopping_index)
        self._finish_with_door_open()

    def test_process_data_csv_records_all_maintenance_variables_during_recipe(self):
        import csv

        self.sequence.start(self.recipe)
        self.assertTrue(self.sequence._data_sample_timer.isActive())
        self.assertEqual(self.sequence._data_sample_timer.interval(), 1000)
        self.sequence.update_analog("BARATRON", 0.7)
        self.sequence.update_analog("CHAMBER_TEMP", 143.25)
        self.sequence.update_analog("MFC1_FLOW", 1.2)
        self.sequence.update_analog("MFC2_FLOW", 0.4)
        self.throttle.position_steps = 27.5
        self.process.plasma_active = True
        self.assertTrue(self.sequence._record_process_sample())
        self.sequence.confirm_wafer_loaded(False)
        self.assertFalse(self.sequence._data_sample_timer.isActive())

        with self.data_log_path.open(encoding="utf-8", newline="") as data_file:
            rows = list(csv.DictReader(data_file))
        self.assertEqual(rows[-1]["pressure_Torr"], "0.7")
        self.assertEqual(rows[-1]["temperature_C"], "143.25")
        self.assertEqual(rows[-1]["MFC1_flow_SLPM"], "1.2")
        self.assertEqual(rows[-1]["MFC2_flow_SLPM"], "0.4")
        self.assertEqual(rows[-1]["throttle_position_steps"], "27.5")
        self.assertEqual(rows[-1]["plasma_state"], "ON")

    def test_data_log_write_failure_runs_safe_shutdown(self):
        class FailingDataLog:
            def __init__(inner_self):
                inner_self.path = self.data_log_path
                inner_self.error = None
                inner_self.available = True
                inner_self.calls = 0

            def record(inner_self, *_args):
                inner_self.calls += 1
                if inner_self.calls == 1:
                    return True
                inner_self.error = "disco lleno"
                inner_self.available = False
                return False

            def close(inner_self):
                pass

        self.sequence._recipe_data_log_factory = FailingDataLog
        finished = []
        self.sequence.finished.connect(lambda success, message: finished.append((success, message)))
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 0.5)
        self.sequence._record_process_sample()

        self.assertEqual(self.sequence.state, RecipeState.VENTING)
        self.assertEqual(self.main.state, MainVacuumState.IDLE)
        self.assertFalse(self.sequence._data_sample_timer.isActive())
        reason_line = next(
            line for line in self.log_path.read_text(encoding="utf-8").splitlines()
            if "INICIO DE DETENCION" in line
        )
        self.assertIn("origen=Fallo del registro CSV", reason_line)
        self.assertIn("disco lleno", reason_line)
        self._finish_with_door_open()
        self.assertEqual(self.sequence.state, RecipeState.ERROR)
        self.assertFalse(finished[0][0])
        self.assertIn(str(self.data_log_path), finished[0][1])

    def test_data_log_creation_failure_blocks_recipe_start(self):
        class UnavailableDataLog:
            path = self.data_log_path
            available = False
            error = "acceso denegado"

            def close(self):
                pass

        results = []
        self.sequence._recipe_data_log_factory = UnavailableDataLog
        self.sequence.finished.connect(lambda success, message: results.append((success, message)))

        self.assertFalse(self.sequence.start(self.recipe))
        self.assertEqual(self.sequence.state, RecipeState.ERROR)
        self.assertEqual(self.door.state, DoorState.CLOSED)
        self.assertFalse(results[0][0])
        self.assertIn(str(self.data_log_path), results[0][1])

    def test_stop_during_process_turns_modules_off_and_starts_vent(self):
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 0.5)
        self._confirm_recipe_mfc_flows()
        self.sequence.pressure_reached(1.5)
        self.sequence.temperature_reached(150)
        self.sequence.stop()

        self.assertFalse(self.process.plasma_active)
        self.assertFalse(self.temperature.is_active)
        self.assertFalse(self.pressure.is_active)
        self.assertEqual(self.vent.state, VentState.RUNNING)
        self._finish_with_door_open()

    def test_recipe_waits_while_vent_start_is_preparing_throttle(self):
        self.vent.start_state = VentState.STARTING
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 1.0)
        self.sequence.stop()

        self.assertEqual(self.vent.start_calls, 1)
        self.assertEqual(self.vent.state, VentState.STARTING)
        self.assertEqual(self.sequence.state, RecipeState.VENTING)

        self.vent.state = VentState.RUNNING
        self._finish_with_door_open()
        self.assertEqual(self.sequence.state, RecipeState.COMPLETED)

    def test_process_alarm_waits_for_throttle_rest_before_venting(self):
        hardware = MockHardware()
        hardware.digital_set("DRIVER_ENABLE", True)
        hardware.set_input_state("THROTTLE_OPEN", False)
        hardware.set_input_state("THROTTLE_CLOSED", False)
        throttle = ThrottleController(hardware, can_operate=lambda: True)
        throttle._position_steps = 398.0
        self.sequence.throttle = throttle
        throttle.safety_return_finished.connect(
            self.sequence._on_safety_return_finished
        )

        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 1.0)
        while throttle.is_moving:
            throttle._pulse()
        self._confirm_recipe_mfc_flows()
        self.assertEqual(self.sequence.state, RecipeState.CONTROLLING_PRESSURE)
        throttle._position_steps = 398.0

        self.sequence.process_alarm("falla crítica simulada")

        self.assertEqual(self.sequence.state, RecipeState.STOPPING_PROCESS)
        lines = self.log_path.read_text(encoding="utf-8").splitlines()
        reason_index = next(i for i, line in enumerate(lines) if "INICIO DE DETENCION" in line)
        stopping_index = next(i for i, line in enumerate(lines) if "Estado de receta: stopping_process" in line)
        self.assertIn("origen=Señales de falla de proceso", lines[reason_index])
        self.assertLess(reason_index, stopping_index)
        self.assertEqual(self.vent.start_calls, 0)
        self.assertTrue(throttle._timer.isActive())
        self.assertEqual(self.main.state, MainVacuumState.RUNNING)
        hardware.set_input_state("THROTTLE_OPEN", True)
        for _ in range(8):
            if not throttle._timer.isActive():
                break
            throttle._pulse()
        self.app.processEvents()

        self.assertEqual(throttle.position_steps, 0.0)
        self.assertTrue(throttle._limit_stable["THROTTLE_OPEN"])
        self.assertEqual(self.sequence.state, RecipeState.VENTING)
        self.assertEqual(self.main.state, MainVacuumState.IDLE)
        self.assertEqual(self.vent.start_calls, 1)
        self._finish_with_door_open()

    def test_process_alarm_continues_shutdown_when_throttle_interlock_is_lost(self):
        hardware = MockHardware()
        hardware.digital_set("DRIVER_ENABLE", True)
        hardware.set_input_state("THROTTLE_OPEN", False)
        throttle = ThrottleController(hardware, can_operate=lambda: False)
        throttle._position_steps = 398.0
        self.sequence.throttle = throttle
        throttle.safety_return_finished.connect(
            self.sequence._on_safety_return_finished
        )
        self.recipe.base_pressure = 0.5
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 1.0)

        self.sequence.process_alarm("falla crítica simulada")

        self.assertEqual(self.sequence.state, RecipeState.VENTING)
        self.assertFalse(throttle._timer.isActive())
        self.assertFalse(hardware.digital_read("STEPPER_OUTPUT_ENABLE"))
        self.assertIn("interlocks", self.sequence._completion_message)
        self._finish_with_door_open()

    def test_process_alarm_continues_shutdown_after_throttle_return_timeout(self):
        hardware = MockHardware()
        hardware.digital_set("DRIVER_ENABLE", True)
        hardware.set_input_state("THROTTLE_OPEN", False)
        hardware.set_input_state("THROTTLE_CLOSED", False)
        throttle = ThrottleController(hardware, can_operate=lambda: True)
        self.sequence.throttle = throttle
        throttle.safety_return_finished.connect(
            self.sequence._on_safety_return_finished
        )
        self.recipe.base_pressure = 0.5
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 1.0)

        self.sequence.process_alarm("falla crítica simulada")
        self.assertEqual(self.sequence.state, RecipeState.STOPPING_PROCESS)
        self.assertEqual(self.vent.start_calls, 0)

        throttle._safety_return_timed_out()
        self.app.processEvents()

        self.assertEqual(self.sequence.state, RecipeState.VENTING)
        self.assertEqual(self.vent.start_calls, 1)
        self.assertIn("tiempo límite de homing", self.sequence._completion_message)
        self._finish_with_door_open()

    def test_manual_maintenance_controls_lock_and_restore(self):
        screen = MaintainerScreen()
        screen.set_sequence_enabled("door", True)
        screen.set_module_controls_enabled(True)
        screen.set_pressure_control_state("regulando")
        screen.set_temperature_control_state("manteniendo")
        screen.set_manual_controls_locked(True)
        self.assertFalse(screen.door_sequence_button.isEnabled())
        self.assertFalse(screen.back_button.isEnabled())
        self.assertFalse(screen.pressure_stop_button.isEnabled())
        self.assertFalse(screen.temperature_stop_button.isEnabled())
        self.assertTrue(all(not widget.isEnabled() for widget in screen._output_widgets))

        screen.set_manual_controls_locked(False)
        self.assertTrue(screen.door_sequence_button.isEnabled())
        self.assertTrue(screen.back_button.isEnabled())

    def test_baratron_failure_runs_safe_shutdown_and_finishes_as_error(self):
        results = []
        self.sequence.finished.connect(lambda success, message: results.append((success, message)))
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.analog_error("BARATRON", "sensor desconectado")

        self.assertEqual(self.sequence.state, RecipeState.VENTING)
        self.assertFalse(self.process.plasma_active)
        self._finish_with_door_open()
        self.assertEqual(self.sequence.state, RecipeState.ERROR)
        self.assertFalse(results[0][0])
        self.assertIn("sensor desconectado", results[0][1])

    def test_log_write_failure_stops_progress_and_runs_safe_shutdown(self):
        class FailingLog:
            def __init__(inner_self):
                inner_self.path = self.log_path
                inner_self.error = None
                inner_self.available = True
                inner_self.closed = False

            def record(
                inner_self, event, _readings, outputs=None,
                throttle_position_steps=None, digital_states=None,
            ):
                if event.startswith("ACCION: Activar Main Vacuum"):
                    inner_self.error = "disco lleno"
                    inner_self.available = False
                    return False
                return True

            def close(inner_self):
                inner_self.closed = True

        self.sequence._recipe_log_factory = FailingLog
        finished = []
        self.sequence.finished.connect(lambda success, message: finished.append((success, message)))
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()

        self.assertEqual(self.main.state, MainVacuumState.IDLE)
        self.assertEqual(self.soft.state, SoftVacuumState.IDLE)
        self.assertEqual(self.vent.state, VentState.RUNNING)
        self._finish_with_door_open()
        self.assertEqual(self.sequence.state, RecipeState.ERROR)
        self.assertFalse(finished[0][0])
        self.assertFalse(self.sequence.log_saved)
        self.assertEqual(self.sequence._completion_origin, "Fallo del registro de receta")
        self.assertIn(str(self.log_path), finished[0][1])

    def test_driver_enable_is_set_only_when_inactive_and_verified(self):
        self.digital_states["DRIVER_ENABLE"] = False

        self.assertTrue(self.sequence.start(self.recipe))

        self.assertEqual(self.digital_set_calls, [("DRIVER_ENABLE", True)])
        self.assertTrue(self.digital_states["DRIVER_ENABLE"])
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_WAFER)
        self.sequence.confirm_wafer_loaded(False)

    def test_driver_enable_already_active_is_not_written(self):
        self.assertTrue(self.sequence.start(self.recipe))

        self.assertEqual(self.digital_set_calls, [])
        self.sequence.confirm_wafer_loaded(False)

    def test_driver_enable_confirmation_failure_blocks_door_opening(self):
        def fail_to_enable(_name, _active):
            raise RuntimeError("salida desconectada")

        self.digital_states["DRIVER_ENABLE"] = False
        self.sequence._digital_state_setter = fail_to_enable
        results = []
        self.sequence.finished.connect(lambda success, message: results.append((success, message)))

        self.assertFalse(self.sequence.start(self.recipe))

        self.assertEqual(self.door.state, DoorState.CLOSED)
        self.assertEqual(self.sequence.state, RecipeState.ERROR)
        self.assertFalse(results[0][0])
        self.assertIn("DRIVER_ENABLE", results[0][1])

    def test_driver_enable_readback_mismatch_blocks_door_opening(self):
        self.digital_states["DRIVER_ENABLE"] = False
        self.sequence._digital_state_setter = lambda _name, _active: None

        self.assertFalse(self.sequence.start(self.recipe))

        self.assertEqual(self.door.state, DoorState.CLOSED)
        self.assertEqual(self.sequence.state, RecipeState.ERROR)

    def test_stop_while_waiting_for_wafer_removal_does_not_restart_vent(self):
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 0.5)
        self.sequence.stop()
        vent_starts_before_completion = self.vent.start_calls
        self.throttle.position_steps = 400.0
        self.sequence.vent_completed()
        self.assertEqual(self.sequence.state, RecipeState.WAITING_FOR_WAFER_REMOVAL)

        self.sequence.stop()

        self.assertEqual(self.vent.start_calls, vent_starts_before_completion)
        self.assertEqual(self.door.state, DoorState.OPEN)
        self.assertEqual(self.sequence.state, RecipeState.COMPLETED)

    def test_recipe_finishes_open_when_user_confirms_wafer_not_removed(self):
        self.sequence.start(self.recipe)
        self.sequence.confirm_wafer_loaded(True)
        self._advance_vacuum_startup_timers()
        self.sequence.update_analog("BARATRON", 0.5)
        self.sequence.stop()
        self.throttle.position_steps = 400.0
        self.sequence.vent_completed()

        self.sequence.confirm_wafer_removed(False)

        self.assertEqual(self.sequence.state, RecipeState.COMPLETED)
        self.assertEqual(self.door.state, DoorState.OPEN)


if __name__ == "__main__":
    unittest.main()
