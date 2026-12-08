"""Touch-friendly numeric keypad for editing a recipe MFC flow."""

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

import config_gui.strings as text


class MFCFlowDialog(QDialog):
    """Collect a decimal setpoint using on-screen numeric buttons."""

    def __init__(self, mfc_name, flow, parent=None):
        super().__init__(parent)
        self.mfc_name = mfc_name
        self.setObjectName("MFCFlowDialog")
        gas = "O₂" if mfc_name == "MFC1" else "N₂"
        self.setWindowTitle(text.tr("Editar caudal {gas}").format(gas=gas))
        self.setModal(True)

        self.value_edit = QLineEdit(format(float(flow), ".3f"))
        self.value_edit.setObjectName("MFCFlowInput")
        self.value_edit.setAlignment(Qt.AlignRight)
        self.value_edit.setReadOnly(True)
        self._fresh_entry = True
        self.value_edit.setMinimumHeight(58)
        self.value_edit.setStyleSheet("font-size: 26px; padding: 6px;")

        self.keypad = QGridLayout()
        self.keypad.setSpacing(8)
        keys = (("7", "8", "9"), ("4", "5", "6"), ("1", "2", "3"), ("C", "0", "."))
        for row, values in enumerate(keys):
            for column, key in enumerate(values):
                button = QPushButton(key)
                button.setObjectName("MFCFlowKey_" + key.replace(".", "Decimal"))
                button.setMinimumSize(76, 58)
                button.setStyleSheet("font-size: 22px;")
                button.clicked.connect(lambda _checked=False, value=key: self._press(value))
                self.keypad.addWidget(button, row, column)

        self.backspace_button = QPushButton("⌫")
        self.backspace_button.setObjectName("MFCFlowBackspace")
        self.backspace_button.setMinimumHeight(48)
        self.backspace_button.clicked.connect(self._backspace)
        self.cancel_button = QPushButton(text.tr(text.RECIPE_CANCEL_BUTTON))
        self.cancel_button.setObjectName("MFCFlowCancel")
        self.cancel_button.setMinimumHeight(48)
        self.cancel_button.clicked.connect(self.reject)
        self.accept_button = QPushButton(text.tr("Aceptar"))
        self.accept_button.setObjectName("MFCFlowAccept")
        self.accept_button.setMinimumHeight(48)
        self.accept_button.clicked.connect(self.accept)

        actions = QHBoxLayout()
        actions.addWidget(self.backspace_button)
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.accept_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 20, 18)
        layout.setSpacing(12)
        layout.addWidget(QLabel(text.tr("Caudal (SLPM)")))
        layout.addWidget(self.value_edit)
        layout.addLayout(self.keypad)
        layout.addLayout(actions)
        self.setMinimumWidth(330)

    @property
    def flow(self):
        return float(self.value_edit.text().replace(",", "."))

    def _press(self, key):
        value = self.value_edit.text()
        if key == "C":
            self.value_edit.clear()
            self._fresh_entry = False
            return
        if self._fresh_entry:
            value = ""
            self._fresh_entry = False
        if key == ".":
            if "." not in value:
                self.value_edit.setText((value or "0") + ".")
            return
        if "." in value and len(value.partition(".")[2]) >= 3:
            return
        if len(value.replace(".", "")) >= 6:
            return
        self.value_edit.setText(value + key)

    def _backspace(self):
        self._fresh_entry = False
        self.value_edit.setText(self.value_edit.text()[:-1])

    def accept(self):
        try:
            value = self.flow
        except ValueError:
            QMessageBox.warning(self, text.tr("Caudal no válido"), text.tr("Ingrese un caudal."))
            return
        minimum, maximum = (0.0, 6.5) if self.mfc_name == "MFC1" else (0.1, 0.65)
        if not minimum <= value <= maximum:
            QMessageBox.warning(
                self,
                text.tr("Caudal no válido"),
                text.tr("El caudal debe estar entre {minimum:g} y {maximum:g} SLPM.").format(
                    minimum=minimum, maximum=maximum,
                ),
            )
            return
        super().accept()
