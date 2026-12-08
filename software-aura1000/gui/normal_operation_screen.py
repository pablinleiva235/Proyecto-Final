"""Pantalla de operación normal con lecturas y espacio para el esquema."""

from dataclasses import replace
from pathlib import Path
import time

from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QFrame,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

import config_gui.strings as text
from gui.widgets.localization import set_localized_text, translate_widget_tree
from gui.widgets.eop_gauge import EOPGauge
from gui.widgets.schematic_diagram import (
    SchematicDiagramWidget,
    SvgStatusIndicatorWidget,
)
from gui.recipe_dialogs import RecipeEditorDialog, RecipeViewerDialog
from gui.mfc_flow_dialog import MFCFlowDialog
from services.recipe_service import RecipeError, RecipeService


class NormalOperationScreen(QWidget):
    """Lecturas analógicas activas, esquema reservado y acciones de receta."""

    back_requested = pyqtSignal()
    start_recipe_requested = pyqtSignal(object)
    stop_recipe_requested = pyqtSignal()

    ANALOG_READOUTS = {
        "CHAMBER_TEMP": (text.OPERATION_TEMPERATURE_LABEL, "°C", 1),
        "BARATRON": (text.OPERATION_PRESSURE_LABEL, "Torr", 3),
        "MFC1_FLOW": (text.OPERATION_MFC1_LABEL, "SLPM", 3),
        "MFC2_FLOW": (text.OPERATION_MFC2_LABEL, "SLPM", 3),
        "EOP": (text.OPERATION_EOP_LABEL, "", 0),
    }

    EQUIPMENT_STATES = {
        "idle": text.EQUIPMENT_IDLE,
        "running": text.EQUIPMENT_RUNNING,
        "finished": text.EQUIPMENT_FINISHED,
    }

    def __init__(self, parent=None, use_mock_hardware=True):
        super().__init__(parent)
        self._readouts = {}
        self._recipe_service = RecipeService()
        self._active_recipe = None
        self._recipe_running = False
        self._drivers_confirmed = False
        self._cycle_started_at = None
        self._cycle_elapsed_seconds = 0
        self._plasma_countdown_started_at = None
        self._plasma_countdown_duration = 0
        self._plasma_countdown_remaining = 0
        self.create_widgets()
        self._cycle_tick_timer = QTimer(self)
        self._cycle_tick_timer.setInterval(1000)
        self._cycle_tick_timer.timeout.connect(self._update_cycle_timer)
        self._plasma_countdown_timer = QTimer(self)
        self._plasma_countdown_timer.setInterval(1000)
        self._plasma_countdown_timer.timeout.connect(
            self._update_plasma_countdown
        )
        self._cycle_reset_timer = QTimer(self)
        self._cycle_reset_timer.setSingleShot(True)
        self._cycle_reset_timer.setInterval(120_000)
        self._cycle_reset_timer.timeout.connect(self._reset_cycle_timer)
        self.setup_layout()
        self.connect_signals()

    def create_widgets(self):
        self.title_label = QLabel(text.NORMAL_OPERATION_TITLE)
        self.title_label.setObjectName("NormalOperationTitle")

        self.simulation_badge = QLabel(self.EQUIPMENT_STATES["idle"])
        self.simulation_badge.setObjectName("SimulationBadge")
        self.simulation_badge.setAlignment(Qt.AlignCenter)
        self.set_equipment_status("idle")

        self.simulation_description = QLabel(text.SIMULATION_MODE_DESCRIPTION)
        self.simulation_description.setObjectName("SimulationDescription")
        self.simulation_description.setWordWrap(True)

        self.readings_panel = self._make_panel(text.OPERATION_READINGS_TITLE)
        readings_layout = self.readings_panel.layout()
        readings_layout.setSpacing(6)
        self.readings_scroll = QScrollArea(self.readings_panel)
        self.readings_scroll.setObjectName("OperationReadingsScroll")
        self.readings_scroll.viewport().setObjectName("OperationReadingsViewport")
        self.readings_scroll.setWidgetResizable(True)
        self.readings_scroll.setFrameShape(QFrame.NoFrame)
        self.readings_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.readings_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.readings_content = QWidget()
        self.readings_content.setObjectName("OperationReadingsContent")
        self.readings_content_layout = QVBoxLayout(self.readings_content)
        self.readings_content_layout.setContentsMargins(0, 0, 0, 0)
        self.readings_content_layout.setSpacing(6)
        readings_layout.addWidget(self.readings_scroll, 1)
        for signal_name, (label, unit, decimals) in self.ANALOG_READOUTS.items():
            self.readings_content_layout.addWidget(
                self._create_readout(signal_name, label, unit, decimals)
            )

        self.readings_content_layout.addWidget(
            self._create_readout("THROTTLE_POSITION", "Apertura throttle", "%", 1)
        )
        self.readings_content_layout.addStretch(1)
        self.readings_scroll.setWidget(self.readings_content)

        self.diagram_panel = self._make_panel(text.OPERATION_DIAGRAM_TITLE)
        self.diagram_image = SchematicDiagramWidget()
        self._diagram_indicator_widgets = {}
        self._diagram_faults = {
            name: False for name in ("RF", "LAMP1", "LAMP2", "LAMP3")
        }
        top_indicators = QHBoxLayout()
        top_indicators.setContentsMargins(0, 0, 0, 0)
        top_indicators.addStretch(1)
        for name, label in (("ATM", "ATM"), ("RF", "RF")):
            top_indicators.addWidget(self._create_diagram_indicator(name, label))
        top_indicators.addStretch(1)
        bottom_indicators = QHBoxLayout()
        bottom_indicators.setContentsMargins(0, 0, 0, 0)
        bottom_indicators.addStretch(1)
        for name, label in (("LAMP1", "Lámpara 1"), ("LAMP2", "Lámpara 2"), ("LAMP3", "Lámpara 3")):
            bottom_indicators.addWidget(self._create_diagram_indicator(name, label))
        bottom_indicators.addStretch(1)
        self.set_theme("dark")
        self.diagram_panel.layout().addLayout(top_indicators)
        self.diagram_panel.layout().addWidget(self.diagram_image, 1)
        self.diagram_panel.layout().addLayout(bottom_indicators)

        self.actions_panel = self._make_panel(text.OPERATION_RECIPE_ACTIONS_TITLE)
        self.active_recipe_label = QLabel(text.ACTIVE_RECIPE_LABEL)
        self.active_recipe_label.setObjectName("OperationReadoutLabel")
        self.active_recipe_name = QLabel(text.NO_ACTIVE_RECIPE)
        self.active_recipe_name.setObjectName("ActiveRecipeName")
        actions_layout = self.actions_panel.layout()
        actions_layout.addWidget(self.active_recipe_label)
        actions_layout.addWidget(self.active_recipe_name)
        self.new_recipe_button = self._recipe_button(text.NEW_RECIPE_BUTTON)
        self.load_recipe_button = self._recipe_button(text.LOAD_RECIPE_BUTTON)
        self.start_recipe_button = self._recipe_button(text.START_RECIPE_BUTTON)
        self.start_recipe_button.setEnabled(False)
        self.start_recipe_button.setToolTip(text.START_RECIPE_PENDING_TOOLTIP)
        self.start_recipe_button.setAccessibleDescription(
            text.tr(text.START_RECIPE_PENDING_TOOLTIP)
        )
        self.view_recipe_button = self._recipe_button(text.VIEW_RECIPE_BUTTON)
        self.view_recipe_button.setEnabled(False)
        self.recipe_status_label = QLabel(text.RECIPE_IDLE_STATUS)
        self.recipe_status_label.setObjectName("OperationReadoutLabel")
        self.recipe_status_label.setWordWrap(True)
        self.cycle_timer_label = QLabel()
        self.cycle_timer_label.setObjectName("OperationReadoutLabel")
        set_localized_text(self.cycle_timer_label, text.RECIPE_CYCLE_TIME_LABEL)
        self.cycle_timer_value = QLabel("00:00:00")
        self.cycle_timer_value.setObjectName("OperationReadoutValue")
        self.plasma_countdown_label = QLabel()
        self.plasma_countdown_label.setObjectName("OperationReadoutLabel")
        set_localized_text(
            self.plasma_countdown_label, text.RECIPE_PLASMA_REMAINING_TIME_LABEL
        )
        self.plasma_countdown_value = QLabel("00:00:00")
        self.plasma_countdown_value.setObjectName("OperationReadoutValue")
        for button in (
            self.new_recipe_button,
            self.load_recipe_button,
            self.start_recipe_button,
            self.view_recipe_button,
        ):
            actions_layout.addWidget(button)
        actions_layout.addWidget(self.recipe_status_label)
        actions_layout.addWidget(self.cycle_timer_label)
        actions_layout.addWidget(self.cycle_timer_value)
        actions_layout.addWidget(self.plasma_countdown_label)
        actions_layout.addWidget(self.plasma_countdown_value)
        actions_layout.addStretch(1)

        self.back_button = QPushButton(text.BACK_BUTTON_TEXT)
        self.back_button.setObjectName("BackButton")

    def setup_layout(self):
        header = QHBoxLayout()
        header.addWidget(self.title_label)
        header.addStretch(1)
        header.addWidget(self.simulation_badge)

        columns = QHBoxLayout()
        columns.setSpacing(14)
        columns.addWidget(self.readings_panel, 1)
        columns.addWidget(self.diagram_panel, 4)
        columns.addWidget(self.actions_panel, 1)

        footer = QHBoxLayout()
        footer.addWidget(self.simulation_description, 1)
        footer.addWidget(self.back_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(12)
        layout.addLayout(header)
        layout.addLayout(columns, 1)
        layout.addLayout(footer)

    def connect_signals(self):
        self.back_button.clicked.connect(self.back_requested.emit)
        self.new_recipe_button.clicked.connect(self._new_recipe)
        self.load_recipe_button.clicked.connect(self._load_recipe)
        self.view_recipe_button.clicked.connect(self._view_recipe)
        self.start_recipe_button.clicked.connect(self._start_recipe_requested)
        self.diagram_image.mfc_clicked.connect(self._edit_mfc_flow)

    def set_theme(self, theme):
        if theme not in ("light", "dark"):
            raise ValueError("El tema debe ser 'light' o 'dark'.")
        self.diagram_image.set_theme(theme)
        for indicator in self._diagram_indicator_widgets.values():
            indicator.set_theme(theme)
        fallback_text = f"{text.tr(text.OPERATION_DIAGRAM_LOAD_ERROR)}\n"
        fallback_text += "tubos_dark.svg" if theme == "dark" else "tubos_ligth.svg"
        self.diagram_image.set_fallback_text(fallback_text)

    @staticmethod
    def _make_panel(title):
        panel = QFrame()
        panel.setObjectName("OperationCard")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        heading = QLabel(title)
        heading.setObjectName("OperationCardTitle")
        layout.addWidget(heading)
        return panel

    def _create_readout(self, signal_name, label, unit, decimals):
        card = QFrame()
        card.setObjectName("OperationReadoutCard")
        row = QHBoxLayout(card)
        row.setContentsMargins(8, 4, 8, 4)
        row.setSpacing(4)
        details = QVBoxLayout()
        details.setSpacing(2)
        name_label = QLabel(label)
        name_label.setObjectName("OperationReadoutLabel")
        value_label = QLabel(text.OPERATION_READING_WAITING)
        value_label.setObjectName("OperationReadoutValue")
        unit_label = QLabel(unit)
        unit_label.setObjectName("OperationReadoutUnit")
        details.addWidget(name_label)
        gauge = None
        error_label = None
        if signal_name == "EOP":
            value_label.hide()
            unit_label.hide()
            gauge = EOPGauge()
            gauge.setObjectName("OperationEOPGauge")
            details.addWidget(gauge)
            error_label = QLabel()
            error_label.setObjectName("OperationReadoutLabel")
            error_label.hide()
            details.addWidget(error_label)
        value_row = QHBoxLayout()
        value_row.setSpacing(4)
        value_row.addWidget(value_label)
        value_row.addWidget(unit_label)
        value_row.addStretch(1)
        details.addLayout(value_row)
        row.addLayout(details, 1)
        self._readouts[signal_name] = {
            "card": card,
            "value": value_label,
            "unit": unit_label,
            "decimals": decimals,
            "gauge": gauge,
            "error": error_label,
        }
        return card

    def _create_diagram_indicator(self, name, label):
        container = QWidget()
        container.setObjectName("OperationDiagramIndicator")
        row = QHBoxLayout(container)
        row.setContentsMargins(4, 0, 4, 0)
        row.setSpacing(6)
        icon = SvgStatusIndicatorWidget()
        caption = QLabel(label)
        caption.setObjectName("OperationReadoutLabel")
        row.addWidget(icon)
        row.addWidget(caption)
        self._diagram_indicator_widgets[name] = icon
        return container

    def set_rf_state(self, enabled):
        self.set_diagram_indicator_state("RF", "on" if enabled else "off")

    def set_diagram_indicator_state(self, name, state):
        if state == "fault":
            self._diagram_faults[name] = True
        elif state == "on" and name in self._diagram_faults:
            self._diagram_faults[name] = False
        elif state == "off" and self._diagram_faults.get(name, False):
            state = "fault"
        self._diagram_indicator_widgets[name].set_state(state)

    def set_digital_state(self, signal_name, enabled):
        diagram_names = {
            "ATM_SWITCH": "ATM",
            "LAMP1_ON_CMD": "LAMP1",
            "LAMP2_ON_CMD": "LAMP2",
            "LAMP3_ON_CMD": "LAMP3",
        }
        diagram_name = diagram_names.get(signal_name)
        if diagram_name is not None:
            self.set_diagram_indicator_state(
                diagram_name, "on" if enabled else "off"
            )

    def set_throttle_position(self, steps):
        readout = self._readouts.get("THROTTLE_POSITION")
        if readout is None:
            return
        if steps is None:
            set_localized_text(readout["value"], text.OPERATION_READING_UNAVAILABLE)
            return
        percent = max(0.0, min(100.0, 100.0 * (1.0 - float(steps) / 1400.0)))
        readout["value"].setProperty("i18nSourceText_text", None)
        readout["value"].setText(f"{percent:.1f}")

    @staticmethod
    def _recipe_button(label):
        button = QPushButton(label)
        button.setObjectName("RecipeActionButton")
        button.setMinimumHeight(44)
        return button

    def set_analog_value(self, signal_name, value):
        readout = self._readouts.get(signal_name)
        if readout is None:
            return
        value = float(value)
        if readout["gauge"] is not None:
            readout["gauge"].set_value(value)
            readout["error"].clear()
            readout["error"].hide()
            readout["gauge"].setToolTip("")
            return
        readout["value"].setProperty("i18nSourceText_text", None)
        readout["value"].setText(f"{value:.{readout['decimals']}f}")
        readout["value"].setToolTip("")

    def set_analog_error(self, signal_name, message):
        readout = self._readouts.get(signal_name)
        if readout is None:
            return
        if readout["gauge"] is not None:
            readout["gauge"].set_value(None)
            set_localized_text(readout["error"], text.OPERATION_READING_ERROR)
            readout["error"].setToolTip(str(message))
            readout["error"].show()
        else:
            set_localized_text(readout["value"], text.OPERATION_READING_ERROR)
            readout["value"].setToolTip(str(message))

    def _new_recipe(self):
        try:
            recipe = replace(
                self._recipe_service.load_template(),
                name="",
                source_path=None,
            )
        except RecipeError as error:
            self._show_recipe_error(error)
            return

        dialog = RecipeEditorDialog(
            recipe, self, save_callback=self._save_recipe_to_disk,
        )
        if dialog.exec_() == dialog.Accepted:
            self._set_active_recipe(dialog.recipe)

    def _load_recipe(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            text.tr(text.RECIPE_LOAD_DIALOG_TITLE),
            str(self._recipe_service.directory),
            text.tr(text.RECIPE_FILE_FILTER),
        )
        if not path:
            return
        try:
            recipe = self._recipe_service.load_file(path)
        except RecipeError as error:
            self._show_recipe_error(error)
            return
        self._set_active_recipe(recipe)

    def _save_recipe_to_disk(self, recipe):
        try:
            path = self._recipe_service.path_for_name(recipe.name)
            overwrite = path.exists()
            if overwrite:
                answer = QMessageBox.question(
                    self,
                    text.tr(text.RECIPE_OVERWRITE_TITLE),
                    text.tr(text.RECIPE_OVERWRITE_MESSAGE),
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                if answer != QMessageBox.Yes:
                    return None
            return self._recipe_service.save(recipe, overwrite=overwrite)
        except (RecipeError, OSError) as error:
            raise RecipeError(str(error)) from error

    def _view_recipe(self):
        if self._active_recipe is None:
            self._show_no_active_recipe()
            return
        viewer = RecipeViewerDialog(self._active_recipe, self)
        if viewer.exec_() == viewer.Accepted and viewer.edit_requested:
            recipe_to_edit = self._active_recipe
            is_template = (
                recipe_to_edit.source_path == self._recipe_service.template_path
            )
            if is_template:
                recipe_to_edit = replace(recipe_to_edit, name="", source_path=None)
            editor = RecipeEditorDialog(
                recipe_to_edit,
                self,
                allow_name_edit=is_template,
                save_callback=self._save_recipe_to_disk,
            )
            if editor.exec_() == editor.Accepted:
                self._set_active_recipe(editor.recipe)

    def _set_active_recipe(self, recipe):
        self._active_recipe = recipe
        self.active_recipe_name.setProperty("i18nSourceText_text", None)
        self.active_recipe_name.setText(recipe.name or text.tr(text.NO_ACTIVE_RECIPE))
        self.view_recipe_button.setEnabled(True)
        self.start_recipe_button.setEnabled(
            not self._recipe_running and self._drivers_confirmed
        )
        self.start_recipe_button.setToolTip("")
        self.start_recipe_button.setAccessibleDescription("")

    def _edit_mfc_flow(self, mfc_name):
        if self._recipe_running or self._active_recipe is None:
            return
        field = {"MFC1": "o2_flow", "MFC2": "n2_flow"}.get(mfc_name)
        if field is None:
            return
        dialog = MFCFlowDialog(mfc_name, getattr(self._active_recipe, field), self)
        if dialog.exec_() != dialog.Accepted:
            return

        candidate = replace(self._active_recipe, **{field: dialog.flow})
        try:
            self._recipe_service.validate(candidate, require_name=True)
        except RecipeError as error:
            self._show_recipe_error(error)
            return

        source_path = candidate.source_path
        is_persistable_file = (
            source_path is not None
            and Path(source_path).resolve() != self._recipe_service.template_path
            and Path(source_path).is_file()
        )
        if is_persistable_file:
            answer = QMessageBox.question(
                self,
                text.tr("Guardar cambio de caudal"),
                text.tr("¿Desea actualizar el archivo de la receta cargada?"),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer == QMessageBox.Yes:
                try:
                    candidate = self._recipe_service.save_to_path(candidate, source_path)
                except (RecipeError, OSError) as error:
                    self._show_recipe_error(error)

        self._set_active_recipe(candidate)

    def _start_recipe_requested(self):
        if self._recipe_running:
            self.stop_recipe_requested.emit()
            return
        if self._active_recipe is None:
            self._show_no_active_recipe()
            return
        try:
            self._recipe_service.validate(self._active_recipe, require_name=True)
        except RecipeError as error:
            self._show_recipe_error(error)
            return
        recipe = self._active_recipe
        details = (
            f"{text.tr(text.RECIPE_NAME_LABEL)}: {recipe.name}\n"
            f"{text.tr(text.RECIPE_DESCRIPTION_LABEL)}: {recipe.description}\n"
            f"{text.tr(text.RECIPE_O2_FLOW_LABEL)}: {recipe.o2_flow:g} SLPM\n"
            f"{text.tr(text.RECIPE_N2_FLOW_LABEL)}: {recipe.n2_flow:g} SLPM\n"
            f"{text.tr(text.RECIPE_BASE_PRESSURE_LABEL)}: {recipe.base_pressure:g} Torr\n"
            f"{text.tr(text.RECIPE_PROCESS_PRESSURE_LABEL)}: {recipe.process_pressure:g} Torr\n"
            f"{text.tr(text.RECIPE_PROCESS_TEMPERATURE_LABEL)}: {recipe.process_temperature:g} °C\n"
            f"{text.tr(text.RECIPE_RF_MAX_ON_TIME_LABEL)}: {recipe.rf_max_on_time} s\n"
            f"{text.tr(text.RECIPE_USE_EOP_LABEL)}: "
            f"{text.tr(text.RECIPE_ENABLED_LABEL if recipe.use_eop else text.RECIPE_DISABLED_LABEL)}"
        )
        answer = QMessageBox.question(
            self, text.tr(text.START_RECIPE_CONFIRM_TITLE), details,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self.start_recipe_requested.emit(recipe)

    def set_recipe_running(self, running, can_stop=True):
        self._recipe_running = bool(running)
        self.back_button.setEnabled(not self._recipe_running)
        self.new_recipe_button.setEnabled(not self._recipe_running)
        self.load_recipe_button.setEnabled(not self._recipe_running)
        self.view_recipe_button.setEnabled(
            not self._recipe_running and self._active_recipe is not None
        )
        set_localized_text(
            self.start_recipe_button,
            text.STOP_RECIPE_BUTTON if self._recipe_running else text.START_RECIPE_BUTTON,
        )
        self.start_recipe_button.setEnabled(
            (self._recipe_running and can_stop)
            or (
                not self._recipe_running
                and self._active_recipe is not None
                and self._drivers_confirmed
            )
        )

    def set_drivers_confirmed(self, confirmed):
        self._drivers_confirmed = bool(confirmed)
        if not self._recipe_running:
            self.start_recipe_button.setEnabled(
                self._active_recipe is not None and self._drivers_confirmed
            )

    def set_recipe_status(self, status):
        set_localized_text(self.recipe_status_label, status)

    def start_cycle_timer(self):
        """Inicia el tiempo de ciclo después de confirmar la carga de oblea."""
        self._cycle_reset_timer.stop()
        self._cycle_tick_timer.stop()
        self._cycle_elapsed_seconds = 0
        self._cycle_started_at = time.monotonic()
        self._update_cycle_timer()
        self._cycle_tick_timer.start()

    def stop_cycle_timer(self):
        """Congela el tiempo de ciclo y lo conserva durante dos minutos."""
        if self._cycle_started_at is None:
            return
        self._update_cycle_timer()
        self._cycle_started_at = None
        self._cycle_tick_timer.stop()
        self._cycle_reset_timer.start()

    def _update_cycle_timer(self):
        if self._cycle_started_at is not None:
            self._cycle_elapsed_seconds = int(
                time.monotonic() - self._cycle_started_at
            )
        hours, remainder = divmod(self._cycle_elapsed_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        self.cycle_timer_value.setText(f"{hours:02d}:{minutes:02d}:{seconds:02d}")

    def _reset_cycle_timer(self):
        self._cycle_elapsed_seconds = 0
        self._cycle_started_at = None
        self._cycle_tick_timer.stop()
        self.cycle_timer_value.setText("00:00:00")

    def start_plasma_countdown(self, duration_seconds):
        """Cuenta el tiempo máximo de RF de la receta desde el encendido."""
        self._plasma_countdown_timer.stop()
        self._plasma_countdown_duration = max(0, int(duration_seconds))
        self._plasma_countdown_remaining = self._plasma_countdown_duration
        self._plasma_countdown_started_at = time.monotonic()
        self._update_plasma_countdown()
        self._plasma_countdown_timer.start()

    def stop_plasma_countdown(self):
        """Congela el restante al apagarse el plasma."""
        if self._plasma_countdown_started_at is not None:
            self._update_plasma_countdown()
            self._plasma_countdown_started_at = None
        self._plasma_countdown_timer.stop()

    def _update_plasma_countdown(self):
        if self._plasma_countdown_started_at is not None:
            elapsed = time.monotonic() - self._plasma_countdown_started_at
            self._plasma_countdown_remaining = max(
                0, self._plasma_countdown_duration - int(elapsed)
            )
        hours, remainder = divmod(self._plasma_countdown_remaining, 3600)
        minutes, seconds = divmod(remainder, 60)
        self.plasma_countdown_value.setText(
            f"{hours:02d}:{minutes:02d}:{seconds:02d}"
        )

    def set_equipment_status(self, status):
        """Actualiza el indicador del equipo en cualquier modo de operación."""
        if status not in self.EQUIPMENT_STATES:
            raise ValueError(f"Estado de equipo desconocido: {status}")
        set_localized_text(self.simulation_badge, self.EQUIPMENT_STATES[status])
        self.simulation_badge.setProperty("equipmentState", status)
        self.simulation_badge.style().unpolish(self.simulation_badge)
        self.simulation_badge.style().polish(self.simulation_badge)

    def confirm_wafer_loaded(self):
        answer = QMessageBox.question(
            self, text.tr(text.WAFER_CONFIRM_TITLE),
            text.tr(text.WAFER_CONFIRM_MESSAGE),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        return answer == QMessageBox.Yes

    def confirm_wafer_removed(self):
        answer = QMessageBox.question(
            self, text.tr(text.WAFER_REMOVAL_CONFIRM_TITLE),
            text.tr(text.WAFER_REMOVAL_CONFIRM_MESSAGE),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        return answer == QMessageBox.Yes

    def _show_no_active_recipe(self):
        QMessageBox.information(
            self,
            text.tr(text.RECIPE_NO_ACTIVE_TITLE),
            text.tr(text.RECIPE_NO_ACTIVE_MESSAGE),
        )

    def _show_recipe_error(self, error):
        message = str(error)
        QMessageBox.warning(
            self,
            text.tr(text.RECIPE_INVALID_TITLE),
            text.tr(message),
        )

    def update_texts(self, *_):
        translate_widget_tree(self)
