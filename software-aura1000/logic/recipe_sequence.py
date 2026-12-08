"""Coordinación del ciclo automático de una receta."""

from enum import Enum
from datetime import datetime
from collections import deque
import time

from PyQt5.QtCore import QObject, QTimer, pyqtSignal

from logic.door_sequence import DoorState
from logic.main_vacuum_sequence import MainVacuumState
from logic.soft_vacuum_sequence import SoftVacuumState
from logic.vent_sequence import VentState
from services.recipe_log import (
    RECIPE_DATA_PATH, RECIPE_LOG_PATH, RECIPE_DIGITAL_SIGNALS,
    RecipeDataLog, RecipeLog,
    next_recipe_log_paths,
)


class RecipeState(Enum):
    IDLE = "idle"
    WAITING_FOR_WAFER = "waiting_for_wafer"
    WAITING_FOR_WAFER_REMOVAL = "waiting_for_wafer_removal"
    CLOSING_DOOR = "closing_door"
    CLOSING_DOOR_AFTER_RECIPE = "closing_door_after_recipe"
    VERIFYING_DOOR_CLOSED = "verifying_door_closed"
    VERIFYING_DOOR_CLOSED_AFTER_RECIPE = "verifying_door_closed_after_recipe"
    STARTING_SOFT_VACUUM = "starting_soft_vacuum"
    WAITING_SOFT_VACUUM_STABILIZATION = "waiting_soft_vacuum_stabilization"
    STARTING_MAIN_VACUUM = "starting_main_vacuum"
    PUMPING_TO_BASE = "pumping_to_base"
    POSITIONING_THROTTLE = "positioning_throttle"
    POSITIONING_THROTTLE_AFTER_VENT = "positioning_throttle_after_vent"
    STARTING_GAS_FLOW = "starting_gas_flow"
    WAITING_FOR_MFC_FLOWS = "waiting_for_mfc_flows"
    CONTROLLING_PRESSURE = "controlling_pressure"
    CONTROLLING_TEMPERATURE = "controlling_temperature"
    RUNNING_PLASMA = "running_plasma"
    STOPPING_PROCESS = "stopping_process"
    VENTING = "venting"
    COMPLETED = "completed"
    ERROR = "error"


class RecipeSequence(QObject):
    """Coordina controladores existentes sin bloquear el event loop de Qt."""

    state_changed = pyqtSignal(object)
    wafer_confirmation_requested = pyqtSignal()
    wafer_removal_confirmation_requested = pyqtSignal()
    error_raised = pyqtSignal(str)
    finished = pyqtSignal(bool, str)
    rf_finished = pyqtSignal()

    SOFT_VACUUM_STABILIZATION_MS = 1000
    MFC_FLOW_CONFIRMATION_TIMEOUT_MS = 15000
    MFC_FLOW_CONFIRMATION_WINDOW_S = 3.0
    EOP_ARM_THRESHOLD_V = 8.0
    EOP_DROP_THRESHOLD_V = 2.0

    def __init__(
        self, door_sequence, soft_vacuum_sequence, main_vacuum_sequence,
        vent_sequence, mfc_controller, pressure_controller,
        temperature_controller, process_controller, digital_state_getter=None,
        recipe_log_factory=None, parent=None, recipe_data_log_factory=None,
        digital_state_setter=None, digital_hardware_reader=None,
        throttle_controller=None,
        can_return_throttle_after_vent=None,
    ):
        super().__init__(parent)
        self.door = door_sequence
        self.soft_vacuum = soft_vacuum_sequence
        self.main_vacuum = main_vacuum_sequence
        self.vent = vent_sequence
        self.mfc = mfc_controller
        self.pressure = pressure_controller
        self.temperature = temperature_controller
        self.process = process_controller
        self.throttle = throttle_controller
        self._can_return_throttle_after_vent = (
            can_return_throttle_after_vent or (lambda: True)
        )
        self._digital_state_getter = digital_state_getter or (lambda _name: None)
        self._digital_state_setter = digital_state_setter
        self._digital_hardware_reader = digital_hardware_reader
        self._recipe_log_factory = recipe_log_factory or RecipeLog
        self._recipe_data_log_factory = recipe_data_log_factory or RecipeDataLog
        self._use_rotating_recipe_paths = (
            recipe_log_factory is None and recipe_data_log_factory is None
        )
        self._recipe_log = None
        self._recipe_data_log = None
        self._analog_readings = {}
        self._digital_states = {name: None for name in RECIPE_DIGITAL_SIGNALS}
        self._digital_log_states = {name: None for name in RECIPE_DIGITAL_SIGNALS}
        self._digital_read_errors = {}
        self._logging_failed = False
        self._data_logging_failed = False
        self._log_saved = False
        self._data_log_saved = False
        self._finalizing = False
        self._recipe = None
        self._completion_origin = None
        self._completion_reason = None
        self._state = RecipeState.IDLE
        self._stopping = False
        self._waiting_for_throttle_rest = False
        self._waiting_for_throttle_before_gas_flow = False
        self._waiting_for_throttle_after_vent = False
        self._suppress_throttle_return_notice = False
        self._shutdown_continuation_started = False
        self._eop = None
        self._eop_armed = False
        self._vacuum_started = False
        self._rf_timer = QTimer(self)
        self._rf_timer.setSingleShot(True)
        self._rf_timer.timeout.connect(self._rf_time_limit_reached)
        self._soft_vacuum_stabilization_timer = QTimer(self)
        self._soft_vacuum_stabilization_timer.setSingleShot(True)
        self._soft_vacuum_stabilization_timer.setInterval(self.SOFT_VACUUM_STABILIZATION_MS)
        self._soft_vacuum_stabilization_timer.timeout.connect(
            self._start_main_vacuum_after_soft_stabilization
        )
        self._mfc_flow_confirmation_timer = QTimer(self)
        self._mfc_flow_confirmation_timer.setSingleShot(True)
        self._mfc_flow_confirmation_timer.setInterval(self.MFC_FLOW_CONFIRMATION_TIMEOUT_MS)
        self._mfc_flow_confirmation_timer.timeout.connect(
            self._mfc_flow_confirmation_timed_out
        )
        self._confirmed_mfc_flows = set()
        self._mfc_flow_samples = {"MFC1": deque(), "MFC2": deque()}
        self._mfc_flow_window_started_at = {"MFC1": None, "MFC2": None}
        self._mfc_flow_window_ready = set()
        self._data_sample_timer = QTimer(self)
        self._data_sample_timer.setInterval(1000)
        self._data_sample_timer.timeout.connect(self._record_process_sample)
        self._door_closed_stable_timer = QTimer(self)
        self._door_closed_stable_timer.setSingleShot(True)
        self._door_closed_stable_timer.setInterval(1000)
        self._door_closed_stable_timer.timeout.connect(
            self._start_vacuum_after_door_stabilization
        )
        if self.throttle is not None:
            self.throttle.safety_return_finished.connect(
                self._on_safety_return_finished
            )

    @property
    def state(self):
        return self._state

    @property
    def recipe(self):
        return self._recipe

    @property
    def is_active(self):
        return self._state not in (
            RecipeState.IDLE, RecipeState.COMPLETED, RecipeState.ERROR,
        )

    @property
    def log_path(self):
        return self._recipe_log.path if self._recipe_log is not None else RECIPE_LOG_PATH

    @property
    def log_saved(self):
        return self._log_saved

    @property
    def data_log_path(self):
        return self._recipe_data_log.path if self._recipe_data_log is not None else RECIPE_DATA_PATH

    @property
    def data_log_saved(self):
        return self._data_log_saved

    def consume_throttle_return_notice_suppression(self):
        suppress = self._suppress_throttle_return_notice
        self._suppress_throttle_return_notice = False
        return suppress

    def start(self, recipe):
        if self.is_active:
            self.error_raised.emit("Ya hay una receta en ejecución.")
            return False
        self._recipe = recipe
        self._stopping = False
        self._waiting_for_throttle_after_vent = False
        self._suppress_throttle_return_notice = False
        self._waiting_for_throttle_rest = False
        self._waiting_for_throttle_before_gas_flow = False
        self._shutdown_continuation_started = False
        self._eop = None
        self._eop_armed = False
        self._failed = False
        self._completion_origin = None
        self._completion_reason = None
        self._digital_read_errors.clear()
        self._digital_states = {
            name: self._read_digital_state(name) for name in RECIPE_DIGITAL_SIGNALS
        }
        self._digital_log_states = dict(self._digital_states)
        self._completion_message = ""
        self._shutdown_errors = []
        self._vacuum_started = False
        self._confirmed_mfc_flows.clear()
        self._soft_vacuum_stabilization_timer.stop()
        self._mfc_flow_confirmation_timer.stop()
        if hasattr(self.mfc, "set_flow_confirmation_mode"):
            self.mfc.set_flow_confirmation_mode(False)
        door_state = self.door.state
        if door_state not in (DoorState.CLOSED, DoorState.OPEN):
            self.error_raised.emit("La puerta debe estar completamente abierta o cerrada antes de iniciar una receta.")
            return False
        if self.vent.state != VentState.IDLE:
            self.error_raised.emit("El venteo debe estar detenido antes de iniciar una receta.")
            return False
        if (self.soft_vacuum.state != SoftVacuumState.IDLE
                or self.main_vacuum.state != MainVacuumState.IDLE):
            self.error_raised.emit("Soft Vacuum y Main Vacuum deben estar detenidos antes de iniciar una receta.")
            return False
        expected_door_signals = (
            (False, True) if door_state == DoorState.CLOSED else (True, False)
        )
        if (self._digital_state_getter("DOOR_OPEN") is not expected_door_signals[0]
                or self._digital_state_getter("DOOR_CLOSE") is not expected_door_signals[1]):
            door_description = "cerrada" if door_state == DoorState.CLOSED else "abierta"
            self.error_raised.emit(
                f"Las entradas digitales no confirman la puerta {door_description}."
            )
            return False
        if self._use_rotating_recipe_paths:
            log_path, data_log_path = next_recipe_log_paths()
            self._recipe_log = self._recipe_log_factory(log_path)
            self._recipe_data_log = self._recipe_data_log_factory(data_log_path)
        else:
            self._recipe_log = self._recipe_log_factory()
            self._recipe_data_log = self._recipe_data_log_factory()
        self._logging_failed = not self._recipe_log.available
        self._data_logging_failed = not self._recipe_data_log.available
        self._log_saved = False
        self._data_log_saved = False
        if self._logging_failed:
            self._handle_log_failure()
            return False
        if self._data_logging_failed:
            self._handle_data_log_failure()
            return False
        if not self._log_event(
            f"INICIO DE RECETA | nombre={recipe.name} | descripcion={recipe.description} | "
            f"O2={recipe.o2_flow:g} SLPM | N2={recipe.n2_flow:g} SLPM | "
            f"presion_base={recipe.base_pressure:g} Torr | "
            f"presion_proceso={recipe.process_pressure:g} Torr | "
            f"temperatura={recipe.process_temperature:g} C | "
            f"tiempo_maximo_RF={recipe.rf_max_on_time} s | "
            f"criterio_EOP={'habilitado' if recipe.use_eop else 'deshabilitado'}",
            digital_states=self._digital_snapshot(),
        ):
            return False
        try:
            read_driver_enable = (
                self._digital_hardware_reader
                if self._digital_hardware_reader is not None
                else self._digital_state_getter
            )
            driver_enabled = read_driver_enable("DRIVER_ENABLE")
            if driver_enabled is not True:
                if self._digital_state_setter is None:
                    raise RuntimeError("No hay un controlador disponible para activar la salida.")
                if not self._perform_action(
                    "Activar DRIVER_ENABLE",
                    lambda: self._digital_state_setter("DRIVER_ENABLE", True),
                    outputs={"DRIVER_ENABLE": True},
                ):
                    return False
                driver_enabled = read_driver_enable("DRIVER_ENABLE")
            if driver_enabled is not True:
                raise RuntimeError("La lectura de confirmación sigue inactiva.")
        except Exception as error:
            message = f"No se pudo confirmar DRIVER_ENABLE activa: {error}"
            self._finish(True, message)
            return False
        if not self._set_state(RecipeState.WAITING_FOR_WAFER):
            return False
        if not self._record_process_sample():
            return False
        self._data_sample_timer.start()
        if door_state == DoorState.CLOSED:
            if not self._perform_action("Abrir puerta para cargar la oblea", self.door.open,
                                        outputs={"DOOR_CLOSE_CMD": False, "DOOR_OPEN_CMD": True}):
                return False
            if self.door.state != DoorState.OPEN:
                self._fail("No se pudo abrir la puerta para cargar la oblea.")
                return False
        else:
            self._log_event("Puerta ya abierta al iniciar; se omite la orden de apertura.")
        self.wafer_confirmation_requested.emit()
        return True

    def confirm_wafer_loaded(self, confirmed):
        if self._state != RecipeState.WAITING_FOR_WAFER:
            return
        if not confirmed:
            self._finish(False, "Inicio cancelado por el usuario.")
            return
        if not self._set_state(RecipeState.CLOSING_DOOR):
            return
        if not self._perform_action("Cerrar puerta", self.door.close,
                                    outputs={"DOOR_OPEN_CMD": False, "DOOR_CLOSE_CMD": True}):
            return
        if self.door.state != DoorState.CLOSED:
            self._fail("No se pudo confirmar el cierre de la puerta.")
            return
        if not self._set_state(RecipeState.VERIFYING_DOOR_CLOSED):
            return
        self._try_start_vacuum()

    def _try_start_vacuum(self):
        if self._state != RecipeState.VERIFYING_DOOR_CLOSED:
            self._door_closed_stable_timer.stop()
            return
        if (self._digital_state_getter("DOOR_OPEN") is not False
                or self._digital_state_getter("DOOR_CLOSE") is not True):
            self._door_closed_stable_timer.stop()
            return
        if not self._door_closed_stable_timer.isActive():
            self._door_closed_stable_timer.start()

    def _start_vacuum_after_door_stabilization(self):
        if self._state != RecipeState.VERIFYING_DOOR_CLOSED:
            return
        if (self._digital_state_getter("DOOR_OPEN") is not False
                or self._digital_state_getter("DOOR_CLOSE") is not True):
            return
        if not self._set_state(RecipeState.STARTING_SOFT_VACUUM):
            return
        if not self._perform_action("Activar Soft Vacuum", self.soft_vacuum.start,
                                    outputs={"SOFT_START_CONTROL": True}):
            return
        if self.soft_vacuum.state != SoftVacuumState.RUNNING:
            self._fail("No se pudo iniciar Soft Vacuum.")
            return
        self._vacuum_started = True
        if not self._set_state(RecipeState.WAITING_SOFT_VACUUM_STABILIZATION):
            return
        self._soft_vacuum_stabilization_timer.start()

    def _start_main_vacuum_after_soft_stabilization(self):
        if (not self.is_active
                or self._state != RecipeState.WAITING_SOFT_VACUUM_STABILIZATION):
            return
        if not self._set_state(RecipeState.STARTING_MAIN_VACUUM):
            return
        if not self._perform_action("Activar Main Vacuum", self.main_vacuum.start,
                                    outputs={"MAIN_VACUUM_CONTROL": True}):
            return
        if self.main_vacuum.state != MainVacuumState.RUNNING:
            self._fail("No se pudo iniciar Main Vacuum.")
            return
        self._set_state(RecipeState.PUMPING_TO_BASE)

    def main_vacuum_started(self):
        if (self.is_active and self._state == RecipeState.STARTING_MAIN_VACUUM
                and self.soft_vacuum.state == SoftVacuumState.RUNNING):
            self._perform_action(
                "Desactivar Soft Vacuum al iniciar Main Vacuum",
                self.soft_vacuum.stop,
                outputs={"SOFT_START_CONTROL": False},
            )

    def update_analog(self, name, value):
        self.cache_analog(name, value)
        if not self.is_active:
            return
        if name in ("MFC1_FLOW", "MFC2_FLOW"):
            self._update_mfc_flow_confirmation(name[:4], value)
        if name == "BARATRON" and self._state == RecipeState.PUMPING_TO_BASE:
            if value <= self._recipe.base_pressure:
                self._prepare_throttle_before_gas_flow()
        elif name == "EOP":
            self._eop = value
            if (self._state == RecipeState.RUNNING_PLASMA and not self._stopping
                    and self._recipe.use_eop):
                if not self._eop_armed:
                    if value > self.EOP_ARM_THRESHOLD_V:
                        self._eop_armed = True
                        self._log_event(
                            f"EOP superó {self.EOP_ARM_THRESHOLD_V:g} V ({value:.2f} V); "
                            f"detección de fin de proceso armada."
                        )
                elif value < self.EOP_DROP_THRESHOLD_V:
                    self._rf_timer.stop()
                    self.rf_finished.emit()
                    self._begin_shutdown(
                        f"RF apagada por EOP inferior a {self.EOP_DROP_THRESHOLD_V:g} V; "
                        f"continúa el cierre normal de la receta.",
                        failed=False,
                        origin="Corte por EOP",
                    )

    def _record_process_sample(self):
        if (not self.is_active or self._recipe_data_log is None
                or self._data_logging_failed):
            return False
        values = {}
        for name in ("BARATRON", "CHAMBER_TEMP", "MFC1_FLOW", "MFC2_FLOW"):
            reading = self._analog_readings.get(name)
            values[name] = reading[0] if reading is not None else None
        values["THROTTLE_POSITION"] = (
            self.throttle.position_steps if self.throttle is not None else None
        )
        values["PLASMA"] = self.process.plasma_active
        values.update(self._digital_snapshot())
        if not self._recipe_data_log.record(values):
            self._data_logging_failed = True
            self._handle_data_log_failure()
            return False
        return True

    def cache_analog(self, name, value):
        try:
            numeric_value = float(value)
            read_at = datetime.now().astimezone().isoformat(timespec="milliseconds")
            self._analog_readings[name] = (numeric_value, read_at)
        except (TypeError, ValueError):
            self._analog_readings[name] = None

    def _update_mfc_flow_confirmation(self, name, value):
        if self._state != RecipeState.WAITING_FOR_MFC_FLOWS:
            return
        if name not in ("MFC1", "MFC2"):
            return
        try:
            value = float(value)
        except (TypeError, ValueError):
            return
        now = time.monotonic()
        samples = self._mfc_flow_samples[name]
        if self._mfc_flow_window_started_at[name] is None:
            self._mfc_flow_window_started_at[name] = now
        samples.append((now, value))
        if (now - self._mfc_flow_window_started_at[name]
                >= self.MFC_FLOW_CONFIRMATION_WINDOW_S):
            self._mfc_flow_window_ready.add(name)
        if name not in self._mfc_flow_window_ready:
            return
        while samples and now - samples[0][0] > self.MFC_FLOW_CONFIRMATION_WINDOW_S:
            samples.popleft()
        if not samples:
            return
        target = self._recipe.o2_flow if name == "MFC1" else self._recipe.n2_flow
        average = sum(sample for _, sample in samples) / len(samples)
        in_tolerance = 0.75 * target <= average <= 1.25 * target
        was_confirmed = name in self._confirmed_mfc_flows
        if in_tolerance == was_confirmed:
            return
        if in_tolerance:
            self._confirmed_mfc_flows.add(name)
            self._log_event(
                f"Caudal {name} confirmado: promedio={average:.3f} SLPM, "
                f"consigna={target:g} SLPM (rango {0.75 * target:.3f}-{1.25 * target:.3f})."
            )
        else:
            self._confirmed_mfc_flows.discard(name)
            self._log_event(
                f"Caudal {name} salio del rango: promedio={average:.3f} SLPM, "
                f"consigna={target:g} SLPM (rango {0.75 * target:.3f}-{1.25 * target:.3f})."
            )
        if {"MFC1", "MFC2"}.issubset(self._confirmed_mfc_flows):
            self._mfc_flow_confirmation_timer.stop()
            if hasattr(self.mfc, "set_flow_confirmation_mode"):
                self.mfc.set_flow_confirmation_mode(False)
            self._log_event("Confirmacion de caudales MFC: OK")
            self._start_pressure_control()

    def _mfc_flow_confirmation_timed_out(self):
        if self._state != RecipeState.WAITING_FOR_MFC_FLOWS:
            return
        missing = ", ".join(sorted({"MFC1", "MFC2"} - self._confirmed_mfc_flows))
        timeout_seconds = self.MFC_FLOW_CONFIRMATION_TIMEOUT_MS / 1000
        self._fail(
            f"No se confirmaron los caudales MFC dentro de +/-25% en {timeout_seconds:g} segundos. "
            f"Pendientes: {missing or 'sin lecturas validas'}.",
            origin="Confirmación de caudales MFC",
        )

    def analog_error(self, name, message):
        self.cache_analog_error(name)
        if not self.is_active or self._stopping:
            return
        if (name in ("MFC1_FLOW", "MFC2_FLOW")
                and self._state == RecipeState.WAITING_FOR_MFC_FLOWS):
            self._fail(
                f"Lectura de caudal {name} perdida: {message}",
                origin=f"Lectura analógica {name}",
            )
            return
        if name == "BARATRON" and self._state in (
            RecipeState.PUMPING_TO_BASE, RecipeState.POSITIONING_THROTTLE,
            RecipeState.STARTING_GAS_FLOW,
            RecipeState.CONTROLLING_PRESSURE,
        ):
            self._fail(
                f"Se perdió la lectura BARATRON: {message}",
                origin="Lectura analógica BARATRON",
            )
        elif name == "CHAMBER_TEMP" and self._state == RecipeState.CONTROLLING_TEMPERATURE:
            self._fail(
                f"Se perdió la lectura de temperatura: {message}",
                origin="Lectura analógica CHAMBER_TEMP",
            )
        elif name == "EOP" and self._state == RecipeState.RUNNING_PLASMA:
            self._fail(
                f"Se perdió la lectura EOP: {message}",
                origin="Lectura analógica EOP",
            )

    def cache_analog_error(self, name, _message=None):
        self._analog_readings[name] = None

    def digital_value(self, name, active):
        if not self.is_active:
            return
        if name in self._digital_states:
            self._digital_states[name] = bool(active)
            self._digital_read_errors.pop(name, None)
        if self._state == RecipeState.VERIFYING_DOOR_CLOSED_AFTER_RECIPE:
            self._try_finish_after_door_close()
            return
        if self._state == RecipeState.VERIFYING_DOOR_CLOSED:
            self._try_start_vacuum()
            return
        if name in ("DOOR_OPEN", "DOOR_CLOSE") and self._state not in (
            RecipeState.WAITING_FOR_WAFER, RecipeState.CLOSING_DOOR,
            RecipeState.VERIFYING_DOOR_CLOSED,
            RecipeState.WAITING_FOR_WAFER_REMOVAL,
            RecipeState.CLOSING_DOOR_AFTER_RECIPE,
            RecipeState.VERIFYING_DOOR_CLOSED_AFTER_RECIPE,
            RecipeState.STOPPING_PROCESS, RecipeState.VENTING,
        ):
            if (name == "DOOR_OPEN" and active) or (name == "DOOR_CLOSE" and not active):
                self._fail(
                    "Se perdio la confirmacion de puerta cerrada durante la receta.",
                    origin=f"Interlock de puerta ({name})",
                )

    def digital_sampled(self, name, active):
        """Cachea cada muestra digital para incluirla en el CSV periódico."""
        if name in self._digital_states:
            previous = self._digital_log_states.get(name)
            self._digital_states[name] = bool(active)
            self._digital_read_errors.pop(name, None)
            if self.is_active and previous != bool(active):
                self._log_event(
                    f"Cambio de estado digital: {name}={'ACTIVO' if active else 'INACTIVO'}",
                    digital_states={name: bool(active)},
                )
            self._digital_log_states[name] = bool(active)

    def digital_error(self, name, message):
        if name in self._digital_states and self.is_active:
            self._digital_states[name] = None
            if self._digital_read_errors.get(name) != str(message):
                self._digital_read_errors[name] = str(message)
                self._log_event(
                    f"ERROR DE LECTURA DIGITAL: {name} | {message}",
                    digital_states={name: None},
                )
            self._digital_log_states[name] = None
        if not self.is_active:
            return
        if (name in ("DOOR_OPEN", "DOOR_CLOSE") and self._state in (
                RecipeState.WAITING_FOR_WAFER_REMOVAL,
                RecipeState.CLOSING_DOOR_AFTER_RECIPE,
                RecipeState.VERIFYING_DOOR_CLOSED_AFTER_RECIPE,
        )):
            self._finish(True, f"No se pudo confirmar el estado final de la puerta: {name}: {message}")
            return
        if name in ("DOOR_OPEN", "DOOR_CLOSE") and self._state not in (
            RecipeState.WAITING_FOR_WAFER, RecipeState.STOPPING_PROCESS,
        ):
            self._fail(
                f"No se pudo monitorear {name}: {message}",
                origin=f"Lectura digital {name}",
            )
        elif name == "ATM_SWITCH" and self._state == RecipeState.VENTING:
            self.vent.stop()
            if self.is_active:
                self._finish(True, f"No se pudo monitorear ATM_SWITCH: {message}")

    def pressure_reached(self, _value):
        if self._state != RecipeState.CONTROLLING_PRESSURE:
            return
        if not self._set_state(RecipeState.CONTROLLING_TEMPERATURE):
            return
        if not self._perform_action(
            f"Activar control de temperatura a {self._recipe.process_temperature:g} C",
            lambda: self.temperature.start(self._recipe.process_temperature),
            outputs={"LAMP1_ON_CMD": True, "LAMP2_ON_CMD": True, "LAMP3_ON_CMD": True,
                     "temperatura_objetivo": f"{self._recipe.process_temperature:g} C"},
        ):
            return
        if not self.temperature.is_active:
            self._fail("No se pudo iniciar el control de temperatura.")

    def temperature_reached(self, _value):
        if self._state != RecipeState.CONTROLLING_TEMPERATURE:
            return
        if not self._log_event(
            f"Consigna de temperatura alcanzada: {float(_value):g} C.",
            digital_states=self._digital_snapshot(),
        ):
            return
        if not self._log_event(
            "Snapshot digital antes de activar RF/plasma",
            digital_states=self._digital_snapshot(),
        ):
            return
        if not self._perform_action("Activar RF/plasma", lambda: self.process.set_plasma(True),
                                    outputs={"RF_ON_CMD": True}):
            return
        if not self.process.plasma_active:
            self._fail("No se pudo encender el plasma.")
            return
        self._eop = None
        self._eop_armed = False
        self._set_state(RecipeState.RUNNING_PLASMA)
        if self._state == RecipeState.RUNNING_PLASMA:
            self._rf_timer.start(int(self._recipe.rf_max_on_time) * 1000)

    def _rf_time_limit_reached(self):
        if (self._state == RecipeState.RUNNING_PLASMA and not self._stopping
                and self.process.plasma_active):
            self.rf_finished.emit()
            self._begin_shutdown(
                f"Tiempo máximo de RF alcanzado ({self._recipe.rf_max_on_time} s).",
                failed=False,
                origin="Tiempo máximo de RF",
            )

    def stop(self):
        if self.is_active:
            if self._state == RecipeState.WAITING_FOR_WAFER_REMOVAL:
                self._finish(
                    self._failed,
                    self._completion_message + " Receta finalizada por el usuario; la puerta queda abierta.",
                )
                return
            if self._state in (
                RecipeState.CLOSING_DOOR_AFTER_RECIPE,
                RecipeState.VERIFYING_DOOR_CLOSED_AFTER_RECIPE,
                RecipeState.POSITIONING_THROTTLE_AFTER_VENT,
            ):
                return
            if self._state == RecipeState.WAITING_FOR_WAFER:
                self._finish(False, "Inicio de receta cancelado.")
                return
            self._begin_shutdown(
                "Receta detenida por el usuario.", failed=False, origin="Usuario"
            )

    def controller_error(self, *_args):
        if not self.is_active:
            return
        message = str(_args[-1]) if _args else "Error en un controlador de proceso."
        if len(_args) >= 2:
            component = str(_args[-2])
            origin = (
                component
                if component.startswith(("Controlador ", "Secuencia "))
                else f"Controlador {component}"
            )
        else:
            origin = "Error de controlador"
        if self._stopping:
            if self._state == RecipeState.VENTING:
                self._finish(True, self._completion_message + " Error durante el venteo: " + message)
            else:
                self._shutdown_errors.append(message)
            return
        self._fail(message, origin=origin)

    def process_state_changed(self, name, enabled):
        if name == "plasma" and not enabled:
            self._rf_timer.stop()
        if self.is_active:
            signals = {
                "lamps13": {"LAMP1_ON_CMD": enabled, "LAMP3_ON_CMD": enabled},
                "lamp2": {"LAMP2_ON_CMD": enabled},
                "plasma": {"RF_ON_CMD": enabled},
            }
            self._log_event(
                f"Estado de módulo: {name} {'ACTIVADO' if enabled else 'DESACTIVADO'}",
                outputs=signals.get(name),
            )

    def module_state_changed(self, module, state):
        if self.is_active:
            value = state.value if hasattr(state, "value") else state
            self._log_event(f"Estado de módulo: {module}={value}")

    def module_action_confirmed(self, name, value):
        if self.is_active:
            self._log_event(f"Acción confirmada: {name}={value}")

    def throttle_output_signal_changed(self, name, active):
        if self.is_active and name in (
            "STEPPER_DIR", "STEPPER_HALF_STEP", "STEPPER_OUTPUT_ENABLE"
        ):
            state = "ACTIVO" if active else "INACTIVO"
            self._log_event(f"Cambio de señal throttle: {name}={state}")

    def throttle_pulse_frequency_changed(self, frequency_hz):
        if self.is_active:
            self._log_event(
                f"Frecuencia de pulsos STEPPER_STEP={float(frequency_hz):g} Hz"
            )

    def interlock_lost(self, message):
        if self.is_active and not self._stopping:
            self._fail(message, origin="Interlock o caudal MFC")

    def process_alarm(self, message):
        """Stops the recipe and returns throttle before shutdown/venting."""
        if self.is_active and not self._stopping:
            self._fail(
                message,
                return_throttle_to_rest=True,
                origin="Señales de falla de proceso",
            )

    def abort_for_hardware_failure(self, message):
        """Closes recipe state without issuing more hardware commands."""
        if not self.is_active:
            return
        self._rf_timer.stop()
        self._eop_armed = False
        self._soft_vacuum_stabilization_timer.stop()
        self._mfc_flow_confirmation_timer.stop()
        if hasattr(self.mfc, "set_flow_confirmation_mode"):
            self.mfc.set_flow_confirmation_mode(False)
        self._waiting_for_throttle_rest = False
        self._waiting_for_throttle_after_vent = False
        self._shutdown_continuation_started = True
        self._stopping = True
        self._failed = True
        self._completion_message = message
        self._completion_origin = "Falla crítica de hardware"
        self._completion_reason = message
        self._shutdown_errors = []
        self._record_shutdown_reason(self._completion_origin, message)
        self._finish(True, message)

    def vent_completed(self):
        if self._state != RecipeState.VENTING:
            return
        # MainWindow inicia el homing al recibir el mismo evento. La puerta
        # continúa sin esperar ese movimiento de fondo.
        self._open_door_after_vent()

    def _open_door_after_vent(self):
        if not self._perform_action("Abrir puerta después del venteo", self.door.open, safety=True,
                                    outputs={"DOOR_CLOSE_CMD": False, "DOOR_OPEN_CMD": True}):
            return
        if not self.is_active:
            return
        if self.door.state != DoorState.OPEN:
            self._finish(True, "Venteo completado. Verifique la apertura de puerta.")
            return
        if not self._set_state(RecipeState.WAITING_FOR_WAFER_REMOVAL):
            return
        self.wafer_removal_confirmation_requested.emit()

    def confirm_wafer_removed(self, confirmed):
        if self._state != RecipeState.WAITING_FOR_WAFER_REMOVAL:
            return
        if not confirmed:
            self._finish(
                self._failed,
                self._completion_message + " El usuario indicó que la oblea no fue retirada; la puerta queda abierta.",
            )
            return
        if not self._set_state(RecipeState.CLOSING_DOOR_AFTER_RECIPE):
            return
        if not self._perform_action(
            "Cerrar puerta después de retirar la oblea",
            self.door.close,
            safety=True,
            outputs={"DOOR_OPEN_CMD": False, "DOOR_CLOSE_CMD": True},
        ):
            return
        if self.door.state != DoorState.CLOSED:
            self._finish(True, "No se pudo ordenar el cierre de la puerta al finalizar la receta.")
            return
        if not self._set_state(RecipeState.VERIFYING_DOOR_CLOSED_AFTER_RECIPE):
            return
        self._try_finish_after_door_close()

    def _try_finish_after_door_close(self):
        if self._state != RecipeState.VERIFYING_DOOR_CLOSED_AFTER_RECIPE:
            return
        if (self._digital_state_getter("DOOR_OPEN") is not False
                or self._digital_state_getter("DOOR_CLOSE") is not True):
            return
        self._finish(self._failed, self._completion_message)

    def _prepare_throttle_before_gas_flow(self):
        if self.throttle is None or self.throttle.is_at_rest_position:
            self._start_gas_flow()
            return
        if not self._set_state(RecipeState.POSITIONING_THROTTLE):
            return
        self._waiting_for_throttle_before_gas_flow = True
        try:
            started = self.throttle.return_to_rest_for_safety()
        except Exception as error:
            self._waiting_for_throttle_before_gas_flow = False
            self._fail(
                f"No se pudo llevar la throttle a reposo antes de los MFC: {error}"
            )
            return
        if started or not self._waiting_for_throttle_before_gas_flow:
            return
        self._waiting_for_throttle_before_gas_flow = False
        self._fail("No se pudo iniciar el posicionamiento de throttle antes de los MFC.")

    def _start_gas_flow(self):
        if not self.is_active:
            return
        if not self._set_state(RecipeState.STARTING_GAS_FLOW):
            return
        if not self._perform_action(
            f"Configurar MFC1 O2 a {self._recipe.o2_flow:g} SLPM",
            lambda: self.mfc.set_flow("MFC1", self._recipe.o2_flow),
            outputs={"MFC1_SETPOINT": f"{self.mfc.flow_to_voltage('MFC1', self._recipe.o2_flow, offset=self.mfc.output_offset('MFC1', self._recipe.o2_flow)):.3f} V ({self._recipe.o2_flow:g} SLPM)"},
        ):
            return
        if not self.is_active:
            return
        if not self._perform_action(
            f"Configurar MFC2 N2 a {self._recipe.n2_flow:g} SLPM",
            lambda: self.mfc.set_flow("MFC2", self._recipe.n2_flow),
            outputs={"MFC2_SETPOINT": f"{self.mfc.flow_to_voltage('MFC2', self._recipe.n2_flow, offset=self.mfc.output_offset('MFC2', self._recipe.n2_flow)):.3f} V ({self._recipe.n2_flow:g} SLPM)"},
        ):
            return
        if not self.is_active:
            return
        if not self._perform_action("Abrir válvula MFC1", lambda: self.mfc.set_valve("MFC1", True),
                                    outputs={"MFC1_OPEN": True}):
            return
        if not self.is_active:
            return
        if not self._perform_action("Abrir válvula MFC2", lambda: self.mfc.set_valve("MFC2", True),
                                    outputs={"MFC2_OPEN": True}):
            return
        if not self.is_active:
            return
        self._confirmed_mfc_flows.clear()
        for samples in self._mfc_flow_samples.values():
            samples.clear()
        self._mfc_flow_window_started_at = {"MFC1": None, "MFC2": None}
        self._mfc_flow_window_ready.clear()
        if hasattr(self.mfc, "set_flow_confirmation_mode"):
            self.mfc.set_flow_confirmation_mode(True)
        if not self._set_state(RecipeState.WAITING_FOR_MFC_FLOWS):
            if hasattr(self.mfc, "set_flow_confirmation_mode"):
                self.mfc.set_flow_confirmation_mode(False)
            return
        self._mfc_flow_confirmation_timer.start()

    def _start_pressure_control(self):
        if (not self.is_active
                or self._state != RecipeState.WAITING_FOR_MFC_FLOWS):
            return
        if not self._set_state(RecipeState.CONTROLLING_PRESSURE):
            return
        if not self._perform_action(
            f"Activar control de presión a {self._recipe.process_pressure:g} Torr",
            lambda: self.pressure.start(
                self._recipe.process_pressure, o2_flow=self._recipe.o2_flow
            ),
            outputs={"consigna_presion": f"{self._recipe.process_pressure:g} Torr",
                     "STEPPER_OUTPUT_ENABLE": True, "STEPPER_HALF_STEP": False,
                     "STEPPER_STEP": "pulsos repetitivos omitidos"},
        ):
            return
        if not self.pressure.is_active:
            self._fail("No se pudo iniciar el control de presión.")

    def _fail(
        self, message, return_throttle_to_rest=False, origin="Falla de secuencia"
    ):
        if self._recipe_log is not None and not self._logging_failed:
            if not self._log_event(
                f"ERROR DE RECETA: {message}",
                digital_states=self._digital_snapshot(),
            ):
                return
        self.error_raised.emit(message)
        self._begin_shutdown(
            message,
            failed=True,
            return_throttle_to_rest=return_throttle_to_rest,
            origin=origin,
        )

    def _begin_shutdown(
        self, message, failed, return_throttle_to_rest=False,
        origin="Falla de secuencia",
    ):
        if self._stopping or not self.is_active:
            return
        self._rf_timer.stop()
        self._eop_armed = False
        self._door_closed_stable_timer.stop()
        self._soft_vacuum_stabilization_timer.stop()
        self._mfc_flow_confirmation_timer.stop()
        if hasattr(self.mfc, "set_flow_confirmation_mode"):
            self.mfc.set_flow_confirmation_mode(False)
        self._stopping = True
        self._waiting_for_throttle_before_gas_flow = False
        self._completion_message = message
        self._completion_origin = origin
        self._completion_reason = message
        self._failed = failed
        self._shutdown_errors = []
        self._waiting_for_throttle_rest = False
        self._shutdown_continuation_started = False
        self._record_shutdown_reason(origin, message)
        self._set_state(RecipeState.STOPPING_PROCESS)
        for label, action, outputs in (
            ("Desactivar RF/plasma", lambda: self.process.set_plasma(False), {"RF_ON_CMD": False}),
            ("Detener control de temperatura y apagar lámparas", self.temperature.stop,
             {"LAMP1_ON_CMD": False, "LAMP2_ON_CMD": False, "LAMP3_ON_CMD": False}),
            ("Apagar MFC y llevar caudales a cero", self.mfc.shutdown,
             {"MFC1_OPEN": False, "MFC1_SETPOINT": "0 V", "MFC2_OPEN": False, "MFC2_SETPOINT": "0 V"}),
            ("Detener control de presión", lambda: self.pressure.stop(return_to_rest=False),
             {"STEPPER_STEP": False, "STEPPER_OUTPUT_ENABLE": False}),
            ("Confirmar lámparas y RF apagados", self.process.stop_all,
             {"LAMP1_ON_CMD": False, "LAMP2_ON_CMD": False, "LAMP3_ON_CMD": False, "RF_ON_CMD": False}),
        ):
            try:
                self._perform_action(label, action, safety=True, outputs=outputs)
            except Exception as error:
                self._shutdown_errors.append(str(error))

        if self.throttle is None:
            self._shutdown_errors.append(
                "No hay un controlador de throttle para ordenar la apertura total."
            )
        else:
            self._waiting_for_throttle_rest = True
            try:
                started = self.throttle.return_to_open_for_safety()
            except Exception as error:
                self._waiting_for_throttle_rest = False
                self._shutdown_errors.append(
                    f"No se pudo iniciar la apertura total de la throttle: {error}"
                )
            else:
                # Completion can be synchronous when the open limit is already active.
                if started or not self._waiting_for_throttle_rest:
                    return
                self._waiting_for_throttle_rest = False

        self._continue_shutdown_after_process()

    def _on_safety_return_finished(self, success, message):
        if self._waiting_for_throttle_after_vent:
            self._waiting_for_throttle_after_vent = False
            self._log_throttle_return_after_vent(success, message, suppress_notice=True)
            self._open_door_after_vent()
            return
        if self._waiting_for_throttle_before_gas_flow and not self._stopping:
            self._waiting_for_throttle_before_gas_flow = False
            if self._recipe_log is not None and not self._logging_failed:
                self._log_event(
                    f"Posicionamiento de throttle antes de MFC: "
                    f"{'OK' if success else 'ERROR'} | {message}"
                )
            if not self.is_active:
                return
            if success and self.throttle.is_at_rest_position:
                self._start_gas_flow()
            else:
                self._fail(
                    "No se puede iniciar el flujo MFC porque la throttle "
                    f"no llegó a reposo: {message}"
                )
            return
        if not self._waiting_for_throttle_rest or not self._stopping:
            return
        self._waiting_for_throttle_rest = False
        if self._recipe_log is not None and not self._logging_failed:
            self._log_event(
                f"Apertura total de throttle: {'OK' if success else 'ERROR'} | {message}"
            )
        if not success:
            self._shutdown_errors.append(message)
        self._continue_shutdown_after_process()

    def _log_throttle_return_after_vent(self, success, message, suppress_notice=False):
        if suppress_notice:
            self._suppress_throttle_return_notice = True
        if self._recipe_log is not None and not self._logging_failed:
            self._log_event(
                f"Retorno de throttle a reposo después del venteo: "
                f"{'OK' if success else 'ERROR'} | {message}"
            )

    def _continue_shutdown_after_process(self):
        if (
            self._shutdown_continuation_started
            or not self._stopping
            or not self.is_active
        ):
            return
        self._shutdown_continuation_started = True
        if self.main_vacuum.state == MainVacuumState.RUNNING:
            try:
                self._perform_action("Desactivar Main Vacuum", self.main_vacuum.stop, safety=True,
                                     outputs={"MAIN_VACUUM_CONTROL": False})
            except Exception as error:
                self._shutdown_errors.append(str(error))
        if self.soft_vacuum.state == SoftVacuumState.RUNNING:
            try:
                self._perform_action("Desactivar Soft Vacuum", self.soft_vacuum.stop, safety=True,
                                     outputs={"SOFT_START_CONTROL": False})
            except Exception as error:
                self._shutdown_errors.append(str(error))
        if self._shutdown_errors:
            self._completion_message += " Error durante apagado seguro: " + "; ".join(self._shutdown_errors)
            self._failed = True
        if (self.main_vacuum.state == MainVacuumState.IDLE
                and self.soft_vacuum.state == SoftVacuumState.IDLE
                and not self._vacuum_started):
            self._finish(self._failed, self._completion_message)
            return
        if self.main_vacuum.state != MainVacuumState.IDLE or self.soft_vacuum.state != SoftVacuumState.IDLE:
            self._finish(True, self._completion_message + " No se pudo detener el vacío; no se inicia venteo.")
            return
        if not self._set_state(RecipeState.VENTING):
            return
        if not self._perform_action("Iniciar venteo", self.vent.start, safety=True,
                                    outputs={"VENT_VALVE_CONTROL": True}):
            return
        if not self.is_active:
            return
        if self.vent.state not in (VentState.STARTING, VentState.RUNNING):
            self._finish(True, self._completion_message + " No se pudo iniciar el venteo.")

    def _finish(self, failed, message):
        self._rf_timer.stop()
        self._eop_armed = False
        self._door_closed_stable_timer.stop()
        self._soft_vacuum_stabilization_timer.stop()
        self._mfc_flow_confirmation_timer.stop()
        if hasattr(self.mfc, "set_flow_confirmation_mode"):
            self.mfc.set_flow_confirmation_mode(False)
        self._data_sample_timer.stop()
        self._waiting_for_throttle_after_vent = False
        self._finalizing = True
        final_state = RecipeState.ERROR if failed else RecipeState.COMPLETED
        if self._recipe_log is not None and not self._logging_failed:
            final_details = (
                f"origen={self._completion_origin} | motivo={self._completion_reason}"
                if self._completion_origin is not None else message
            )
            if (self._completion_origin is not None
                    and message != self._completion_reason):
                final_details += f" | detalle_cierre={message}"
            if not self._log_event(
                f"Estado final de receta: {final_state.value} | "
                f"FIN DE RECETA | resultado={'ERROR' if failed else 'OK'} | {final_details}",
                digital_states=self._digital_snapshot(),
            ):
                failed = True
                message += " No se pudo completar el registro."
        if failed:
            final_state = RecipeState.ERROR
        if self._recipe_log is not None:
            self._recipe_log.close()
            self._log_saved = not self._logging_failed and self._recipe_log.error is None
            if not self._log_saved:
                failed = True
                if str(self._recipe_log.path) not in message:
                    message += f" El registro no pudo guardarse en {self._recipe_log.path}."
                final_state = RecipeState.ERROR
        if self._recipe_data_log is not None:
            self._recipe_data_log.close()
            self._data_log_saved = (
                not self._data_logging_failed and self._recipe_data_log.error is None
            )
            if not self._data_log_saved:
                failed = True
                if str(self._recipe_data_log.path) not in message:
                    message += f" Los datos de proceso no pudieron guardarse en {self._recipe_data_log.path}."
                final_state = RecipeState.ERROR
        self._state = final_state
        self.state_changed.emit(final_state)
        self.finished.emit(not failed, message)
        self._recipe = None
        self._stopping = False
        self._vacuum_started = False
        self._finalizing = False

    def _set_state(self, state):
        if self._recipe_log is not None and not self._logging_failed:
            if not self._log_event(
                f"Estado de receta: {state.value}",
                digital_states=self._digital_snapshot(),
            ):
                if not self._stopping:
                    return False
        self._state = state
        self.state_changed.emit(state)
        return True

    def _log_event(self, event, outputs=None, digital_states=None):
        if self._recipe_log is None or self._logging_failed:
            return False
        throttle_position_steps = (
            getattr(self.throttle, "position_steps", None)
            if self.throttle is not None else None
        )
        if self._recipe_log.record(
            event,
            self._analog_readings,
            outputs=outputs,
            throttle_position_steps=throttle_position_steps,
            digital_states=digital_states,
        ):
            return True
        self._logging_failed = True
        if self._stopping or self._finalizing:
            if self._stopping:
                self._shutdown_errors.append(f"Registro: {self._recipe_log.error}")
                self._failed = True
            return False
        self._handle_log_failure()
        return False

    def _digital_snapshot(self):
        return {
            name: self._digital_states.get(name)
            for name in RECIPE_DIGITAL_SIGNALS
        }

    def _record_shutdown_reason(self, origin, message):
        return self._log_event(
            f"INICIO DE DETENCION | origen={origin} | motivo={message}",
            digital_states=self._digital_snapshot(),
        )

    def _read_digital_state(self, name):
        try:
            value = self._digital_state_getter(name)
            return value if isinstance(value, bool) else None
        except Exception:
            return None

    def _perform_action(self, description, action, safety=False, outputs=None):
        if self._stopping and not safety:
            return False
        was_stopping = self._stopping
        if self._logging_failed:
            if not safety:
                return False
        elif not self._log_event(f"ACCION: {description}", outputs=outputs):
            if not was_stopping or not safety:
                return False
        action()
        return safety or not self._stopping

    def _handle_log_failure(self):
        if self._recipe_log is None:
            return
        self._logging_failed = True
        message = (
            f"No se pudo guardar el registro de receta en {self._recipe_log.path}: "
            f"{self._recipe_log.error or 'error de escritura'}"
        )
        if self.is_active:
            self._begin_shutdown(
                message, failed=True, origin="Fallo del registro de receta"
            )
        else:
            self._finish(True, message)

    def _handle_data_log_failure(self):
        if self._recipe_data_log is None:
            return
        self._data_logging_failed = True
        self._data_sample_timer.stop()
        message = (
            f"No se pudieron guardar las variables de proceso en "
            f"{self._recipe_data_log.path}: {self._recipe_data_log.error or 'error de escritura'}"
        )
        if self.is_active:
            self._begin_shutdown(
                message, failed=True, origin="Fallo del registro CSV"
            )
        else:
            self._finish(True, message)
