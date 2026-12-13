"""Secuencia de apagado seguro del equipo y venteo condicional."""

from PyQt5.QtCore import QObject, pyqtSignal

from config.digital_signals import DIGITALSIGNALS
from logic.vent_sequence import VentState
from services.shutdown_log import ShutdownLog


class ShutdownSequence(QObject):
    sequence_completed = pyqtSignal()
    sequence_error = pyqtSignal(str)

    def __init__(
        self,
        hardware,
        soft_vacuum_sequence,
        main_vacuum_sequence,
        vent_sequence,
        preserve_driver_enabled=False,
        parent=None,
        preserve_filament_enabled=False,
    ):
        super().__init__(parent)
        self._hardware = hardware
        self._soft_vacuum_sequence = soft_vacuum_sequence
        self._main_vacuum_sequence = main_vacuum_sequence
        self._vent_sequence = vent_sequence
        self._preserve_driver_enabled = preserve_driver_enabled
        self._preserve_filament_enabled = preserve_filament_enabled
        self._shutdown_log = None
        self._errors = []
        self._running = False
        self._vent_handler_connected = False

    def start(self):
        """Apaga los módulos y, si aún hay vacío, espera el venteo."""
        if self._running:
            return
        self._running = True
        self._errors = []
        self._shutdown_log = ShutdownLog()
        self._log("Inicio del apagado seguro")
        self._errors.extend(self._shutdown_log.errors)

        if not self._enable_driver_for_shutdown():
            if self._preserve_driver_enabled:
                self._keep_driver_enabled()
            else:
                self._restore_driver_initial_state()
            self._log(
                "Se omitió la escritura de módulos porque DRIVER_ENABLE "
                "no pudo confirmarse activo."
            )
            self._finish()
            return

        self._shutdown_sequences()
        self._apply_safe_hardware_state("Estado seguro global previo al venteo")
        self._check_vacuum_and_vent()

    def _enable_driver_for_shutdown(self):
        try:
            if self._hardware.digital_read("DRIVER_ENABLE") is not True:
                self._hardware.digital_set("DRIVER_ENABLE", True)
            if self._hardware.digital_read("DRIVER_ENABLE") is not True:
                raise RuntimeError("la lectura física continúa inactiva")
            self._log_result(
                "DRIVER_ENABLE para apagado", True,
                "salida activa confirmada físicamente",
            )
            return True
        except Exception as error:
            self._add_error(
                f"No se pudo confirmar DRIVER_ENABLE activa para el apagado: {error}",
                "DRIVER_ENABLE para apagado", error,
            )
            return False

    def _keep_driver_enabled(self):
        try:
            self._hardware.digital_set("DRIVER_ENABLE", True)
            if self._hardware.digital_read("DRIVER_ENABLE") is not True:
                raise RuntimeError("la lectura física continúa inactiva")
            self._log_result(
                "DRIVER_ENABLE para salida de mantenimiento", True,
                "salida activa confirmada físicamente",
            )
        except Exception as error:
            self._add_error(
                f"No se pudo mantener DRIVER_ENABLE activo: {error}",
                "DRIVER_ENABLE para salida de mantenimiento", error,
            )

    def _restore_driver_initial_state(self):
        config = DIGITALSIGNALS["DRIVER_ENABLE"]
        initial_active = int(config["initial_state"]) == int(config["active_state"])
        try:
            self._hardware.digital_set("DRIVER_ENABLE", initial_active)
            if self._hardware.digital_read("DRIVER_ENABLE") is not initial_active:
                raise RuntimeError("la lectura física no coincide con initial_state")
            self._log_result(
                "DRIVER_ENABLE estado inicial", True,
                f"estado lógico confirmado={initial_active}",
            )
        except Exception as error:
            self._add_error(
                f"No se pudo restaurar DRIVER_ENABLE a initial_state: {error}",
                "DRIVER_ENABLE estado inicial", error,
            )

    def _shutdown_sequences(self):
        for name, sequence in (
            ("Venteo previo", self._vent_sequence),
            ("Vacío principal", self._main_vacuum_sequence),
            ("Soft Vacuum", self._soft_vacuum_sequence),
        ):
            self._log(f"{name}: inicio")
            try:
                sequence.shutdown()
                self._log_result(name, True)
            except Exception as error:
                self._add_error(f"{name}: {error}", name, error)

    def _apply_safe_hardware_state(self, label):
        try:
            hardware_errors = self._hardware.shutdown_state(
                result_callback=self._shutdown_log.log_result,
                preserve_driver_enabled=self._preserve_driver_enabled,
                preserve_filament_enabled=self._preserve_filament_enabled,
            )
            for error in hardware_errors or []:
                self._errors.append(error)
                self._log(error)
        except Exception as error:
            self._add_error(f"{label}: {error}", label, error)

    def _check_vacuum_and_vent(self):
        try:
            atm_active = self._hardware.digital_read("ATM_SWITCH")
            if not isinstance(atm_active, bool):
                raise RuntimeError("la lectura no devolvió un estado booleano")
            self._log_result(
                "Lectura ATM_SWITCH", True,
                f"atmósfera={'confirmada' if atm_active else 'no confirmada'}",
            )
        except Exception as error:
            self._add_error(f"No se pudo leer ATM_SWITCH: {error}", "Lectura ATM_SWITCH", error)
            self._apply_safe_hardware_state("Estado seguro tras fallo de ATM_SWITCH")
            self._finish()
            return

        if atm_active:
            self._log("ATM_SWITCH indica atmósfera; no se requiere venteo.")
            self._finish()
            return

        self._log("ATM_SWITCH indica vacío; se requiere venteo.")
        if not self._ensure_driver_for_vent():
            self._apply_safe_hardware_state("Estado seguro tras fallo de DRIVER_ENABLE")
            self._finish()
            return

        if not self._vent_handler_connected:
            self._vent_sequence.vent_completed.connect(self._handle_vent_completed)
            self._vent_sequence.sequence_error.connect(self._handle_vent_error)
            self._vent_handler_connected = True
        try:
            self._vent_sequence.start()
            if self._vent_sequence.state != VentState.RUNNING:
                raise RuntimeError("la secuencia no quedó en estado RUNNING")
            self._log_result("Inicio del venteo", True, "esperando confirmación de atmósfera")
        except Exception as error:
            self._add_error(f"No se pudo iniciar el venteo: {error}", "Inicio del venteo", error)
            self._apply_safe_hardware_state("Estado seguro tras fallo al iniciar venteo")
            self._finish()

    def _ensure_driver_for_vent(self):
        try:
            if self._hardware.digital_read("DRIVER_ENABLE") is not True:
                self._hardware.digital_set("DRIVER_ENABLE", True)
            if self._hardware.digital_read("DRIVER_ENABLE") is not True:
                raise RuntimeError("la lectura física continúa inactiva")
            self._log_result(
                "DRIVER_ENABLE para venteo", True,
                "salida activa confirmada físicamente",
            )
            return True
        except Exception as error:
            self._add_error(
                f"No se pudo habilitar DRIVER_ENABLE para el venteo: {error}",
                "DRIVER_ENABLE para venteo", error,
            )
            return False

    def _handle_vent_completed(self):
        if not self._running:
            return
        self._log_result("Venteo", True, "atmósfera confirmada y válvula cerrada")
        self._apply_safe_hardware_state("Estado seguro global posterior al venteo")
        self._finish()

    def _handle_vent_error(self, message):
        if not self._running:
            return
        self._errors.append(f"Venteo: {message}")
        self._log_result("Venteo", False, str(message))
        self._apply_safe_hardware_state("Estado seguro tras error de venteo")
        self._finish()

    def _add_error(self, message, name, error):
        self._errors.append(message)
        self._log_result(name, False, str(error))

    def _log(self, message):
        self._shutdown_log.log(message)

    def _log_result(self, name, success, detail=""):
        self._shutdown_log.log_result(name, success, detail)

    def _finish(self):
        if not self._running:
            return
        if self._shutdown_log is not None:
            self._errors.extend(
                error for error in self._shutdown_log.errors
                if error not in self._errors
            )
            if self._errors:
                self._log("Apagado finalizado con fallas: " + " | ".join(self._errors))
            else:
                self._log("Apagado finalizado sin fallas")
            self._shutdown_log.close()
            self._errors.extend(
                error for error in self._shutdown_log.errors
                if error not in self._errors
            )
        errors = self._errors.copy()
        self._running = False
        if errors:
            self.sequence_error.emit(" | ".join(errors))
        self.sequence_completed.emit()
