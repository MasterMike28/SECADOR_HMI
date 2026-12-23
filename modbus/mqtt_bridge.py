# -*- coding: utf-8 -*-
"""Publicación de telemetría de la HMI mediante MQTT."""

import configparser
import base64
import binascii
import json
import logging
import math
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
    """Publica telemetría y valida comandos recibidos sin ejecutarlos."""

    connection_changed = Signal(bool, str)
    publication_failed = Signal(str)
    comando_remoto_recibido = Signal(dict)
    comando_remoto_rechazado = Signal(str)

    _COMMANDS_WITHOUT_VALUE = {
        "INICIAR_CICLO",
        "CONFIRMAR_ETAPA",
        "STOP_EMERGENCIA",
    }
    _COMMAND_VALUE_LIMITS = {
        "SET_M1": (0.0, 50.0),
        "SET_M2": (0.0, 50.0),
        "SET_TEMP": (-30.0, 40.0),
    }
    _CONSIGNA_COMMANDS = {
        "freq_m1_hz": ("SET_M1", "sp_freq_m1_hz"),
        "freq_m2_hz": ("SET_M2", "sp_freq_m2_hz"),
        "temp_gas": ("SET_TEMP", "sp_temp_gas"),
    }
    _MAX_COMMAND_PAYLOAD_BYTES = 4096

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
        client.on_message = self._on_message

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
        if self._connected:
            result, _message_id = _client.subscribe(
                config.MQTT_COMMAND_TOPIC,
                qos=0,
            )
            if result != mqtt.MQTT_ERR_SUCCESS:
                error = (
                    "No se pudo suscribir al topic de comandos MQTT "
                    f"(código {result})."
                )
                logging.warning(error)
                self.comando_remoto_rechazado.emit(error)
            else:
                logging.info(
                    "Suscrito a comandos MQTT en %s.",
                    config.MQTT_COMMAND_TOPIC,
                )

    @classmethod
    def _decode_command_payload(cls, payload):
        if not isinstance(payload, (bytes, bytearray)):
            raise ValueError("El payload debe ser bytes.")
        if len(payload) > cls._MAX_COMMAND_PAYLOAD_BYTES:
            raise ValueError("El payload excede el tamaño permitido.")

        try:
            decoded = json.loads(bytes(payload).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("El payload no contiene JSON UTF-8 válido.") from exc

        if isinstance(decoded, dict) and "data" in decoded:
            encoded = decoded["data"]
            if not isinstance(encoded, str):
                raise ValueError("El campo data Base64 debe ser texto.")
            try:
                payload = base64.b64decode(encoded, validate=True)
                if len(payload) > cls._MAX_COMMAND_PAYLOAD_BYTES:
                    raise ValueError("El contenido Base64 excede el tamaño permitido.")
                decoded = json.loads(payload.decode("utf-8"))
            except (
                binascii.Error,
                UnicodeDecodeError,
                json.JSONDecodeError,
            ) as exc:
                raise ValueError(
                    "El campo data no contiene JSON Base64 válido."
                ) from exc

        if not isinstance(decoded, dict):
            raise ValueError("El comando debe ser un objeto JSON.")

        if decoded.get("tipo") == "consigna":
            variable = decoded.get("variable")
            if not isinstance(variable, str):
                raise ValueError("Falta la variable de la consigna.")
            variable = variable.strip()
            mapping = cls._CONSIGNA_COMMANDS.get(variable)
            if mapping is None:
                raise ValueError(
                    f"Consigna {variable!r}: consigna no soportada todavía."
                )
            command, setpoint_key = mapping
            normalized = cls._validated_numeric_command(
                command,
                decoded.get("valor"),
            )
            normalized.update(
                {
                    "tipo": "consigna",
                    "variable": variable,
                    "setpoint": setpoint_key,
                }
            )
            return normalized

        command = decoded.get(
            "comando",
            decoded.get("command", decoded.get("cmd")),
        )
        if not isinstance(command, str):
            raise ValueError("Falta el nombre del comando.")
        command = command.strip().upper()

        if command in {"RELE_ON", "RELE_OFF"}:
            bit = decoded.get("bit")
            if isinstance(bit, bool) or not isinstance(bit, int) or not 0 <= bit <= 8:
                raise ValueError("El bit del relé debe ser un entero entre 0 y 8.")
            return {"comando": command, "bit": bit}

        normalized = {"comando": command}
        if command in cls._COMMANDS_WITHOUT_VALUE:
            return normalized

        if command in cls._COMMAND_VALUE_LIMITS:
            return cls._validated_numeric_command(
                command,
                decoded.get("valor", decoded.get("value")),
            )

        raise ValueError(f"Comando no reconocido: {command or '(vacío)'}.")

    @classmethod
    def _validated_numeric_command(cls, command, value):
        if isinstance(value, bool):
            raise ValueError(f"{command} requiere un valor numérico.")
        try:
            numeric_value = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{command} requiere un valor numérico.") from exc
        if not math.isfinite(numeric_value):
            raise ValueError(f"{command} requiere un valor finito.")
        minimum, maximum = cls._COMMAND_VALUE_LIMITS[command]
        if not minimum <= numeric_value <= maximum:
            units = " °C" if command == "SET_TEMP" else " Hz"
            raise ValueError(
                f"{command} debe estar entre {minimum:g} y "
                f"{maximum:g}{units}."
            )
        return {"comando": command, "valor": numeric_value}

    def _on_message(self, _client, _userdata, message):
        if message.topic != config.MQTT_COMMAND_TOPIC:
            return
        if getattr(message, "retain", False):
            reason = "Comando retenido rechazado; envía comandos sin retain."
            logging.warning(reason)
            self.comando_remoto_rechazado.emit(reason)
            return
        try:
            command = self._decode_command_payload(message.payload)
        except ValueError as exc:
            logging.warning("Comando MQTT rechazado: %s", exc)
            self.comando_remoto_rechazado.emit(str(exc))
            return
        command["topic"] = message.topic
        self.comando_remoto_recibido.emit(command)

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
