import unittest
from unittest.mock import Mock, call, patch
from dataclasses import replace
from tempfile import TemporaryDirectory
from pathlib import Path

from PyQt5.QtCore import QPoint, QRectF, Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QMessageBox

from gui.normal_operation_screen import NormalOperationScreen
from gui.widgets.schematic_diagram import SchematicDiagramWidget
from gui.mfc_flow_dialog import MFCFlowDialog
from services.recipe_service import Recipe, RecipeService


class NormalOperationEquipmentStatusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_both_modes_display_the_same_equipment_states(self):
        for use_mock_hardware in (True, False):
            with self.subTest(use_mock_hardware=use_mock_hardware):
                screen = NormalOperationScreen(
                    use_mock_hardware=use_mock_hardware
                )
                self.assertEqual(screen.simulation_badge.text(), "REPOSO")

                for state, expected in (
                    ("running", "EN PROCESO"),
                    ("finished", "TERMINADO"),
                    ("idle", "REPOSO"),
                ):
                    screen.set_equipment_status(state)
                    self.assertEqual(screen.simulation_badge.text(), expected)

    def test_cycle_timer_starts_on_request_and_stops_at_wafer_removal(self):
        screen = NormalOperationScreen()
        self.assertEqual(screen.cycle_timer_value.text(), "00:00:00")
        self.assertIsNone(screen._cycle_started_at)

        with patch("gui.normal_operation_screen.time.monotonic", side_effect=[10, 10, 16, 18]):
            screen.start_cycle_timer()
            self.assertEqual(screen.cycle_timer_value.text(), "00:00:00")
            screen._update_cycle_timer()
            self.assertEqual(screen.cycle_timer_value.text(), "00:00:06")
            screen.stop_cycle_timer()

        self.assertEqual(screen.cycle_timer_value.text(), "00:00:08")
        self.assertIsNone(screen._cycle_started_at)
        self.assertFalse(screen._cycle_tick_timer.isActive())
        self.assertTrue(screen._cycle_reset_timer.isActive())

    def test_cycle_timer_resets_after_two_minutes_and_new_cycle_cancels_reset(self):
        screen = NormalOperationScreen()
        with patch("gui.normal_operation_screen.time.monotonic", side_effect=[20, 20, 25]):
            screen.start_cycle_timer()
            screen.stop_cycle_timer()
        self.assertEqual(screen.cycle_timer_value.text(), "00:00:05")

        with patch("gui.normal_operation_screen.time.monotonic", return_value=30):
            screen.start_cycle_timer()
        self.assertFalse(screen._cycle_reset_timer.isActive())
        self.assertEqual(screen.cycle_timer_value.text(), "00:00:00")
        screen.stop_cycle_timer()
        screen._reset_cycle_timer()
        self.assertEqual(screen.cycle_timer_value.text(), "00:00:00")

    def test_plasma_countdown_stops_with_remaining_time(self):
        screen = NormalOperationScreen()
        with patch(
            "gui.normal_operation_screen.time.monotonic",
            side_effect=[10, 10, 13, 13],
        ):
            screen.start_plasma_countdown(90)
            self.assertEqual(screen.plasma_countdown_value.text(), "00:01:30")
            screen._update_plasma_countdown()
            self.assertEqual(screen.plasma_countdown_value.text(), "00:01:27")
            screen.stop_plasma_countdown()

        self.assertEqual(screen.plasma_countdown_value.text(), "00:01:27")
        self.assertIsNone(screen._plasma_countdown_started_at)
        self.assertFalse(screen._plasma_countdown_timer.isActive())

    def test_plasma_countdown_clamps_at_zero(self):
        screen = NormalOperationScreen()
        with patch(
            "gui.normal_operation_screen.time.monotonic",
            side_effect=[10, 10, 15, 15],
        ):
            screen.start_plasma_countdown(5)
            screen._update_plasma_countdown()
            screen.stop_plasma_countdown()

        self.assertEqual(screen.plasma_countdown_value.text(), "00:00:00")


class SchematicDiagramTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_assets_load_for_both_themes_and_theme_change_preserves_state(self):
        diagram = SchematicDiagramWidget()
        self.assertTrue(diagram.assets_available)

        diagram.set_pump_state("alert")
        self.assertTrue(diagram.assets_available)
        diagram.set_valve_state("left_valve_1", "half")
        diagram.set_theme("light")

        self.assertTrue(diagram.assets_available)
        self.assertEqual(diagram.theme, "light")
        self.assertEqual(diagram._states["left_valve_1"], "half")
        self.assertEqual(diagram._states["left_valve_2"], "close")

    def test_component_state_updates_only_selected_component(self):
        diagram = SchematicDiagramWidget()

        diagram.set_pump_state("open")
        diagram.set_mfc_state("mfc_o2", "alert")
        diagram.set_chamber_state("plasma")

        self.assertEqual(diagram._states["pump"], "open")
        self.assertEqual(diagram._states["mfc_o2"], "alert")
        self.assertEqual(diagram._states["chamber"], "plasma")
        self.assertEqual(diagram._states["mfc_n2"], "idle")
        self.assertEqual(diagram._states["right_valve_1"], "close")

    def test_component_states_updates_batch_and_validates_atomically(self):
        diagram = SchematicDiagramWidget()
        diagram.set_component_states({"pump": "open", "chamber": "heating"})

        self.assertEqual(diagram._states["pump"], "open")
        self.assertEqual(diagram._states["chamber"], "heating")
        self.assertTrue(diagram.assets_available)

        with self.assertRaises(ValueError):
            diagram.set_component_states({"pump": "idle", "chamber": "alert"})
        self.assertEqual(diagram._states["pump"], "open")
        self.assertEqual(diagram._states["chamber"], "heating")

    def test_unavailable_component_state_is_rejected(self):
        diagram = SchematicDiagramWidget()

        with self.assertRaises(ValueError):
            diagram.set_component_state("arm", "open")

    def test_clicks_on_mfc_components_emit_the_matching_name_at_scaled_size(self):
        diagram = SchematicDiagramWidget()
        diagram.resize(1047, 579)
        received = []
        diagram.mfc_clicked.connect(received.append)

        for name, expected in (("mfc_o2", "MFC1"), ("mfc_n2", "MFC2")):
            rect = diagram.COMPONENTS[name][2]
            QTest.mouseClick(
                diagram,
                Qt.LeftButton,
                pos=QPoint(round(rect.center().x()), round(rect.center().y())),
            )
            self.assertEqual(received[-1], expected)

        diagram.resize(800, 500)
        rect = diagram.COMPONENTS["mfc_o2"][2]
        scale = min(800 / diagram.CANVAS_WIDTH, 500 / diagram.CANVAS_HEIGHT)
        x_offset = (800 - diagram.CANVAS_WIDTH * scale) / 2
        y_offset = (500 - diagram.CANVAS_HEIGHT * scale) / 2
        point = QPoint(
            round(x_offset + rect.center().x() * scale),
            round(y_offset + rect.center().y() * scale),
        )
        QTest.mouseClick(diagram, Qt.LeftButton, pos=point)
        self.assertEqual(received[-1], "MFC1")


class MFCFlowEditingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def recipe():
        return Recipe(
            name="Test", description="Test recipe", o2_flow=0.5, n2_flow=0.2,
            base_pressure=0.5, process_pressure=1.2, process_temperature=150,
        )

    def test_no_recipe_or_running_recipe_does_not_open_editor(self):
        screen = NormalOperationScreen()
        with patch("gui.normal_operation_screen.MFCFlowDialog") as dialog:
            screen._edit_mfc_flow("MFC1")
            dialog.assert_not_called()
            screen._set_active_recipe(self.recipe())
            screen.set_recipe_running(True)
            screen._edit_mfc_flow("MFC1")
            dialog.assert_not_called()

    def test_valid_flow_updates_only_the_loaded_recipe_in_memory(self):
        screen = NormalOperationScreen()
        screen._set_active_recipe(self.recipe())
        dialog = Mock()
        dialog.Accepted = 1
        dialog.exec_.return_value = 1
        dialog.flow = 0.75
        with patch("gui.normal_operation_screen.MFCFlowDialog", return_value=dialog), \
                patch("gui.normal_operation_screen.QMessageBox.question", return_value=QMessageBox.No):
            screen._edit_mfc_flow("MFC1")

        self.assertEqual(screen._active_recipe.o2_flow, 0.75)
        self.assertEqual(screen._active_recipe.n2_flow, 0.2)

    def test_invalid_recipe_after_flow_change_is_not_applied(self):
        screen = NormalOperationScreen()
        screen._set_active_recipe(self.recipe())
        dialog = Mock()
        dialog.Accepted = 1
        dialog.exec_.return_value = 1
        dialog.flow = 6.0  # Makes the recipe's process pressure invalid.
        with patch("gui.normal_operation_screen.MFCFlowDialog", return_value=dialog), \
                patch.object(screen, "_show_recipe_error") as show_error:
            screen._edit_mfc_flow("MFC1")

        self.assertEqual(screen._active_recipe.o2_flow, 0.5)
        show_error.assert_called_once()

    def test_numeric_keypad_replaces_current_value_and_accepts_valid_entry(self):
        dialog = MFCFlowDialog("MFC1", 0.5)
        dialog._press("0")
        dialog._press(".")
        dialog._press("7")
        dialog._press("5")
        self.assertEqual(dialog.flow, 0.75)
        with patch.object(QMessageBox, "warning"):
            dialog.accept()
        self.assertEqual(dialog.result(), dialog.Accepted)

    def test_saving_modified_loaded_recipe_preserves_its_file_path(self):
        with TemporaryDirectory() as directory:
            service = RecipeService(directory)
            original = service.save(self.recipe())
            alternate_name = replace(original, name="Different display name", n2_flow=0.25)
            saved = service.save_to_path(alternate_name, original.source_path)

            self.assertEqual(saved.source_path, original.source_path)
            self.assertEqual(service.load_file(original.source_path).n2_flow, 0.25)


class SchematicRenderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_valve_rendering_applies_orientation_by_position(self):
        rect = QRectF(10, 20, 100, 80)
        center = rect.center()

        for name in (
            "left_valve_1",
            "right_valve_1",
            "vent_valve",
        ):
            with self.subTest(name=name):
                painter = Mock()
                renderer = Mock()

                SchematicDiagramWidget._render_valve(painter, renderer, name, rect)

                renderer.render.assert_called_once_with(painter, rect)
                painter.save.assert_called_once_with()
                painter.restore.assert_called_once_with()
                if name == "left_valve_1":
                    painter.translate.assert_not_called()
                    painter.scale.assert_not_called()
                    painter.rotate.assert_not_called()
                elif name == "right_valve_1":
                    painter.translate.assert_has_calls([call(center), call(-center)])
                    painter.scale.assert_called_once_with(-1, 1)
                    painter.rotate.assert_not_called()
                else:
                    painter.translate.assert_has_calls([call(center), call(-center)])
                    painter.rotate.assert_called_once_with(-90)
                    painter.scale.assert_not_called()

    def test_requested_component_and_label_offsets(self):
        components = SchematicDiagramWidget.COMPONENTS
        for name in (
            "left_valve_1", "left_valve_2", "left_valve_3",
            "right_valve_1", "right_valve_2", "right_valve_3",
        ):
            with self.subTest(component=name):
                self.assertEqual(components[name][2].y(),
                                 {"left_valve_1": 67, "left_valve_2": 191,
                                  "left_valve_3": 315, "right_valve_1": 67,
                                  "right_valve_2": 191, "right_valve_3": 315}[name])

        self.assertEqual(components["vent_valve"][2].x(), 430)
        self.assertEqual(components["chamber"][2].y(), 317)
        self.assertEqual(components["magnetron"][2].y(), 370)
        self.assertEqual(
            [components[name][2].y() for name in ("mfc_o2", "mfc_n2", "mfc_aux")],
            [79, 203, 327],
        )
        self.assertEqual(
            [label[2] for label in SchematicDiagramWidget.LABELS if label[0].startswith("MFC")],
            [185, 309, 433],
        )
        chamber_open_rect = SchematicDiagramWidget._component_render_rect(
            "chamber", components["chamber"][2], "open"
        )
        self.assertEqual(chamber_open_rect.y(), 267)


if __name__ == "__main__":
    unittest.main()
