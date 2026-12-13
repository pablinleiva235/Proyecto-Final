from PyQt5.QtWidgets import (
    QApplication,
    QMainWindow,
    QWidget,
    QVBoxLayout,
    QStackedWidget,
    QMessageBox,
    QDialog,
)
from PyQt5.QtCore import pyqtSignal

from config_gui.strings import (
    APP_TITLE,
    EXIT_CONFIRMATION_TITLE,
    EXIT_CONFIRMATION_MESSAGE,
    MAINTENANCE_EXIT_CONFIRMATION_TITLE,
    MAINTENANCE_EXIT_CONFIRMATION_MESSAGE,
    MAINTENANCE_SHUTDOWN_ERROR_TITLE,
)
from config_gui.constants import (WELCOME_SCREEN, STARTUP_SCREEN, MAINTAINER_SCREEN, STATISTICS_SCREEN, NORMAL_OPERATION_SCREEN)
from config_gui.maintainer_signals import (MAINTAINER_SIGNALS,MAINTAINER_OUTPUT_SIGNALS)

from controllers.navigation_controller import NavigationController
from controllers.signal_controller import SignalController
from controllers.interlock_controller import InterlockController
from controllers.analog_signal_controller import AnalogSignalController
from controllers.mfc_controller import MFCController
from controllers.throttle_controller import ThrottleController
from controllers.pressure_controller import PressureController
from controllers.process_controller import ProcessController
from controllers.temperature_controller import TemperatureController
from PyQt5.QtCore import QTimer
from config_gui.app_config import USE_MOCK_HARDWARE
from config.digital_signals import DIGITALSIGNALS
from config.pressure_limits import THROTTLE_REST_PRESSURE_THRESHOLD_TORR
from logic.door_sequence import DoorState

from gui.widgets.top_bar_widget import TopBarWidget
from gui.welcome_screen import WelcomeScreen
from gui.maintainer_screen import MaintainerScreen
from gui.statistics_screen import StatisticsScreen
from gui.normal_operation_screen import NormalOperationScreen
from gui.startup_screen import StartupScreen
from gui.login_dialog import LoginDialog
from gui.settings_dialog import SettingsDialog
from gui.mfc_calibration_dialog import MFCCalibrationDialog
from services.maintenance_data_log import MaintenanceDataLog
from gui.widgets.localization import translate_widget_tree
import config_gui.strings as strings

from logic.door_sequence import DoorSequence
from logic.soft_vacuum_sequence import (SoftVacuumSequence, SoftVacuumState)
from logic.main_vacuum_sequence import (MainVacuumSequence, MainVacuumState)
from logic.vent_sequence import (VentSequence, VentState)
from logic.recipe_sequence import RecipeSequence, RecipeState

# gui-developement
class MainWindow(QMainWindow):

    exit_requested = pyqtSignal()
    emergency_shutdown_requested = pyqtSignal()

    def __init__(
        self,
        hardware,
        door_sequence,
        soft_vacuum_sequence,
        main_vacuum_sequence,
        vent_sequence,
        settings_manager=None,
        use_mock_hardware=USE_MOCK_HARDWARE,
        shutdown_sequence=None,
        startup_screen=None,
    ):
        super().__init__()

        self.hardware = hardware

        self.door_sequence = door_sequence
        self.soft_vacuum_sequence = soft_vacuum_sequence
        self.main_vacuum_sequence = main_vacuum_sequence
        self.vent_sequence = vent_sequence
        self.shutdown_sequence = shutdown_sequence
        self._maintenance_shutdown_pending = False
        self._maintenance_shutdown_error = None
        self.settings_manager = settings_manager
        self.use_mock_hardware = bool(use_mock_hardware)
        self.startup_screen = startup_screen or StartupScreen()
        self._mfc_calibration_dialogs = {}


        self.create_widgets()
        self.setup_layout()
        self.connect_signals()
        self.update_texts()

        self._show_welcome_screen()

    def closeEvent(self, event):
        self._stop_maintenance_recording()
        super().closeEvent(event)


    def create_widgets(self):
        # Configura la ventana principal
        self.setWindowTitle(APP_TITLE)

        # Componentes principales de la aplicación
        self.central_widget = QWidget()
        self.top_bar = TopBarWidget(simulation_mode=self.use_mock_hardware)
        self.top_bar.hide()
        self.stack = QStackedWidget()

        # Pantallas
        self.welcome_screen = WelcomeScreen()
        self.maintainer_screen = MaintainerScreen()
        self.statistics_screen = StatisticsScreen()
        self.normal_operation_screen = NormalOperationScreen(
            use_mock_hardware=self.use_mock_hardware
        )

        # Controlador de navegación
        self.navigation_controller = NavigationController(self.stack)

        # Registra las pantallas con nombres lógicos
        self.navigation_controller.register_screen(
            STARTUP_SCREEN,
            self.startup_screen,
        )
        self.navigation_controller.register_screen(
            WELCOME_SCREEN,
            self.welcome_screen,
        )
        self.navigation_controller.register_screen(
            MAINTAINER_SCREEN,
            self.maintainer_screen,
        )
        self.navigation_controller.register_screen(
            STATISTICS_SCREEN,
            self.statistics_screen,
        )
        self.navigation_controller.register_screen(
            NORMAL_OPERATION_SCREEN,
            self.normal_operation_screen,
        )

        # Inicializa la interfaz real con el hardware del Plasma Asher.
        # Controlador encargado del monitoreo y control de señales digitales.
        self.signal_controller = SignalController(
            hardware=self.hardware,
            monitored_signals=MAINTAINER_SIGNALS,
            output_signals=MAINTAINER_OUTPUT_SIGNALS,
            poll_interval_ms=100,
            can_toggle=self._can_toggle_manual_output,
        )
        self._driver_read_error = False

        # Controlador de interlocks - Determina el uso seguro de las secuencias según el estado del equipo
        self.interlock_controller = InterlockController(
            door_sequence=self.door_sequence,
            soft_vacuum_sequence=self.soft_vacuum_sequence,
            main_vacuum_sequence=self.main_vacuum_sequence,
            vent_sequence=self.vent_sequence,
            driver_enabled=lambda: (
                not self._driver_read_error
                and self.hardware.digital_read("DRIVER_ENABLE")
            ),
            processes_inactive=lambda: not (
                self.process_controller.lamps13_active
                or self.process_controller.lamp2_active
                or self.process_controller.plasma_active
            ),
        )

        self.analog_controller = AnalogSignalController(
            hardware=self.hardware,
            monitored_signals=(
                "BARATRON", "CHAMBER_TEMP", "MFC1_FLOW", "MFC2_FLOW",
                "EOP",
            ),
            poll_interval_ms=100,
            parent=self,
        )
        self.mfc_controller = MFCController(
            hardware=self.hardware,
            can_operate=self._can_control_process_modules,
            parent=self,
        )
        self.throttle_controller = ThrottleController(
            hardware=self.hardware,
            can_operate=self._can_move_throttle,
            can_operate_process=self._can_operate_throttle_process,
            parent=self,
        )
        self.pressure_controller = PressureController(
            throttle_controller=self.throttle_controller,
            can_operate=self._can_operate_throttle_process,
            parent=self,
        )
        self.process_controller = ProcessController(
            hardware=self.hardware,
            can_operate=self._can_control_process_modules,
            can_enable_plasma=self.mfc_controller.can_enable_plasma,
            mfc_controller=self.mfc_controller,
            parent=self,
        )
        self.temperature_controller = TemperatureController(
            process_controller=self.process_controller,
            can_operate=self._can_control_process_modules,
            parent=self,
        )
        self.recipe_sequence = RecipeSequence(
            door_sequence=self.door_sequence,
            soft_vacuum_sequence=self.soft_vacuum_sequence,
            main_vacuum_sequence=self.main_vacuum_sequence,
            vent_sequence=self.vent_sequence,
            mfc_controller=self.mfc_controller,
            pressure_controller=self.pressure_controller,
            temperature_controller=self.temperature_controller,
            process_controller=self.process_controller,
            digital_state_getter=self.signal_controller.get_last_state,
            parent=self,
            digital_state_setter=self.hardware.digital_set,
            digital_hardware_reader=self.hardware.digital_read,
            throttle_controller=self.throttle_controller,
            can_return_throttle_after_vent=self._can_return_throttle_after_vent,
        )
        self.module_monitor_timer = QTimer(self)
        self.module_monitor_timer.setInterval(100)
        self.module_monitor_timer.timeout.connect(self._monitor_migrated_modules)
        self._driver_enable_retry_timer = QTimer(self)
        self._driver_enable_retry_timer.setSingleShot(True)
        self._driver_enable_retry_timer.setInterval(15)
        self._driver_enable_retry_timer.timeout.connect(
            lambda: self._attempt_normal_operation_driver_enable(2)
        )
        self._module_access = False
        self._emergency_shutdown_in_progress = False
        self._maintenance_low_pressure_seen = False
        self._maintenance_data_values = {}
        self._maintenance_data_log = None
        self._maintenance_sample_timer = QTimer(self)
        self._maintenance_sample_timer.setInterval(1000)
        self._maintenance_sample_timer.timeout.connect(self._record_maintenance_sample)
        self._maintenance_timeout_timer = QTimer(self)
        self._maintenance_timeout_timer.setSingleShot(True)
        self._maintenance_timeout_timer.setInterval(180000)
        self._maintenance_timeout_timer.timeout.connect(self._stop_maintenance_recording)

        self.door_sequence.set_can_open(
            self.interlock_controller.can_open_door
        )
        self.door_sequence.set_can_operate(
            self.interlock_controller.can_operate_sequences
        )
        self.soft_vacuum_sequence.set_can_start(
            self.interlock_controller.can_start_soft_vacuum
        )
        self.soft_vacuum_sequence.set_can_operate(
            self.interlock_controller.can_operate_sequences
        )
        self.main_vacuum_sequence.set_can_start(
            self.interlock_controller.can_start_main_vacuum
        )
        self.main_vacuum_sequence.set_can_stop(
            self.interlock_controller.can_stop_main_vacuum
        )
        self.main_vacuum_sequence.set_can_operate(
            self.interlock_controller.can_operate_sequences
        )
        self.vent_sequence.set_can_start(
            self.interlock_controller.can_start_vent
        )
        self.vent_sequence.set_can_operate(
            self.interlock_controller.can_operate_sequences
        )
        
    def setup_layout(self):
        # Organiza la barra superior y el contenido principal
        main_layout = QVBoxLayout()
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        main_layout.addWidget(self.top_bar)
        main_layout.addWidget(self.stack)

        self.central_widget.setLayout(main_layout)
        self.setCentralWidget(self.central_widget)

    def show_startup_screen(self):
        """Muestra el preencendido dentro de la ventana principal."""
        self.top_bar.hide()
        self.navigation_controller.show_screen(STARTUP_SCREEN)

    def show_application_home(self):
        """Muestra la bienvenida y la barra superior tras el preencendido."""
        self.navigation_controller.show_screen(WELCOME_SCREEN)
        self.top_bar.show()

    def connect_signals(self):
        self._schematic_module_states = {
            "door": self.door_sequence.state,
            "soft_vacuum": self.soft_vacuum_sequence.state,
            "main_vacuum": self.main_vacuum_sequence.state,
            "vent": self.vent_sequence.state,
            "mfc1": False,
            "mfc2": False,
            "mfc1_error": False,
            "mfc2_error": False,
            "temperature": self.temperature_controller.state,
            "plasma": self.process_controller.plasma_active,
        }

        # Solicita autenticación para ingresar al modo Maintainer
        self.welcome_screen.maintainer_requested.connect(
            self._request_maintainer_access
        )

        self.welcome_screen.statistics_requested.connect(
            self._show_statistics_screen
        )
        self.welcome_screen.normal_operation_requested.connect(
            self._show_normal_operation_screen
        )

        # Navegación hacia la pantalla de bienvenida
        self.maintainer_screen.back_requested.connect(
            self._request_maintenance_exit
        )
        self.maintainer_screen.maintenance_record_toggle_requested.connect(
            self._toggle_maintenance_recording
        )
        self.statistics_screen.back_requested.connect(
            self._show_welcome_screen
        )
        self.normal_operation_screen.back_requested.connect(
            self._show_welcome_screen
        )
        self.normal_operation_screen.start_recipe_requested.connect(self._start_recipe)
        self.normal_operation_screen.stop_recipe_requested.connect(self._stop_recipe)
        self.normal_operation_screen.diagram_image.chamber_clicked.connect(
            self._toggle_door_from_normal_operation
        )
        self.recipe_sequence.state_changed.connect(self._handle_recipe_state)
        self.recipe_sequence.rf_finished.connect(self._handle_rf_finished)
        self.recipe_sequence.wafer_confirmation_requested.connect(self._confirm_recipe_wafer)
        self.recipe_sequence.wafer_removal_confirmation_requested.connect(
            self._confirm_recipe_wafer_removal
        )
        self.recipe_sequence.error_raised.connect(self._handle_recipe_error)
        self.recipe_sequence.finished.connect(self._handle_recipe_finished)
        self.recipe_sequence.state_changed.connect(self._sync_schematic_diagram)
        self.door_sequence.state_changed.connect(
            lambda state: self._set_schematic_module_state("door", state)
        )
        self.soft_vacuum_sequence.state_changed.connect(
            lambda state: self._set_schematic_module_state("soft_vacuum", state)
        )
        self.main_vacuum_sequence.state_changed.connect(
            lambda state: self._set_schematic_module_state("main_vacuum", state)
        )
        self.vent_sequence.state_changed.connect(
            lambda state: self._set_schematic_module_state("vent", state)
        )
        self.mfc_controller.valve_state_changed.connect(
            self._handle_schematic_mfc_state
        )
        self.mfc_controller.operation_error.connect(
            self._handle_schematic_mfc_error
        )
        self.temperature_controller.state_changed.connect(
            lambda state: self._set_schematic_module_state("temperature", state)
        )
        self.process_controller.state_changed.connect(
            self._handle_schematic_process_state
        )

        if self.shutdown_sequence is not None:
            self.shutdown_sequence.sequence_error.connect(
                self._handle_maintenance_shutdown_error
            )
            self.shutdown_sequence.sequence_completed.connect(
                self._handle_maintenance_shutdown_completed
            )

        # Solicitud global de salida
        self.top_bar.exit_requested.connect(
            self.exit_requested.emit
        )
        self.top_bar.settings_requested.connect(self._open_settings_dialog)
        if self.settings_manager is not None:
            self.settings_manager.language_changed.connect(self.update_texts)
            self.settings_manager.theme_changed.connect(
                self.normal_operation_screen.set_theme
            )
            self.settings_manager.theme_changed.connect(
                self.statistics_screen.set_theme
            )
            self.normal_operation_screen.set_theme(self.settings_manager.theme)
            self.statistics_screen.set_theme(self.settings_manager.theme)


        # ===================================================================================
        # Conexión con SignalController - (control de señales digitales en mantainer_screen)
        # ===================================================================================
        # Solicitudes de cambio desde MaintainerScreen hacia SignalController.
        self.maintainer_screen.output_toggle_requested.connect(
            self.signal_controller.request_toggle
        )
        # Informa visualmente que una salida está siendo procesada.
        self.signal_controller.signal_processing.connect(
            self.maintainer_screen.set_signal_processing
        )
        # Actualiza el estado visual confirmado.
        self.signal_controller.signal_state_changed.connect(
            self._display_digital_signal_state
        )
        # Informa a las secuencias sobre cambios
        # relevantes en las entradas digitales.
        self.signal_controller.signal_state_changed.connect(
            self._handle_digital_signal_changed
        )
        self.signal_controller.signal_state_changed.connect(
            self.recipe_sequence.digital_value
        )
        self.signal_controller.signal_sampled.connect(
            self._handle_digital_signal_sampled
        )
        self.signal_controller.signal_sampled.connect(
            self.recipe_sequence.digital_sampled
        )
        # Manejo temporal de errores.
        self.signal_controller.signal_error.connect(
            self._handle_signal_error
        )
        self.signal_controller.signal_error.connect(
            self.recipe_sequence.digital_error
        )

        # ====================
        # Sequencias definidas
        # ====================
    # Puerta
        self.maintainer_screen.door_sequence_requested.connect(
           self.door_sequence.toggle
        )
        self.door_sequence.state_changed.connect(
            self._handle_door_state_changed
        )
        self.door_sequence.sequence_error.connect(
            self._handle_door_sequence_error
        )
        self.door_sequence.sequence_error.connect(
            lambda message: self.recipe_sequence.controller_error("Secuencia de puerta", message)
        )
    # Soft Vacuum
        self.maintainer_screen.soft_vacuum_sequence_requested.connect(
            self.soft_vacuum_sequence.toggle
        )
        self.soft_vacuum_sequence.state_changed.connect(
            self._handle_soft_vacuum_state_changed
        )
        self.soft_vacuum_sequence.sequence_error.connect(
            self._handle_soft_vacuum_sequence_error
        )
        self.soft_vacuum_sequence.sequence_error.connect(
            lambda message: self.recipe_sequence.controller_error("Secuencia Soft Vacuum", message)
        )
    # Main Vacuum
        self.maintainer_screen.main_vacuum_sequence_requested.connect(
            self.main_vacuum_sequence.toggle
        )
        self.main_vacuum_sequence.state_changed.connect(
            self._handle_main_vacuum_state_changed
        )
        self.main_vacuum_sequence.sequence_error.connect(
            self._handle_main_vacuum_sequence_error
        )
        self.main_vacuum_sequence.sequence_error.connect(
            lambda message: self.recipe_sequence.controller_error("Secuencia Main Vacuum", message)
        )
    # Vent sequence
        self.maintainer_screen.vent_chamber_sequence_requested.connect(
            self.vent_sequence.toggle
        )
        self.vent_sequence.state_changed.connect(
            self._handle_vent_state_changed
        )
        self.door_sequence.state_changed.connect(
            lambda state: self.recipe_sequence.module_state_changed("Puerta", state)
        )
        self.soft_vacuum_sequence.state_changed.connect(
            lambda state: self.recipe_sequence.module_state_changed("Soft Vacuum", state)
        )
        self.main_vacuum_sequence.state_changed.connect(
            lambda state: self.recipe_sequence.module_state_changed("Main Vacuum", state)
        )
        self.vent_sequence.state_changed.connect(
            lambda state: self.recipe_sequence.module_state_changed("Venteo", state)
        )
        self.vent_sequence.vent_completed.connect(
            self._handle_vent_completed
        )
        self.vent_sequence.vent_completed.connect(self.recipe_sequence.vent_completed)
        self.vent_sequence.sequence_error.connect(
            self._handle_vent_sequence_error
        )
        self.vent_sequence.sequence_error.connect(
            lambda message: self.recipe_sequence.controller_error("Secuencia de venteo", message)
        )

        # Lecturas analógicas de mantenimiento.
        self.analog_controller.signal_value_changed.connect(
            self._route_analog_value
        )
        self.analog_controller.signal_error.connect(
            self.maintainer_screen.set_analog_error
        )
        self.analog_controller.signal_error.connect(
            self.normal_operation_screen.set_analog_error
        )
        self.analog_controller.signal_error.connect(
            self.recipe_sequence.cache_analog_error
        )
        self.analog_controller.signal_error.connect(
            self._handle_analog_error
        )
        self.analog_controller.signal_error.connect(
            self.recipe_sequence.analog_error
        )

        # Controles de MFC, throttle, lámparas y plasma.
        self.maintainer_screen.mfc_flow_requested.connect(self.mfc_controller.set_flow)
        self.maintainer_screen.mfc_valve_requested.connect(self.mfc_controller.set_valve)
        self.maintainer_screen.mfc_calibration_requested.connect(
            self._start_mfc_calibration
        )
        self.mfc_controller.calibration_progress.connect(
            self._update_mfc_calibration_progress
        )
        self.mfc_controller.calibration_state_changed.connect(
            self.maintainer_screen.set_mfc_calibration_running
        )
        self.mfc_controller.calibration_finished.connect(
            self._show_mfc_calibration_result
        )
        for name in ("MFC1", "MFC2"):
            self.maintainer_screen.set_mfc_calibration_date(
                name, self.mfc_controller.calibration_date(name)
            )
        self.mfc_controller.flow_applied.connect(self.maintainer_screen.set_mfc_flow)
        self.mfc_controller.valve_state_changed.connect(self.maintainer_screen.set_mfc_valve_state)
        self.mfc_controller.flow_applied.connect(
            lambda name, value: self.recipe_sequence.module_action_confirmed(
                f"{name} flow",
                f"{value:g} SLPM; {self.mfc_controller.flow_to_voltage(name, value, offset=self.mfc_controller.output_offset(name, value)):.3f} V",
            )
        )
        self.mfc_controller.valve_state_changed.connect(
            lambda name, opened: self.recipe_sequence.module_action_confirmed(
                f"{name} valve", "open" if opened else "closed"
            )
        )
        self.mfc_controller.operation_error.connect(self._handle_module_error)
        self.mfc_controller.operation_error.connect(self.recipe_sequence.controller_error)
        self.mfc_controller.flow_measured.connect(
            lambda name, value: self._publish_analog_value(f"{name}_FLOW", value)
        )
        self.mfc_controller.flow_fault.connect(self._handle_mfc_flow_fault)
        self.mfc_controller.plasma_disable_requested.connect(
            lambda: self.process_controller.set_plasma(False)
        )
        self.maintainer_screen.throttle_move_requested.connect(self._toggle_manual_throttle)
        self.maintainer_screen.throttle_steps_requested.connect(
            self.throttle_controller.move_steps
        )
        self.throttle_controller.movement_changed.connect(self.maintainer_screen.set_throttle_moving)
        self.throttle_controller.output_signal_changed.connect(
            self.recipe_sequence.throttle_output_signal_changed
        )
        self.throttle_controller.pulse_frequency_changed.connect(
            self.recipe_sequence.throttle_pulse_frequency_changed
        )
        self.throttle_controller.position_changed.connect(
            self.maintainer_screen.set_throttle_position
        )
        self.throttle_controller.position_changed.connect(
            self.normal_operation_screen.set_throttle_position
        )
        self.maintainer_screen.set_throttle_position(
            self.throttle_controller.position_steps
        )
        self.normal_operation_screen.set_throttle_position(
            self.throttle_controller.position_steps
        )
        self.throttle_controller.limit_state_changed.connect(
            self.maintainer_screen.set_signal_active
        )
        self.throttle_controller.movement_changed.connect(
            lambda moving, direction: self.recipe_sequence.module_action_confirmed(
                "Throttle", direction if moving else "stopped"
            )
        )
        self.throttle_controller.operation_error.connect(self._handle_throttle_error)
        self.throttle_controller.operation_error.connect(
            lambda message: self.recipe_sequence.controller_error("Controlador throttle", message)
        )
        self.throttle_controller.startup_homing_failed.connect(
            self._handle_throttle_error
        )
        self.throttle_controller.startup_homing_completed.connect(
            lambda: self.recipe_sequence.module_action_confirmed(
                "Throttle", "homing completado en THROTTLE_OPEN"
            )
        )
        self.maintainer_screen.pressure_start_requested.connect(
            lambda target: self.pressure_controller.start(
                target, o2_flow=self.maintainer_screen.mfc1_card.setpoint.value()
            )
        )
        self.maintainer_screen.pressure_stop_requested.connect(
            self.pressure_controller.stop
        )
        self.pressure_controller.pressure_unavailable.connect(
            self.maintainer_screen.set_pressure_reading_unavailable
        )
        self.pressure_controller.state_changed.connect(
            self.maintainer_screen.set_pressure_control_state
        )
        self.pressure_controller.state_changed.connect(
            lambda state: self.recipe_sequence.module_state_changed("Control de presión", state)
        )
        self.pressure_controller.operation_error.connect(
            self._handle_pressure_error
        )
        self.pressure_controller.operation_error.connect(
            lambda message: self.recipe_sequence.controller_error("Controlador de presión", message)
        )
        self.pressure_controller.setpoint_reached.connect(self.recipe_sequence.pressure_reached)
        self.maintainer_screen.temperature_start_requested.connect(
            self.temperature_controller.start
        )
        self.maintainer_screen.temperature_stop_requested.connect(
            self.temperature_controller.stop
        )
        self.temperature_controller.temperature_changed.connect(
            self.maintainer_screen.set_temperature_reading
        )
        self.temperature_controller.temperature_unavailable.connect(
            self.maintainer_screen.set_temperature_reading_unavailable
        )
        self.temperature_controller.state_changed.connect(
            self.maintainer_screen.set_temperature_control_state
        )
        self.temperature_controller.state_changed.connect(
            lambda state: self.recipe_sequence.module_state_changed("Control de temperatura", state)
        )
        self.temperature_controller.operation_error.connect(
            self._handle_temperature_error
        )
        self.temperature_controller.operation_error.connect(
            lambda message: self.recipe_sequence.controller_error("Controlador de temperatura", message)
        )
        self.temperature_controller.setpoint_reached.connect(self.recipe_sequence.temperature_reached)
        self.maintainer_screen.lamps13_requested.connect(self.process_controller.start_lamps13)
        self.maintainer_screen.lamp2_requested.connect(self.process_controller.set_lamp2)
        self.maintainer_screen.plasma_requested.connect(self.process_controller.set_plasma)
        self.process_controller.state_changed.connect(self.maintainer_screen.set_process_state)
        self.process_controller.state_changed.connect(
            self._handle_process_module_state
        )
        self.process_controller.fault_status_changed.connect(
            self._handle_process_fault_status
        )
        self.process_controller.state_changed.connect(self.recipe_sequence.process_state_changed)
        self.normal_operation_screen.set_rf_state(self.process_controller.plasma_active)
        self.process_controller.operation_error.connect(self._handle_module_error)
        self.process_controller.operation_error.connect(self.recipe_sequence.controller_error)
        self.process_controller.alarm_raised.connect(self.recipe_sequence.process_alarm)
        self.process_controller.alarm_raised.connect(self._handle_process_alarm)
        self.process_controller.fault_monitoring_failed.connect(
            self._handle_fault_monitoring_failure
        )
        self.throttle_controller.safety_return_finished.connect(
            self._handle_throttle_safety_return_finished
        )
        self.process_controller.warning_raised.connect(self._handle_process_warning)
        self.module_monitor_timer.start()
        self.maintainer_screen.set_module_controls_enabled(False)

        # =========================================================
        # Estado inicial de las secuencias
        # =========================================================
        self.maintainer_screen.set_door_state( self.door_sequence.state )
        self.maintainer_screen.set_soft_vacuum_state( self.soft_vacuum_sequence.state )
        self.maintainer_screen.set_main_vacuum_state(self.main_vacuum_sequence.state )
        self.maintainer_screen.set_vent_state(self.vent_sequence.state )
        self._sync_schematic_diagram()
        self._update_sequence_permissions()

    def _set_schematic_module_state(self, module, state):
        self._schematic_module_states[module] = state
        self._sync_schematic_diagram()

    def _handle_schematic_mfc_state(self, name, opened):
        module = {"MFC1": "mfc1", "MFC2": "mfc2"}.get(name)
        if module is None:
            return
        self._schematic_module_states[module] = bool(opened)
        self._schematic_module_states[f"{module}_error"] = False
        self._sync_schematic_diagram()

    def _handle_schematic_mfc_error(self, name, _message):
        module = {"MFC1": "mfc1", "MFC2": "mfc2"}.get(name)
        if module is None:
            return
        self._schematic_module_states[f"{module}_error"] = True
        self._sync_schematic_diagram()

    def _handle_schematic_process_state(self, name, enabled):
        if name == "plasma":
            self._set_schematic_module_state("plasma", bool(enabled))

    @staticmethod
    def _state_value(state):
        return getattr(state, "value", state)

    def _sync_schematic_diagram(self, *_args):
        """Render confirmed module states using the SVG variants available."""
        states = self._schematic_module_states
        door = self._state_value(states["door"])
        soft_vacuum = self._state_value(states["soft_vacuum"])
        main_vacuum = self._state_value(states["main_vacuum"])
        vent = self._state_value(states["vent"])
        temperature = self._state_value(states["temperature"])

        valve_state = lambda state: (
            "open" if state == "running" else
            "half" if state in ("starting", "stopping") else "close"
        )
        chamber = (
            "plasma" if states["plasma"] else
            "heating" if temperature in ("precalentando", "manteniendo") else
            "open" if door == "open" else "idle"
        )
        diagram_states = {
            "pump": (
                "alert" if main_vacuum == "error" else
                "open" if main_vacuum == "running" else "idle"
            ),
            "left_valve_1": "open" if states["mfc2"] else "close",
            "left_valve_2": valve_state(soft_vacuum),
            "left_valve_3": valve_state(main_vacuum),
            "vent_valve": valve_state(vent),
            "right_valve_1": "open" if states["mfc1"] else "close",
            "right_valve_2": "open" if states["mfc2"] else "close",
            "mfc_o2": (
                "alert" if states["mfc1_error"] else
                "open" if states["mfc1"] else "idle"
            ),
            "mfc_n2": (
                "alert" if states["mfc2_error"] else
                "open" if states["mfc2"] else "idle"
            ),
            "chamber": chamber,
        }
        self.normal_operation_screen.diagram_image.set_component_states(diagram_states)

    def _request_maintenance_exit(self):
        if self._maintenance_shutdown_pending:
            return
        if self.shutdown_sequence is None:
            QMessageBox.warning(
                self,
                strings.tr(MAINTENANCE_SHUTDOWN_ERROR_TITLE),
                strings.tr("No está disponible la secuencia de apagado seguro."),
                QMessageBox.Ok,
            )
            return

        response = QMessageBox.question(
            self,
            strings.tr(MAINTENANCE_EXIT_CONFIRMATION_TITLE),
            strings.tr(MAINTENANCE_EXIT_CONFIRMATION_MESSAGE),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if response != QMessageBox.Yes:
            return

        self._maintenance_shutdown_pending = True
        self._maintenance_shutdown_error = None
        self.maintainer_screen.back_button.setEnabled(False)
        try:
            self.shutdown_sequence.start()
        except Exception as error:
            self._maintenance_shutdown_error = str(error)
            self._handle_maintenance_shutdown_completed()

    def _handle_maintenance_shutdown_error(self, message):
        self._maintenance_shutdown_error = message

    def _handle_maintenance_shutdown_completed(self):
        if not self._maintenance_shutdown_pending:
            return
        error = self._maintenance_shutdown_error
        self._maintenance_shutdown_pending = False
        self.maintainer_screen.back_button.setEnabled(True)
        if error:
            QMessageBox.warning(
                self,
                strings.tr(MAINTENANCE_SHUTDOWN_ERROR_TITLE),
                error,
                QMessageBox.Ok,
            )
        self._show_welcome_screen()

    def _open_settings_dialog(self):
        if self.settings_manager is None:
            return
        dialog = SettingsDialog(self.settings_manager, self)
        dialog.exec_()

    def update_texts(self, *_):
        translate_widget_tree(self)
        self.setWindowTitle(strings.tr(APP_TITLE))



    def _show_welcome_screen(self):
        if self.recipe_sequence.is_active:
            return
        self._stop_maintenance_recording()
    # Muestra la pantalla de bienvenida
        if not self.pressure_controller.is_active and not self.temperature_controller.is_active:
            self.signal_controller.stop_monitoring()
            self.analog_controller.stop_monitoring()
        self.navigation_controller.show_screen(
            WELCOME_SCREEN
        )

    def _show_maintainer_screen(self):
        if self.recipe_sequence.is_active:
            return
    # Muestra la pantalla de mantenimiento e inicia el monitoreo de señales
        self.navigation_controller.show_screen(
            MAINTAINER_SCREEN
        )
        self.signal_controller.start_monitoring()
        self.analog_controller.start_monitoring()
        self._sync_module_permissions()

    def _show_statistics_screen(self):
        if self.recipe_sequence.is_active:
            return
    # Muestra la pantalla de estadísticas
        self.navigation_controller.show_screen(
            STATISTICS_SCREEN
        )
        self.statistics_screen.refresh_data()
        if not self.pressure_controller.is_active and not self.temperature_controller.is_active:
            self.analog_controller.stop_monitoring()

    def _show_normal_operation_screen(self):
        """Muestra operación normal e inicia el monitoreo analógico."""
        try:
            if self.hardware.digital_read("FILAMENT_ENABLE") is not True:
                self.hardware.digital_set("FILAMENT_ENABLE", True)
            if self.hardware.digital_read("FILAMENT_ENABLE") is not True:
                raise RuntimeError("la lectura de confirmación sigue inactiva")
        except Exception as error:
            QMessageBox.critical(
                self,
                "Error de activación del filamento",
                f"No se pudo activar FILAMENT_ENABLE: {error}",
            )
            return

        self.normal_operation_screen.set_drivers_confirmed(False)
        self.navigation_controller.show_screen(
            NORMAL_OPERATION_SCREEN
        )
        self.signal_controller.start_monitoring()
        self.analog_controller.start_monitoring()
        self._attempt_normal_operation_driver_enable(1)

    def _toggle_door_from_normal_operation(self):
        """Alterna la puerta desde el esquema si no hay una receta activa."""
        if self.recipe_sequence.is_active:
            return
        self.door_sequence.toggle()

    def _attempt_normal_operation_driver_enable(self, attempt):
        try:
            if self.hardware.digital_read("DRIVER_ENABLE") is not True:
                self.hardware.digital_set("DRIVER_ENABLE", True)
            if self.hardware.digital_read("DRIVER_ENABLE") is True:
                self._driver_enable_retry_timer.stop()
                self.normal_operation_screen.set_drivers_confirmed(True)
                return
            error = "la lectura de confirmación sigue inactiva"
        except Exception as error:
            error = str(error)

        self.normal_operation_screen.set_drivers_confirmed(False)
        if attempt == 1:
            self._driver_enable_retry_timer.start()
            return
        QMessageBox.critical(
            self,
            "Error de activación de drivers",
            f"No se pudieron activar los drivers: {error}",
        )

    def _start_recipe(self, recipe):
        try:
            driver_enabled = self.hardware.digital_read("DRIVER_ENABLE") is True
        except Exception:
            driver_enabled = False
        if not driver_enabled:
            self.normal_operation_screen.set_drivers_confirmed(False)
            QMessageBox.critical(
                self,
                "Drivers no activos",
                "No se puede iniciar la receta porque los drivers no están activos.",
            )
            return
        self.signal_controller.start_monitoring()
        self.analog_controller.start_monitoring()
        self.signal_controller.refresh_signals()
        self.normal_operation_screen.set_equipment_status("running")
        if not self.recipe_sequence.start(recipe):
            self.normal_operation_screen.set_equipment_status("idle")

    def _stop_recipe(self):
        self.normal_operation_screen.set_equipment_status("idle")
        self.recipe_sequence.stop()

    def _handle_rf_finished(self):
        self.normal_operation_screen.set_equipment_status("finished")

    def _handle_process_module_state(self, name, enabled):
        if name == "plasma":
            self.normal_operation_screen.set_rf_state(enabled)
            if not enabled:
                self.normal_operation_screen.stop_plasma_countdown()

    def _handle_process_fault_status(self, signal_name, failed):
        if not failed:
            return
        indicator_by_signal = {
            "LAMP1_FAIL": "LAMP1",
            "LAMP2_FAIL": "LAMP2",
            "LAMP3_FAIL": "LAMP3",
            "PLASMA_FAIL": "RF",
        }
        indicator_name = indicator_by_signal.get(signal_name)
        if indicator_name:
            self.normal_operation_screen.set_diagram_indicator_state(
                indicator_name, "fault"
            )

    def _confirm_recipe_wafer(self):
        self.recipe_sequence.confirm_wafer_loaded(
            self.normal_operation_screen.confirm_wafer_loaded()
        )

    def _confirm_recipe_wafer_removal(self):
        self.recipe_sequence.confirm_wafer_removed(
            self.normal_operation_screen.confirm_wafer_removed()
        )

    def _handle_recipe_state(self, state):
        label = strings.RECIPE_STATE_LABELS.get(state.value, state.value)
        self.normal_operation_screen.set_recipe_status(label)
        if state == RecipeState.CLOSING_DOOR:
            self.normal_operation_screen.start_cycle_timer()
        elif state == RecipeState.RUNNING_PLASMA:
            self.normal_operation_screen.start_plasma_countdown(
                self.recipe_sequence.recipe.rf_max_on_time
            )
        elif state == RecipeState.WAITING_FOR_WAFER_REMOVAL:
            self.normal_operation_screen.stop_cycle_timer()
        running = self.recipe_sequence.is_active
        can_stop = state not in (
            RecipeState.STOPPING_PROCESS,
            RecipeState.VENTING,
            RecipeState.POSITIONING_THROTTLE_AFTER_VENT,
            RecipeState.CLOSING_DOOR_AFTER_RECIPE,
            RecipeState.VERIFYING_DOOR_CLOSED_AFTER_RECIPE,
        )
        self.normal_operation_screen.set_recipe_running(running, can_stop=can_stop)
        self.maintainer_screen.set_manual_controls_locked(running)

    def _handle_recipe_error(self, message):
        self.normal_operation_screen.set_equipment_status("idle")
        self.normal_operation_screen.set_recipe_status(message)
        QMessageBox.warning(
            self, strings.tr(strings.RECIPE_INVALID_TITLE), strings.tr(message)
        )

    def _handle_recipe_finished(self, success, message):
        self.normal_operation_screen.stop_cycle_timer()
        self.normal_operation_screen.set_equipment_status("idle")
        self.normal_operation_screen.set_recipe_status(
            strings.RECIPE_STATE_LABELS["completed" if success else "error"]
        )
        self.normal_operation_screen.set_recipe_running(False)
        self.maintainer_screen.set_manual_controls_locked(False)
        if self._emergency_shutdown_in_progress:
            return
        self._sync_module_permissions()
        if self.recipe_sequence.log_saved:
            message += "\n\n" + strings.tr(strings.RECIPE_LOG_SAVED_MESSAGE).format(
                path=self.recipe_sequence.log_path
            )
        else:
            message += "\n\n" + strings.tr(strings.RECIPE_LOG_FAILED_MESSAGE).format(
                path=self.recipe_sequence.log_path
            )
        if self.recipe_sequence.data_log_saved:
            message += "\n\n" + strings.tr(strings.RECIPE_DATA_SAVED_MESSAGE).format(
                path=self.recipe_sequence.data_log_path
            )
        else:
            message += "\n\n" + strings.tr(strings.RECIPE_DATA_FAILED_MESSAGE).format(
                path=self.recipe_sequence.data_log_path
            )
        all_logs_saved = self.recipe_sequence.log_saved and self.recipe_sequence.data_log_saved
        dialog = QMessageBox.information if success and all_logs_saved else QMessageBox.warning
        dialog(self, strings.tr(strings.START_RECIPE_BUTTON), strings.tr(message))

    def start_recipe_pressure_control(self, recipe):
        """Punto de entrada para la etapa de presión del coordinador de recetas."""
        self.pressure_controller.start(
            recipe.process_pressure, o2_flow=recipe.o2_flow
        )

    def stop_recipe_pressure_control(self):
        """Detiene el lazo si la secuencia de receta aborta o cambia de etapa."""
        self.pressure_controller.stop(return_to_rest=False)

    def _request_maintainer_access(self):
        if self.recipe_sequence.is_active:
            return
    # Solicita autenticación antes de ingresar al modo de mantenimiento
        login_dialog = LoginDialog(self)
        login_dialog.update_texts()

        result = login_dialog.exec_()

        if result == QDialog.Accepted:
            self._show_maintainer_screen()

    def _handle_signal_error(
        self,
        signal_name: str,
        message: str,
    ) -> None:
        """Muestra el error en la señal y lo registra en consola."""

        self.maintainer_screen.set_signal_error(signal_name, message)

        print(
            f"[SignalController] ERROR {signal_name}: {message}"
        )
        if signal_name == "DRIVER_ENABLE":
            self._driver_read_error = True
            self._update_sequence_permissions()

    def _can_toggle_manual_output(self, signal_name, requested_state):
        """Aplica los permisos existentes a las salidas manuales asociadas."""
        if self.recipe_sequence.is_active:
            raise RuntimeError("Los controles manuales estÃ¡n bloqueados durante una receta.")
        if (
            signal_name in ("MFC3_OPEN", "MFC4_OPEN")
            and requested_state
            and not self._can_control_process_modules()
        ):
            raise RuntimeError(strings.tr(strings.MFC_VALVE_INTERLOCK_ERROR))
        return True

    def _handle_digital_signal_changed(
        self,
        signal_name,
        active,
    ):
        if signal_name == "DRIVER_ENABLE":
            self._driver_read_error = False
            self._sync_module_permissions()
            self._update_sequence_permissions()
        elif signal_name in ("DOOR_OPEN", "DOOR_CLOSE"):
            self._sync_module_permissions()

    def _display_digital_signal_state(self, signal_name, active):
        # Los finales de carrera de throttle se muestran solo tras el debounce
        # del controlador; el resto conserva la lectura confirmada habitual.
        if signal_name not in ("THROTTLE_OPEN", "THROTTLE_CLOSED"):
            self.maintainer_screen.set_signal_active(signal_name, active)
        self.normal_operation_screen.set_digital_state(signal_name, active)

    def _handle_digital_signal_sampled(self, signal_name, active):
        if signal_name == "DRIVER_ENABLE":
            if active:
                self.maintainer_screen.clear_operation_message("DRIVER_ENABLE")
            if self._driver_read_error:
                self._driver_read_error = False
                self._sync_module_permissions()
                self._update_sequence_permissions()
        elif signal_name == "ATM_SWITCH":
            self.vent_sequence.update_atmospheric_state(active)
    """
    def _confirm_exit(self):
    # Confirma con el usuario antes de cerrar la aplicación
        response = QMessageBox.question(
        self,
        strings.tr(EXIT_CONFIRMATION_TITLE),
        strings.tr(EXIT_CONFIRMATION_MESSAGE),
        QMessageBox.Yes | QMessageBox.No,
        QMessageBox.No,
        )
        print(
            "[topBar] "
            "Cierre del programa."
        )
        if response == QMessageBox.No:
            print(
                "[topBar] "
                "Cancelado"
            )
            return
        self.shutdown_controller.start()
    """
    def _update_sequence_permissions(self):
        """
        Actualiza visualmente los permisos de las
        secuencias según los interlocks actuales.
        """
        permissions = (
            self.interlock_controller.get_permissions()
        )

        for sequence_name, enabled in permissions.items():
            self.maintainer_screen.set_sequence_enabled(
                sequence_name,
                enabled,
            )


    # ============================================================
    # Secuencias funcionales - Manejo de eventos
    # ============================================================
# Puerta
    def _handle_door_state_changed(
        self,
        state,
    ):
        print(
            f"[DoorSequence] Estado: {state.value}"
        )
        self.maintainer_screen.set_door_state(
            state
        )
        self._sync_module_permissions()
        self._update_sequence_permissions()

    def _handle_door_sequence_error(self, message):
        self._handle_functional_sequence_error(
            "Puerta", self.door_sequence.state == DoorState.ERROR, message
        )

# Soft Vacumm
    def _handle_soft_vacuum_state_changed(self,state):
        print(
            "[SoftVacuumSequence] "
            f"Estado: {state.value}"
        )
        self.maintainer_screen.set_soft_vacuum_state(state)
        if state == SoftVacuumState.RUNNING:
            self.interlock_controller.vacuum_started()
        self._update_sequence_permissions()

    def _handle_soft_vacuum_sequence_error(self,message):
        self._handle_functional_sequence_error(
            "Soft Vacuum",
            self.soft_vacuum_sequence.state == SoftVacuumState.ERROR,
            message,
        )

# Main Vacuum
    def _handle_main_vacuum_state_changed(self,state):
        print(
            "[MainVacuumSequence] "
            f"Estado: {state.value}"
        )
        self.maintainer_screen.set_main_vacuum_state(state)
        self._sync_module_permissions()
        if state == MainVacuumState.RUNNING:
            self.interlock_controller.vacuum_started()
            self._handle_main_vacuum_started()
        self._update_sequence_permissions()

    def _handle_main_vacuum_started(self):
        #Coordina las acciones necesarias después del arranque de Main Vacuum.
        if (self.soft_vacuum_sequence.state == SoftVacuumState.RUNNING):
            if self.recipe_sequence.is_active:
                self.recipe_sequence.main_vacuum_started()
            else:
                self.soft_vacuum_sequence.stop()

    def _handle_main_vacuum_sequence_error(self,message):
        self._handle_functional_sequence_error(
            "Main Vacuum",
            self.main_vacuum_sequence.state == MainVacuumState.ERROR,
            message,
        )

    def _handle_functional_sequence_error(self, sequence_name, is_hardware_failure, message):
        """Presenta errores recuperables y deriva fallas de hardware al apagado global."""
        print(f"[{sequence_name}] ERROR: {message}")
        if is_hardware_failure:
            self._handle_critical_hardware_failure(sequence_name, message)
            return

        QMessageBox.warning(
            self,
            strings.tr(f"Error en secuencia: {sequence_name}"),
            strings.tr(message),
            QMessageBox.Ok,
        )

    def _handle_vent_state_changed(self,state):
        print(
            "[VentSequence] "
            f"Estado: {state.value}"
        )
        self.maintainer_screen.set_vent_state(state)
        self._sync_module_permissions()
        self._update_sequence_permissions()

#Venteo
    def _handle_vent_completed(self):
        print(
            "[VentSequence] Venteo completado."
        )
        self.interlock_controller.vent_completed()
        try:
            if not self._can_return_throttle_after_vent():
                raise RuntimeError(
                    "No se puede iniciar el homing de la throttle después del venteo: "
                    "los interlocks no están habilitados."
                )
            self.throttle_controller.home_on_startup(keep_driver_enabled=True)
        except Exception as error:
            self._handle_throttle_error(str(error))
        self._update_sequence_permissions()

    def home_throttle_after_startup(self):
        """Enable and verify the stepper driver, then home the throttle."""
        try:
            self.hardware.digital_set("DRIVER_ENABLE", True)
            if self.hardware.digital_read("DRIVER_ENABLE") is not True:
                raise RuntimeError(
                    "No se pudo confirmar DRIVER_ENABLE antes del homing de startup."
                )
            self.throttle_controller.home_on_startup()
        except Exception as error:
            try:
                self.hardware.digital_set("DRIVER_ENABLE", False)
                if self.hardware.digital_read("DRIVER_ENABLE") is not False:
                    raise RuntimeError("No se confirmó la deshabilitación de DRIVER_ENABLE.")
            except Exception as cleanup_error:
                error = RuntimeError(f"{error}; limpieza de DRIVER_ENABLE: {cleanup_error}")
            self._handle_throttle_error(str(error))

    def _can_return_throttle_after_vent(self):
        if not self.interlock_controller.can_operate_sequences():
            return False
        return (
            self.soft_vacuum_sequence.state == SoftVacuumState.IDLE
            and self.main_vacuum_sequence.state == MainVacuumState.IDLE
            and self.vent_sequence.state == VentState.IDLE
        )

    def _handle_vent_sequence_error(self,message):
        self._handle_functional_sequence_error(
            "Venteo", self.vent_sequence.state == VentState.ERROR, message
        )

    def _can_control_process_modules(self):
        if not self.interlock_controller.can_operate_sequences():
            return False
        door_is_closed = (
            self.door_sequence.state == DoorState.CLOSED
            and self.signal_controller.get_last_state("DOOR_CLOSE") is True
            and self.signal_controller.get_last_state("DOOR_OPEN") is False
        )
        return (
            self.main_vacuum_sequence.state == MainVacuumState.RUNNING
            and door_is_closed
            and self.vent_sequence.state == VentState.IDLE
        )

    def _can_move_throttle(self):
        """Permite movimiento manual con driver confirmado y venteo inactivo."""
        return (
            self.interlock_controller.can_operate_sequences()
            and self.vent_sequence.state == VentState.IDLE
        )

    def _can_operate_throttle_process(self):
        """Permite presión/throttle con vacío y driver, sin interlock de puerta."""
        return (
            self.interlock_controller.can_operate_sequences()
            and self.main_vacuum_sequence.state == MainVacuumState.RUNNING
            and self.vent_sequence.state == VentState.IDLE
        )

    def _sync_module_permissions(self):
        allowed = self._can_control_process_modules()
        self.maintainer_screen.set_module_controls_enabled(
            allowed,
            throttle_enabled=self._can_move_throttle(),
            pressure_enabled=self._can_operate_throttle_process(),
        )
        if allowed == self._module_access:
            return
        self._module_access = allowed
        if not allowed:
            try:
                driver_was_enabled = (
                    self.hardware.digital_read("DRIVER_ENABLE") is True
                )
            except Exception:
                driver_was_enabled = None
            if not self._ensure_driver_enabled_for_safe_shutdown():
                return
            if self.recipe_sequence.state in (
                RecipeState.STOPPING_PROCESS,
                RecipeState.VENTING,
            ):
                return
            if (
                self.pressure_controller.is_active
                and not self._can_operate_throttle_process()
            ):
                self.pressure_controller.abort(
                    "Se perdió el vacío principal o el interlock de venteo."
                )
            if self.temperature_controller.is_active:
                self.temperature_controller.abort(
                    "Se perdió el vacío principal, la confirmación de puerta cerrada o el interlock de venteo."
                )
            if (
                not self.pressure_controller.is_active
                and self.throttle_controller.is_moving
                and not self._can_move_throttle()
            ):
                self.throttle_controller.stop()
            self.mfc_controller.shutdown()
            try:
                self.process_controller.stop_all()
            except Exception as error:
                self._handle_module_error("Apagado seguro", str(error))
            if driver_was_enabled is False:
                driver = DIGITALSIGNALS["DRIVER_ENABLE"]
                initial_active = (
                    int(driver["initial_state"]) == int(driver["active_state"])
                )
                try:
                    self.hardware.digital_set("DRIVER_ENABLE", initial_active)
                except Exception as error:
                    self._handle_module_error(
                        "Apagado seguro",
                        f"No se pudo restaurar DRIVER_ENABLE a initial_state: {error}",
                    )

    def _ensure_driver_enabled_for_safe_shutdown(self):
        """Habilita y confirma el driver antes de una parada automática de módulos."""
        try:
            if self.hardware.digital_read("DRIVER_ENABLE") is not True:
                self.hardware.digital_set("DRIVER_ENABLE", True)
            if self.hardware.digital_read("DRIVER_ENABLE") is not True:
                raise RuntimeError("la lectura física continúa inactiva")
            return True
        except Exception as error:
            self._handle_module_error(
                "Apagado seguro",
                f"No se pudo confirmar DRIVER_ENABLE activa; se omitieron escrituras de módulos: {error}",
            )
            return False

    def _monitor_migrated_modules(self):
        self.throttle_controller.stop_if_limit_reached()
        self.process_controller.check_faults()
        if self._emergency_shutdown_in_progress:
            return
        for signal_name, enabled in (
            self.process_controller.fault_monitoring_state().items()
        ):
            self.maintainer_screen.set_signal_fault_monitoring(signal_name, enabled)

    def _handle_module_error(self, module_name, message):
        if module_name in ("lamp2", "plasma"):
            self.maintainer_screen.set_process_state(module_name, False)
        self.maintainer_screen.set_operation_message(
            f"{module_name}: {message}", is_error=True
        )

    def _show_mfc_calibration_result(self, name, success, offset, error, saved):
        if saved:
            self.maintainer_screen.set_mfc_calibration_date(
                name, self.mfc_controller.calibration_date(name)
            )
        dialog = self._mfc_calibration_dialogs.get(name)
        if dialog is not None:
            dialog.set_result(
                success,
                saved,
                error,
                self.mfc_controller.calibration_date(name),
            )
            return

        title = strings.tr("Calibración de MFC")
        if success:
            message = strings.tr(
                "La calibración de {name} fue exitosa. Tabla de offsets guardada. Última calibración: {date}."
            ).format(name=name, date=self.mfc_controller.calibration_date(name))
            QMessageBox.information(self, title, message, QMessageBox.Ok)
        else:
            if saved:
                message = strings.tr(
                    "La calibración de {name} no pudo finalizar correctamente, pero se guardó la tabla de offsets. Motivo: {error}"
                ).format(name=name, error=error or "Error desconocido")
            else:
                message = strings.tr(
                    "No se pudo completar la calibración de {name}. No se guardó un offset nuevo. Motivo: {error}"
                ).format(name=name, error=error or "Error desconocido")
            QMessageBox.warning(self, title, message, QMessageBox.Ok)

    def _start_mfc_calibration(self, name):
        existing = self._mfc_calibration_dialogs.get(name)
        if existing is not None:
            existing.raise_()
            existing.activateWindow()
            return
        dialog = MFCCalibrationDialog(name, self)
        self._mfc_calibration_dialogs[name] = dialog
        dialog.finished.connect(
            lambda _result, mfc=name, calibration_dialog=dialog:
                self._close_mfc_calibration_dialog(mfc, calibration_dialog)
        )
        dialog.show()
        self.mfc_controller.calibrate_output_offset(name)

    def _update_mfc_calibration_progress(
        self, name, phase, completed, total, current_flow, offsets
    ):
        dialog = self._mfc_calibration_dialogs.get(name)
        if dialog is not None:
            dialog.update_progress(phase, completed, total, current_flow, offsets)

    def _close_mfc_calibration_dialog(self, name, dialog):
        if self._mfc_calibration_dialogs.get(name) is dialog:
            self._mfc_calibration_dialogs.pop(name, None)
        dialog.deleteLater()

    def _toggle_manual_throttle(self, closing):
        if self.throttle_controller.is_moving:
            self.throttle_controller.stop()
        else:
            self.throttle_controller.start(closing)

    def _handle_throttle_error(self, message):
        self.maintainer_screen.set_throttle_moving(False, "detenido")
        self._handle_module_error("Throttle", message)

    def _route_analog_value(self, signal_name, value):
        if signal_name in ("MFC1_FLOW", "MFC2_FLOW"):
            self.mfc_controller.update_flow_measurement(signal_name[:4], value)
            return
        self._publish_analog_value(signal_name, value)
        self._handle_analog_value(signal_name, value)

    def _publish_analog_value(self, signal_name, value):
        self._maintenance_data_values[signal_name] = value
        self.maintainer_screen.set_analog_value(signal_name, value)
        self.normal_operation_screen.set_analog_value(signal_name, value)
        self.recipe_sequence.cache_analog(signal_name, value)
        self.recipe_sequence.update_analog(signal_name, value)

    def _handle_analog_value(self, signal_name, value):
        if signal_name == "BARATRON":
            self.pressure_controller.set_pressure_reading(value)
            if not self.recipe_sequence.is_active:
                self._handle_maintenance_low_pressure(value)
        elif signal_name == "CHAMBER_TEMP":
            self.temperature_controller.set_temperature_reading(value)

    def _handle_maintenance_low_pressure(self, pressure):
        if pressure >= THROTTLE_REST_PRESSURE_THRESHOLD_TORR:
            self._maintenance_low_pressure_seen = False
            return
        if self._maintenance_low_pressure_seen:
            return
        self._maintenance_low_pressure_seen = True

        if self.pressure_controller.state == "reposicionando":
            return
        if self.pressure_controller.is_active:
            self.pressure_controller.stop(return_to_rest=True)
            return
        if (
            self.throttle_controller.is_at_rest_position
            or self.throttle_controller.is_returning_to_rest
        ):
            return
        try:
            self.throttle_controller.return_to_rest_for_safety()
        except Exception as error:
            self._handle_throttle_error(str(error))

    def _stop_pressure_and_throttle(self, message, return_to_rest=False):
        """Detiene ambos controles aunque no haya una receta activa."""
        if (
            self.pressure_controller.is_active
            or self.throttle_controller.is_reserved_for_pressure
        ):
            try:
                self.pressure_controller.abort(message)
            except Exception as error:
                self._handle_pressure_error(str(error))
        if return_to_rest:
            try:
                self.throttle_controller.return_to_rest_for_safety()
            except Exception as error:
                self._handle_throttle_error(str(error))
                self.maintainer_screen.set_operation_message(
                    f"{message} No se pudo llevar la throttle a reposo: {error}",
                    is_error=True,
                )
            return
        try:
            self.throttle_controller.stop()
        except Exception as error:
            self._handle_throttle_error(str(error))

    def _handle_throttle_safety_return_finished(self, success, message):
        if not self.recipe_sequence.consume_throttle_return_notice_suppression():
            self.maintainer_screen.set_operation_message(
                message if success else f"Retorno de throttle fallido: {message}",
                is_error=not success,
            )

    def _handle_mfc_flow_fault(self, message):
        self.maintainer_screen.set_operation_message(
            f"Falla de caudal: {message} Se ejecutó el apagado seguro.", is_error=True
        )
        try:
            self.mfc_controller.shutdown()
        finally:
            try:
                self.process_controller.stop_all()
            except Exception:
                pass
            self._stop_pressure_and_throttle(
                "Control detenido por falla de caudal MFC."
            )
            self.recipe_sequence.interlock_lost(f"Falla de caudal: {message}")
            QMessageBox.warning(
                self, strings.tr("Falla de caudal"),
                strings.tr(f"Se detuvo el proceso por una desviación de caudal:\n\n{message}"),
                QMessageBox.Ok,
            )

    def _handle_analog_error(self, signal_name, message):
        self._maintenance_data_values[signal_name] = None
        if signal_name == "BARATRON":
            self.pressure_controller.invalidate_pressure(message)
            self.maintainer_screen.set_pressure_reading_unavailable(message)
        elif signal_name == "CHAMBER_TEMP":
            self.temperature_controller.invalidate_temperature(message)

    def _toggle_maintenance_recording(self):
        if self._maintenance_data_log is not None:
            self._stop_maintenance_recording()
            return
        try:
            log = MaintenanceDataLog()
        except Exception as error:
            self.maintainer_screen.set_maintenance_recording(False)
            QMessageBox.warning(
                self, "Error de registro", f"No se pudo iniciar el registro:\n{error}"
            )
            return
        if not log.available:
            self.maintainer_screen.set_maintenance_recording(False)
            QMessageBox.warning(
                self, "Error de registro", f"No se pudo iniciar el registro:\n{log.error}"
            )
            return
        self._maintenance_data_log = log
        self.maintainer_screen.set_maintenance_recording(True)
        self._record_maintenance_sample()
        if self._maintenance_data_log is not None:
            self._maintenance_sample_timer.start()
            self._maintenance_timeout_timer.start()

    def _record_maintenance_sample(self):
        log = self._maintenance_data_log
        if log is None:
            return
        values = dict(self._maintenance_data_values)
        values["THROTTLE_POSITION"] = self.throttle_controller.position_steps
        values["PLASMA"] = self.process_controller.plasma_active
        if not log.record(values):
            error = log.error or "Error de escritura desconocido."
            self._finish_maintenance_recording(
                f"No se pudo guardar el registro:\n{error}", error=True
            )

    def _stop_maintenance_recording(self):
        if self._maintenance_data_log is None:
            return
        log = self._maintenance_data_log
        self._maintenance_sample_timer.stop()
        self._maintenance_timeout_timer.stop()
        log.close()
        if log.error is None:
            self._finish_maintenance_recording(
                f"Los datos se guardaron en:\n{log.path}"
            )
        else:
            self._finish_maintenance_recording(
                f"Error al guardar el registro:\n{log.error}", error=True
            )

    def _finish_maintenance_recording(self, message, error=False):
        self._maintenance_data_log = None
        self._maintenance_sample_timer.stop()
        self._maintenance_timeout_timer.stop()
        self.maintainer_screen.set_maintenance_recording(False)
        self.maintainer_screen.set_operation_message("")
        dialog = QMessageBox.warning if error else QMessageBox.information
        dialog(self, "Registro de mantenimiento", message, QMessageBox.Ok)

    def _handle_pressure_error(self, message):
        self.maintainer_screen.set_pressure_control_error(message)
        self._handle_module_error("Presión", message)

    def _handle_temperature_error(self, message):
        self.maintainer_screen.set_temperature_control_error(message)
        self._handle_module_error("Temperatura", message)

    def _handle_process_alarm(self, message):
        if not self.recipe_sequence.is_active:
            self._stop_pressure_and_throttle(
                "Control detenido por una alarma crítica de proceso.",
                return_to_rest=True,
            )
        if self.temperature_controller.is_active:
            self.temperature_controller.abort("Se abortó el control térmico por una alarma de proceso.")
        self.maintainer_screen.set_operation_message(message, is_error=True)
        QMessageBox.warning(
            self,
            strings.tr("Alarma de seguridad"),
            strings.tr("Se detuvieron lámparas y plasma por una falla:\n\n" + message),
            QMessageBox.Ok,
        )

    def _handle_fault_monitoring_failure(self, source, message):
        """Aplica el estado seguro global si falla la lectura de interlocks de seguridad."""
        self._handle_critical_hardware_failure(
            f"lectura de {source}", message
        )

    def _handle_critical_hardware_failure(self, source, message):
        """Detiene controles, asegura el hardware, informa y cierra la aplicación."""
        if self._emergency_shutdown_in_progress:
            return
        self.module_monitor_timer.stop()
        self.analog_controller.stop_monitoring()
        self._emergency_shutdown_in_progress = True
        self.emergency_shutdown_requested.emit()
        details = [f"Falla crítica en {source}: {message}"]

        try:
            self.recipe_sequence.abort_for_hardware_failure(details[0])
        except Exception as error:
            details.append(f"No se pudo cerrar el estado de receta: {error}")

        for label, action in (
            ("Control térmico", lambda: self.temperature_controller.abort(
                "Control detenido por una falla crítica de hardware."
            )),
            ("Control de presión y throttle", lambda: self._stop_pressure_and_throttle(
                "Control detenido por una falla crítica de hardware."
            )),
            ("MFC", self.mfc_controller.shutdown),
            ("Lámparas y plasma", self.process_controller.stop_all),
        ):
            try:
                action()
            except Exception as error:
                details.append(f"{label}: {error}")

        try:
            errors = self.hardware.shutdown_state() or []
            if errors:
                details.extend(str(error) for error in errors)
            else:
                details.append(
                    "Se solicitó el estado seguro del hardware sin errores reportados."
                )
        except Exception as error:
            details.append(f"No se pudo ejecutar el apagado seguro: {error}")

        QMessageBox.critical(
            self,
            strings.tr("Falla crítica de hardware"),
            strings.tr("\n".join(details)),
        )
        QApplication.exit(1)

    def _handle_process_warning(self, message):
        QMessageBox.warning(
            self,
            strings.tr("Advertencia del magnetrón"),
            strings.tr(message),
            QMessageBox.Ok,
        )

