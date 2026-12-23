# -*- coding: utf-8 -*-
"""Teclados táctiles reutilizables para la HMI."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)


class NumericKeypadDialog(QDialog):
    def __init__(
        self,
        titulo="Ingrese un valor",
        valor=0.0,
        minimo=0.0,
        maximo=100.0,
        unidad="",
        permitir_negativos=True,
        parent=None,
    ):
        super().__init__(parent)
        self.setWindowTitle(titulo)
        self.setModal(True)
        self.resize(500, 370)
        self.minimo = minimo
        self.maximo = maximo
        self.setStyleSheet(
            "QDialog{background:#111827;color:#F9FAFB;}"
            "QLineEdit{background:#1F2937;color:white;border:1px solid #374151;"
            "font-size:28px;padding:8px;} "
            "QLabel{color:#F9FAFB;} "
            "QPushButton{background:#374151;color:white;border:1px solid #4B5563;"
            "border-radius:6px;font-size:18px;min-height:55px;min-width:55px;} "
            "QPushButton:pressed{background:#1F2937;} "
        )
        layout = QVBoxLayout(self)
        self.display = QLineEdit(str(valor))
        self.display.setReadOnly(True)
        layout.addWidget(QLabel(
            f"{titulo} · rango {minimo:g} a {maximo:g} {unidad}".strip()
        ))
        layout.addWidget(self.display)
        grid = QGridLayout()
        keys = [
            ("1", 0, 0), ("2", 0, 1), ("3", 0, 2),
            ("4", 1, 0), ("5", 1, 1), ("6", 1, 2),
            ("7", 2, 0), ("8", 2, 1), ("9", 2, 2),
            ("±", 3, 0), ("0", 3, 1), (".", 3, 2),
        ]
        for text, row, column in keys:
            button = QPushButton(text)
            button.clicked.connect(lambda _checked=False, key=text: self._key(key))
            grid.addWidget(button, row, column)
        buttons = QHBoxLayout()
        back = QPushButton("⌫")
        clear = QPushButton("C")
        cancel = QPushButton("Cancelar")
        accept = QPushButton("Aceptar")
        back.clicked.connect(self._backspace)
        clear.clicked.connect(lambda: self.display.clear())
        cancel.clicked.connect(self.reject)
        accept.clicked.connect(self.accept_value)
        buttons.addWidget(back)
        buttons.addWidget(clear)
        buttons.addWidget(cancel)
        buttons.addWidget(accept)
        layout.addLayout(grid)
        layout.addLayout(buttons)
        self.permitir_negativos = permitir_negativos

    def _key(self, key):
        text = self.display.text()
        if key == "±":
            if self.permitir_negativos:
                self.display.setText(text[1:] if text.startswith("-") else "-" + text)
            return
        if key == "." and "." in text:
            return
        if key == "." and text in ("", "-"):
            text = "0"
        self.display.setText(text + key)

    def _backspace(self):
        self.display.setText(self.display.text()[:-1])

    def accept_value(self):
        try:
            value = float(self.display.text())
        except (TypeError, ValueError):
            self.display.setText("Valor inválido")
            return
        if not self.minimo <= value <= self.maximo:
            self.display.setText(
                f"Rango {self.minimo:g}–{self.maximo:g}"
            )
            return
        self._accepted_value = value
        self.accept()

    def obtener_valor(self):
        return getattr(self, "_accepted_value", None)


class AlphaKeypadDialog(QDialog):
    def __init__(self, titulo="Ingrese texto", valor="", parent=None):
        super().__init__(parent)
        self.setWindowTitle(titulo)
        self.resize(640, 390)
        self.setStyleSheet(
            "QDialog{background:#111827;color:#F9FAFB;}"
            "QLineEdit{background:#1F2937;color:white;border:1px solid #374151;"
            "font-size:22px;padding:8px;} "
            "QPushButton{background:#374151;color:white;border:1px solid #4B5563;"
            "border-radius:6px;font-size:16px;min-height:48px;min-width:48px;} "
        )
        layout = QVBoxLayout(self)
        self.display = QLineEdit(valor)
        layout.addWidget(self.display)
        rows = (
            "1234567890",
            "QWERTYUIOP",
            "ASDFGHJKL",
            "ZXCVBNM_-",
        )
        grid = QGridLayout()
        for row_index, row in enumerate(rows):
            for column, char in enumerate(row):
                button = QPushButton(char)
                button.clicked.connect(
                    lambda _checked=False, key=char: self.display.setText(
                        self.display.text() + key
                    )
                )
                grid.addWidget(button, row_index, column)
        space = QPushButton("ESPACIO")
        space.clicked.connect(
            lambda: self.display.setText(self.display.text() + " ")
        )
        back = QPushButton("⌫")
        back.clicked.connect(
            lambda: self.display.setText(self.display.text()[:-1])
        )
        clear = QPushButton("C")
        clear.clicked.connect(self.display.clear)
        cancel = QPushButton("Cancelar")
        cancel.clicked.connect(self.reject)
        accept = QPushButton("Aceptar")
        accept.clicked.connect(self.accept)
        layout.addLayout(grid)
        bottom = QHBoxLayout()
        bottom.addWidget(space)
        bottom.addWidget(back)
        bottom.addWidget(clear)
        bottom.addWidget(cancel)
        bottom.addWidget(accept)
        layout.addLayout(bottom)

    def obtener_texto(self):
        return self.display.text()
