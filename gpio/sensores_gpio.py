# -*- coding: utf-8 -*-
"""Entradas críticas de puerta y emergencia con gpiozero."""

import logging
import threading

import config

try:
    from gpiozero import Button
    from gpiozero.exc import GPIOZeroError
except ImportError:
    Button = None
    GPIOZeroError = RuntimeError


class SafetyInputs:
    def __init__(self, emergency_callback=None, door_callback=None):
        self._lock = threading.RLock()
        self.estop = None
        self.door = None
        self.emergency_callback = emergency_callback
        self.door_callback = door_callback
        self._estop_emergency = False
        self._door_closed = True

        if Button is None:
            logging.warning("[SEGURIDAD] gpiozero no disponible; modos físicos simulados.")
            return
        try:
            self.estop = Button(
                config.GPIO_ESTOP,
                pull_up=config.GPIO_PULL_UP,
                bounce_time=config.BOUNCE_ESTOP,
            )
            self.estop.when_pressed = self._estop_pressed
            self.estop.when_released = self._estop_released
            self._estop_emergency = bool(self.estop.is_active)
        except (GPIOZeroError, OSError, RuntimeError, ValueError) as exc:
            logging.error("[E-STOP] No se pudo inicializar GPIO %s: %s", config.GPIO_ESTOP, exc)
            self._estop_emergency = True

        try:
            self.door = Button(
                config.GPIO_DOOR_SW,
                pull_up=config.GPIO_PULL_UP,
                bounce_time=config.BOUNCE_DOOR_SW,
            )
            self.door.when_pressed = self._door_pressed
            self.door.when_released = self._door_released
            self._door_closed = bool(self.door.is_pressed)
        except (GPIOZeroError, OSError, RuntimeError, ValueError) as exc:
            logging.error("[PUERTA] No se pudo inicializar GPIO %s: %s", config.GPIO_DOOR_SW, exc)
            self._door_closed = False

    def _estop_pressed(self):
        """Pull-up: activo/HIGH significa emergencia o cable abierto."""
        with self._lock:
            self._estop_emergency = True
        if self.emergency_callback is not None:
            self.emergency_callback()

    def _estop_released(self):
        with self._lock:
            self._estop_emergency = False

    def _door_pressed(self):
        with self._lock:
            self._door_closed = True
        if self.door_callback is not None:
            self.door_callback(True)

    def _door_released(self):
        with self._lock:
            self._door_closed = False
        if self.door_callback is not None:
            self.door_callback(False)

    def estop_activo(self):
        if self.estop is not None:
            try:
                with self._lock:
                    self._estop_emergency = bool(self.estop.is_active)
            except (GPIOZeroError, OSError, RuntimeError, ValueError):
                self._estop_emergency = True
        return self._estop_emergency

    def puerta_cerrada(self):
        if self.door is not None:
            try:
                with self._lock:
                    self._door_closed = bool(self.door.is_pressed)
            except (GPIOZeroError, OSError, RuntimeError, ValueError):
                self._door_closed = False
        return self._door_closed

    def close(self):
        for device in (self.estop, self.door):
            if device is not None:
                try:
                    device.close()
                except (GPIOZeroError, OSError, RuntimeError, ValueError):
                    logging.exception("No se pudo cerrar una entrada GPIO.")
