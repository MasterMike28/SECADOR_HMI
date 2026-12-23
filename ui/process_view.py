# -*- coding: utf-8 -*-
import os
from PySide6.QtWidgets import QWidget
from PySide6.QtGui import QPainter, QPixmap, QFont, QColor, QPen
from PySide6.QtCore import Qt, QRect, Signal, QPoint, QPropertyAnimation
from ui.theme import (
    ERROR,
    SUCCESS,
    WINDOW,
)

class FlowArrowWidget(QWidget):
    def __init__(self, color_str, parent=None):
        super().__init__(parent)
        self.setFixedSize(16, 16)
        self.color = QColor(color_str)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(self.color)
        points = [QPoint(0, 4), QPoint(16, 8), QPoint(0, 12)]
        painter.drawPolygon(points)


class ProcessView(QWidget):
    motorClicked = Signal()
    setPointRequested = Signal(str, str, float) 

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(320) 
        
        self.vfd_data = {"freq_real": 0.0, "rpm_real": 0, "current": 0, "alarm": 0, "status": 0}
        
        # --- NUEVOS INDICADORES DE SENSORES FÍSICOS AGREGADOS ---
        self.sensores = {
            "P_VALV_01_OUT": {"nombre": "PE 01", "valor": 1013.0, "unidad": "Pa", "color": "#00FFFF", "pos": (0.90, 0.24)},
            "T_VALV_01_OUT": {"nombre": "HE 01", "valor": 50.5, "unidad": "%RH", "color": "#FFD700", "pos": (0.65, 0.48)},
            "T_PROD_OUT":    {"nombre": "TE 08", "valor": 25.0, "unidad": "°C", "color": "#FFC000", "pos": (0.08, 0.46)},
            "M1_HZ":         {"nombre": "M1 Freq", "valor": 0.0, "unidad": "Hz", "color": "#00BFFF", "pos": (0.09, 0.08)},
            "M1_RPM":        {"nombre": "M1 Vel", "valor": 0.0, "unidad": "RPM", "color": "#00BFFF", "pos": (0.09, 0.18)},
            "M1_AMP":        {"nombre": "M1 Corr", "valor": 0.0, "unidad": "A", "color": "#00BFFF", "pos": (0.09, 0.28)},
            "OPTICO_REV":    {"nombre": "VUELTAS", "valor": 0, "unidad": "rev", "color": "#FF00FF", "pos": (0.09, 0.72)},
            "PUERTA":        {"nombre": "PUERTA", "valor": "CERRADA", "unidad": "", "color": "#00FF00", "pos": (0.09, 0.82)},
            "M2_RPM":        {"nombre": "M2 Vel", "valor": 0.0, "unidad": "RPM", "color": "#FFFFFF", "pos": (0.90, 0.08)},
            "M2_HZ":         {"nombre": "M2 Freq", "valor": 0.0, "unidad": "Hz", "color": "#FFFFFF", "pos": (0.90, 0.17)},
            "M2_AMP":        {"nombre": "M2 Corr", "valor": 0.0, "unidad": "A", "color": "#FFFFFF", "pos": (0.90, 0.26)},
            "T_COND_01_OUT": {"nombre": "TT 01", "valor": 5.0, "unidad": "°C", "color": "#00FF00", "pos": (0.36, 0.57)},
            "P_COND_01_OUT": {"nombre": "PT 01", "valor": 10.5, "unidad": "bar", "color": "#00FFFF", "pos": (0.90, 0.52)},
            "T_COND_02_OUT": {"nombre": "TT 03", "valor": -20.0, "unidad": "°C", "color": "#00FF00", "pos": (0.34, 0.88)},
            "H_COND_02_OUT": {"nombre": "HT 01", "valor": 10.0, "unidad": "%RH", "color": "#FFD700", "pos": (0.51, 0.88)},
            "P_PUMP_IN":     {"nombre": "PT 02", "valor": 1013.0, "unidad": "Pa", "color": "#00FFFF", "pos": (0.11, 0.63)},
            "O2_NIVEL_PUMP": {"nombre": "AE 01", "valor": 20.9, "unidad": "%", "color": "#FFFF00", "pos": (0.90, 0.69)},
            "T_HEATER_OUT":  {"nombre": "TT 07", "valor": 45.0, "unidad": "°C", "color": "#00FF00", "pos": (0.80, 0.88)},
        }
        
        self.actuadores = {
            "M1_CAMARA": {"nombre": "M1 Tambor", "pos": (0.30, 0.53), "estado": False},
            "M2_VENT":   {"nombre": "M2 Vent.",  "pos": (0.70, 0.03), "estado": False},
            "BOMBA_VAC": {"nombre": "Bomba Vac", "pos": (0.81, 0.69), "estado": False},
            "HEATER":    {"nombre": "Heater",    "pos": (0.55, 0.68), "estado": False},
        }

        self.sensor_hitboxes = {}
        self.sensor_presionado = None
        self._sensor_layout_cache = None

        self.image_path = os.path.join("resources", "hmi_background2.png")
        if os.path.exists(self.image_path):
            self.background_pixmap = QPixmap(self.image_path)
        else:
            self.background_pixmap = None

        self.flechas = []
        self.timer_blink = 0 
        self.frame_giro = 0 
        self.flow_active = False

        self.crear_flecha((0.78, 0.42), (0.25, 0.42), "#00BFFF", 2500)
        self.crear_flecha((0.70, 0.76), (0.70, 0.28), "#FF0000", 2000)
        self.crear_flecha((0.38, 0.80), (0.38, 0.94), "#FFFF00", 2000)

    def crear_flecha(self, start_ratio, end_ratio, color, duracion_ms):
        arrow = FlowArrowWidget(color, self)
        arrow.hide()
        anim = QPropertyAnimation(arrow, b"pos")
        anim.setDuration(duracion_ms)
        anim.setLoopCount(-1)
        self.flechas.append((arrow, anim, start_ratio, end_ratio))

    def _image_rect(self):
        return self.rect()

    def _motor_hitbox(self):
        image_rect = self._image_rect()
        return QRect(
            image_rect.x() + int(image_rect.width() * 0.43),
            image_rect.y() + int(image_rect.height() * 0.27),
            int(image_rect.width() * 0.27),
            int(image_rect.height() * 0.38),
        )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sensor_layout_cache = None
        image_rect = self._image_rect()
        for arrow, anim, start_ratio, end_ratio in self.flechas:
            was_running = anim.state() == QPropertyAnimation.Running
            if was_running:
                anim.stop()
            start = QPoint(
                image_rect.x() + int(image_rect.width() * start_ratio[0]),
                image_rect.y() + int(image_rect.height() * start_ratio[1]),
            )
            end = QPoint(
                image_rect.x() + int(image_rect.width() * end_ratio[0]),
                image_rect.y() + int(image_rect.height() * end_ratio[1]),
            )
            anim.setStartValue(start)
            anim.setEndValue(end)
            if was_running and self.flow_active:
                anim.start()

    def update_telemetry(self, data):
        self.vfd_data = data
        self.timer_blink = (self.timer_blink + 1) % 2 
        self.frame_giro = (self.frame_giro + 1) % 4 

        for sensor_id, key, digits in (
            ("M1_HZ", "freq_real", 1),
            ("M1_RPM", "rpm_real", 0),
            ("M1_AMP", "current", 1),
        ):
            value = data.get(key)
            self.sensores[sensor_id]["valor"] = (
                round(value, digits) if value is not None else "--"
            )
        if "M2_HZ" in self.sensores:
            frequency = data.get("m2_freq_hz")
            self.sensores["M2_HZ"]["valor"] = (
                round(frequency, 1) if frequency is not None else "--"
            )
        if "M2_AMP" in self.sensores:
            current = data.get("m2_current_a")
            self.sensores["M2_AMP"]["valor"] = (
                round(current, 1) if current is not None else "--"
            )
        if "M2_RPM" in self.sensores:
            frequency = data.get("m2_freq_hz")
            self.sensores["M2_RPM"]["valor"] = (
                round((120 * frequency / 4) * 0.97, 0)
                if frequency is not None
                else "--"
            )
        
        # Actualizamos los sensores físicos en la UI
        if "OPTICO_REV" in self.sensores: 
            self.sensores["OPTICO_REV"]["valor"] = data.get("vueltas", 0)
            
        if "PUERTA" in self.sensores:
            estado_puerta = "CERRADA" if data.get("puerta_cerrada", True) else "ABIERTA"
            self.sensores["PUERTA"]["valor"] = estado_puerta
            self.sensores["PUERTA"]["color"] = (
                SUCCESS if estado_puerta == "CERRADA" else ERROR
            )
        if "P_VALV_01_OUT" in self.sensores:
            vacuum_status = data.get("vacuum_status")
            if vacuum_status:
                self.sensores["P_VALV_01_OUT"]["valor"] = vacuum_status
                self.sensores["P_VALV_01_OUT"]["unidad"] = ""
                self.sensores["P_VALV_01_OUT"]["color"] = (
                    SUCCESS
                    if vacuum_status in ("OK", "CONFIRMADO")
                    else "#FBBF24"
                )

        motor_en_marcha = (self.vfd_data.get("freq_real") or 0) > 0.5
        ventilador_en_marcha = (self.vfd_data.get("m2_freq_hz") or 0) > 0.5
        self.actuadores["M1_CAMARA"]["estado"] = motor_en_marcha
        self.actuadores["M2_VENT"]["estado"] = ventilador_en_marcha
        self.actuadores["BOMBA_VAC"]["estado"] = bool(
            self.vfd_data.get("vacuum_pump_on", False)
        )

        self.flow_active = motor_en_marcha
        if motor_en_marcha:
            for arrow, anim, _, _ in self.flechas:
                if not arrow.isVisible(): arrow.show(); anim.start()
        else:
            for arrow, anim, _, _ in self.flechas:
                if arrow.isVisible(): arrow.hide(); anim.stop()
                    
        self.update() 

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.fillRect(self.rect(), QColor(WINDOW))

        image_rect = self._image_rect()
        if self.background_pixmap:
            painter.drawPixmap(image_rect, self.background_pixmap)

        if self.vfd_data.get("alarm", 0) != 0 or self.vfd_data.get("m2_status") not in (0, None):
            painter.setFont(QFont("DejaVu Sans", 9, QFont.Bold))
            rect_alarma = QRect(image_rect.x() + 4, image_rect.y() + 5, image_rect.width() - 8, 25)
            if self.timer_blink == 0:
                painter.setBrush(QColor("#D32F2F"))
                painter.setPen(Qt.NoPen)
                painter.drawRect(rect_alarma)
                painter.setPen(QPen(Qt.white))
                painter.drawText(
                    rect_alarma,
                    Qt.AlignCenter,
                    f"VFD: {self.vfd_data.get('alarm_text', self.vfd_data.get('status_text', 'revisar estado'))}",
                )
            else:
                painter.setBrush(QColor(WINDOW))
                painter.setPen(QPen(QColor("#D32F2F"), 2))
                painter.drawRect(rect_alarma)
                painter.setPen(QPen(QColor("#FCA5A5")))
                painter.drawText(
                    rect_alarma,
                    Qt.AlignCenter,
                    f"VFD M2: {self.vfd_data.get('m2_status_text', 'revisar estado')}",
                )

        self.sensor_hitboxes.clear()
        self._draw_floating_sensors(painter)
        self._draw_actuators(painter)

    def _draw_floating_sensors(self, painter):
        painter.setFont(QFont("DejaVu Sans", 7, QFont.Bold))
        metrics = painter.fontMetrics()
        for sensor_id, data, rect in self._sensor_layout():
            value = data.get("valor")
            value_text = (
                f"{value:.1f}"
                if isinstance(value, float)
                else str(value) if value is not None else "--"
            )
            if data["unidad"]:
                value_text = f"{value_text} {data['unidad']}"

            painter.setPen(QPen(QColor(data["color"]), 2))
            painter.setBrush(QColor(19, 23, 29, 220))
            painter.drawRoundedRect(rect, 3, 3)
            painter.setPen(QColor("#B7C0C9"))
            label_rect = rect.adjusted(5, 0, -2, 0)
            label_rect.setWidth(
                min(metrics.horizontalAdvance(data["nombre"]) + 2, rect.width() - 12)
            )
            value_rect = QRect(label_rect.right() + 2, rect.y(), rect.right() - label_rect.right() - 5, rect.height())
            painter.drawText(label_rect, Qt.AlignVCenter | Qt.AlignLeft, data["nombre"])
            painter.setPen(QColor("#F9FAFB"))
            painter.drawText(value_rect, Qt.AlignVCenter | Qt.AlignRight, value_text)
            self.sensor_hitboxes[sensor_id] = rect

    def _sensor_layout(self):
        size = self.size()
        if self._sensor_layout_cache is not None:
            cached_size, layout = self._sensor_layout_cache
            if cached_size == size:
                return layout

        width = 120
        height = 22
        margin = 2
        top_limit = 29
        max_x = max(margin, self.width() - width - margin)
        max_y = max(top_limit, self.height() - height - margin)
        x_step = width + 6
        y_step = height + 4
        placed = []
        layout = []

        for sensor_id, data in self.sensores.items():
            target_x = int(data["pos"][0] * self.width() - width / 2)
            target_y = int(data["pos"][1] * self.height() - height / 2)
            x_offsets = [0]
            y_offsets = [0]
            for step in range(1, self.width() // x_step + 2):
                x_offsets.extend((-step * x_step, step * x_step))
            for step in range(1, self.height() // y_step + 2):
                y_offsets.extend((-step * y_step, step * y_step))

            candidates = sorted(
                (
                    (dx * dx + dy * dy, target_x + dx, target_y + dy)
                    for dx in x_offsets
                    for dy in y_offsets
                ),
                key=lambda candidate: candidate[0],
            )
            rect = None
            for _, x, y in candidates:
                candidate = QRect(
                    min(max_x, max(margin, x)),
                    min(max_y, max(top_limit, y)),
                    width,
                    height,
                )
                padded_candidate = candidate.adjusted(-2, -2, 2, 2)
                if all(
                    not padded_candidate.intersects(existing.adjusted(-2, -2, 2, 2))
                    for existing in placed
                ):
                    rect = candidate
                    break

            if rect is None:
                rect = QRect(
                    min(max_x, max(margin, target_x)),
                    min(max_y, max(top_limit, target_y)),
                    width,
                    height,
                )
            placed.append(rect)
            layout.append((sensor_id, data, rect))

        self._sensor_layout_cache = (size, layout)
        return layout

    def _draw_actuators(self, painter):
        painter.setFont(QFont("DejaVu Sans", 6, QFont.Bold))
        for actuator in self.actuadores.values():
            active = actuator["estado"]
            x = int(actuator["pos"][0] * self.width())
            y = int(actuator["pos"][1] * self.height())
            painter.setPen(QPen(QColor("#111827"), 1))
            painter.setBrush(QColor(SUCCESS if active else "#707984"))
            painter.drawEllipse(QPoint(x, y), 4, 4)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            for sensor_id, rect in self.sensor_hitboxes.items():
                if rect.contains(event.pos()):
                    self.sensor_presionado = sensor_id
                    return

            if self._motor_hitbox().contains(event.pos()):
                self.motorClicked.emit()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self.sensor_presionado is None:
            return

        sensor_id = self.sensor_presionado
        self.sensor_presionado = None
        rect = self.sensor_hitboxes.get(sensor_id)
        if rect is not None and rect.contains(event.pos()):
            data = self.sensores[sensor_id]
            value = data["valor"]
            if isinstance(value, (int, float)):
                self.setPointRequested.emit(sensor_id, data["nombre"], value)
