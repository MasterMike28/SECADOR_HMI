# -*- coding: utf-8 -*-
"""Pruebas independientes para cada entrada GPIO y para cuadratura A/B."""

import threading

from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

import config
from ui.theme import (
    ACCENT_TEXT,
    DIALOG_STYLESHEET,
    ERROR,
    SUCCESS,
    WARNING,
)

try:
    from gpiozero import DigitalInputDevice, RotaryEncoder
    from gpiozero.exc import GPIOZeroError

    _GPIO_IMPORT_ERROR = ""
except ImportError as exc:
    DigitalInputDevice = None
    RotaryEncoder = None
    GPIOZeroError = RuntimeError
    _GPIO_IMPORT_ERROR = str(exc)

_SIGNALS = (
    ("Sensor inductivo 1", config.GPIO_INDUCTIVO),
    ("Sensor inductivo 2", config.GPIO_INDUCTIVO_2),
    ("Encoder A", config.GPIO_ENCODER_A),
    ("Encoder B", config.GPIO_ENCODER_B),
)
_QUADRATURE_ROW = len(_SIGNALS)


class _SingleGPIOReadWorker(QThread):
    readings_updated = Signal(bool)
    error_occurred = Signal(str)

    def __init__(self, pin, parent=None):
        super().__init__(parent)
        self.pin = pin
        self._stop_requested = threading.Event()

    def request_stop(self):
        self._stop_requested.set()

    def run(self):
        if DigitalInputDevice is None:
            self.error_occurred.emit(
                f"gpiozero no está disponible: {_GPIO_IMPORT_ERROR}"
            )
            return

        device = None
        try:
            device = DigitalInputDevice(
                self.pin,
                pull_up=config.GPIO_PULL_UP,
            )
            while not self._stop_requested.is_set():
                self.readings_updated.emit(bool(device.pin.state))
                self._stop_requested.wait(0.1)
        except (GPIOZeroError, OSError, ValueError) as exc:
            self.error_occurred.emit(str(exc))
        finally:
            if device is not None:
                device.close()


class _EncoderReadWorker(QThread):
    readings_updated = Signal(object)
    error_occurred = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stop_requested = threading.Event()

    def request_stop(self):
        self._stop_requested.set()

    def run(self):
        if RotaryEncoder is None:
            self.error_occurred.emit(
                f"gpiozero no está disponible: {_GPIO_IMPORT_ERROR}"
            )
            return

        encoder = None
        try:
            encoder = RotaryEncoder(
                config.GPIO_ENCODER_A,
                config.GPIO_ENCODER_B,
                max_steps=0,
                bounce_time=None,
            )
            previous_steps = encoder.steps
            direction = "Sin movimiento"

            while not self._stop_requested.is_set():
                steps = encoder.steps
                if steps > previous_steps:
                    direction = "Horario"
                elif steps < previous_steps:
                    direction = "Antihorario"
                previous_steps = steps

                self.readings_updated.emit(
                    {
                        "encoder_a": bool(encoder.a.pin.state),
                        "encoder_b": bool(encoder.b.pin.state),
                        "encoder_steps": steps,
                        "encoder_direction": direction,
                    }
                )
                self._stop_requested.wait(0.1)
        except (GPIOZeroError, OSError, ValueError) as exc:
            self.error_occurred.emit(str(exc))
        finally:
            if encoder is not None:
                encoder.close()


class GPIODirectTestWindow(QDialog):
    """Permite probar cada entrada por separado y A/B en modo cuadratura."""

    @property
    def active_workers(self):
        return tuple(self._workers.values())

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Prueba independiente de entradas GPIO")
        self.setFixedSize(760, 420)
        self._workers = {}
        self._worker_failed = set()
        self._close_pending = False
        self.setStyleSheet(DIALOG_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        title = QLabel(
            "Inicia y detén cada señal por separado. La prueba de cuadratura "
            "ocupa A y B simultáneamente."
        )
        title.setWordWrap(True)
        title.setStyleSheet(f"font-weight: bold; color: {ACCENT_TEXT};")
        layout.addWidget(title)

        warning = QLabel(
            "Usa señales adaptadas a 3,3 V; nunca conectes 5 V ni la salida "
            "industrial del sensor directamente. La lectura no valida "
            "interlocks ni sustituye la cadena cableada de seguridad."
        )
        warning.setWordWrap(True)
        warning.setStyleSheet(f"color: {WARNING}; font-weight: bold;")
        layout.addWidget(warning)

        self.table = QTableWidget(_QUADRATURE_ROW + 1, 4)
        self.table.setHorizontalHeaderLabels(
            ("Señal", "GPIO BCM", "Lectura", "Prueba")
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.setSelectionMode(QTableWidget.NoSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 210)
        self.table.setColumnWidth(1, 120)
        self.table.setColumnWidth(2, 260)
        self.table.setColumnWidth(3, 140)
        self.table.verticalHeader().setDefaultSectionSize(38)

        self._row_buttons = []
        for row, (name, pin) in enumerate(_SIGNALS):
            self._add_signal_row(row, name, str(pin))
        self._add_signal_row(
            _QUADRATURE_ROW,
            "Encoder incremental A/B",
            f"{config.GPIO_ENCODER_A}/{config.GPIO_ENCODER_B}",
        )
        self.table.item(_QUADRATURE_ROW, 2).setText("Sin leer")
        layout.addWidget(self.table)

        self.result_label = QLabel(
            "Selecciona INICIAR en la fila que quieras verificar."
        )
        self.result_label.setWordWrap(True)
        self.result_label.setStyleSheet(f"color: {WARNING};")
        layout.addWidget(self.result_label)

        buttons = QHBoxLayout()
        self.close_button = QPushButton("CERRAR")
        self.close_button.setStyleSheet(
            "QPushButton { background-color: #303740; border-color: #414B57; }"
        )
        self.close_button.clicked.connect(self.close)
        buttons.addStretch()
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)

    def _add_signal_row(self, row, name, pins):
        self.table.setItem(row, 0, QTableWidgetItem(name))
        self.table.setItem(row, 1, QTableWidgetItem(pins))
        self.table.setItem(row, 2, QTableWidgetItem("Sin leer"))
        button = QPushButton("INICIAR")
        button.clicked.connect(
            lambda _checked=False, signal_row=row: self.toggle_signal(signal_row)
        )
        self.table.setCellWidget(row, 3, button)
        self._row_buttons.append(button)

    def toggle_signal(self, row):
        worker = self._workers.get(row)
        if worker is not None:
            self.stop_signal(row)
            return
        if row not in range(_QUADRATURE_ROW + 1):
            raise ValueError(f"Señal GPIO fuera de rango: {row}")
        if self._close_pending:
            return

        if row == _QUADRATURE_ROW:
            conflicting_rows = (2, 3)
            worker = _EncoderReadWorker(self)
            worker.readings_updated.connect(self._show_encoder_reading)
        else:
            conflicting_rows = (
                (_QUADRATURE_ROW,) if row in (2, 3) else ()
            )
            worker = _SingleGPIOReadWorker(_SIGNALS[row][1], self)
            worker.readings_updated.connect(
                lambda value, signal_row=row: self._show_gpio_reading(
                    signal_row, value
                )
            )

        if any(active_row in self._workers for active_row in conflicting_rows):
            self.result_label.setText(
                "Detén primero la otra prueba que usa el mismo canal del encoder."
            )
            self.result_label.setStyleSheet(f"color: {WARNING};")
            return

        worker.error_occurred.connect(
            lambda error, signal_row=row: self._show_error(signal_row, error)
        )
        worker.finished.connect(
            lambda signal_row=row: self._worker_finished(signal_row)
        )
        self._workers[row] = worker
        self._worker_failed.discard(row)
        self._set_row_running(row, True)
        self._set_reading_text(row, "Leyendo…", WARNING)
        if row == _QUADRATURE_ROW:
            for encoder_row in (2, 3):
                self._row_buttons[encoder_row].setEnabled(False)
                self._set_reading_text(encoder_row, "Ocupado por cuadratura", WARNING)
        else:
            self._set_reading_text(row, "Leyendo…", WARNING)
            if row in (2, 3):
                self._row_buttons[_QUADRATURE_ROW].setEnabled(False)
        self.result_label.setText(f"Leyendo {self.table.item(row, 0).text()}…")
        self.result_label.setStyleSheet(f"color: {WARNING};")
        worker.start()

    def stop_signal(self, row):
        worker = self._workers.get(row)
        if worker is None:
            return
        self._row_buttons[row].setEnabled(False)
        self._row_buttons[row].setText("DETENIENDO…")
        worker.request_stop()

    def _show_gpio_reading(self, row, value):
        self._set_reading_text(
            row,
            "ALTO (~3,3 V)" if value else "BAJO (~0 V)",
            SUCCESS,
        )

    def _show_encoder_reading(self, readings):
        for row, key, label in (
            (2, "encoder_a", "Encoder A"),
            (3, "encoder_b", "Encoder B"),
        ):
            value = readings[key]
            self._set_reading_text(
                row,
                f"{label}: {'ALTO' if value else 'BAJO'}",
                SUCCESS,
            )
        self._set_reading_text(
            _QUADRATURE_ROW,
            f"{readings['encoder_steps']:+d} pasos — "
            f"{readings['encoder_direction']}",
            SUCCESS,
        )
        self.result_label.setText(
            "Cuadratura activa: un paso por ciclo A/B completo. "
            "El sentido depende del orden de conexión A/B."
        )
        self.result_label.setStyleSheet(f"color: {SUCCESS};")

    def _show_error(self, row, error):
        self._worker_failed.add(row)
        self._set_reading_text(row, f"Error: {error}", ERROR)
        self.result_label.setText(
            f"No se pudo leer {self.table.item(row, 0).text()}: {error}"
        )
        self.result_label.setStyleSheet(f"color: {ERROR};")

    def _worker_finished(self, row):
        self._workers.pop(row, None)
        if row not in self._worker_failed:
            self._set_reading_text(row, "Detenido", WARNING)
        self._set_row_running(row, False)
        if row == _QUADRATURE_ROW:
            for encoder_row in (2, 3):
                if encoder_row not in self._workers:
                    self._row_buttons[encoder_row].setEnabled(True)
                    if self.table.item(encoder_row, 2).text() == "Ocupado por cuadratura":
                        self._set_reading_text(encoder_row, "Sin leer", WARNING)
        elif row in (2, 3) and _QUADRATURE_ROW not in self._workers:
            self._row_buttons[_QUADRATURE_ROW].setEnabled(True)

        if self._close_pending and not self._workers:
            self.close()

    def _set_row_running(self, row, running):
        button = self._row_buttons[row]
        button.setEnabled(True)
        button.setText("DETENER" if running else "INICIAR")

    def _set_reading_text(self, row, text, color):
        item = self.table.item(row, 2)
        item.setText(text)
        item.setForeground(QColor(color))

    def closeEvent(self, event):
        if self._workers:
            self._close_pending = True
            for row, worker in tuple(self._workers.items()):
                self._row_buttons[row].setEnabled(False)
                worker.request_stop()
            self.result_label.setText(
                "Deteniendo las pruebas GPIO antes de cerrar…"
            )
            event.ignore()
            return
        event.accept()
