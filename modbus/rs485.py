# -*- coding: utf-8 -*-
"""Maestro Modbus RTU multiesclavo para los variadores GTAKE GK610."""

import logging
import math
import threading
import time

import config
from modbus.diagnostic_lock import RS485_DIAGNOSTIC_LOCK


class GtakeRS485Master:
    """Controla los VFD ID 1 y 2, con simulación segura por defecto."""

    def __init__(self, port=None):
        self.port = port or config.RS485_PORT
        self.instrument = None
        self.sentido_actual = "STOP"
        self.simulation_only = True
        self._simulation_lock = threading.Lock()
        self._slaves = {
            config.SLAVE_ID_TAMBOR: self._new_slave_state(),
            config.SLAVE_ID_VENTILADOR: self._new_slave_state(),
        }

    @staticmethod
    def _new_slave_state():
        return {
            "command": config.CMD_STOP,
            "frequency_raw": 0,
            "freq_hz": 0.0,
            "current_a": 0.0,
            "dc_bus_v": 0,
            "status": 0,
        }

    def _get_slave(self, slave_id):
        try:
            return self._slaves[slave_id]
        except KeyError as exc:
            raise ValueError(f"Esclavo VFD no configurado: {slave_id}") from exc

    @staticmethod
    def _serial_errors():
        try:
            import serial
            from minimalmodbus import ModbusException
        except ImportError:
            return (), ()
        return (ModbusException,), (serial.SerialException, OSError)

    def conectar(self, port=None):
        """Abre el puerto configurado; no intenta hardware en modo simulación."""
        if port:
            self.port = port
        if not config.ENABLE_REAL_RS485_VFD:
            self.desconectar()
            logging.info(
                "[SIMULACIÓN RS485] Conexión física deshabilitada para %s.",
                self.port,
            )
            return False

        self.desconectar()
        try:
            import minimalmodbus
            import serial
        except ImportError as exc:
            logging.error("Dependencia Modbus/serial no disponible: %s", exc)
            self.simulation_only = True
            return False

        try:
            with RS485_DIAGNOSTIC_LOCK:
                instrument = minimalmodbus.Instrument(
                    self.port,
                    config.SLAVE_ID_TAMBOR,
                    mode=minimalmodbus.MODE_RTU,
                )
                instrument.serial.baudrate = config.BAUDRATE
                instrument.serial.bytesize = config.RS485_BYTESIZE
                instrument.serial.parity = config.RS485_PARITY
                instrument.serial.stopbits = config.RS485_STOPBITS
                instrument.serial.timeout = config.RS485_TIMEOUT
                instrument.clear_buffers_before_each_transaction = True
                instrument.close_port_after_each_call = False
                self.instrument = instrument
            self.simulation_only = False
            logging.info(
                "RS485 conectado en %s (%s bps, 8%s%s).",
                self.port,
                config.BAUDRATE,
                config.RS485_PARITY,
                config.RS485_STOPBITS,
            )
            return True
        except (serial.SerialException, OSError, ValueError, IOError) as exc:
            logging.error("No se pudo abrir RS485 en %s: %s", self.port, exc)
            self.instrument = None
            self.simulation_only = True
            return False

    def desconectar(self):
        instrument = self.instrument
        self.instrument = None
        if instrument is not None:
            try:
                with RS485_DIAGNOSTIC_LOCK:
                    instrument.serial.close()
            except (OSError, IOError) as exc:
                logging.error("No se pudo cerrar RS485 en %s: %s", self.port, exc)
        self.simulation_only = True

    def cambiar_puerto(self, port):
        if self.instrument is not None:
            self.comando_parada_todos()
        self.desconectar()
        self.port = port
        return self.conectar(port)

    def _read_register_locked(self, slave_id, register):
        self.instrument.address = slave_id
        return self.instrument.read_register(
            register,
            number_of_decimals=0,
            functioncode=3,
            signed=False,
        )

    def _write_register_locked(self, slave_id, register, value):
        self.instrument.address = slave_id
        self.instrument.write_register(
            register,
            value,
            number_of_decimals=0,
            functioncode=6,
            signed=False,
        )

    def verificar_configuracion_vfd(self, slave_id):
        """Verifica b0-01=9 y b1-00=2 mediante dos lecturas FC03."""
        self._get_slave(slave_id)
        if self.simulation_only or self.instrument is None:
            return {
                "online": False,
                "valid": False,
                "frequency_source": None,
                "run_source": None,
                "error": "VFD desconectado o en modo simulación.",
            }

        modbus_errors, serial_errors = self._serial_errors()
        try:
            with RS485_DIAGNOSTIC_LOCK:
                frequency_source = self._read_register_locked(slave_id, 0x0201)
                time.sleep(config.RS485_INTER_FRAME_DELAY)
                run_source = self._read_register_locked(slave_id, 0x0300)
            return {
                "online": True,
                "valid": frequency_source == 9 and run_source == 2,
                "frequency_source": frequency_source,
                "run_source": run_source,
                "error": None,
            }
        except modbus_errors + serial_errors as exc:
            return {
                "online": False,
                "valid": False,
                "frequency_source": None,
                "run_source": None,
                "error": str(exc),
            }

    def enviar_comando(self, slave_id, cmd):
        self._get_slave(slave_id)
        if cmd not in (
            config.CMD_RUN_FWD,
            config.CMD_RUN_REV,
            config.CMD_STOP,
            config.CMD_RESET,
        ):
            raise ValueError(f"Código de mando GK610 no admitido: {cmd}")

        if self.simulation_only or self.instrument is None:
            with self._simulation_lock:
                state = self._get_slave(slave_id)
                state["command"] = cmd
                if cmd in (config.CMD_STOP, config.CMD_RESET):
                    state["freq_hz"] = 0.0
                    state["frequency_raw"] = 0
                if slave_id == config.SLAVE_ID_TAMBOR:
                    self.sentido_actual = {
                        config.CMD_RUN_FWD: "FWD",
                        config.CMD_RUN_REV: "REV",
                        config.CMD_STOP: "STOP",
                        config.CMD_RESET: "STOP",
                    }[cmd]
            logging.info(
                "[SIMULACIÓN RS485] ID %s FC06 0x%04X <- %s",
                slave_id,
                config.REG_GK610_CONTROL,
                cmd,
            )
            return cmd

        modbus_errors, serial_errors = self._serial_errors()
        try:
            with RS485_DIAGNOSTIC_LOCK:
                self._write_register_locked(slave_id, config.REG_GK610_CONTROL, cmd)
        except modbus_errors + serial_errors as exc:
            raise RuntimeError(
                f"Falló FC06 al escribir 0x{config.REG_GK610_CONTROL:04X}: {exc}"
            ) from exc
        if slave_id == config.SLAVE_ID_TAMBOR:
            self.sentido_actual = {
                config.CMD_RUN_FWD: "FWD",
                config.CMD_RUN_REV: "REV",
                config.CMD_STOP: "STOP",
                config.CMD_RESET: "STOP",
            }[cmd]
        return cmd

    def fijar_frecuencia(self, slave_id, freq_hz):
        self._get_slave(slave_id)
        if not isinstance(freq_hz, (int, float)) or not math.isfinite(freq_hz):
            raise ValueError("La frecuencia debe ser un número finito.")
        freq_hz = min(max(float(freq_hz), 0.0), config.VFD_MAX_FREQUENCY_HZ)
        raw = int(round(freq_hz * config.VFD_FREQ_MULTIPLIER))

        if self.simulation_only or self.instrument is None:
            with self._simulation_lock:
                state = self._get_slave(slave_id)
                state["frequency_raw"] = raw
                state["freq_hz"] = raw / config.VFD_FREQ_MULTIPLIER
            logging.info(
                "[SIMULACIÓN RS485] ID %s FC06 0x%04X <- %s (%s Hz)",
                slave_id,
                config.REG_GK610_FREQ_SET,
                raw,
                freq_hz,
            )
            return raw

        modbus_errors, serial_errors = self._serial_errors()
        try:
            with RS485_DIAGNOSTIC_LOCK:
                self._write_register_locked(slave_id, config.REG_GK610_FREQ_SET, raw)
        except modbus_errors + serial_errors as exc:
            raise RuntimeError(
                f"Falló FC06 al escribir 0x{config.REG_GK610_FREQ_SET:04X}: {exc}"
            ) from exc
        return raw

    def leer_frecuencia_salida(self, slave_id):
        """Lee solo 0x6301 para comprobar el enclavamiento del ventilador."""
        self._get_slave(slave_id)
        if self.simulation_only or self.instrument is None:
            with self._simulation_lock:
                return self._get_slave(slave_id)["freq_hz"]
        modbus_errors, serial_errors = self._serial_errors()
        try:
            with RS485_DIAGNOSTIC_LOCK:
                raw = self._read_register_locked(
                    slave_id,
                    config.REG_GK610_FREQ_OUT,
                )
        except modbus_errors + serial_errors as exc:
            logging.error(
                "No se pudo leer frecuencia del VFD ID %s: %s",
                slave_id,
                exc,
            )
            return None
        return raw * config.VFD_OUTPUT_FREQUENCY_SCALE_HZ

    def leer_telemetria(self, slave_id):
        self._get_slave(slave_id)
        if self.simulation_only or self.instrument is None:
            with self._simulation_lock:
                state = dict(self._get_slave(slave_id))
            return {
                "online": True,
                "status": state["status"],
                "freq_hz": state["freq_hz"],
                "current_a": state["current_a"],
                "dc_bus_v": state["dc_bus_v"],
                "simulado": True,
                "error": None,
            }

        registers = (
            ("status", config.REG_GK610_STATUS),
            ("frequency_raw", config.REG_GK610_FREQ_OUT),
            ("current_raw", config.REG_GK610_CURRENT),
            ("dc_bus_v", config.REG_GK610_DC_BUS),
        )
        values = {}
        modbus_errors, serial_errors = self._serial_errors()
        try:
            with RS485_DIAGNOSTIC_LOCK:
                for index, (name, register) in enumerate(registers):
                    values[name] = self._read_register_locked(slave_id, register)
                    if index < len(registers) - 1:
                        time.sleep(config.RS485_INTER_FRAME_DELAY)
        except modbus_errors + serial_errors as exc:
            return {
                "online": False,
                "status": None,
                "freq_hz": None,
                "current_a": None,
                "dc_bus_v": None,
                "simulado": False,
                "error": str(exc),
            }

        return {
            "online": True,
            "status": values["status"],
            "freq_hz": values["frequency_raw"] * config.VFD_OUTPUT_FREQUENCY_SCALE_HZ,
            "current_a": values["current_raw"] * config.VFD_CURRENT_SCALE_A,
            "dc_bus_v": values["dc_bus_v"],
            "simulado": False,
            "error": None,
        }

    def comando_marcha_fwd(self):
        return self.enviar_comando(config.SLAVE_ID_TAMBOR, config.CMD_RUN_FWD)

    def comando_marcha_rev(self):
        return self.enviar_comando(config.SLAVE_ID_TAMBOR, config.CMD_RUN_REV)

    def comando_parada(self):
        return self.enviar_comando(config.SLAVE_ID_TAMBOR, config.CMD_STOP)

    def comando_parada_todos(self):
        errors = []
        for slave_id in (config.SLAVE_ID_TAMBOR, config.SLAVE_ID_VENTILADOR):
            try:
                self.enviar_comando(slave_id, config.CMD_STOP)
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"ID {slave_id}: {exc}")
        if errors:
            raise RuntimeError("Falló STOP en variador(es): " + "; ".join(errors))

    def fijar_frecuencia_hz(self, hz):
        return self.fijar_frecuencia(config.SLAVE_ID_TAMBOR, hz)

    def write_register(self, register, value, number_of_decimals=0, functioncode=6):
        """Adaptador para llamadas heredadas; traduce Hz y comandos al mapa GK610."""
        if register == config.REG_GK610_CONTROL:
            return self.enviar_comando(config.SLAVE_ID_TAMBOR, int(value))
        if register == config.REG_GK610_FREQ_SET:
            return self.fijar_frecuencia(
                config.SLAVE_ID_TAMBOR,
                float(value) / config.VFD_FREQ_MULTIPLIER,
            )
        raise ValueError(f"Registro GK610 no disponible para escritura: {register!r}")

    def read_register(self, register, number_of_decimals=0, functioncode=3):
        telemetry = self.leer_telemetria(config.SLAVE_ID_TAMBOR)
        if not telemetry["online"]:
            raise RuntimeError(telemetry["error"] or "VFD sin respuesta.")
        register_values = {
            config.REG_GK610_STATUS: telemetry["status"],
            config.REG_GK610_FREQ_OUT: round(
                telemetry["freq_hz"] / config.VFD_OUTPUT_FREQUENCY_SCALE_HZ
            ),
            config.REG_GK610_CURRENT: round(
                telemetry["current_a"] / config.VFD_CURRENT_SCALE_A
            ),
            config.REG_GK610_DC_BUS: telemetry["dc_bus_v"],
        }
        try:
            value = register_values[register]
        except KeyError as exc:
            raise ValueError(f"Registro GK610 sin telemetría: {register!r}") from exc
        if value is None:
            raise RuntimeError(f"No se recibió dato para el registro 0x{register:04X}.")
        return value

    def read_register_for_slave(self, slave_id, register):
        """Compatibilidad de lectura dirigida a cualquier esclavo VFD."""
        telemetry = self.leer_telemetria(slave_id)
        if not telemetry["online"]:
            raise RuntimeError(telemetry["error"] or "VFD sin respuesta.")
        values = {
            config.REG_GK610_STATUS: telemetry["status"],
            config.REG_GK610_FREQ_OUT: round(
                telemetry["freq_hz"] / config.VFD_OUTPUT_FREQUENCY_SCALE_HZ
            ),
            config.REG_GK610_CURRENT: round(
                telemetry["current_a"] / config.VFD_CURRENT_SCALE_A
            ),
            config.REG_GK610_DC_BUS: telemetry["dc_bus_v"],
        }
        if register not in values:
            raise ValueError(f"Registro GK610 sin telemetría: {register!r}")
        return values[register]


VariadorElimex = GtakeRS485Master
ElimexVFD = GtakeRS485Master
