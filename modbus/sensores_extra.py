# -*- coding: utf-8 -*-
"""Lecturas auxiliares no bloqueantes para oxígeno y sondas Rotronic."""

import logging
import re
import threading

import serial

import config
from modbus.diagnostic_lock import RS485_DIAGNOSTIC_LOCK

try:
    from minimalmodbus import Instrument, MODE_RTU, ModbusException
except ImportError:
    Instrument = None
    MODE_RTU = None
    ModbusException = serial.SerialException


class ExtraSensorReader:
    def __init__(self):
        self._lock = threading.Lock()

    def read_oxygen_percent(self, port=None, slave_id=None):
        """Lee AI6: 4–20 mA -> 0–1000 ppm -> porcentaje O2."""
        if Instrument is None:
            return None
        port = port or config.RS485_PORT
        slave_id = slave_id or config.WAVESHARE_AI_DEFAULT_SLAVE_ID
        try:
            with RS485_DIAGNOSTIC_LOCK:
                instrument = Instrument(
                    port,
                    slave_id,
                    mode=MODE_RTU,
                )
                instrument.serial.baudrate = config.BAUDRATE
                instrument.serial.bytesize = config.RS485_BYTESIZE
                instrument.serial.parity = "N"
                instrument.serial.stopbits = config.RS485_STOPBITS
                instrument.serial.timeout = config.RS485_TIMEOUT
                instrument.clear_buffers_before_each_transaction = True
                raw = instrument.read_register(
                    config.O2_AI_REGISTER,
                    number_of_decimals=0,
                    functioncode=config.WAVESHARE_AI_READ_FUNCTION_CODE,
                    signed=False,
                )
                instrument.serial.close()
        except (
            OSError,
            ValueError,
            ModbusException,
            serial.SerialException,
            IOError,
        ) as exc:
            logging.warning("[O2] Lectura AI6 fallida: %s", exc)
            return None

        if not isinstance(raw, (int, float)):
            return None
        current_ua = float(raw)
        current_ma = current_ua * config.WAVESHARE_AI_SCALE_MA_PER_REGISTER
        if current_ma < config.O2_CURRENT_MIN_MA:
            return None

        ppm = (
            (current_ua - config.O2_CURRENT_4MA_UA)
            * (
                config.O2_PPM_AT_20MA
                - config.O2_PPM_AT_4MA
            )
            / (
                config.O2_CURRENT_20MA_UA
                - config.O2_CURRENT_4MA_UA
            )
        )
        ppm = min(max(ppm, 0.0), config.O2_PPM_AT_20MA)
        return ppm / config.O2_PPM_TO_PERCENT

    def read_rotronic(self, port, capture_s=None):
        """Consulta pasivamente una sonda HC2A-S por su puerto UART."""
        if not config.ENABLE_ROTRONIC_SENSORS:
            return None
        if not port:
            return None
        capture_s = capture_s or config.ROTRONIC_TIMEOUT
        try:
            with serial.Serial(
                port=port,
                baudrate=config.ROTRONIC_BAUDRATE,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=capture_s,
            ) as uart:
                uart.reset_input_buffer()
                uart.write(b"{99RDD}\r")
                data = uart.read(512)
        except (serial.SerialException, OSError, ValueError) as exc:
            logging.warning("[Rotronic] Puerto %s no disponible: %s", port, exc)
            return None

        if not data:
            return None
        text = data.decode("ascii", errors="ignore")
        humidity = re.search(r"(?:%RH|RH)[=:\s]*([+-]?\d+(?:[.,]\d+)?)", text, re.I)
        temperature = re.search(r"(?:°C|T)[=:\s]*([+-]?\d+(?:[.,]\d+)?)", text, re.I)
        result = {}
        if humidity:
            result["humidity_pct"] = float(humidity.group(1).replace(",", "."))
        if temperature:
            result["temperature_c"] = float(temperature.group(1).replace(",", "."))
        return result or None
