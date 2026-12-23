# -*- coding: utf-8 -*-
"""Captura pasiva UART del sensor de humedad/temperatura Rotronic HC2A."""

import time

import serial
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QPlainTextEdit,
    QSpinBox,
    QVBoxLayout,
)

from ui.theme import DIALOG_STYLESHEET, ERROR, SUCCESS, WARNING


class _HC2AUARTReadWorker(QThread):
    data_received = Signal(str)
    completed = Signal(bool, str)

    def __init__(self, port, duration_s, parent=None):
        super().__init__(parent)
        self.port = port
        self.duration_s = duration_s

    def run(self):
        received_bytes = 0
        try:
            with serial.Serial(
                port=self.port,
                baudrate=19200,
                bytesize=serial.EIGHTBITS,
                parity=serial.PARITY_NONE,
                stopbits=serial.STOPBITS_ONE,
                timeout=0.25,
            ) as uart:
                deadline = time.monotonic() + self.duration_s
                while (
                    time.monotonic() < deadline
                    and not self.isInterruptionRequested()
                ):
                    data = uart.read(max(1, min(uart.in_waiting or 1, 256)))
                    if not data:
                        continue
                    received_bytes += len(data)
                    text = data.decode("ascii", errors="backslashreplace")
                    self.data_received.emit(
                        f"RX {data.hex(' ')} | {text!r}"
                    )
        except (serial.SerialException, OSError, ValueError) as exc:
            self.completed.emit(False, f"No se pudo leer {self.port}: {exc}")
            return

        if received_bytes:
            message = f"Captura terminada: {received_bytes} bytes recibidos."
        else:
            message = (
                "No llegaron bytes. El HC2A podría requerir una consulta "
                "RoASCII; esta prueba no transmite comandos."
            )
        self.completed.emit(True, message)


class HC2AUARTWindow(QDialog):
    """Permite escuchar el UART del HC2A sin transmitir ni accionar hardware."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Prueba HC2A — UART solo lectura")
        self.resize(720, 440)
        self.setStyleSheet(DIALOG_STYLESHEET)
        self._worker = None
        self._close_after_worker = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)

        instructions = QLabel(
            "Captura pasiva a 19200 baud, 8N1 (encuadre provisional: la ficha "
            "confirma el baud rate, no paridad ni bits). No se envían bytes "
            "al sensor ni se escriben salidas."
        )
        instructions.setWordWrap(True)
        instructions.setStyleSheet(f"font-weight: bold; color: {WARNING};")
        layout.addWidget(instructions)

        wiring = QLabel(
            "Solo conectar recepción: HC2A pin 4 TXD → GPIO15/RXD, pin físico "
            "10; pin 2 GND → GND de Raspberry; pin 1 V+ → 3,3 V, pin físico 1. "
            "Dejar HC2A RXD y las salidas analógicas desconectadas en esta prueba."
        )
        wiring.setWordWrap(True)
        layout.addWidget(wiring)

        settings = QHBoxLayout()
        settings.addWidget(QLabel("UART:"))
        self.port_input = QLineEdit("/dev/serial0")
        self.port_input.setMinimumWidth(180)
        settings.addWidget(self.port_input)
        settings.addWidget(QLabel("Duración:"))
        self.duration_input = QSpinBox()
        self.duration_input.setRange(5, 120)
        self.duration_input.setValue(30)
        self.duration_input.setSuffix(" s")
        settings.addWidget(self.duration_input)
        settings.addStretch()
        layout.addLayout(settings)

        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.document().setMaximumBlockCount(1000)
        layout.addWidget(self.output, 1)

        self.status_label = QLabel("Listo para iniciar la captura.")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        buttons = QHBoxLayout()
        self.start_button = QPushButton("INICIAR CAPTURA")
        self.start_button.clicked.connect(self.start_capture)
        self.stop_button = QPushButton("DETENER")
        self.stop_button.setEnabled(False)
        self.stop_button.clicked.connect(self.stop_capture)
        self.close_button = QPushButton("CERRAR")
        self.close_button.clicked.connect(self.close)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        buttons.addStretch()
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)

    def start_capture(self):
        if self._worker is not None:
            return
        port = self.port_input.text().strip()
        if not port:
            self.status_label.setText("Indica el puerto UART.")
            self.status_label.setStyleSheet(f"color: {ERROR};")
            return

        self.output.clear()
        self.status_label.setText("Escuchando el sensor; no se transmite.")
        self.status_label.setStyleSheet(f"color: {WARNING};")
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self._worker = _HC2AUARTReadWorker(
            port,
            self.duration_input.value(),
            self,
        )
        self._worker.data_received.connect(self.output.appendPlainText)
        self._worker.completed.connect(self._capture_completed)
        self._worker.finished.connect(self._capture_finished)
        self._worker.start()

    def stop_capture(self):
        if self._worker is not None and self._worker.isRunning():
            self.stop_button.setEnabled(False)
            self.status_label.setText("Deteniendo la captura…")
            self._worker.requestInterruption()

    def _capture_completed(self, success, message):
        self.status_label.setText(message)
        self.status_label.setStyleSheet(
            f"color: {SUCCESS if success else ERROR};"
        )

    def _capture_finished(self):
        self._worker = None
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        if self._close_after_worker:
            self.close()

    def closeEvent(self, event):
        if self._worker is not None and self._worker.isRunning():
            self._close_after_worker = True
            self._worker.requestInterruption()
            event.ignore()
            return
        super().closeEvent(event)
