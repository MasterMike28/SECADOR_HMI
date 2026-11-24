# -*- coding: utf-8 -*-
"""Control físico del PCF8575 con inicialización en estado seguro."""

import logging

import config

try:
    import smbus2
except ImportError as exc:
    smbus2 = None
    _SMBUS_IMPORT_ERROR = str(exc)
else:
    _SMBUS_IMPORT_ERROR = ""


class PCF8575OutputController:
    """Controla salidas y apaga todos los relés al abrir el bus I2C."""

    def __init__(
        self,
        bus_id=config.I2C_BUS_ID,
        address=config.PCF8575_I2C_ADDR,
    ):
        if smbus2 is None:
            raise RuntimeError(f"smbus2 no está disponible: {_SMBUS_IMPORT_ERROR}")

        self.address = address
        self.bus_id = bus_id
        self.state_mask = config.PCF8575_SAFE_STATE
        self.bus = smbus2.SMBus(bus_id)
        try:
            self.apagar_todo()
        except Exception:
            self.bus.close()
            self.bus = None
            raise

        logging.info(
            "[PCF8575] Bus %s, dirección 0x%02X inicializados; "
            "estado seguro escrito: 0x%04X",
            self.bus_id,
            self.address,
            self.state_mask,
        )

    def set_canal(self, canal: int, activar: bool):
        if not 0 <= canal <= 15:
            return
        if not isinstance(activar, bool):
            raise TypeError("activar debe ser bool.")

        bit_mask = 1 << canal
        bit_high = activar != config.PCF8575_RELAY_ACTIVE_LOW
        state_mask = self.state_mask
        if bit_high:
            state_mask |= bit_mask
        else:
            state_mask &= ~bit_mask
        self._escribir(state_mask & config.PCF8575_REGISTER_MASK)
        return self.state_mask

    def apagar_todo(self):
        self._escribir(
            config.PCF8575_SAFE_STATE & config.PCF8575_REGISTER_MASK
        )
        return self.state_mask

    def _escribir(self, state_mask):
        if self.bus is None:
            raise RuntimeError("El bus I2C del PCF8575 está cerrado.")
        if not 0 <= state_mask <= config.PCF8575_REGISTER_MASK:
            raise ValueError(f"Máscara PCF8575 fuera de rango: {state_mask}")

        message = smbus2.i2c_msg.write(
            self.address,
            (state_mask & 0xFF, (state_mask >> 8) & 0xFF),
        )
        self.bus.i2c_rdwr(message)
        self.state_mask = state_mask

    def close(self):
        if self.bus is None:
            return
        bus = self.bus
        try:
            self.apagar_todo()
        finally:
            self.bus = None
            bus.close()
