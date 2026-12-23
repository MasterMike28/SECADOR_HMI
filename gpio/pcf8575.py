# -*- coding: utf-8 -*-
"""Controladores simulado y físico del mapa PCF8575 -> ULN2803 -> relés.

``PCF8575RelayController`` modela salidas en memoria. La aplicación usa
``PCF8575HardwareController`` para inicializar el dispositivo físico en estado
seguro antes de mostrar la HMI.
"""

import logging
import threading
import time

import config

try:
    from smbus2 import SMBus, i2c_msg
except ImportError as exc:
    SMBus = None
    i2c_msg = None
    _SMBUS_IMPORT_ERROR = str(exc)
else:
    _SMBUS_IMPORT_ERROR = ""

try:
    from gpiozero import DigitalOutputDevice
    from gpiozero.exc import GPIOZeroError
except ImportError as exc:
    DigitalOutputDevice = None
    GPIOZeroError = RuntimeError
    _GPIO_IMPORT_ERROR = str(exc)
else:
    _GPIO_IMPORT_ERROR = ""


class PCF8575RelayController:
    """Simula los canales de relé definidos en ``config.RELAY_CHANNELS``."""

    simulation_only = True

    def __init__(self):
        self.address = config.PCF8575_ADDR
        self.bus_id = config.I2C_BUS
        self.bus = None
        self.state_mask = config.PCF8575_SAFE_STATE
        self._lock = threading.Lock()
        logging.info(
            "[SIMULACIÓN I2C] PCF8575 0x%02X inicializado en estado seguro 0x%04X",
            self.address,
            self.state_mask,
        )

    def _write_simulated_state(self):
        logging.info(
            "[SIMULACIÓN I2C] PCF8575 0x%02X <- 0x%04X",
            self.address,
            self.state_mask,
        )

    def habilitar_ss(self, habilitar):
        if not isinstance(habilitar, bool):
            raise TypeError("habilitar debe ser bool.")
        if habilitar:
            logging.warning(
                "[SIMULACIÓN] No se habilita S/S: el controlador está en simulación."
            )
            return False
        logging.info("[SIMULACIÓN] S/S permanece deshabilitada.")
        return True

    def set_relay(self, canal_idx, estado_bool):
        if canal_idx not in config.RELAY_CHANNELS:
            raise ValueError(f"Canal PCF8575 no configurado: {canal_idx}")
        if not isinstance(estado_bool, bool):
            raise TypeError("estado_bool debe ser bool.")

        with self._lock:
            bit_mask = 1 << canal_idx
            bit_high = estado_bool != config.PCF8575_RELAY_ACTIVE_LOW
            if bit_high:
                self.state_mask |= bit_mask
            else:
                self.state_mask &= ~bit_mask
            self.state_mask &= config.PCF8575_REGISTER_MASK
            self._write_simulated_state()
            return self.state_mask

    def apagar_todo(self):
        with self._lock:
            self.state_mask = config.PCF8575_SAFE_STATE
            self._write_simulated_state()
            return self.state_mask

    def apagar_por_seguridad(self):
        self.habilitar_ss(False)
        return self.apagar_todo()

    def relay_activo(self, canal_idx):
        if canal_idx not in config.RELAY_CHANNELS:
            raise ValueError(f"Canal PCF8575 no configurado: {canal_idx}")
        with self._lock:
            bit_is_high = bool(self.state_mask & (1 << canal_idx))
            return (
                not bit_is_high
                if config.PCF8575_RELAY_ACTIVE_LOW
                else bit_is_high
            )

    # Aliases para la interfaz y el controlador heredados.
    def set_canal(self, canal, activar):
        return self.set_relay(canal, activar)


class PCF8575HardwareController:
    """Control físico del PCF8575 y del habilitador activo-bajo de S/S."""

    def __init__(self, bus_id=config.I2C_BUS, address=config.PCF8575_ADDR):
        self.address = address
        self.bus_id = bus_id
        self.state_mask = config.PCF8575_SAFE_STATE
        self.bus = None
        self.ss_enable_device = None
        self.ss_enabled = False
        self.simulation_only = True
        self._lock = threading.RLock()

        if DigitalOutputDevice is None:
            logging.warning(
                "[GPIO S/S] gpiozero no disponible (%s); S/S queda deshabilitada "
                "por el pull-up físico y se usa simulación.",
                _GPIO_IMPORT_ERROR,
            )
            return

        try:
            self.ss_enable_device = DigitalOutputDevice(
                config.GPIO_SS_ENABLE,
                active_high=not config.SS_ENABLE_ACTIVE_LOW,
                initial_value=False,
            )
        except (GPIOZeroError, OSError, RuntimeError, ValueError) as exc:
            logging.warning(
                "[GPIO S/S] No se pudo configurar BCM %s (%s); "
                "se usa simulación sin abrir el PCF8575.",
                config.GPIO_SS_ENABLE,
                exc,
            )
            return

        if not config.ENABLE_REAL_I2C_GPIO:
            logging.info(
                "[SIMULACIÓN I2C] ENABLE_REAL_I2C_GPIO=False; "
                "PCF8575 deshabilitado y S/S mantenida en nivel seguro."
            )
            return

        if SMBus is None:
            logging.warning(
                "[PCF8575] smbus2 no disponible (%s); S/S queda deshabilitada "
                "y se usa simulación.",
                _SMBUS_IMPORT_ERROR,
            )
            return

        try:
            self.bus = SMBus(bus_id)
            self.apagar_todo()
        except (OSError, RuntimeError, ValueError) as exc:
            logging.warning(
                "[PCF8575] No se pudo inicializar el bus %s (0x%02X): %s. "
                "S/S queda deshabilitada y se usa simulación.",
                bus_id,
                address,
                exc,
            )
            if self.bus is not None:
                try:
                    self.bus.close()
                except (OSError, RuntimeError):
                    logging.exception("No se pudo cerrar el bus I2C tras el fallo.")
            self.bus = None
            return

        self.simulation_only = False
        time.sleep(0.050)
        try:
            self.habilitar_ss(True)
        except (OSError, RuntimeError, ValueError) as exc:
            logging.error("[PCF8575] Inicialización I2C correcta, pero no se pudo habilitar S/S: %s", exc)
            self.habilitar_ss(False)

        logging.info(
            "[PCF8575] Bus %s, dirección 0x%02X inicializados; "
            "estado seguro escrito: 0x%04X; S/S deshabilitada en BCM %s.",
            self.bus_id,
            self.address,
            self.state_mask,
            config.GPIO_SS_ENABLE,
        )

    def _write_state(self, state_mask):
        if not 0 <= state_mask <= config.PCF8575_REGISTER_MASK:
            raise ValueError(f"Máscara PCF8575 fuera de rango: {state_mask}")
        if self.bus is None:
            if self.simulation_only:
                self.state_mask = state_mask
                logging.info(
                    "[SIMULACIÓN PCF8575] Estado bits: 0x%04X", state_mask
                )
                return
            raise RuntimeError("El bus I2C del PCF8575 está cerrado.")

        def write_once():
            message = i2c_msg.write(
                self.address,
                (
                    state_mask & 0xFF,
                    (state_mask >> 8) & 0xFF,
                ),
            )
            self.bus.i2c_rdwr(message)

        try:
            write_once()
        except OSError as exc:
            if getattr(exc, "errno", None) != 5:
                raise
            logging.warning("[PCF8575] Errno 5 en I2C; reabriendo SMBus.")
            try:
                if self.bus is not None:
                    self.bus.close()
            finally:
                self.bus = None
            self.bus = SMBus(self.bus_id)
            write_once()
        self.state_mask = state_mask

    def set_relay(self, channel, enabled):
        if channel not in config.RELAY_CHANNELS:
            raise ValueError(f"Canal PCF8575 no configurado: {channel}")
        if not isinstance(enabled, bool):
            raise TypeError("enabled debe ser bool.")

        with self._lock:
            bit_mask = 1 << channel
            bit_high = enabled != config.PCF8575_RELAY_ACTIVE_LOW
            state_mask = self.state_mask
            if bit_high:
                state_mask |= bit_mask
            else:
                state_mask &= ~bit_mask
            state_mask &= config.PCF8575_REGISTER_MASK
            if state_mask == self.state_mask:
                return self.state_mask
            self._write_state(state_mask & config.PCF8575_REGISTER_MASK)
            return self.state_mask

    def apagar_todo(self):
        with self._lock:
            self._write_state(
                config.PCF8575_SAFE_STATE & config.PCF8575_REGISTER_MASK
            )
            return self.state_mask

    def relay_activo(self, channel):
        if channel not in config.RELAY_CHANNELS:
            raise ValueError(f"Canal PCF8575 no configurado: {channel}")
        with self._lock:
            bit_is_high = bool(self.state_mask & (1 << channel))
            return (
                not bit_is_high
                if config.PCF8575_RELAY_ACTIVE_LOW
                else bit_is_high
            )

    def habilitar_ss(self, habilitar: bool):
        if not isinstance(habilitar, bool):
            raise TypeError("habilitar debe ser bool.")
        with self._lock:
            if not habilitar:
                if self.ss_enable_device is not None:
                    try:
                        self.ss_enable_device.off()
                    except (GPIOZeroError, OSError, RuntimeError, ValueError) as exc:
                        raise RuntimeError(
                            f"No se pudo llevar BCM {config.GPIO_SS_ENABLE} "
                            "a nivel alto."
                        ) from exc
                self.ss_enabled = False
                return True

            if self.simulation_only or self.bus is None:
                logging.warning(
                    "[GPIO S/S] Se rechaza habilitar S/S: el hardware "
                    "no está inicializado."
                )
                return False
            if self.state_mask != config.PCF8575_SAFE_STATE:
                logging.error(
                    "[GPIO S/S] Se rechaza habilitar S/S: PCF8575 no está "
                    "en estado seguro (0x%04X).",
                    self.state_mask,
                )
                return False

            try:
                self.ss_enable_device.on()
            except GPIOZeroError as exc:
                raise RuntimeError(
                    f"No se pudo llevar BCM {config.GPIO_SS_ENABLE} a nivel bajo."
                ) from exc
            self.ss_enabled = True
            logging.info(
                "[GPIO S/S] Habilitada por BCM %s en nivel bajo.",
                config.GPIO_SS_ENABLE,
            )
            return True

    def apagar_por_seguridad(self):
        """Corta S/S primero y luego solicita el estado seguro del expansor."""
        with self._lock:
            self.habilitar_ss(False)
            return self.apagar_todo()

    def close(self):
        with self._lock:
            first_error = None
            try:
                self.habilitar_ss(False)
            except (GPIOZeroError, OSError, RuntimeError, ValueError) as exc:
                first_error = exc
            try:
                self.apagar_todo()
            except (OSError, RuntimeError, ValueError) as exc:
                if first_error is None:
                    first_error = exc
            if self.bus is not None:
                bus = self.bus
                self.bus = None
                try:
                    bus.close()
                except (OSError, RuntimeError, ValueError) as exc:
                    if first_error is None:
                        first_error = exc
            # Conserva el objeto GPIO para que el pin de S/S siga en HIGH seguro
            # hasta que el proceso termine de apagar el hardware.
            if first_error is not None:
                raise first_error


PCF8575OutputController = PCF8575HardwareController
