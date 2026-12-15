import json
import os
from pathlib import Path
import sys
import tempfile

from PyQt5.QtCore import Qt, QSettings
from PyQt5.QtGui import QIcon
from PyQt5.QtWidgets import (
    QDialog,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QHBoxLayout,
    QStackedWidget,
    QWidget,
)

from config_gui.users import MAINTAINER_USERNAME, MAINTAINER_PASSWORD
from config_gui import strings
from gui.widgets.localization import set_localized_text, translate_widget_tree


SETTINGS_ORGANIZATION = "UTN"
SETTINGS_APPLICATION = "Plasma Asher AURA 1000"
USERNAME_SETTINGS_KEY = "maintenance/username"
PASSWORD_SETTINGS_KEY = "maintenance/password"
CREDENTIALS_FILENAME = "maintenance_credentials.json"
EYE_ICON_FILENAME = "eye.svg"
EYE_OFF_ICON_FILENAME = "eye_off.svg"


class CredentialsStorageError(Exception):
    """Raised when maintenance credentials cannot be read or written."""


def credentials_file_path():
    if getattr(sys, "frozen", False):
        directory = Path(sys.executable).resolve().parent
    else:
        directory = Path(__file__).resolve().parents[1]
    return directory / CREDENTIALS_FILENAME


def _icon_path(filename):
    if getattr(sys, "frozen", False):
        directory = Path(sys.executable).resolve().parent
    else:
        directory = Path(__file__).resolve().parents[1]
    return directory / "assets" / "icons" / filename


def _write_credentials(path, username, password):
    path = Path(path)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            json.dump(
                {"username": username, "password": password},
                temporary_file,
                ensure_ascii=False,
                indent=2,
            )
            temporary_file.write("\n")
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, path)
    except (OSError, UnicodeError) as error:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise CredentialsStorageError from error


def _read_credentials(path):
    try:
        with Path(path).open("r", encoding="utf-8") as credentials_file:
            credentials = json.load(credentials_file)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise CredentialsStorageError from error

    if not isinstance(credentials, dict):
        raise CredentialsStorageError("Formato de credenciales inválido.")
    username = credentials.get("username")
    password = credentials.get("password")
    if not isinstance(username, str) or not username.strip():
        raise CredentialsStorageError("Usuario inválido en el archivo de credenciales.")
    if not isinstance(password, str) or not password:
        raise CredentialsStorageError("Contraseña inválida en el archivo de credenciales.")
    return username, password


class LoginDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)

        self._settings = QSettings(SETTINGS_ORGANIZATION, SETTINGS_APPLICATION)
        self.create_widgets()
        self.setup_layout()
        self.connect_signals()

        self._configure_dialog()
        self.update_texts()

    def create_widgets(self):
        self.pages = QStackedWidget()

        self.login_page = QWidget()
        login_layout = QVBoxLayout(self.login_page)
        login_layout.setContentsMargins(0, 0, 0, 0)
        login_layout.setSpacing(14)

        self.title_label = QLabel(strings.LOGIN_TITLE)
        self.title_label.setObjectName("LoginTitle")
        self.title_label.setAlignment(Qt.AlignCenter)

        self.username_label = QLabel(strings.USERNAME_LABEL)
        self.username_input = QLineEdit()
        self.username_input.setObjectName("LoginInput")
        self.username_input.setPlaceholderText(strings.USERNAME_PLACEHOLDER)

        self.password_label = QLabel(strings.PASSWORD_LABEL)
        self.password_input = QLineEdit()
        self.password_input.setObjectName("LoginInput")
        self.password_input.setPlaceholderText(strings.PASSWORD_PLACEHOLDER)
        self.password_input.setEchoMode(QLineEdit.Password)
        self._add_password_visibility_toggle(self.password_input)

        self.error_label = self._make_error_label("LoginErrorLabel")
        self.success_label = QLabel()
        self.success_label.setObjectName("LoginSuccessLabel")
        self.success_label.setAlignment(Qt.AlignCenter)
        self.success_label.hide()

        self.login_button = QPushButton(strings.LOGIN_BUTTON_TEXT)
        self.login_button.setObjectName("LoginButton")
        self.cancel_button = QPushButton(strings.CANCEL_BUTTON_TEXT)
        self.cancel_button.setObjectName("CancelButton")

        login_buttons = QHBoxLayout()
        login_buttons.setSpacing(16)
        login_buttons.addWidget(self.cancel_button)
        login_buttons.addWidget(self.login_button)

        self.change_credentials_link = QLabel()
        self.change_credentials_link.setObjectName("ChangeCredentialsLink")
        self.change_credentials_link.setAlignment(Qt.AlignCenter)
        self.change_credentials_link.setTextFormat(Qt.RichText)
        self.change_credentials_link.setTextInteractionFlags(Qt.LinksAccessibleByMouse | Qt.LinksAccessibleByKeyboard)

        login_layout.addWidget(self.title_label)
        login_layout.addSpacing(16)
        login_layout.addWidget(self.username_label)
        login_layout.addWidget(self.username_input)
        login_layout.addWidget(self.password_label)
        login_layout.addWidget(self.password_input)
        login_layout.addWidget(self.error_label)
        login_layout.addWidget(self.success_label)
        login_layout.addSpacing(10)
        login_layout.addLayout(login_buttons)
        login_layout.addWidget(self.change_credentials_link)

        self.change_page = QWidget()
        change_layout = QVBoxLayout(self.change_page)
        change_layout.setContentsMargins(0, 0, 0, 0)
        change_layout.setSpacing(12)

        self.change_title_label = QLabel(strings.CHANGE_CREDENTIALS_TITLE)
        self.change_title_label.setObjectName("LoginTitle")
        self.change_title_label.setAlignment(Qt.AlignCenter)

        self.current_username_label, self.current_username_input = self._make_field(
            strings.CURRENT_USERNAME_LABEL, strings.CURRENT_USERNAME_PLACEHOLDER
        )
        self.current_password_label, self.current_password_input = self._make_field(
            strings.CURRENT_PASSWORD_LABEL, strings.CURRENT_PASSWORD_PLACEHOLDER, password=True
        )
        self.new_username_label, self.new_username_input = self._make_field(
            strings.NEW_USERNAME_LABEL, strings.NEW_USERNAME_PLACEHOLDER
        )
        self.new_password_label, self.new_password_input = self._make_field(
            strings.NEW_PASSWORD_LABEL, strings.NEW_PASSWORD_PLACEHOLDER, password=True
        )
        self.confirm_password_label, self.confirm_password_input = self._make_field(
            strings.CONFIRM_PASSWORD_LABEL, strings.CONFIRM_PASSWORD_PLACEHOLDER, password=True
        )

        self.change_error_label = self._make_error_label("ChangeCredentialsErrorLabel")
        self.back_button = QPushButton(strings.CANCEL_BUTTON_TEXT)
        self.back_button.setObjectName("CancelButton")
        self.save_credentials_button = QPushButton(strings.SAVE_CREDENTIALS_BUTTON_TEXT)
        self.save_credentials_button.setObjectName("LoginButton")
        change_buttons = QHBoxLayout()
        change_buttons.setSpacing(16)
        change_buttons.addWidget(self.back_button)
        change_buttons.addWidget(self.save_credentials_button)

        change_layout.addWidget(self.change_title_label)
        change_layout.addSpacing(8)
        for label, field in (
            (self.current_username_label, self.current_username_input),
            (self.current_password_label, self.current_password_input),
            (self.new_username_label, self.new_username_input),
            (self.new_password_label, self.new_password_input),
            (self.confirm_password_label, self.confirm_password_input),
        ):
            change_layout.addWidget(label)
            change_layout.addWidget(field)
        change_layout.addWidget(self.change_error_label)
        change_layout.addSpacing(4)
        change_layout.addLayout(change_buttons)

        self.pages.addWidget(self.login_page)
        self.pages.addWidget(self.change_page)

    def _make_field(self, label_text, placeholder, password=False):
        label = QLabel(label_text)
        field = QLineEdit()
        field.setObjectName("LoginInput")
        field.setPlaceholderText(placeholder)
        if password:
            field.setEchoMode(QLineEdit.Password)
            self._add_password_visibility_toggle(field)
        return label, field

    def _add_password_visibility_toggle(self, field):
        action = field.addAction(
            QIcon(str(_icon_path(EYE_ICON_FILENAME))),
            QLineEdit.TrailingPosition,
        )
        field._password_visibility_action = action
        action.setCheckable(True)
        action.setText(strings.tr(strings.SHOW_PASSWORD_TOOLTIP))
        action.setToolTip(strings.tr(strings.SHOW_PASSWORD_TOOLTIP))
        action.toggled.connect(
            lambda visible, target=field, toggle=action: self._set_password_visibility(
                target, toggle, visible
            )
        )

    @staticmethod
    def _set_password_visibility(field, action, visible):
        field.setEchoMode(QLineEdit.Normal if visible else QLineEdit.Password)
        tooltip = (
            strings.SHOW_PASSWORD_TOOLTIP
            if visible is False
            else strings.HIDE_PASSWORD_TOOLTIP
        )
        filename = EYE_ICON_FILENAME if visible is False else EYE_OFF_ICON_FILENAME
        action.setIcon(QIcon(str(_icon_path(filename))))
        action.setText(strings.tr(tooltip))
        action.setToolTip(strings.tr(tooltip))

    @staticmethod
    def _make_error_label(object_name):
        label = QLabel()
        label.setObjectName(object_name)
        label.setAlignment(Qt.AlignCenter)
        label.hide()
        return label

    def setup_layout(self):
        main_layout = QVBoxLayout()
        main_layout.setContentsMargins(32, 32, 32, 32)
        main_layout.addWidget(self.pages)
        self.setLayout(main_layout)

    def connect_signals(self):
        self.login_button.clicked.connect(self._validate_credentials)
        self.cancel_button.clicked.connect(self.reject)
        self.change_credentials_link.linkActivated.connect(self._show_change_page)
        self.back_button.clicked.connect(self._show_login_page)
        self.save_credentials_button.clicked.connect(self._change_credentials)

        self.username_input.returnPressed.connect(self.password_input.setFocus)
        self.password_input.returnPressed.connect(self._validate_credentials)
        self.confirm_password_input.returnPressed.connect(self._change_credentials)

        for field in (self.username_input, self.password_input):
            field.textChanged.connect(self._hide_login_messages)
        for field in (
            self.current_username_input,
            self.current_password_input,
            self.new_username_input,
            self.new_password_input,
            self.confirm_password_input,
        ):
            field.textChanged.connect(self._hide_change_messages)

    def _configure_dialog(self):
        self.setWindowTitle(strings.LOGIN_WINDOW_TITLE)
        self.setModal(True)
        self.setFixedWidth(440)
        self.username_input.setFocus()

    def _stored_credentials(self):
        path = credentials_file_path()
        if path.exists():
            return _read_credentials(path)

        username = self._settings.value(USERNAME_SETTINGS_KEY, MAINTAINER_USERNAME, type=str)
        password = self._settings.value(PASSWORD_SETTINGS_KEY, MAINTAINER_PASSWORD, type=str)
        if not username.strip() or not password:
            raise CredentialsStorageError("No hay credenciales válidas para migrar.")
        _write_credentials(path, username, password)
        self._settings.remove(USERNAME_SETTINGS_KEY)
        self._settings.remove(PASSWORD_SETTINGS_KEY)
        self._settings.sync()
        return username, password

    def _validate_credentials(self):
        username = self.username_input.text().strip()
        password = self.password_input.text()
        try:
            expected_username, expected_password = self._stored_credentials()
        except CredentialsStorageError:
            self._show_error(strings.CREDENTIALS_STORAGE_ERROR_MESSAGE)
            return

        if username == expected_username and password == expected_password:
            self.accept()
            return
        self._show_error(strings.INVALID_CREDENTIALS_MESSAGE)
        self.password_input.clear()
        self.password_input.setFocus()

    def _show_change_page(self):
        self._clear_change_form()
        self.pages.setCurrentWidget(self.change_page)
        self.current_username_input.setFocus()

    def _show_login_page(self):
        self.pages.setCurrentWidget(self.login_page)
        self.username_input.setFocus()

    def _change_credentials(self):
        current_username = self.current_username_input.text().strip()
        current_password = self.current_password_input.text()
        new_username = self.new_username_input.text().strip()
        new_password = self.new_password_input.text()
        confirmation = self.confirm_password_input.text()

        if not all((current_username, current_password, new_username, new_password, confirmation)):
            self._show_change_error(strings.CREDENTIALS_FIELDS_REQUIRED_MESSAGE)
            return

        try:
            expected_username, expected_password = self._stored_credentials()
        except CredentialsStorageError:
            self._show_change_error(strings.CREDENTIALS_STORAGE_ERROR_MESSAGE)
            return
        if current_username != expected_username or current_password != expected_password:
            self._show_change_error(strings.CURRENT_CREDENTIALS_INVALID_MESSAGE)
            self.current_password_input.clear()
            self.current_password_input.setFocus()
            return

        if new_password != confirmation:
            self._show_change_error(strings.NEW_PASSWORDS_MISMATCH_MESSAGE)
            self.new_password_input.clear()
            self.confirm_password_input.clear()
            self.new_password_input.setFocus()
            return

        try:
            _write_credentials(
                credentials_file_path(), new_username, new_password
            )
        except CredentialsStorageError:
            self._show_change_error(strings.CREDENTIALS_SAVE_FAILED_MESSAGE)
            return

        self._clear_change_form()
        self.username_input.setText(new_username)
        self.password_input.clear()
        self.pages.setCurrentWidget(self.login_page)
        self.password_input.setFocus()
        set_localized_text(self.success_label, strings.CREDENTIALS_UPDATED_MESSAGE)
        self.success_label.show()

    def _clear_change_form(self):
        for field in (
            self.current_username_input,
            self.current_password_input,
            self.new_username_input,
            self.new_password_input,
            self.confirm_password_input,
        ):
            field.clear()
        self._hide_change_messages()

    def _hide_login_messages(self):
        self.error_label.hide()
        self.success_label.hide()

    def _hide_change_messages(self):
        self.change_error_label.hide()

    def _show_error(self, message):
        set_localized_text(self.error_label, message)
        self.error_label.show()

    def _show_change_error(self, message):
        set_localized_text(self.change_error_label, message)
        self.change_error_label.show()

    def update_texts(self, *_):
        translate_widget_tree(self)
        link_text = strings.tr(strings.CHANGE_CREDENTIALS_LINK)
        self.change_credentials_link.setText(f'<a href="change">{link_text}</a>')
