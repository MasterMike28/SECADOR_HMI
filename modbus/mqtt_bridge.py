# -*- coding: utf-8 -*-
"""Publicación de telemetría de la HMI mediante MQTT."""

import configparser
import json
import logging
import os
import stat
import uuid

from PySide6.QtCore import QObject, Signal

import config

try:
    import paho.mqtt.client as mqtt
except ImportError as exc:
    mqtt = None
    _PAHO_IMPORT_ERROR = str(exc)
else:
    _PAHO_IMPORT_ERROR = ""


class MqttBridge(QObject):
    """Publica snapshots JSON; no recibe ni ejecuta comandos MQTT."""

    connection_changed = Signal(bool, str)
    publication_failed = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._client = None
        self._connected = False
        self._started = False
        self._configuration_error = None

    @staticmethod
    def _read_credentials():
        username = os.environ.get("SECADOR_MQTT_USERNAME")
        password = os.environ.get("SECADOR_MQTT_PASSWORD")
        if username and password:
            return username, password

        credentials_path = config.MQTT_CREDENTIALS_FILE
        try:
            mode = stat.S_IMODE(os.stat(credentials_path).st_mode)
        except FileNotFoundError:
            return None, None
        except OSError as exc:
            raise RuntimeError(
                f"No se pudo leer el archivo privado de MQTT: {exc}"
            ) from exc

        if mode & 0o077:
            raise RuntimeError(
                "El archivo mqtt.ini debe ser privado (permisos 600)."
            )

        parser = configparser.ConfigParser(interpolation=None)
        try:
            with open(credentials_path, encoding="utf-8") as credentials_file:
                parser.read_file(credentials_file)
        except (OSError, configparser.Error, UnicodeError) as exc:
            raise RuntimeError(
                f"El archivo privado de MQTT no es válido: {exc}"
            ) from exc

        username = parser.get("mqtt", "username", fallback="").strip()
        password = parser.get("mqtt", "password", fallback="")
        if not username or not password:
            return None, None
        return username, password

    def start(self):
        if self._started:
            return
        if mqtt is None:
            self._configuration_error = (
                f"Falta paho-mqtt: {_PAHO_IMPORT_ERROR}"
            )
            self.connection_changed.emit(False, self._configuration_error)
            return

        try:
            username, password = self._read_credentials()
        except RuntimeError as exc:
            self._configuration_error = str(exc)
            self.connection_changed.emit(False, self._configuration_error)
            return

        if not username or not password:
            self._configuration_error = (
                "Credenciales no configuradas en "
                f"{config.MQTT_CREDENTIALS_FILE}."
            )
            self.connection_changed.emit(False, self._configuration_error)
            return

        client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"secador-hmi-{uuid.uuid4().hex[:12]}",
            protocol=mqtt.MQTTv311,
        )
        client.username_pw_set(username, password)
        client.reconnect_delay_set(min_delay=1, max_delay=30)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect

        try:
            client.connect_async(
                config.MQTT_BROKER,
                config.MQTT_PORT,
                keepalive=60,
            )
            client.loop_start()
        except (OSError, RuntimeError, ValueError) as exc:
            self._configuration_error = f"No se pudo iniciar MQTT: {exc}"
            self.connection_changed.emit(False, self._configuration_error)
            return

        self._client = client
        self._started = True
        if config.MQTT_PORT == 1883:
            logging.warning(
                "MQTT usa el puerto 1883 sin TLS; solicita TLS al administrador "
                "del broker antes de transmitir datos sensibles."
            )

    def _on_connect(self, _client, _userdata, _flags, reason_code, _properties):
        self._connected = reason_code == 0
        message = (
            f"Conectado a {config.MQTT_BROKER}:{config.MQTT_PORT}"
            if self._connected
            else f"Conexión MQTT rechazada: {reason_code}"
        )
        self.connection_changed.emit(self._connected, message)

    def _on_disconnect(
        self,
        _client,
        _userdata,
        _disconnect_flags,
        reason_code,
        _properties,
    ):
        was_connected = self._connected
        self._connected = False
        if was_connected:
            self.connection_changed.emit(
                False,
                f"Desconectado del broker MQTT: {reason_code}",
            )

    def publicar_telemetria(self, datos: dict):
        if not isinstance(datos, dict):
            raise TypeError("La telemetría MQTT debe ser un diccionario.")
        if self._client is None or not self._connected:
            return False

        try:
            payload = json.dumps(
                datos,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
            result = self._client.publish(
                config.MQTT_TELEMETRY_TOPIC,
                payload,
                qos=0,
                retain=False,
            )
        except (TypeError, ValueError, RuntimeError) as exc:
            message = f"No se pudo serializar/publicar telemetría MQTT: {exc}"
            logging.error(message)
            self.publication_failed.emit(message)
            return False

        if result.rc != mqtt.MQTT_ERR_SUCCESS:
            message = f"Publicación MQTT fallida (código {result.rc})."
            logging.warning(message)
            self.publication_failed.emit(message)
            return False
        return True

    def stop(self):
        client = self._client
        self._client = None
        self._connected = False
        self._started = False
        if client is None:
            return
        try:
            client.disconnect()
        finally:
            client.loop_stop()
