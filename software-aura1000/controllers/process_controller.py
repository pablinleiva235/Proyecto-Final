"""Control de lámparas/plasma y supervisión de sus señales de falla."""

import time
from PyQt5.QtCore import QObject, QTimer, pyqtSignal


class ProcessController(QObject):
    operation_error = pyqtSignal(str, str)
    alarm_raised = pyqtSignal(str)
    warning_raised = pyqtSignal(str)
    fault_monitoring_failed = pyqtSignal(str, str)
    state_changed = pyqtSignal(str, bool)
    fault_status_changed = pyqtSignal(str, bool)

    IGNITION_DELAY_S = 2.0
    LAMP_FAULT_CONFIRMATION_READS = 2

    def __init__(
        self,
        hardware,
        can_operate=None,
        can_enable_plasma=None,
        parent=None,
        mfc_controller=None,
    ):
        super().__init__(parent)
        self._hardware = hardware
        self._can_operate = can_operate or (lambda: True)
        self._can_enable_plasma = can_enable_plasma or (lambda: True)
        self._mfc_controller = mfc_controller
        self._lamps13 = False
        self._lamp2 = False
        self._plasma = False
        self._plasma_started_at = 0.0
        self._plasma_grace_debug_reported = False
        self._warning_shown = False
        self._lamp_fault_reads = {
            "LAMP1_FAIL": 0,
            "LAMP2_FAIL": 0,
            "LAMP3_FAIL": 0,
        }
        self._pulse_timer = QTimer(self)
        self._pulse_timer.setSingleShot(True)
        self._pulse_timer.timeout.connect(self._finish_lamps13)

    def set_controls_enabled(self, enabled):
        if not enabled:
            self.stop_all()

    @property
    def lamps13_active(self):
        return self._lamps13

    @property
    def lamp2_active(self):
        return self._lamp2

    @property
    def plasma_active(self):
        return self._plasma

    def fault_monitoring_state(self):
        """Indica qué entradas de falla están habilitadas para interpretación."""
        plasma_grace_passed = (
            self._plasma
            and time.monotonic() - self._plasma_started_at > self.IGNITION_DELAY_S
        )
        return {
            "LAMP1_FAIL": self._lamps13,
            "LAMP2_FAIL": self._lamp2,
            "LAMP3_FAIL": self._lamps13,
            "PLASMA_FAIL": plasma_grace_passed,
        }

    def start_lamps13(self, seconds):
        hardware_attempted = False
        try:
            duration = float(seconds)
            if not 0 < duration <= 28:
                raise ValueError("El pulso debe durar más de 0 y hasta 28 segundos.")
            self._require_operation()
            hardware_attempted = True
            self._write("LAMP1_ON_CMD", True)
            self._write("LAMP3_ON_CMD", True)
            self._lamp_fault_reads["LAMP1_FAIL"] = 0
            self._lamp_fault_reads["LAMP3_FAIL"] = 0
            self._lamps13 = True
            self._pulse_timer.start(round(duration * 1000))
            self.state_changed.emit("lamps13", True)
        except Exception as error:
            if hardware_attempted:
                for signal in ("LAMP1_ON_CMD", "LAMP3_ON_CMD"):
                    try:
                        self._write(signal, False)
                    except Exception:
                        pass
                self._lamps13 = False
                self.state_changed.emit("lamps13", False)
            self.operation_error.emit("Lámparas 1 y 3", str(error))

    def set_lamps13(self, enabled):
        """Mantiene L1/L3 en el estado solicitado, sin temporizador de pulso."""
        enabled = bool(enabled)
        try:
            if enabled:
                self._require_operation()
            self._pulse_timer.stop()
            self._write("LAMP1_ON_CMD", enabled)
            self._write("LAMP3_ON_CMD", enabled)
            if not enabled:
                self._lamp_fault_reads["LAMP1_FAIL"] = 0
                self._lamp_fault_reads["LAMP3_FAIL"] = 0
            self._lamps13 = enabled
            self.state_changed.emit("lamps13", enabled)
            return True
        except Exception as error:
            # A partial write must not leave one outer lamp energized.
            for signal in ("LAMP1_ON_CMD", "LAMP3_ON_CMD"):
                try:
                    self._write(signal, False)
                except Exception:
                    pass
            self._lamps13 = False
            self.state_changed.emit("lamps13", False)
            self.operation_error.emit("L?mparas 1 y 3", str(error))
            return False

    def set_lamp2(self, enabled):
        return self._set_output("LAMP2_ON_CMD", "lamp2", enabled)

    def set_plasma(self, enabled):
        if enabled:
            try:
                self._require_operation()
                if not self._can_enable_plasma():
                    raise RuntimeError("Para activar plasma, abra MFC1 y configure una consigna de O₂ mayor que cero.")
                self._write("RF_ON_CMD", True)
                self._plasma = True
                self._plasma_started_at = time.monotonic()
                self._plasma_grace_debug_reported = False
                self.state_changed.emit("plasma", True)
                return True
            except Exception as error:
                try:
                    self._write("RF_ON_CMD", False)
                except Exception:
                    pass
                self._plasma = False
                self._plasma_grace_debug_reported = False
                self.state_changed.emit("plasma", False)
                # debugg de contorl de lamparas y plasma
                print(f"[PLASMA] Error al activar: {error}")
                self.operation_error.emit("Plasma", str(error))
                return False
        else:
            return self._set_output("RF_ON_CMD", "plasma", False)

    def check_faults(self):
        def read_fault_input(signal_name):
            try:
                return self._hardware.digital_read(signal_name)
            except Exception as error:
                raise RuntimeError(f"{signal_name}: {error}") from error

        try:
            lamp1 = self._lamps13 and read_fault_input("LAMP1_FAIL")
            lamp2 = self._lamp2 and read_fault_input("LAMP2_FAIL")
            lamp3 = self._lamps13 and read_fault_input("LAMP3_FAIL")
            raw_lamp_faults = {
                "LAMP1_FAIL": bool(lamp1),
                "LAMP2_FAIL": bool(lamp2),
                "LAMP3_FAIL": bool(lamp3),
            }
            active_lamps = {
                "LAMP1_FAIL": self._lamps13,
                "LAMP2_FAIL": self._lamp2,
                "LAMP3_FAIL": self._lamps13,
            }
            for signal_name, is_active in active_lamps.items():
                if not is_active or not raw_lamp_faults[signal_name]:
                    self._lamp_fault_reads[signal_name] = 0
                else:
                    self._lamp_fault_reads[signal_name] += 1
            lamp1 = self._lamp_fault_reads["LAMP1_FAIL"] >= self.LAMP_FAULT_CONFIRMATION_READS
            lamp2 = self._lamp_fault_reads["LAMP2_FAIL"] >= self.LAMP_FAULT_CONFIRMATION_READS
            lamp3 = self._lamp_fault_reads["LAMP3_FAIL"] >= self.LAMP_FAULT_CONFIRMATION_READS
            plasma_elapsed = time.monotonic() - self._plasma_started_at
            plasma_grace_passed = (
                self._plasma and plasma_elapsed > self.IGNITION_DELAY_S
            )
            plasma_fail_state = (
                read_fault_input("PLASMA_FAIL") if plasma_grace_passed else False
            )
            plasma = plasma_grace_passed and plasma_fail_state
            for signal_name, failed in (
                ("LAMP1_FAIL", lamp1),
                ("LAMP2_FAIL", lamp2),
                ("LAMP3_FAIL", lamp3),
                ("PLASMA_FAIL", plasma),
            ):
                if failed:
                    self.fault_status_changed.emit(signal_name, True)
            if plasma_grace_passed and not self._plasma_grace_debug_reported:
                self._plasma_grace_debug_reported = True
                # debugg de contorl de lamparas y plasma
                print(
                    f"[PLASMA] Venció la gracia de ignición: "
                    f"{plasma_elapsed:.2f} s; PLASMA_FAIL lógico="
                    f"{'ACTIVO' if plasma_fail_state else 'INACTIVO'}; "
                    f"alarma={'SÍ' if plasma else 'NO'}."
                )
            warning = read_fault_input("MAGNETRON_WARNING")
            overheat = read_fault_input("MAGNETRON_OVERHEAT")
        except Exception as error:
            # debugg de contorl de lamparas y plasma
            print(f"[PROCESO] Error de monitoreo de entradas de falla: {error}")
            self.fault_monitoring_failed.emit(
                "Entradas de falla de proceso", str(error)
            )
            return

        try:
            failures = []
            if lamp1: failures.append("Falla en lámpara 1 (pérdida de corriente).")
            if lamp2: failures.append("Falla en lámpara 2 (pérdida de corriente).")
            if lamp3: failures.append("Falla en lámpara 3 (pérdida de corriente).")
            if plasma: failures.append("Falla en plasma (no encendió o se interrumpió la RF).")
            if overheat: failures.append("Sobretemperatura del magnetrón.")
            if failures:
                # debugg de contorl de lamparas y plasma
                print(f"[PROCESO] Falla crítica detectada: {'; '.join(failures)}")
                try:
                    self.stop_all()
                except Exception as error:
                    self.operation_error.emit("Apagado por falla crítica", str(error))
                self._close_mfc_valves()
                try:
                    self._write("ALARM_INDICATION", True)
                except Exception as error:
                    self.operation_error.emit("Indicador de alarma", str(error))
                self.alarm_raised.emit("\n".join(failures))
            elif warning and not self._warning_shown:
                self._warning_shown = True
                self._write("ALARM_INDICATION", True)
                self.warning_raised.emit("El magnetrón alcanzó la señal de advertencia de temperatura.")
            elif not warning:
                self._warning_shown = False
                self._write("ALARM_INDICATION", False)
        except Exception as error:
            self.operation_error.emit("Monitoreo de fallas", str(error))

    def _close_mfc_valves(self):
        if self._mfc_controller is None:
            return
        for mfc_name in ("MFC1", "MFC2"):
            try:
                self._mfc_controller.set_valve(mfc_name, False)
            except Exception as error:
                self.operation_error.emit(
                    f"Cierre de {mfc_name}", str(error)
                )

    def stop_all(self):
        self._pulse_timer.stop()
        errors = []
        for signal in ("LAMP1_ON_CMD", "LAMP2_ON_CMD", "LAMP3_ON_CMD", "RF_ON_CMD"):
            try:
                self._write(signal, False)
            except Exception as error:
                errors.append(f"{signal}: {error}")
        self._lamps13 = self._lamp2 = self._plasma = False
        for signal_name in self._lamp_fault_reads:
            self._lamp_fault_reads[signal_name] = 0
        self._plasma_started_at = 0.0
        self._plasma_grace_debug_reported = False
        for name in ("lamps13", "lamp2", "plasma"):
            self.state_changed.emit(name, False)
        if errors:
            raise RuntimeError("; ".join(errors))

    def _finish_lamps13(self):
        try:
            self._write("LAMP1_ON_CMD", False)
            self._write("LAMP3_ON_CMD", False)
            self._lamps13 = False
            self._lamp_fault_reads["LAMP1_FAIL"] = 0
            self._lamp_fault_reads["LAMP3_FAIL"] = 0
            self.state_changed.emit("lamps13", False)
        except Exception as error:
            self.operation_error.emit("Lámparas 1 y 3", str(error))

    def _set_output(self, signal, state_name, enabled):
        try:
            if enabled:
                self._require_operation()
            self._write(signal, bool(enabled))
            setattr(self, "_" + state_name, bool(enabled))
            if state_name == "lamp2":
                self._lamp_fault_reads["LAMP2_FAIL"] = 0
            self.state_changed.emit(state_name, bool(enabled))
            if state_name == "plasma" and not enabled:
                self._plasma_started_at = 0.0
            return True
        except Exception as error:
            if enabled:
                try:
                    self._write(signal, False)
                except Exception:
                    pass
                setattr(self, "_" + state_name, False)
                self.state_changed.emit(state_name, False)
            self.operation_error.emit(state_name, str(error))
            return False

    def _require_operation(self):
        if not self._can_operate():
            raise RuntimeError("Para activar lámparas o plasma, el vacío principal debe estar activo y la puerta cerrada.")

    def _write(self, signal, active):
        if self._hardware.digital_read("DRIVER_ENABLE") is not True:
            raise RuntimeError("DRIVER_ENABLE debe estar activo para modificar las salidas de proceso.")
        try:
            self._hardware.digital_set(signal, active)
            if signal in (
                "LAMP1_ON_CMD",
                "LAMP2_ON_CMD",
                "LAMP3_ON_CMD",
                "RF_ON_CMD",
            ):
                # debugg de contorl de lamparas y plasma
                print(
                    f"[PROCESO] Señal {signal} cambiada a "
                    f"{'ACTIVO' if active else 'INACTIVO'}."
                )
        except Exception as error:
            if signal in (
                "LAMP1_ON_CMD",
                "LAMP2_ON_CMD",
                "LAMP3_ON_CMD",
                "RF_ON_CMD",
            ):
                # debugg de contorl de lamparas y plasma
                print(f"[PROCESO] Error al cambiar {signal}: {error}")
            raise
