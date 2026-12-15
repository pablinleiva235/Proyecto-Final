import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication, QDialog, QLineEdit

import config_gui.strings as strings
from config_gui.users import MAINTAINER_PASSWORD, MAINTAINER_USERNAME
from gui.login_dialog import (
    LoginDialog,
    PASSWORD_SETTINGS_KEY,
    USERNAME_SETTINGS_KEY,
    CredentialsStorageError,
    _icon_path,
)


class MemorySettings:
    values = {}

    def __init__(self, *_args):
        pass

    def value(self, key, default=None, type=None):
        value = self.values.get(key, default)
        return type(value) if type is not None else value

    def remove(self, key):
        self.values.pop(key, None)

    def setValue(self, key, value):
        self.values[key] = value

    def sync(self):
        pass


class LoginDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.original_language = strings.get_language()
        strings.set_language("es")
        MemorySettings.values = {}
        self.temp_directory = tempfile.TemporaryDirectory()
        self.credentials_path = Path(self.temp_directory.name) / "maintenance_credentials.json"
        self.settings_patch = patch("gui.login_dialog.QSettings", MemorySettings)
        self.path_patch = patch("gui.login_dialog.credentials_file_path", return_value=self.credentials_path)
        self.settings_patch.start()
        self.path_patch.start()

    def tearDown(self):
        self.path_patch.stop()
        self.settings_patch.stop()
        self.temp_directory.cleanup()
        strings.set_language(self.original_language)

    def _read_file_credentials(self):
        return json.loads(self.credentials_path.read_text(encoding="utf-8"))

    def test_link_opens_credential_change_form_and_back_returns_to_login(self):
        dialog = LoginDialog()
        try:
            self.assertIn("Modificar usuario y contraseña", dialog.change_credentials_link.text())
            dialog._show_change_page()
            self.assertIs(dialog.pages.currentWidget(), dialog.change_page)
            dialog._show_login_page()
            self.assertIs(dialog.pages.currentWidget(), dialog.login_page)
        finally:
            dialog.close()

    def test_password_visibility_toggles_independently_for_every_password_field(self):
        dialog = LoginDialog()
        password_fields = (
            dialog.password_input,
            dialog.current_password_input,
            dialog.new_password_input,
            dialog.confirm_password_input,
        )
        try:
            actions = [field._password_visibility_action for field in password_fields]
            for field, action in zip(password_fields, actions):
                self.assertEqual(field.echoMode(), QLineEdit.Password)
                self.assertFalse(action.isChecked())
                self.assertFalse(action.icon().isNull())

            actions[1].trigger()
            self.assertEqual(password_fields[1].echoMode(), QLineEdit.Normal)
            self.assertEqual(password_fields[0].echoMode(), QLineEdit.Password)
            self.assertEqual(password_fields[2].echoMode(), QLineEdit.Password)
            self.assertEqual(password_fields[3].echoMode(), QLineEdit.Password)
            self.assertTrue(actions[1].isChecked())

            actions[1].trigger()
            self.assertEqual(password_fields[1].echoMode(), QLineEdit.Password)
            self.assertFalse(actions[1].isChecked())
        finally:
            dialog.close()

    def test_development_eye_icons_resolve_from_project_assets(self):
        icons_directory = Path(__file__).resolve().parents[1] / "assets" / "icons"

        self.assertEqual(_icon_path("eye.svg"), icons_directory / "eye.svg")
        self.assertEqual(_icon_path("eye_off.svg"), icons_directory / "eye_off.svg")
        self.assertTrue((icons_directory / "eye.svg").is_file())
        self.assertTrue((icons_directory / "eye_off.svg").is_file())

    def test_existing_qsettings_credentials_are_migrated_and_removed(self):
        MemorySettings.values = {
            USERNAME_SETTINGS_KEY: "legacy-user",
            PASSWORD_SETTINGS_KEY: "legacy-password",
        }
        dialog = LoginDialog()
        try:
            self.assertEqual(dialog._stored_credentials(), ("legacy-user", "legacy-password"))
            self.assertEqual(
                self._read_file_credentials(),
                {"username": "legacy-user", "password": "legacy-password"},
            )
            self.assertNotIn(USERNAME_SETTINGS_KEY, MemorySettings.values)
            self.assertNotIn(PASSWORD_SETTINGS_KEY, MemorySettings.values)
        finally:
            dialog.close()

    def test_missing_file_uses_defaults_and_creates_json(self):
        dialog = LoginDialog()
        try:
            self.assertEqual(dialog._stored_credentials(), (MAINTAINER_USERNAME, MAINTAINER_PASSWORD))
            self.assertEqual(
                self._read_file_credentials(),
                {"username": MAINTAINER_USERNAME, "password": MAINTAINER_PASSWORD},
            )
        finally:
            dialog.close()

    def test_current_credentials_must_be_valid_before_saving(self):
        dialog = LoginDialog()
        try:
            dialog.current_username_input.setText("wrong")
            dialog.current_password_input.setText("wrong")
            dialog.new_username_input.setText("new-user")
            dialog.new_password_input.setText("new-password")
            dialog.confirm_password_input.setText("new-password")

            dialog._change_credentials()

            self.assertTrue(dialog.change_error_label.isVisible())
            self.assertEqual(self._read_file_credentials()["username"], MAINTAINER_USERNAME)
            self.assertEqual(self._read_file_credentials()["password"], MAINTAINER_PASSWORD)
        finally:
            dialog.close()

    def test_valid_change_persists_and_new_credentials_can_log_in(self):
        dialog = LoginDialog()
        try:
            dialog.current_username_input.setText(MAINTAINER_USERNAME)
            dialog.current_password_input.setText(MAINTAINER_PASSWORD)
            dialog.new_username_input.setText("new-user")
            dialog.new_password_input.setText("new-password")
            dialog.confirm_password_input.setText("new-password")

            dialog._change_credentials()

            self.assertEqual(
                self._read_file_credentials(),
                {"username": "new-user", "password": "new-password"},
            )
            self.assertTrue(dialog.success_label.isVisible())
            dialog.username_input.setText("new-user")
            dialog.password_input.setText("new-password")
            dialog._validate_credentials()
            self.assertEqual(dialog.result(), QDialog.Accepted)
        finally:
            dialog.close()

    def test_mismatched_new_passwords_do_not_save(self):
        dialog = LoginDialog()
        try:
            dialog.current_username_input.setText(MAINTAINER_USERNAME)
            dialog.current_password_input.setText(MAINTAINER_PASSWORD)
            dialog.new_username_input.setText("new-user")
            dialog.new_password_input.setText("first")
            dialog.confirm_password_input.setText("second")

            dialog._change_credentials()

            self.assertTrue(dialog.change_error_label.isVisible())
            self.assertEqual(self._read_file_credentials()["username"], MAINTAINER_USERNAME)
        finally:
            dialog.close()

    def test_write_failure_does_not_report_success_or_replace_credentials(self):
        dialog = LoginDialog()
        try:
            dialog._stored_credentials()
            dialog.current_username_input.setText(MAINTAINER_USERNAME)
            dialog.current_password_input.setText(MAINTAINER_PASSWORD)
            dialog.new_username_input.setText("new-user")
            dialog.new_password_input.setText("new-password")
            dialog.confirm_password_input.setText("new-password")

            with patch("gui.login_dialog._write_credentials", side_effect=CredentialsStorageError):
                dialog._change_credentials()

            self.assertEqual(self._read_file_credentials()["username"], MAINTAINER_USERNAME)
            self.assertFalse(dialog.success_label.isVisible())
            self.assertTrue(dialog.change_error_label.isVisible())
        finally:
            dialog.close()

    def test_invalid_json_blocks_login_instead_of_falling_back(self):
        self.credentials_path.write_text("{invalid", encoding="utf-8")
        dialog = LoginDialog()
        try:
            dialog.username_input.setText(MAINTAINER_USERNAME)
            dialog.password_input.setText(MAINTAINER_PASSWORD)
            dialog._validate_credentials()

            self.assertNotEqual(dialog.result(), QDialog.Accepted)
            self.assertTrue(dialog.error_label.isVisible())
        finally:
            dialog.close()


if __name__ == "__main__":
    unittest.main()
