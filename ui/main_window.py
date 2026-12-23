# -*- coding: utf-8 -*-
import logging
from collections import deque
from datetime import datetime
import uuid
from serial.tools import list_ports

from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QFrame, QDialog, QComboBox, 
    QMessageBox, QDoubleSpinBox, QGroupBox
)
from PySide6.QtCore import QThread, Qt, QTimer, Signal

import config
from ui.theme import (
    BORDER,
    DIALOG_STYLESHEET,
    ERROR,
    ERROR_BG,
    SUCCESS,
    SUCCESS_BG,
    SURFACE,
    TEXT,
    TEXT_MUTED,
    WARNING,
    WARNING_BG,
    WINDOW,
    status_label_style,
)
from ui.process_view import ProcessView
from ui.dialog_etapa import EtapaConfirmDialog
from ui.event_windows import AlarmWindow, HistoryWindow
from ui.test_mode_window import TestModeWindow
from ui.variables_window import VariablesWindow
from gpio.pcf8575 import PCF8575HardwareController
from gpio.state_machine import LiofilizadoraWorker, ProcessMeasurementStore
from modbus.rs485 import GtakeRS485Master
from modbus.mqtt_bridge import MqttBridge
from modbus.sensores_extra import ExtraSensorReader
from utils.csv_logger import BatchCSVLogger
from ui.widgets.touch_keypad import AlphaKeypadDialog


class _MqttStopWorker(QThread):
    def __init__(self, bridge, parent=None):
        super().__init__(parent)
        self.bridge = bridge

    def run(self):
        try:
            self.bridge.stop()
        except (OSError, RuntimeError, ValueError):
            logging.exception("No se pudo detener el cliente MQTT limpiamente.")


class _PrepareRelayTestWorker(QThread):
    completed = Signal(bool, str)

    def __init__(self, outputs, parent=None):
        super().__init__(parent)
        self.outputs = outputs

    def run(self):
        try:
            self.outputs.habilitar_ss(False)
            self.outputs.apagar_todo()
        except (OSError, RuntimeError, ValueError) as exc:
            try:
                self.outputs.habilitar_ss(False)
            except (OSError, RuntimeError, ValueError):
                logging.exception("No se pudo cortar S/S tras fallar la preparación.")
            self.completed.emit(False, str(exc))
            return
        self.completed.emit(True, "")


class _PCF8575SafetyWorker(QThread):
    completed = Signal(bool, str)

    def __init__(self, outputs, vfd, process_worker, close_after, parent=None):
        super().__init__(parent)
        self.outputs = outputs
        self.vfd = vfd
        self.process_worker = process_worker
        self.close_after = close_after

    def run(self):
        errors = []
        if self.process_worker.isRunning():
            self.process_worker.wait()
        try:
            self.vfd.comando_parada_todos()
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"STOP VFD inicial: {exc}")
        if self.process_worker.isRunning():
            self.process_worker.wait()
            try:
                self.vfd.comando_parada_todos()
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"STOP VFD final: {exc}")
        try:
            self.outputs.apagar_por_seguridad()
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"PCF8575: {exc}")
        if self.close_after:
            try:
                if hasattr(self.outputs, "close"):
                    self.outputs.close()
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"Cierre PCF8575: {exc}")
            try:
                self.vfd.desconectar()
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"Cierre RS485: {exc}")
        if errors:
            self.completed.emit(False, "; ".join(errors))
            return
        self.completed.emit(True, "")


class _VFDConnectionWorker(QThread):
    completed = Signal(bool, str)

    def __init__(self, vfd, port, parent=None):
        super().__init__(parent)
        self.vfd = vfd
        self.port = port

    def run(self):
        if self.port is None:
            if self.vfd.instrument is not None:
                try:
                    self.vfd.comando_parada_todos()
                except (OSError, RuntimeError, ValueError) as exc:
                    self.completed.emit(False, f"No se pudo detener ambos VFD: {exc}")
                    return
            self.vfd.desconectar()
            self.completed.emit(True, "DISCONNECTED")
            return
        if self.vfd.instrument is not None:
            try:
                self.vfd.comando_parada_todos()
            except (OSError, RuntimeError, ValueError) as exc:
                self.completed.emit(False, f"No se pudo detener ambos VFD: {exc}")
                return
        if not self.vfd.conectar(self.port):
            self.completed.emit(
                False,
                "Conexión física deshabilitada o no se pudo abrir el puerto.",
            )
            return
        results = [
            self.vfd.verificar_configuracion_vfd(slave_id)
            for slave_id in (
                config.SLAVE_ID_TAMBOR,
                config.SLAVE_ID_VENTILADOR,
            )
        ]
        if not all(result["valid"] for result in results):
            details = "; ".join(
                result.get("error")
                or (
                    "b0-01="
                    f"{result.get('frequency_source')}, b1-00="
                    f"{result.get('run_source')}"
                )
                for result in results
                if not result["valid"]
            )
            self.vfd.desconectar()
            self.completed.emit(False, f"Verificación GK610 fallida: {details}")
            return
        self.completed.emit(True, self.port)


class _VFDTelemetryWorker(QThread):
    completed = Signal(object)

    def __init__(self, vfd, parent=None):
        super().__init__(parent)
        self.vfd = vfd

    def run(self):
        data = {
            config.SLAVE_ID_TAMBOR: self.vfd.leer_telemetria(
                config.SLAVE_ID_TAMBOR
            ),
            config.SLAVE_ID_VENTILADOR: self.vfd.leer_telemetria(
                config.SLAVE_ID_VENTILADOR
            ),
        }
        self.completed.emit(data)


class _ExtraSensorTelemetryWorker(QThread):
    completed = Signal(object)

    def __init__(self, reader, parent=None):
        super().__init__(parent)
        self.reader = reader

    def run(self):
        rotronic1 = self.reader.read_rotronic(config.ROTRONIC_1_PORT)
        rotronic2 = self.reader.read_rotronic(config.ROTRONIC_2_PORT)
        oxygen = self.reader.read_oxygen_percent()
        self.completed.emit({
            "rotronic1": rotronic1,
            "rotronic2": rotronic2,
            "oxigeno_pct": oxygen,
        })


class _VFDOperationWorker(QThread):
    completed = Signal(bool, str)

    def __init__(self, vfd, slave_id, frequency_hz, command, parent=None):
        super().__init__(parent)
        self.vfd = vfd
        self.slave_id = slave_id
        self.frequency_hz = frequency_hz
        self.command = command

    def run(self):
        try:
            if self.frequency_hz is not None:
                self.vfd.fijar_frecuencia(self.slave_id, self.frequency_hz)
            if self.command is not None:
                self.vfd.enviar_comando(self.slave_id, self.command)
        except (OSError, RuntimeError, ValueError) as exc:
            self.completed.emit(False, str(exc))
            return
        self.completed.emit(True, "Orden procesada.")


class ConfigDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Configuración de Puerto RS485")
        self.setFixedSize(380, 210)
        self.setStyleSheet(DIALOG_STYLESHEET)
        
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Seleccione el puerto RS485 detectado:"))
        
        self.combo_puertos = QComboBox()
        self.refresh_ports()
        layout.addWidget(self.combo_puertos)
        
        btn_layout = QHBoxLayout()
        btn_actualizar = QPushButton("🔄 Re-escanear Puertos")
        btn_actualizar.setStyleSheet("background-color: #374151; color: white;")
        
        btn_conectar = QPushButton("🔌 Conectar Puerto")
        btn_conectar.setStyleSheet("background-color: #10B981; color: white;")
        btn_desconectar = QPushButton("Desconectar")
        btn_desconectar.setStyleSheet("background-color: #B91C1C; color: white;")
        
        btn_actualizar.clicked.connect(self.refresh_ports)
        btn_conectar.clicked.connect(self.accept)
        btn_desconectar.clicked.connect(lambda: self.done(2))
        
        btn_layout.addWidget(btn_actualizar)
        btn_layout.addWidget(btn_conectar)
        btn_layout.addWidget(btn_desconectar)
        layout.addLayout(btn_layout)

    def refresh_ports(self):
        self.combo_puertos.clear()
        puertos = [p.device for p in list_ports.comports()]
        if config.RS485_PORT not in puertos:
            puertos.append(config.RS485_PORT)
        self.combo_puertos.addItems(puertos)

    def get_selected_port(self):
        return self.combo_puertos.currentText()


class ControlMotorDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.parent_window = parent
        self.setWindowTitle("Control Motor - Tambor Liofilizador")
        self.setFixedSize(460, 320)
        self.setStyleSheet(DIALOG_STYLESHEET)

        layout = QVBoxLayout(self)
        self.lbl_resultado = QLabel(
            "En modo simulado, las órdenes no activan hardware."
        )
        self.lbl_resultado.setWordWrap(True)
        layout.addWidget(self.lbl_resultado)

        grupo_freq = QGroupBox("Ajuste de Velocidad")
        layout_freq = QHBoxLayout()
        self.input_hz = QDoubleSpinBox()
        self.input_hz.setRange(0.0, 50.0)
        self.input_hz.setValue(10.0)
        self.input_hz.setSuffix(" Hz")
        self.input_hz.setSingleStep(1.0)
        self.input_hz.setMinimumHeight(35)
        self.input_hz.setStyleSheet(
            f"background-color: {SURFACE}; color: #10B981; font-weight: bold;"
        )
        
        btn_set_hz = QPushButton("Enviar Frecuencia")
        btn_set_hz.setStyleSheet(
            "background-color: #10B981; color: white; font-weight: bold; "
            "border-radius: 4px;"
        )
        btn_set_hz.setMinimumHeight(35)
        btn_set_hz.clicked.connect(self.enviar_frecuencia)
        
        layout_freq.addWidget(QLabel("Target:"))
        layout_freq.addWidget(self.input_hz)
        layout_freq.addWidget(btn_set_hz)
        grupo_freq.setLayout(layout_freq)

        grupo_giro = QGroupBox("Sentido de Giro (Marcha)")
        layout_giro = QHBoxLayout()
        btn_fwd = QPushButton("▶ Adelante (FWD)")
        btn_fwd.setStyleSheet(
            "background-color: #10B981; color: white; font-weight: bold; "
            "padding: 10px; border-radius: 4px;"
        )
        btn_rev = QPushButton("◀ Reversa (REV)")
        btn_rev.setStyleSheet(
            "background-color: #F59E0B; color: black; font-weight: bold; "
            "padding: 10px; border-radius: 4px;"
        )
        
        btn_fwd.clicked.connect(
            lambda: self.enviar_comando(config.CMD_RUN_FWD)
        )
        btn_rev.clicked.connect(lambda: self.enviar_comando(config.CMD_RUN_REV))
        
        layout_giro.addWidget(btn_fwd)
        layout_giro.addWidget(btn_rev)
        grupo_giro.setLayout(layout_giro)

        grupo_stop = QGroupBox("Detención")
        layout_stop = QHBoxLayout()
        btn_stop = QPushButton("🛑 Parar Motor (STOP)")
        btn_stop.setStyleSheet(
            "background-color: #EF4444; color: white; font-weight: bold; "
            "padding: 10px; border-radius: 4px;"
        )
        btn_stop.clicked.connect(lambda: self.enviar_comando(config.CMD_STOP))
        layout_stop.addWidget(btn_stop)
        grupo_stop.setLayout(layout_stop)

        layout.addWidget(grupo_freq)
        layout.addWidget(grupo_giro)
        layout.addWidget(grupo_stop)

    def enviar_frecuencia(self):
        self.parent_window.submit_vfd_operation(
            config.SLAVE_ID_TAMBOR,
            self.input_hz.value(),
            None,
            self,
        )

    def enviar_comando(self, comando):
        self.parent_window.submit_vfd_operation(
            config.SLAVE_ID_TAMBOR,
            None,
            comando,
            self,
        )


class SetPointDialog(QDialog):
    def __init__(self, sensor_id, nombre, valor_actual, parent=None):
        super().__init__(parent)
        self.sensor_id = sensor_id
        self.setWindowTitle(f"Ajustar: {nombre}")
        self.setFixedSize(320, 160)
        self.setStyleSheet(DIALOG_STYLESHEET)

        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(f"Ingrese nuevo Set Point para {nombre}:"))

        self.input_val = QDoubleSpinBox()
        self.input_val.setRange(-1000.0, 5000.0) 
        self.input_val.setValue(valor_actual)
        self.input_val.setDecimals(1)
        self.input_val.setMinimumHeight(38)
        self.input_val.setStyleSheet(
            f"background-color: {SURFACE}; color: {TEXT};"
        )
        layout.addWidget(self.input_val)

        btn_layout = QHBoxLayout()
        btn_cancelar = QPushButton("Cancelar")
        btn_cancelar.setStyleSheet(
            "background-color: #374151; color: white; padding: 6px;"
        )
        self.btn_guardar = QPushButton("Guardar")
        self.btn_guardar.setStyleSheet(
            "background-color: #10B981; color: white; "
            "font-weight: bold; padding: 6px;"
        )
        
        btn_cancelar.clicked.connect(self.reject)
        self.btn_guardar.clicked.connect(self.accept)

        btn_layout.addWidget(btn_cancelar)
        btn_layout.addWidget(self.btn_guardar)
        layout.addLayout(btn_layout)

    def get_value(self):
        return self.input_val.value()


class MainWindow(QMainWindow):
    def __init__(self, hardware_outputs=None):
        super().__init__()
        self.hardware_outputs = (
            hardware_outputs
            if hardware_outputs is not None
            else PCF8575HardwareController()
        )
        self._prepare_relay_test_worker = None
        self._safety_worker = None
        self._connection_worker = None
        self._telemetry_worker = None
        self._extra_sensor_worker = None
        self._vfd_operation_worker = None
        self._mqtt_stop_worker = None
        self._operation_dialog = None
        self._mqtt_status = "Iniciando"
        self._last_remote_command = "Ninguno"
        self._mqtt_setpoints = {}
        self.vfd_telemetry = {
            config.SLAVE_ID_TAMBOR: {
                "online": False, "status": None, "freq_hz": None,
                "current_a": None, "dc_bus_v": None, "error": None,
            },
            config.SLAVE_ID_VENTILADOR: {
                "online": False, "status": None, "freq_hz": None,
                "current_a": None, "dc_bus_v": None, "error": None,
            },
        }
        self._close_requested = False
        self._shutdown_complete = False
        self.operation_mode = config.MODO_OPERACION_PRUEBAS
        self.process_measurements = ProcessMeasurementStore()

        app = QApplication.instance()
        if app is not None:
            app.setStyleSheet(DIALOG_STYLESHEET)
        self.setWindowTitle(f"{config.APP_NAME} UBB")
        self.setFixedSize(config.WINDOW_WIDTH, config.WINDOW_HEIGHT)
        self.setStyleSheet(DIALOG_STYLESHEET)

        self.vfd = GtakeRS485Master()
        self.mqtt_bridge = MqttBridge(self)
        self.mqtt_bridge.connection_changed.connect(
            self._mqtt_connection_changed
        )
        self.mqtt_bridge.publication_failed.connect(
            self._mqtt_publication_failed
        )
        self.mqtt_bridge.comando_remoto_recibido.connect(
            self._remote_command_received
        )
        self.mqtt_bridge.comando_remoto_rechazado.connect(
            self._remote_command_rejected
        )
        self.worker = LiofilizadoraWorker(
            outputs=self.hardware_outputs,
            vfd=self.vfd,
            operation_mode=self.operation_mode,
            measurement_store=self.process_measurements,
        )
        self.worker.solicitar_confirmacion.connect(self.mostrar_popup_etapa)
        self.worker.solicitar_confirmacion_vacio.connect(
            self.mostrar_confirmacion_vacio
        )
        self.worker.estado_cambiado.connect(self.registrar_estado_proceso)
        self.worker.alerta_emitida.connect(self.registrar_alerta)
        
        self.variables_window = None
        self.alarm_window = None
        self.history_window = None
        self.test_mode_window = None
        self._alarm_records = deque(maxlen=2000)
        self._history_records = deque(maxlen=5000)
        self._remote_command_records = deque(maxlen=100)
        self._csv_logger = BatchCSVLogger()
        self._csv_timer = None
        self._extra_sensor_reader = ExtraSensorReader()
        self.extra_sensor_telemetry = {
            "rotronic1": None,
            "rotronic2": None,
            "oxigeno_pct": None,
        }
        self._next_alarm_id = 1
        self._last_recorded_state = None
        self._record_history(
            "Sistema",
            "Aplicación iniciada "
            + ("en modo simulación" if self.worker.simulation_only else "con periféricos configurados"),
        )

        self.create_ui()

        # Timer para lectura continua
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.monitor_loop)
        self.timer.start(config.REFRESH_TIME)
        self.mqtt_timer = QTimer(self)
        self.mqtt_timer.timeout.connect(self._publish_mqtt_telemetry)
        self.mqtt_timer.start(config.MQTT_PUBLISH_INTERVAL_MS)
        self._csv_timer = QTimer(self)
        self._csv_timer.timeout.connect(self._log_csv_snapshot)
        self._csv_timer.start(int(config.CSV_LOG_INTERVAL_S * 1000))
        if config.ENABLE_MQTT_TELEMETRY:
            self.mqtt_bridge.start()

    def create_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout()
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        central.setLayout(layout)

        header = QFrame()
        header.setFixedHeight(52)
        header.setStyleSheet(
            f"background: {WINDOW}; border-bottom: 1px solid {BORDER};"
        )
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(10, 4, 10, 4)
        header_layout.setSpacing(8)

        titulo = QLabel(
            f"LIOFILIZADOR UBB  <span style='color:{TEXT_MUTED};"
            f"font-size:11px'>v{config.APP_VERSION}</span>"
        )
        titulo.setTextFormat(Qt.RichText)
        titulo.setMinimumWidth(190)
        titulo.setStyleSheet(
            f"color: {TEXT}; font-size: 15px; font-weight: bold;"
        )

        self.lbl_estado_proceso = QLabel("●  REPOSO")
        self.lbl_estado_proceso.setAlignment(Qt.AlignCenter)
        self.lbl_estado_proceso.setMinimumHeight(34)
        self.lbl_estado_proceso.setMinimumWidth(190)
        self.lbl_estado_proceso.setStyleSheet(
            f"{status_label_style(WARNING, WARNING_BG, '#B45309')} "
            "font-size: 13px;"
        )

        self.estado = QLabel("●  RS485 SIN CONEXIÓN")
        self.estado.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.estado.setMinimumHeight(34)
        self.estado.setMinimumWidth(180)
        self.estado.setStyleSheet(
            f"{status_label_style(ERROR, ERROR_BG, '#B91C1C')} font-size: 12px;"
        )
        self.estado.setToolTip("Variador no conectado. Configure el puerto RS485.")

        self.selector_modo = QComboBox()
        self.selector_modo.addItem(
            "PRUEBAS / SIMULACIÓN",
            config.MODO_OPERACION_PRUEBAS,
        )
        self.selector_modo.addItem("REAL", config.MODO_OPERACION_REAL)
        self.selector_modo.setMinimumWidth(142)
        self.selector_modo.setMinimumHeight(34)
        self.selector_modo.setToolTip(
            "REAL solo habilita el ciclo cuando el hardware, las mediciones "
            "críticas y los criterios de fase estén validados."
        )
        self.selector_modo.currentIndexChanged.connect(
            self._operation_mode_changed
        )

        header_layout.addWidget(titulo, 0)
        header_layout.addWidget(self.selector_modo, 0)
        header_layout.addWidget(self.lbl_estado_proceso, 1)
        header_layout.addWidget(self.estado, 0)
        layout.addWidget(header)

        self.process = ProcessView()
        layout.addWidget(self.process)

        footer = QFrame()
        footer.setFixedHeight(112)
        footer.setStyleSheet(
            f"background: {WINDOW}; border-top: 1px solid {BORDER};"
        )
        footer_layout = QVBoxLayout(footer)
        footer_layout.setContentsMargins(8, 6, 8, 6)
        footer_layout.setSpacing(6)

        self.btn_iniciar = QPushButton("ENVIAR PRUEBA NUMÉRICA")
        self.btn_iniciar.setMinimumHeight(48)
        self.btn_iniciar.setStyleSheet(
            "font-size: 15px; font-weight: bold; background-color: #059669; "
            "color: white; border: 2px solid #34D399; border-radius: 7px; "
            "padding: 0 12px;"
        )
        self.btn_iniciar.setToolTip(
            "Publica una muestra MQTT con valores numéricos simulados; "
            "no inicia actuadores."
        )
        self.btn_iniciar.clicked.connect(self.iniciar_proceso_secado)

        self.btn_stop = QPushButton("PARADA DE EMERGENCIA")
        self.btn_stop.setMinimumHeight(48)
        self.btn_stop.setStyleSheet(
            "font-size: 15px; font-weight: bold; background-color: #B91C1C; "
            "color: white; border: 2px solid #F87171; border-radius: 7px; "
            "padding: 0 12px;"
        )
        self.btn_stop.setToolTip("Detener el proceso y apagar las salidas controladas")
        self.btn_stop.clicked.connect(self.detener_proceso)

        self.btn_rearm = QPushButton("REARMAR EMERGENCIA")
        self.btn_rearm.setMinimumHeight(48)
        self.btn_rearm.setStyleSheet(
            "font-size: 13px; font-weight: bold; background-color: #374151; "
            "color: white; border: 2px solid #FBBF24; border-radius: 7px;"
        )
        self.btn_rearm.clicked.connect(self.rearmar_emergencia)

        acciones_layout = QHBoxLayout()
        acciones_layout.setSpacing(8)
        acciones_layout.addWidget(self.btn_iniciar, 1)
        acciones_layout.addWidget(self.btn_stop, 1)
        acciones_layout.addWidget(self.btn_rearm, 1)
        footer_layout.addLayout(acciones_layout)

        botones_nav = [
            "MOTOR CÁMARA", "CONFIG", "ALARMAS",
            "HISTÓRICOS", "VARIABLES", "PRUEBAS", "EXPORTAR CSV", "PANTALLA",
        ]
        self.btns = {}

        for texto in botones_nav:
            boton = QPushButton(texto)
            boton.setMinimumHeight(44)
            boton.setStyleSheet(
                "QPushButton { font-size: 13px; font-weight: bold; "
                "background-color: #374151; color: white; "
                "border: 1px solid #6B7280; border-radius: 6px; padding: 0 5px; }"
                "QPushButton:hover { background-color: #4B5563; }"
                "QPushButton:pressed { background-color: #1F2937; }"
            )
            nav_colors = {
                "MOTOR CÁMARA": ("#1D4ED8", "#60A5FA", "#2563EB", "#1E40AF"),
                "CONFIG": ("#B45309", "#FBBF24", "#D97706", "#92400E"),
                "ALARMAS": ("#991B1B", "#F87171", "#B91C1C", "#7F1D1D"),
                "HISTÓRICOS": ("#0F766E", "#5EEAD4", "#0D9488", "#115E59"),
            }
            if texto in nav_colors:
                background, border, hover, pressed = nav_colors[texto]
                boton.setStyleSheet(
                    "QPushButton { font-size: 13px; font-weight: bold; "
                    f"background-color: {background}; color: white; "
                    f"border: 1px solid {border}; border-radius: 6px; padding: 0 5px; }}"
                    f"QPushButton:hover {{ background-color: {hover}; }}"
                    f"QPushButton:pressed {{ background-color: {pressed}; }}"
                )
            boton.setToolTip({
                "MOTOR CÁMARA": "Abrir control manual del motor de cámara",
                "CONFIG": "Configurar la conexión RS485",
                "ALARMAS": "Consultar y reconocer alarmas y avisos de esta sesión",
                "HISTÓRICOS": "Consultar los estados y eventos de proceso de esta sesión",
                "VARIABLES": "Ver las variables disponibles del sistema",
                "PRUEBAS": "Control manual de salidas; solo probar con las cargas aisladas",
                "EXPORTAR CSV": "Nombrar el lote y exportar el CSV a un pendrive",
                "PANTALLA": "Alternar entre ventana y pantalla completa",
            }[texto])
            self.btns[texto] = boton

        navegacion_layout = QHBoxLayout()
        navegacion_layout.setSpacing(6)
        for texto in botones_nav:
            navegacion_layout.addWidget(self.btns[texto], 1)
        footer_layout.addLayout(navegacion_layout)

        layout.addWidget(footer)

        self.btns["CONFIG"].clicked.connect(self.abrir_configuracion)
        self.btns["MOTOR CÁMARA"].clicked.connect(self.abrir_control_motor)
        self.btns["ALARMAS"].clicked.connect(self.abrir_ventana_alarmas)
        self.btns["HISTÓRICOS"].clicked.connect(self.abrir_ventana_historicos)
        self.btns["VARIABLES"].clicked.connect(self.abrir_ventana_variables)
        self.btns["PRUEBAS"].clicked.connect(self.abrir_modo_pruebas)
        self.btns["EXPORTAR CSV"].clicked.connect(self.exportar_csv_tactil)
        self.btns["PANTALLA"].clicked.connect(self.alternar_pantalla_completa)
        
        self.process.motorClicked.connect(self.abrir_control_motor)
        self.process.setPointRequested.connect(self.abrir_dialogo_setpoint)

    def abrir_configuracion(self):
        if self.worker.isRunning():
            QMessageBox.warning(
                self,
                "Proceso en ejecución",
                "Detén el proceso antes de cambiar el puerto RS485.",
            )
            return
        if self._m1_jog_test_running():
            QMessageBox.warning(
                self,
                "Prueba de giro activa",
                "Detén M1 antes de cambiar el puerto o la conexión RS485.",
            )
            return
        dialogo = ConfigDialog(self)
        result = dialogo.exec()
        if result == 2:
            self._start_vfd_connection(None)
        elif result == QDialog.Accepted:
            puerto = dialogo.get_selected_port()
            if "Sin puertos" not in puerto:
                self._start_vfd_connection(puerto)

    def conectar_vfd_real(self, puerto):
        """Alias conservado para abrir conexión sin bloquear la GUI."""
        self._start_vfd_connection(puerto)

    def _start_vfd_connection(self, port):
        if self._connection_worker is not None and self._connection_worker.isRunning():
            return
        self.estado.setText("●  RS485 CONECTANDO")
        self._connection_worker = _VFDConnectionWorker(self.vfd, port, self)
        self._connection_worker.completed.connect(self._vfd_connection_complete)
        self._connection_worker.finished.connect(self._vfd_connection_finished)
        self._connection_worker.start()

    def _vfd_connection_complete(self, success, detail):
        if self._close_requested:
            return
        if success and detail == "DISCONNECTED":
            self._actualizar_estado_conexion("DESCONECTADO", conectado=False)
            self._record_history("Modbus", "Variadores desconectados")
        elif success:
            self._actualizar_estado_conexion(detail, conectado=True)
            self._record_history("Modbus", f"VFD 1 y 2 verificados en {detail}")
        else:
            self._actualizar_estado_conexion(detail, conectado=False)
            QMessageBox.warning(self, "Conexión RS485", detail)

    def _vfd_connection_finished(self):
        self._connection_worker = None

    def _actualizar_estado_conexion(self, detalle=None, conectado=False):
        if conectado:
            puerto = detalle or getattr(self.vfd, "port", None) or "ACTIVO"
            self.estado.setText("●  RS485 CONECTADO")
            self.estado.setStyleSheet(
                f"{status_label_style(SUCCESS, SUCCESS_BG, '#059669')} "
                "font-size: 12px;"
            )
            self.estado.setToolTip(f"Comunicación Modbus activa por {puerto}.")
            return

        self.estado.setText(
            "●  SIMULACIÓN"
            if self.vfd.simulation_only and not config.ENABLE_REAL_RS485_VFD
            else "●  RS485 SIN CONEXIÓN"
        )
        self.estado.setStyleSheet(
            f"{status_label_style(ERROR, ERROR_BG, '#B91C1C')} font-size: 12px;"
        )
        self.estado.setToolTip(f"Revise la conexión RS485 y el variador. {detalle or ''}".strip())

    def _operation_mode_changed(self, index):
        selected_mode = self.selector_modo.itemData(index)
        if selected_mode == self.operation_mode:
            return
        if self.worker.isRunning() or self._m1_jog_test_running():
            QMessageBox.warning(
                self,
                "Operación en ejecución",
                "No se puede cambiar el modo mientras el proceso o la prueba "
                "de giro M1 están activos.",
            )
            self._restore_mode_selection()
            return
        if selected_mode == config.MODO_OPERACION_REAL:
            confirmation = QMessageBox.warning(
                self,
                "Seleccionar modo REAL",
                "El ciclo REAL permanece bloqueado hasta validar las señales "
                "DAQ y los criterios de término de cada fase. ¿Deseas seleccionar "
                "REAL para ejecutar el precheck cuando esos requisitos estén listos?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if confirmation != QMessageBox.Yes:
                self._restore_mode_selection()
                return

        self.operation_mode = selected_mode
        self.worker.operation_mode = selected_mode
        self._record_history("Modo", f"Modo de operación: {selected_mode}")
        if selected_mode == config.MODO_OPERACION_REAL:
            self.lbl_estado_proceso.setText("●  REAL — PRECHECK REQUERIDO")
            self.btn_iniciar.setText("INICIAR CICLO REAL")
            self.btn_iniciar.setToolTip(
                "Iniciar el ciclo real después de superar el precheck."
            )
        else:
            self.lbl_estado_proceso.setText("●  PRUEBAS / SIMULACIÓN")
            self.btn_iniciar.setText("ENVIAR PRUEBA NUMÉRICA")
            self.btn_iniciar.setToolTip(
                "Publicar una muestra MQTT con números simulados; "
                "no inicia actuadores."
            )

    def _restore_mode_selection(self):
        index = self.selector_modo.findData(self.operation_mode)
        self.selector_modo.blockSignals(True)
        self.selector_modo.setCurrentIndex(index)
        self.selector_modo.blockSignals(False)

    def _m1_jog_test_running(self):
        test_window = self.test_mode_window
        jog_window = (
            test_window._m1_jog_window
            if test_window is not None
            else None
        )
        worker = jog_window._worker if jog_window is not None else None
        return worker is not None and worker.isRunning()

    def abrir_control_motor(self):
        if self._m1_jog_test_running():
            QMessageBox.warning(
                self,
                "Prueba de giro activa",
                "Espera a que M1 se detenga antes de abrir otro control de motor.",
            )
            return
        if self.worker.isRunning():
            QMessageBox.warning(
                self,
                "Proceso en ejecución",
                "El control manual está bloqueado durante la receta.",
            )
            return
        if self.operation_mode == config.MODO_OPERACION_PRUEBAS:
            QMessageBox.information(
                self,
                "Prueba de giro limitada",
                "En PRUEBAS usa el botón GIRO M1 — 5 Hz. El control manual "
                "general queda bloqueado para evitar consignas sin límite "
                "de prueba.",
            )
            return
        dialogo = ControlMotorDialog(self)
        dialogo.exec()

    def submit_vfd_operation(self, slave_id, frequency_hz, command, dialog):
        if self._vfd_operation_worker is not None and self._vfd_operation_worker.isRunning():
            dialog.lbl_resultado.setText("Hay otra orden Modbus en curso.")
            return
        dialog.lbl_resultado.setText("Enviando orden al variador...")
        self._operation_dialog = dialog
        self._vfd_operation_worker = _VFDOperationWorker(
            self.vfd,
            slave_id,
            frequency_hz,
            command,
            self,
        )
        self._vfd_operation_worker.completed.connect(self._vfd_operation_complete)
        self._vfd_operation_worker.finished.connect(self._vfd_operation_finished)
        self._vfd_operation_worker.start()

    def _vfd_operation_complete(self, success, message):
        dialog = self._operation_dialog
        if dialog is not None:
            dialog.lbl_resultado.setText(
                ("Orden completada: " if success else "Error RS485: ") + message
            )
        if not success:
            logging.error("Falló una orden Modbus manual: %s", message)

    def _vfd_operation_finished(self):
        self._vfd_operation_worker = None
        self._operation_dialog = None

    def abrir_dialogo_setpoint(self, sensor_id, nombre, valor_actual):
        dialogo = SetPointDialog(sensor_id, nombre, valor_actual, self)
        if dialogo.exec() == QDialog.Accepted:
            nuevo_valor = dialogo.get_value()
            self.process.sensores[sensor_id]["valor"] = nuevo_valor
            self.process.update() 

    def monitor_loop(self):
        """Actualiza el P&ID y programa la telemetría serie en un QThread."""
        vueltas = self.worker.sensor_optico.obtener_vueltas()
        puerta = (
            self.worker.sensor_puerta.sensor is not None
            and self.worker.sensor_puerta.esta_cerrada()
            if config.ENABLE_REAL_I2C_GPIO
            else self.worker.sensor_puerta.esta_cerrada()
        )
        if self._telemetry_worker is None:
            self._telemetry_worker = _VFDTelemetryWorker(self.vfd, self)
            self._telemetry_worker.completed.connect(self._telemetry_complete)
            self._telemetry_worker.finished.connect(self._telemetry_finished)
            self._telemetry_worker.start()
        if self._extra_sensor_worker is None:
            self._extra_sensor_worker = _ExtraSensorTelemetryWorker(
                self._extra_sensor_reader,
                self,
            )
            self._extra_sensor_worker.completed.connect(
                self._extra_sensor_complete
            )
            self._extra_sensor_worker.finished.connect(
                self._extra_sensor_finished
            )
            self._extra_sensor_worker.start()

        tambor = self.vfd_telemetry[config.SLAVE_ID_TAMBOR]
        ventilador = self.vfd_telemetry[config.SLAVE_ID_VENTILADOR]
        status = tambor.get("status")
        tambor_status_problem = status not in (0, None)
        ventilador_status = ventilador.get("status")
        ventilador_status_problem = ventilador_status not in (0, None)
        if tambor_status_problem:
            alarm = status
            alarm_text = f"M1 {self._vfd_status_text(tambor)}"
        elif ventilador_status_problem:
            alarm = ventilador_status
            alarm_text = f"M2 {self._vfd_status_text(ventilador)}"
        elif not tambor.get("online") or not ventilador.get("online"):
            alarm = -1
            alarm_text = (
                "M1 sin comunicación"
                if not tambor.get("online")
                else "M2 sin comunicación"
            )
        else:
            alarm = 0
            alarm_text = "Sin alarma"
        datos_frescos = {
            "freq_real": tambor.get("freq_hz"),
            "rpm_real": self._frequency_to_rpm(tambor.get("freq_hz")),
            "current": tambor.get("current_a"),
            "dc_bus_v": tambor.get("dc_bus_v"),
            "alarm": alarm,
            "alarm_text": alarm_text,
            "status": status,
            "status_text": self._vfd_status_text(tambor),
            "vfd_online": tambor.get("online", False),
            "vfd_simulated": tambor.get("simulado", False),
            "m2_freq_hz": ventilador.get("freq_hz"),
            "m2_current_a": ventilador.get("current_a"),
            "m2_dc_bus_v": ventilador.get("dc_bus_v"),
            "m2_status": ventilador.get("status"),
            "m2_status_text": self._vfd_status_text(ventilador),
            "m2_online": ventilador.get("online", False),
            "m2_simulated": ventilador.get("simulado", False),
            "vacuum_pump_on": self.worker.outputs.relay_activo(
                config.RELAY_VACUUM_PUMP
            ),
            "sentido": self.vfd.sentido_actual if self.vfd else "STOP",
            "vueltas": vueltas,
            "puerta_cerrada": puerta,
            "vacuum_status": (
                "CONFIRMADO"
                if getattr(self.worker, "_vacuum_manual_confirmed", False)
                else (
                    "ESPERA OK"
                    if config.ENABLE_VACUUM_SENSOR is False
                    and self.worker.estado_actual
                    == config.EstadoLiofilizadora.EVACUACION_VACIO
                    else "MANUAL"
                    if config.ENABLE_VACUUM_SENSOR is False
                    else "--"
                )
            ),
        }
        self.process.update_telemetry(datos_frescos)

    def _mqtt_connection_changed(self, connected, message):
        self._mqtt_status = message
        if connected:
            logging.info("MQTT: %s", message)
        else:
            logging.warning("MQTT: %s", message)

    def _mqtt_publication_failed(self, message):
        logging.warning("MQTT: %s", message)

    def _remote_command_received(self, command):
        name = command["comando"]
        value = command.get("valor")
        if name == "STOP_EMERGENCIA":
            self.detener_proceso()
            self._record_history(
                "MQTT RX",
                "STOP_EMERGENCIA recibido; parada solicitada.",
            )
        if command.get("tipo") == "consigna":
            summary = (
                f"Consigna {command['variable']} = {value:g}; "
                "pendiente, no aplicada"
            )
        elif name in ("SET_M1", "SET_M2", "SET_TEMP") and value is not None:
            setpoint_key = {
                "SET_M1": "sp_freq_m1_hz",
                "SET_M2": "sp_freq_m2_hz",
                "SET_TEMP": "sp_temp_gas",
            }[name]
            summary = f"{name} = {value:g}; pendiente, no aplicada"
            self._mqtt_setpoints[setpoint_key] = value
        elif name in ("RELE_ON", "RELE_OFF"):
            summary = f"{name} bit {command['bit']}; solo recibido, no ejecutado"
        else:
            summary = name if value is None else f"{name} = {value:g}"

        if command.get("tipo") == "consigna":
            self._mqtt_setpoints[command["setpoint"]] = value
        self._last_remote_command = summary
        self._remote_command_records.append({
            "timestamp": self._event_timestamp(),
            "topic": command.get("topic", config.MQTT_COMMAND_TOPIC),
            "command": name,
            "variable": command.get("variable", ""),
            "value": value,
            "bit": command.get("bit"),
            "result": (
                "Pendiente; no aplicada"
                if "pendiente" in summary
                else "Recibido; hardware no accionado"
            ),
        })
        logging.info(
            "Comando MQTT recibido para prueba (sin accionar hardware): %s",
            summary,
        )
        self._record_history(
            "MQTT RX — PENDIENTE" if "pendiente" in summary else "MQTT RX — SOLO PRUEBA",
            f"Recibido {summary}; no se accionó hardware.",
        )

    def _remote_command_rejected(self, reason):
        self._last_remote_command = f"Rechazado: {reason}"
        self._remote_command_records.append({
            "timestamp": self._event_timestamp(),
            "topic": config.MQTT_COMMAND_TOPIC,
            "command": "RECHAZADO",
            "variable": "",
            "value": str(reason),
            "bit": None,
            "result": "Mensaje inválido; no ejecutado",
        })
        logging.warning("MQTT RX: %s", reason)
        self._record_history(
            "MQTT RX — RECHAZADO",
            f"{reason}; no se ejecutó ninguna acción.",
        )

    def _mqtt_telemetry_snapshot(self):
        process_names = (
            "temp_prod",
            "temp_gas",
            "temp_enf1",
            "temp_enf2",
            "presion_mbar",
            "oxigeno_pct",
            "humedad_hr",
            "rotronic1_temp_c",
            "rotronic1_hr_pct",
            "rotronic2_temp_c",
            "rotronic2_hr_pct",
        )
        process_values, quality = self.process_measurements.snapshot(
            process_names,
            config.PROCESS_MEASUREMENT_MAX_AGE_S,
        )

        def physical_vfd_value(slave_id, field):
            telemetry = self.vfd_telemetry[slave_id]
            if telemetry.get("simulado"):
                quality[field] = "simulado"
                return None
            if not telemetry.get("online"):
                quality[field] = "sin_comunicacion"
                return None
            value = telemetry.get(
                {
                    "freq_m1_hz": "freq_hz",
                    "freq_m2_hz": "freq_hz",
                }.get(field, field)
            )
            if value is None:
                quality[field] = "dato_ausente"
                return None
            quality[field] = "valido"
            return value

        freq_m1 = physical_vfd_value(
            config.SLAVE_ID_TAMBOR,
            "freq_m1_hz",
        )
        freq_m2 = physical_vfd_value(
            config.SLAVE_ID_VENTILADOR,
            "freq_m2_hz",
        )

        if self.hardware_outputs.simulation_only:
            relay_mask = None
            quality["reles_mask"] = "simulado"
        else:
            relay_mask = self.hardware_outputs.state_mask
            quality["reles_mask"] = "valido"

        outstanding_alarms = [
            record
            for record in self._alarm_records
            if record["severity"] == "ALTA" and not record["acknowledged"]
        ]
        if outstanding_alarms:
            alarm_text = outstanding_alarms[-1]["message"]
            alarm_code = outstanding_alarms[-1].get(
                "mqtt_code",
                self._mqtt_alarm_code(alarm_text, "ALTA"),
            )
        elif not all(
            self.vfd_telemetry[slave_id].get("online")
            and not self.vfd_telemetry[slave_id].get("simulado")
            for slave_id in (
                config.SLAVE_ID_TAMBOR,
                config.SLAVE_ID_VENTILADOR,
            )
        ):
            alarm_text = "SIN_VALIDAR: telemetría física incompleta"
            alarm_code = config.MQTT_ALARM_CODES["TELEMETRIA_NO_VALIDADA"]
        else:
            vfd_faults = [
                f"M{index}: {self._vfd_status_text(telemetry)}"
                for index, telemetry in enumerate(
                    (
                        self.vfd_telemetry[config.SLAVE_ID_TAMBOR],
                        self.vfd_telemetry[config.SLAVE_ID_VENTILADOR],
                    ),
                    start=1,
                )
                if telemetry.get("status") not in (0, None)
            ]
            alarm_text = "; ".join(vfd_faults) if vfd_faults else "OK"
            alarm_code = self._mqtt_alarm_code(alarm_text)

        state = self.worker.estado_actual
        recipe = config.RECETA_DEFAULT.get(state, {})
        setpoints = {
            "sp_presion_mbar": recipe.get("presion_objetivo_mbar"),
            "sp_temp_gas": recipe.get("temperatura_gas_objetivo_c"),
            "sp_humedad_hr": recipe.get(
                "humedad_relativa_objetivo_percent"
            ),
            "sp_oxigeno_pct": recipe.get("oxigeno_max_percent"),
            "sp_freq_m1_hz": recipe.get("frecuencia_m1_hz"),
            "sp_freq_m2_hz": recipe.get(
                "frecuencia_m2_hz",
                recipe.get("frecuencia_m2_inicio_hz"),
            ),
        }
        setpoint_quality = {}
        for key, value in setpoints.items():
            if value is not None:
                setpoint_quality[key] = "receta"
        for key, value in self._mqtt_setpoints.items():
            setpoints[key] = value
            setpoint_quality[key] = "consigna_pendiente_no_aplicada"
        quality.update(setpoint_quality)
        valid_quality = {"valido", "simulado"}
        valid_variable_count = sum(
            isinstance(process_values.get(key), (int, float))
            and not isinstance(process_values.get(key), bool)
            and quality.get(key) in valid_quality
            for key in (
                "temp_prod",
                "temp_gas",
                "temp_enf1",
                "temp_enf2",
                "presion_mbar",
                "oxigeno_pct",
                "humedad_hr",
            )
        )
        valid_variable_count += sum(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and quality.get(key) in valid_quality
            for key, value in (
                ("freq_m1_hz", freq_m1),
                ("freq_m2_hz", freq_m2),
            )
        )
        state_code = getattr(state, "value", 255)
        if not isinstance(state_code, int):
            state_code = 255
        mode_code = config.MQTT_MODE_CODES.get(self.operation_mode, 255)

        return {
            "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
            "modo": mode_code,
            "modo_texto": self.operation_mode,
            "estado": state_code,
            "estado_texto": getattr(state, "name", "DESCONOCIDO"),
            "temp_prod": process_values["temp_prod"],
            "temp_gas": process_values["temp_gas"],
            "temp_enf1": process_values["temp_enf1"],
            "temp_enf2": process_values["temp_enf2"],
            "presion_mbar": process_values["presion_mbar"],
            "oxigeno_pct": process_values["oxigeno_pct"],
            "humedad_hr": process_values["humedad_hr"],
            "rotronic1_temp_c": process_values["rotronic1_temp_c"],
            "rotronic1_hr_pct": process_values["rotronic1_hr_pct"],
            "rotronic2_temp_c": process_values["rotronic2_temp_c"],
            "rotronic2_hr_pct": process_values["rotronic2_hr_pct"],
            "freq_m1_hz": freq_m1,
            "freq_m2_hz": freq_m2,
            "reles_mask": relay_mask,
            "alarma": alarm_code,
            "alarma_texto": alarm_text,
            "calidad": quality,
            **setpoints,
            "n_variables_validas": valid_variable_count,
        }

    @staticmethod
    def _mqtt_alarm_code(message, severity=None):
        text = str(message or "").strip().casefold()
        if not text or text in ("ok", "sin alarma"):
            return config.MQTT_ALARM_CODES["OK"]
        if any(
            marker in text
            for marker in (
                "prueba_mqtt",
                "prueba_numerica",
                "prueba numerica",
            )
        ):
            return config.MQTT_ALARM_CODES["PRUEBA_MQTT"]
        if "sin validar" in text or "telemetría física incompleta" in text:
            return config.MQTT_ALARM_CODES["TELEMETRIA_NO_VALIDADA"]
        if any(term in text for term in ("sin comunicación", "rs485", "modbus")):
            return config.MQTT_ALARM_CODES["FALLA_COMUNICACION_MODBUS"]
        if any(term in text for term in ("vfd", "variador", "subtensión", "estado/alarma")):
            return config.MQTT_ALARM_CODES["FALLA_VARIADOR"]
        if "variable" in text and any(
            term in text for term in ("crítica", "ausente", "inválida", "vencida")
        ):
            return config.MQTT_ALARM_CODES["VARIABLE_CRITICA_INVALIDA"]
        if any(term in text for term in ("interlock", "enclavamiento", "puerta abierta")):
            return config.MQTT_ALARM_CODES["ENCLAVAMIENTO_SEGURIDAD"]
        if any(term in text for term in ("precheck", "autodiagnóstico")):
            return config.MQTT_ALARM_CODES["FALLA_PRECHECK"]
        if any(term in text for term in ("emergencia", "parada solicitada")):
            return config.MQTT_ALARM_CODES["PARADA_EMERGENCIA"]
        if any(term in text for term in ("falla de proceso", "falló", "fallo en")):
            return config.MQTT_ALARM_CODES["FALLA_PROCESO"]
        if severity == "ALTA":
            return config.MQTT_ALARM_CODES["ALARMA_NO_CLASIFICADA"]
        return config.MQTT_ALARM_CODES["AVISO_NO_CRITICO"]

    def _publish_mqtt_telemetry(self):
        try:
            self.mqtt_bridge.publicar_telemetria(
                self._mqtt_telemetry_snapshot()
            )
        except (TypeError, ValueError, RuntimeError):
            logging.exception("No se pudo preparar la telemetría MQTT.")

    def _start_csv_lote(self, lote_name="lote"):
        try:
            path = self._csv_logger.start(lote_name)
            self._record_history("CSV", f"Lote iniciado: {path}")
            self._log_csv_snapshot()
        except (OSError, RuntimeError, ValueError) as exc:
            logging.exception("No se pudo iniciar el CSV.")
            QMessageBox.warning(
                self,
                "Registro CSV",
                f"No se pudo crear el archivo del lote: {exc}",
            )

    def _log_csv_snapshot(self):
        if self._csv_logger.path is None:
            return
        snapshot = self._mqtt_telemetry_snapshot()
        tambor = self.vfd_telemetry[config.SLAVE_ID_TAMBOR]
        ventilador = self.vfd_telemetry[config.SLAVE_ID_VENTILADOR]
        relay_mask = snapshot.get("reles_mask")
        row = {
            "timestamp_iso": snapshot.get("timestamp"),
            "etapa": snapshot.get("estado"),
            "temp_prod_c": snapshot.get("temp_prod"),
            "temp_gas_c": snapshot.get("temp_gas"),
            "temp_enf1_c": snapshot.get("temp_enf1"),
            "temp_enf2_c": snapshot.get("temp_enf2"),
            "rotronic1_temp_c": snapshot.get("rotronic1_temp_c"),
            "rotronic1_hr_pct": snapshot.get("rotronic1_hr_pct"),
            "rotronic2_temp_c": snapshot.get("rotronic2_temp_c"),
            "rotronic2_hr_pct": snapshot.get("rotronic2_hr_pct"),
            "oxigeno_pct": snapshot.get("oxigeno_pct"),
            "vacio_manual_ok": getattr(
                self.worker,
                "_vacuum_manual_confirmed",
                False,
            ),
            "freq_m1_hz": tambor.get("freq_hz"),
            "curr_m1_a": tambor.get("current_a"),
            "freq_m2_hz": ventilador.get("freq_hz"),
            "curr_m2_a": ventilador.get("current_a"),
            "reles_mask_hex": (
                f"0x{relay_mask:04X}" if isinstance(relay_mask, int) else None
            ),
            "estop_activo": getattr(
                getattr(self.worker, "safety_inputs", None),
                "estop_activo",
                lambda: False,
            )(),
            "alarma": snapshot.get("alarma_texto"),
        }
        self._csv_logger.log(row)

    @staticmethod
    def _frequency_to_rpm(freq_hz):
        if freq_hz is None:
            return None
        return (120 * freq_hz / 4) * (1 - 0.03)

    @staticmethod
    def _vfd_status_text(telemetry):
        status = telemetry.get("status")
        if not telemetry.get("online", False):
            return "Sin comunicación"
        if status == 0x2900:
            return "LU - subtensión"
        if status not in (0, None):
            return f"Estado/alarma 0x{status:04X}; revisar"
        return "Sin alarma"

    def _telemetry_complete(self, telemetry):
        self.vfd_telemetry = telemetry
        if self.vfd.simulation_only:
            self._actualizar_estado_conexion("SIMULACIÓN", conectado=False)
        elif not all(item.get("online") for item in telemetry.values()):
            errors = "; ".join(
                item.get("error") or "respuesta incompleta"
                for item in telemetry.values()
                if not item.get("online")
            )
            self._actualizar_estado_conexion(errors, conectado=False)
        else:
            self._actualizar_estado_conexion(self.vfd.port, conectado=True)

    def _telemetry_finished(self):
        self._telemetry_worker = None

    def _extra_sensor_complete(self, telemetry):
        self.extra_sensor_telemetry = telemetry
        oxygen = telemetry.get("oxigeno_pct")
        if isinstance(oxygen, (int, float)):
            self.process_measurements.update(
                {"oxigeno_pct": oxygen}
            )
        rotronic1 = telemetry.get("rotronic1") or {}
        rotronic2 = telemetry.get("rotronic2") or {}
        measurements = {}
        if isinstance(rotronic1.get("temperature_c"), (int, float)):
            measurements["rotronic1_temp_c"] = rotronic1["temperature_c"]
        if isinstance(rotronic1.get("humidity_pct"), (int, float)):
            measurements["rotronic1_hr_pct"] = rotronic1["humidity_pct"]
        if isinstance(rotronic2.get("temperature_c"), (int, float)):
            measurements["rotronic2_temp_c"] = rotronic2["temperature_c"]
        if isinstance(rotronic2.get("humidity_pct"), (int, float)):
            measurements["rotronic2_hr_pct"] = rotronic2["humidity_pct"]
        if measurements:
            self.process_measurements.update(measurements)

    def _extra_sensor_finished(self):
        self._extra_sensor_worker = None

    def exportar_csv_tactil(self):
        keypad = AlphaKeypadDialog(
            "Nombre del lote para exportar",
            "lote_actual",
            parent=self,
        )
        if keypad.exec() != QDialog.Accepted:
            return
        lote_name = keypad.obtener_texto().strip()
        if not lote_name:
            QMessageBox.warning(
                self,
                "Exportación CSV",
                "Ingrese un nombre válido para el lote.",
            )
            return
        if self._csv_logger.path is None:
            self._start_csv_lote(lote_name)
        destination, error = self._csv_logger.export_to_usb()
        if destination:
            QMessageBox.information(
                self,
                "Exportación CSV",
                f"CSV copiado y sincronizado:\n{destination}",
            )
        else:
            QMessageBox.warning(
                self,
                "Exportación CSV",
                error,
            )

    def abrir_ventana_variables(self):
        if self.variables_window is None:
            self.variables_window = VariablesWindow(self.obtener_variables_sistema, self)
        self.variables_window.show()
        self.variables_window.raise_()
        self.variables_window.activateWindow()

    def abrir_ventana_alarmas(self):
        if self.alarm_window is None:
            self.alarm_window = AlarmWindow(
                lambda: self._alarm_records,
                self.reconocer_alarma,
                self,
            )
        self.alarm_window.refresh()
        self.alarm_window.show()
        self.alarm_window.raise_()
        self.alarm_window.activateWindow()

    def abrir_ventana_historicos(self):
        if self.history_window is None:
            self.history_window = HistoryWindow(lambda: self._history_records, self)
        self.history_window.refresh()
        self.history_window.show()
        self.history_window.raise_()
        self.history_window.activateWindow()

    def abrir_modo_pruebas(self):
        if self.test_mode_window is not None and self.test_mode_window.isVisible():
            self.test_mode_window.raise_()
            self.test_mode_window.activateWindow()
            return
        if self.worker.isRunning():
            QMessageBox.warning(
                self,
                "Proceso en ejecución",
                "Detén primero la secuencia antes de habilitar S/S para PRUEBAS.",
            )
            return
        if (
            self._prepare_relay_test_worker is not None
            and self._prepare_relay_test_worker.isRunning()
        ):
            return
        try:
            self.hardware_outputs.habilitar_ss(False)
        except (OSError, RuntimeError, ValueError) as exc:
            logging.exception("No se pudo deshabilitar S/S antes de PRUEBAS.")
            QMessageBox.critical(
                self,
                "Error de seguridad GPIO",
                f"No se pudo deshabilitar S/S en BCM "
                f"{config.GPIO_SS_ENABLE}: {exc}",
            )
            return

        self.lbl_estado_proceso.setText("●  PREPARANDO SALIDAS")
        self._prepare_relay_test_worker = _PrepareRelayTestWorker(
            self.hardware_outputs,
            self,
        )
        self._prepare_relay_test_worker.completed.connect(
            self._relay_test_prepared
        )
        self._prepare_relay_test_worker.finished.connect(
            self._prepare_relay_test_finished
        )
        self._prepare_relay_test_worker.start()

    def _relay_test_prepared(self, success, error):
        if not success:
            self.lbl_estado_proceso.setText("●  SALIDAS DESHABILITADAS")
            QMessageBox.critical(
                self,
                "Error de seguridad I2C",
                f"No se pudo preparar el PCF8575/S/S para PRUEBAS: {error}",
            )
            return
        if self.test_mode_window is None:
            self.test_mode_window = TestModeWindow(self)
            self.test_mode_window.finished.connect(self._relay_test_closed)
        mode = (
            "PRUEBAS — SIMULACIÓN"
            if self.hardware_outputs.simulation_only
            else "PRUEBAS — S/S DESHABILITADA"
        )
        self.lbl_estado_proceso.setText(f"●  {mode}")
        self.test_mode_window.show()
        self.test_mode_window.raise_()
        self.test_mode_window.activateWindow()

    def _prepare_relay_test_finished(self):
        self._prepare_relay_test_worker = None

    def _relay_test_closed(self, _result):
        self.lbl_estado_proceso.setText("●  REPOSO")
        self._request_safe_shutdown()

    @staticmethod
    def _event_timestamp():
        return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")

    def _record_history(self, event_type, detail, state=None):
        current_state = state
        if current_state is None:
            current_state = getattr(self.worker.estado_actual, "name", "DESCONOCIDO")
        self._history_records.append({
            "timestamp": self._event_timestamp(),
            "type": event_type,
            "state": str(current_state),
            "detail": str(detail),
        })
        if self.history_window is not None:
            self.history_window.refresh()

    def registrar_estado_proceso(self, state_text):
        if state_text != self._last_recorded_state:
            self._record_history("Estado", state_text, state_text)
            self._last_recorded_state = state_text
            self._log_csv_snapshot()
        if any(
            term in state_text.lower()
            for term in ("emergencia", "abortado", "falla", "fallo")
        ):
            self._request_safe_shutdown()
        self.actualizar_estado_barra(state_text)

    def registrar_alerta(self, message):
        state = getattr(self.worker.estado_actual, "name", "DESCONOCIDO")
        severity = (
            "ALTA"
            if any(
                term in message.lower()
                for term in ("fall", "emergencia", "interlock", "enclavamiento")
            )
            else "AVISO"
        )
        if severity == "ALTA":
            self._request_safe_shutdown()
        record = {
            "id": self._next_alarm_id,
            "timestamp": self._event_timestamp(),
            "severity": severity,
            "state": state,
            "message": str(message),
            "mqtt_code": self._mqtt_alarm_code(message, severity),
            "acknowledged": False,
        }
        self._next_alarm_id += 1
        self._alarm_records.append(record)
        self._record_history("Alarma" if severity == "ALTA" else "Aviso", message, state)
        if self.alarm_window is not None:
            self.alarm_window.refresh()

    def reconocer_alarma(self, alarm_id):
        for record in self._alarm_records:
            if record["id"] == alarm_id:
                record["acknowledged"] = True
                self._record_history(
                    "Reconocimiento",
                    f"Alarma reconocida: {record['message']}",
                    record["state"],
                )
                if self.alarm_window is not None:
                    self.alarm_window.refresh()
                return

    def obtener_variables_sistema(self):
        """Prepara una instantánea de las variables disponibles sin leer hardware."""
        rows = [
            ("Sistema", "Aplicación", config.APP_NAME, ""),
            ("Sistema", "Versión", config.APP_VERSION, ""),
            ("Sistema", "MQTT", self._mqtt_status, ""),
            ("Sistema", "Último comando MQTT", self._last_remote_command, ""),
            ("Sistema", "Actualización HMI", config.REFRESH_TIME, "ms"),
            ("Proceso", "Estado", self.lbl_estado_proceso.text().removeprefix("Estado: "), ""),
            ("Proceso", "En ejecución", self.worker.ejecutando, ""),
            ("Proceso", "Último valor confirmado", self.worker.valor_confirmado, ""),
            ("Modbus", "Puerto", getattr(self.vfd, "port", config.RS485_PORT), ""),
            ("Modbus", "Conectado", self.vfd.instrument is not None, ""),
            ("Modbus", "IDs VFD", f"{config.SLAVE_ID_TAMBOR}, {config.SLAVE_ID_VENTILADOR}", ""),
            ("Modbus", "Velocidad serial", config.BAUDRATE, "baud"),
            ("Modbus", "Trama", f"8{config.RS485_PARITY}{config.RS485_STOPBITS}", ""),
            ("Modbus", "RS485 VFD físico habilitado", config.ENABLE_REAL_RS485_VFD, ""),
            ("Modbus", "RS485 DAQ físico habilitado", config.ENABLE_REAL_RS485_DAQ, ""),
            ("I2C", "Salidas físicas habilitadas", config.ENABLE_REAL_I2C_GPIO, ""),
        ]
        rows.extend(self._remote_command_variable_rows())

        for slave_id, name in (
            (config.SLAVE_ID_TAMBOR, "Tambor"),
            (config.SLAVE_ID_VENTILADOR, "Ventilador"),
        ):
            telemetry = self.vfd_telemetry[slave_id]
            rows.extend([
                (f"VFD {name} / ID {slave_id}", "En línea", telemetry.get("online"), ""),
                (f"VFD {name} / ID {slave_id}", "Frecuencia", telemetry.get("freq_hz"), "Hz"),
                (f"VFD {name} / ID {slave_id}", "Corriente", telemetry.get("current_a"), "A"),
                (f"VFD {name} / ID {slave_id}", "Bus DC", telemetry.get("dc_bus_v"), "V"),
                (f"VFD {name} / ID {slave_id}", "Estado/alarma", telemetry.get("status"), ""),
                (f"VFD {name} / ID {slave_id}", "Diagnóstico", self._vfd_status_text(telemetry), ""),
                (f"VFD {name} / ID {slave_id}", "Modo simulado", telemetry.get("simulado"), ""),
            ])
            if telemetry.get("error"):
                rows.append((f"VFD {name} / ID {slave_id}", "Error", telemetry["error"], ""))

        rows.extend([
            ("Variador / tambor", "RPM estimadas", self._frequency_to_rpm(
                self.vfd_telemetry[config.SLAVE_ID_TAMBOR].get("freq_hz")
            ), "RPM"),
            ("Variador", "Sentido", self.vfd.sentido_actual, ""),
            ("Proceso", "Pulsos ópticos", self.worker.sensor_optico.obtener_vueltas(), "rev"),
            ("Proceso", "Puerta cerrada", self.worker.sensor_puerta.esta_cerrada(), ""),
        ])

        for sensor_id, sensor in self.process.sensores.items():
            rows.append((
                "Sensores / proceso",
                f"{sensor_id} ({sensor['nombre']})",
                sensor.get("valor"),
                sensor.get("unidad", ""),
            ))

        sensor_puerta_disponible = self.worker.sensor_puerta.sensor is not None
        rows.extend([
            ("GPIO", "Sensor óptico / GPIO", config.SENSOR_GPIO, "BCM"),
            ("GPIO", "Pulsos ópticos", self.worker.sensor_optico.obtener_vueltas(), "pulsos"),
            ("GPIO", "Sensor inductivo / GPIO", config.SENSOR_INDUCTIVO_GPIO, "BCM"),
            (
                "GPIO",
                "Puerta cerrada",
                self.worker.sensor_puerta.esta_cerrada() if sensor_puerta_disponible else None,
                "",
            ),
            ("GPIO", "Sensor inductivo inicializado", sensor_puerta_disponible, ""),
            ("GPIO", "Sensor óptico inicializado", self.worker.sensor_optico.sensor is not None, ""),
            ("I2C", "Bus", config.I2C_BUS_ID, ""),
            ("I2C", "Dirección PCF8575", f"0x{config.PCF8575_I2C_ADDR:02X}", ""),
            (
                "I2C",
                "PCF8575 físico inicializado",
                not self.hardware_outputs.simulation_only,
                "",
            ),
            ("GPIO", "Habilitación S/S", config.GPIO_SS_ENABLE, "BCM"),
            ("GPIO", "S/S habilitada", self.hardware_outputs.ss_enabled, ""),
        ])

        output_mask = self.worker.outputs.state_mask
        for nombre in sorted(name for name in vars(config) if name.startswith("CH_")):
            canal = getattr(config, nombre)
            bit_high = bool(output_mask & (1 << canal))
            activo = (
                not bit_high
                if config.PCF8575_RELAY_ACTIVE_LOW
                else bit_high
            )
            rows.append(("Relés / PCF8575", nombre, activo, f"canal {canal}"))

        nombres_registros = (
            name for name in vars(config)
            if name.startswith("REG_") or (name.startswith("P") and name[1:].isdigit())
        )
        for nombre in sorted(nombres_registros):
            valor = getattr(config, nombre)
            if isinstance(valor, int):
                rows.append(("Registros Modbus", nombre, valor, "registro"))

        return rows

    def _remote_command_variable_rows(self):
        rows = [
            ("MQTT RX", "Modo de operación", self.operation_mode, ""),
            ("MQTT RX", "Topic de recepción", config.MQTT_COMMAND_TOPIC, ""),
            ("MQTT RX", "Último comando", self._last_remote_command, ""),
        ]
        for index, record in enumerate(
            reversed(self._remote_command_records),
            start=1,
        ):
            group = f"MQTT RX #{index}"
            rows.extend([
                (group, "Hora", record["timestamp"], ""),
                (group, "Topic", record["topic"], ""),
                (group, "Comando", record["command"], ""),
                (group, "Variable", record["variable"], ""),
                (group, "Valor / detalle", record["value"], ""),
                (group, "Bit de relé", record["bit"], ""),
                (group, "Resultado", record["result"], ""),
            ])
        return rows

    def iniciar_proceso_secado(self):
        if not self.worker.isRunning():
            if (
                self._prepare_relay_test_worker is not None
                and self._prepare_relay_test_worker.isRunning()
            ) or (
                self.test_mode_window is not None
                and self.test_mode_window.isVisible()
            ):
                QMessageBox.warning(
                    self,
                    "Pruebas activas",
                    "Cierra PRUEBAS antes de iniciar la secuencia de proceso.",
                )
                return
            if self.operation_mode == config.MODO_OPERACION_PRUEBAS:
                self._send_mqtt_test_message()
                return
            if self.operation_mode != config.MODO_OPERACION_REAL:
                QMessageBox.warning(
                    self,
                    "Modo no válido",
                    f"Modo de operación desconocido: {self.operation_mode}",
                )
                return
            self._record_history("Operación", "Inicio de proceso solicitado")
            self._start_csv_lote("lote_actual")
            self.worker.start()

    def _send_mqtt_test_message(self):
        payload = self._mqtt_telemetry_snapshot()
        simulated_values = {
            "temp_prod": -12.4,
            "temp_gas": -5.1,
            "temp_enf1": -22.0,
            "temp_enf2": -18.5,
            "presion_mbar": 1012.5,
            "oxigeno_pct": 0.85,
            "humedad_hr": 24.0,
            "freq_m1_hz": 12.0,
            "freq_m2_hz": 35.0,
            "sp_presion_mbar": 6.11,
            "sp_temp_gas": -5.0,
            "sp_humedad_hr": 15.0,
            "sp_oxigeno_pct": 1.12,
            "sp_freq_m1_hz": 12.0,
            "sp_freq_m2_hz": 35.0,
        }
        payload.update(simulated_values)
        quality = payload.setdefault("calidad", {})
        quality.update({name: "simulado" for name in simulated_values})
        payload.update(
            {
                "id_prueba": uuid.uuid4().hex,
                "tipo_mensaje": "PRUEBA_MQTT_NUMERICA",
                "prueba": True,
                "modo": config.MQTT_MODE_CODES[config.MODO_OPERACION_PRUEBAS],
                "modo_texto": config.MODO_OPERACION_PRUEBAS,
                "estado": int(config.EstadoLiofilizadora.IDLE),
                "estado_texto": "PRUEBA_MQTT",
                "alarma": config.MQTT_ALARM_CODES["PRUEBA_MQTT"],
                "alarma_texto": "PRUEBA_NUMERICA - NO ES DATO DE PLANTA",
                "n_variables_validas": 9,
            }
        )
        try:
            accepted = self.mqtt_bridge.publicar_telemetria(payload)
        except (TypeError, ValueError, RuntimeError) as exc:
            logging.exception("Falló la publicación de prueba MQTT.")
            QMessageBox.warning(
                self,
                "Prueba MQTT",
                f"No se pudo preparar el mensaje de prueba: {exc}",
            )
            self._record_history("MQTT", "Falló la preparación del mensaje de prueba")
            return

        if accepted:
            QMessageBox.information(
                self,
                "Prueba MQTT",
                "El cliente MQTT aceptó la publicación con valores "
                "numéricos simulados en "
                f"{config.MQTT_TELEMETRY_TOPIC}.\n\n"
                "Esto confirma que se encoló para envío, no que el servidor "
                "ya la haya recibido. Verifica el topic en el servidor. "
                "El mensaje lleva la marca PRUEBA_MQTT_NUMERICA.",
            )
            self._record_history(
                "MQTT",
                "Publicación de prueba aceptada por el cliente MQTT",
            )
        else:
            QMessageBox.warning(
                self,
                "Prueba MQTT no enviada",
                "El cliente MQTT no está conectado o rechazó la publicación.\n"
                f"Estado: {self._mqtt_status}",
            )
            self._record_history("MQTT", "Publicación de prueba no aceptada")

    def actualizar_mediciones_proceso(self, measurements):
        """Publica una muestra física validada para el precheck y MQTT."""
        self.process_measurements.update(measurements)

    def detener_proceso(self):
        if self.worker.isRunning():
            self._record_history("Operación", "Parada solicitada por el operador")
            self.worker.detener()
        self._request_safe_shutdown()

    def actualizar_estado_barra(self, texto_estado):
        estado = texto_estado.removeprefix("ETAPA: ").strip()
        self.lbl_estado_proceso.setText(f"●  {estado}")
        if "EMERGENCIA" in estado or "ABORTADO" in estado or "FALLA" in estado:
            self.lbl_estado_proceso.setStyleSheet(
                status_label_style("#FECACA", "#7F1D1D", "#EF4444")
                + " font-size: 13px;"
            )
        elif "FINALIZADO" in estado:
            self.lbl_estado_proceso.setStyleSheet(
                status_label_style("#A7F3D0", "#064E3B", "#059669")
                + " font-size: 13px;"
            )
        else:
            self.lbl_estado_proceso.setStyleSheet(
                status_label_style(WARNING, WARNING_BG, "#B45309")
                + " font-size: 13px;"
            )

    def mostrar_confirmacion_vacio(self, solicitar):
        if not solicitar:
            return
        respuesta = QMessageBox.question(
            self,
            "Confirmación de vacío",
            "Confirma que el vacío se alcanzó manualmente y que es seguro "
            "ejecutar Anti-Suckback.",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if respuesta == QMessageBox.Yes:
            self._record_history(
                "Operación",
                "Vacío confirmado manualmente por el operador",
            )
            self.worker.confirmar_vacio_alcanzado(True)
        else:
            self._record_history(
                "Operación",
                "Confirmación manual de vacío cancelada",
            )
            self.worker.confirmar_vacio_alcanzado(False)

    def rearmar_emergencia(self):
        safety_inputs = getattr(self.worker, "safety_inputs", None)
        if safety_inputs is None or safety_inputs.estop_activo():
            QMessageBox.warning(
                self,
                "Emergencia activa",
                "El rearme solo es posible cuando el GPIO 17 vuelve a LOW "
                "(contacto NC cerrado).",
            )
            return
        if self.worker.isRunning():
            QMessageBox.warning(
                self,
                "Proceso activo",
                "Detén el proceso antes de realizar el rearme manual.",
            )
            return
        self._record_history("Seguridad", "Rearme manual confirmado")
        self.lbl_estado_proceso.setText("●  REPOSO")

    def mostrar_popup_etapa(self, etapa, parametro, valor, unidad):
        dialog = EtapaConfirmDialog(etapa, parametro, valor, unidad, parent=self)
        if dialog.exec() == QDialog.Accepted:
            confirmed_value = dialog.obtener_valor()
            self._record_history(
                "Confirmación",
                f"{etapa}: {parametro} = {confirmed_value:g} {unidad}".strip(),
            )
            self.worker.recibir_respuesta_usuario(True, confirmed_value)
        else:
            self._record_history("Operación", f"Etapa cancelada por el operador: {etapa}")
            self.worker.detener()
            self.worker.recibir_respuesta_usuario(False, 0.0)

    def alternar_pantalla_completa(self):
        """Alterna entre ventana normal y pantalla completa para la demostración."""
        if self.isFullScreen():
            self.showNormal()
            self.setFixedSize(config.WINDOW_WIDTH, config.WINDOW_HEIGHT)
        else:
            self.showFullScreen()

    def closeEvent(self, event):
        if self.test_mode_window is not None and self.test_mode_window.isVisible():
            self.test_mode_window.close()
            if self.test_mode_window.isVisible():
                event.ignore()
                return

        if self._shutdown_complete:
            event.accept()
            return

        event.ignore()
        self._close_requested = True
        self.timer.stop()
        self.mqtt_timer.stop()
        self._csv_timer.stop()
        self._csv_logger.close()
        self._request_safe_shutdown(close_after=True)

    def _request_safe_shutdown(self, close_after=False):
        if self.worker.isRunning() and not self.worker._stop_requested:
            self.worker.detener()
        try:
            self.hardware_outputs.habilitar_ss(False)
        except (OSError, RuntimeError, ValueError) as exc:
            logging.exception("No se pudo cortar S/S en BCM %s.", config.GPIO_SS_ENABLE)
            QMessageBox.critical(
                self,
                "Error de seguridad GPIO",
                f"No se pudo confirmar S/S deshabilitada en BCM "
                f"{config.GPIO_SS_ENABLE}: {exc}",
            )

        if close_after:
            self._close_requested = True

        if self._safety_worker is not None and self._safety_worker.isRunning():
            return

        self._safety_worker = _PCF8575SafetyWorker(
            self.hardware_outputs,
            self.vfd,
            self.worker,
            close_after=close_after,
            parent=self,
        )
        self._safety_worker.completed.connect(self._safety_operation_completed)
        self._safety_worker.finished.connect(self._safety_worker_finished)
        self._safety_worker.start()

    def _safety_operation_completed(self, success, error):
        if not success:
            logging.error("Falló la operación segura del PCF8575: %s", error)
            QMessageBox.critical(
                self,
                "Error de seguridad I2C",
                f"No se pudo confirmar PCF8575 en estado seguro: {error}",
            )

    def _safety_worker_finished(self):
        worker = self._safety_worker
        self._safety_worker = None
        if worker is not None and worker.close_after:
            self._shutdown_complete = True
            self._wait_for_workers_before_close()
            return
        if self._close_requested:
            self._request_safe_shutdown(close_after=True)

    def _wait_for_workers_before_close(self):
        if self._mqtt_stop_worker is None:
            self._mqtt_stop_worker = _MqttStopWorker(self.mqtt_bridge, self)
            self._mqtt_stop_worker.start()

        active_workers = (
            self.worker,
            self._prepare_relay_test_worker,
            self._connection_worker,
            self._telemetry_worker,
            self._extra_sensor_worker,
            self._vfd_operation_worker,
            self._mqtt_stop_worker,
        )
        if any(worker is not None and worker.isRunning() for worker in active_workers):
            QTimer.singleShot(50, self._wait_for_workers_before_close)
            return
        self.close()
