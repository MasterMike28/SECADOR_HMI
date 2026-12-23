# -*- coding: utf-8 -*-
"""Secuencia de proceso con salidas y variadores inyectables."""

import logging
import math
import threading
import time

from PySide6.QtCore import QThread, Signal, Slot

import config
from gpio.pcf8575 import PCF8575RelayController
from gpio.sensor_inductivo import SensorPuertaInductivo
from gpio.sensor_optico import CameraOpticalSensor
from gpio.sensores_gpio import SafetyInputs
from modbus.rs485 import GtakeRS485Master

try:
    from gpiozero.exc import GPIOZeroError
except ImportError:
    GPIOZeroError = RuntimeError


class ProcessMeasurementStore:
    """Comparte la última muestra física y su antigüedad entre hilos."""

    def __init__(self):
        self._lock = threading.Lock()
        self._measurements = {}

    def update(self, measurements, sampled_at=None):
        if not isinstance(measurements, dict):
            raise TypeError("Las mediciones deben entregarse como diccionario.")
        timestamp = time.monotonic() if sampled_at is None else sampled_at
        with self._lock:
            for name, value in measurements.items():
                if value is not None and (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                    or not math.isfinite(value)
                ):
                    value = None
                self._measurements[name] = (value, timestamp)

    def missing(self, names, max_age_s):
        now = time.monotonic()
        with self._lock:
            return tuple(
                name
                for name in names
                if name not in self._measurements
                or self._measurements[name][0] is None
                or now - self._measurements[name][1] > max_age_s
            )

    def snapshot(self, names, max_age_s):
        now = time.monotonic()
        values = {}
        quality = {}
        with self._lock:
            for name in names:
                record = self._measurements.get(name)
                if record is None:
                    values[name] = None
                    quality[name] = "no_integrado"
                elif record[0] is None:
                    values[name] = None
                    quality[name] = "invalido"
                elif now - record[1] > max_age_s:
                    values[name] = None
                    quality[name] = "vencido"
                else:
                    values[name] = record[0]
                    quality[name] = "valido"
        return values, quality


class _SimulatedInput:
    def __init__(self, value):
        self._value = value
        self.sensor = None

    def is_active(self):
        return self._value


class _SimulatedDoorSensor(_SimulatedInput):
    def esta_cerrada(self):
        return self.is_active()


class _SimulatedOpticalSensor(_SimulatedInput):
    def __init__(self):
        super().__init__(False)
        self._pulses = 0

    def obtener_vueltas(self):
        return self._pulses

    def reiniciar(self):
        self._pulses = 0

    def simular_marca(self):
        self._pulses += 1


class LiofilizadoraWorker(QThread):
    """Ejecuta la receta en un QThread y aplica los enclavamientos de proceso."""

    estado_cambiado = Signal(str)
    progreso_etapa = Signal(str, int, int)
    solicitar_confirmacion = Signal(str, str, float, str)
    solicitar_confirmacion_vacio = Signal(bool)
    alerta_emitida = Signal(str)

    simulation_only = True

    _CONFIRMATION_FIELDS = {
        config.EstadoLiofilizadora.WARMUP_BOMBA: (
            "duracion_s", "Tiempo de precalentamiento", "s"
        ),
        config.EstadoLiofilizadora.EVACUACION_VACIO: (
            "presion_objetivo_pa", "Presión objetivo", "Pa"
        ),
        config.EstadoLiofilizadora.INERTIZACION_N2: (
            "oxigeno_max_percent", "Límite máximo de oxígeno residual", "%"
        ),
        config.EstadoLiofilizadora.CONGELACION_IQF: (
            "temperatura_objetivo_c", "Temperatura objetivo", "°C"
        ),
        config.EstadoLiofilizadora.SECADO_PRIMARIO: (
            "temperatura_gas_objetivo_c", "Temperatura de gas", "°C"
        ),
        config.EstadoLiofilizadora.SECADO_SECUNDARIO: (
            "temperatura_gas_objetivo_c", "Temperatura de gas", "°C"
        ),
        config.EstadoLiofilizadora.ENFRIAMIENTO_FINAL: (
            "duracion_s", "Tiempo de enfriamiento", "s"
        ),
        config.EstadoLiofilizadora.POSICIONAMIENTO_TAMBOR: (
            "timeout_s", "Timeout de posicionamiento", "s"
        ),
    }

    _PROCESS_STATES = (
        config.EstadoLiofilizadora.WARMUP_BOMBA,
        config.EstadoLiofilizadora.EVACUACION_VACIO,
        config.EstadoLiofilizadora.INERTIZACION_N2,
        config.EstadoLiofilizadora.CONGELACION_IQF,
        config.EstadoLiofilizadora.SECADO_PRIMARIO,
        config.EstadoLiofilizadora.SECADO_SECUNDARIO,
        config.EstadoLiofilizadora.ENFRIAMIENTO_FINAL,
        config.EstadoLiofilizadora.POSICIONAMIENTO_TAMBOR,
    )

    def __init__(
        self,
        parent=None,
        outputs=None,
        vfd=None,
        operation_mode=config.MODO_OPERACION_PRUEBAS,
        measurement_store=None,
    ):
        super().__init__(parent)
        self.outputs = outputs or PCF8575RelayController()
        self.vfd = vfd or GtakeRS485Master()
        self.operation_mode = operation_mode
        self.measurement_store = (
            measurement_store
            if measurement_store is not None
            else ProcessMeasurementStore()
        )
        self.sensor_puerta = _SimulatedDoorSensor(True)
        self.sensor_optico = _SimulatedOpticalSensor()
        self.safety_inputs = None

        self.ejecutando = False
        self.confirmado = False
        self.valor_confirmado = 0.0
        self.estado_actual = config.EstadoLiofilizadora.IDLE
        self.subestado_actual = None
        self._stop_requested = False
        self._confirmation_lock = threading.Lock()
        self._confirmed_value = None
        self._compressor_on = False
        self._last_compressor_off_at = None
        self._heater_on = False
        self._vacuum_manual_confirmed = False

    @property
    def simulation_only(self):
        return self.outputs.simulation_only or self.vfd.simulation_only

    @Slot(bool, float)
    def recibir_respuesta_usuario(self, exito, valor):
        with self._confirmation_lock:
            self.confirmado = True
            self._confirmed_value = float(valor)
            self.valor_confirmado = float(valor)
            if not exito:
                self._stop_requested = True

    @Slot(bool)
    def confirmar_vacio_alcanzado(self, confirmado=True):
        if confirmado:
            self._vacuum_manual_confirmed = True
        else:
            self._stop_requested = True

    def _wait_for_manual_vacuum_confirmation(self):
        self.alerta_emitida.emit(
            "Vacío sin sensor automático: confirme manualmente en la HMI "
            "cuando alcance el vacío."
        )
        while self.ejecutando and not self._stop_requested:
            if self._vacuum_manual_confirmed:
                if not self._close_vacuum_safely():
                    return False
                self.solicitar_confirmacion_vacio.emit(False)
                return True
            self.msleep(50)
        self.solicitar_confirmacion_vacio.emit(False)
        return False

    def run(self):
        self.ejecutando = True
        self._stop_requested = False
        if (
            self.safety_inputs is not None
            and self.safety_inputs.estop_activo()
        ):
            self.alerta_emitida.emit("E-STOP activo al arrancar.")
            self.ejecutando = False
            self._set_state(config.EstadoLiofilizadora.FALLA_EMERGENCIA)
            return
        if self.operation_mode == config.MODO_OPERACION_PRUEBAS:
            self.alerta_emitida.emit(
                "Ciclo bloqueado: PRUEBAS / SIMULACIÓN no acciona "
                "automáticamente las salidas."
            )
            self._set_state(config.EstadoLiofilizadora.IDLE)
            self.ejecutando = False
            return
        self._set_state(config.EstadoLiofilizadora.PRE_CHECK)
        try:
            if self.operation_mode not in (
                config.MODO_OPERACION_PRUEBAS,
                config.MODO_OPERACION_REAL,
            ):
                raise RuntimeError(
                    f"Modo de operación no reconocido: {self.operation_mode!r}"
                )
            self._initialize_process_inputs()
            if not self._precheck():
                raise RuntimeError("Falló el autodiagnóstico.")

            for state in self._PROCESS_STATES:
                if self._stop_requested:
                    return
                if not self._confirm_stage(state):
                    return
                self._ensure_phase_measurements(state)
                self._set_state(state)
                self._apply_phase(state)
                if (
                    state == config.EstadoLiofilizadora.EVACUACION_VACIO
                    and not config.ENABLE_VACUUM_SENSOR
                ):
                    self._vacuum_manual_confirmed = False
                    self.solicitar_confirmacion_vacio.emit(True)
                    if not self._wait_for_manual_vacuum_confirmation():
                        return
                if not self._run_phase_duration(state):
                    return

                if state == config.EstadoLiofilizadora.EVACUACION_VACIO:
                    if not self._close_vacuum_safely():
                        return
                elif state == config.EstadoLiofilizadora.INERTIZACION_N2:
                    self.outputs.set_relay(config.RELAY_N2_VALVE, False)
                elif state == config.EstadoLiofilizadora.SECADO_PRIMARIO:
                    if config.MODO_DEMO_RAPIDO and not self._run_defrost_cycle():
                        return
                elif state == config.EstadoLiofilizadora.SECADO_SECUNDARIO:
                    self._set_heater(False)
                    if not self._wait_seconds(config.POST_HEATER_COOLDOWN_S):
                        return
                elif state == config.EstadoLiofilizadora.ENFRIAMIENTO_FINAL:
                    self._set_heater(False)
                    self._set_compressor(False)
                    self._stop_fan()

            if not self._stop_requested:
                self._set_state(config.EstadoLiofilizadora.COMPLETADO)
                self.estado_cambiado.emit(
                    "PROCESO FINALIZADO"
                    if not self.simulation_only
                    else "PROCESO FINALIZADO (SIMULACIÓN)"
                )
        except Exception as exc:
            logging.exception("Fallo en la secuencia de proceso.")
            self.alerta_emitida.emit(f"Falla de proceso: {exc}")
            self._set_state(config.EstadoLiofilizadora.FALLA_EMERGENCIA)
        finally:
            if self._stop_requested:
                self._set_state(config.EstadoLiofilizadora.FALLA_EMERGENCIA)
            self._safe_shutdown()
            self._close_process_inputs()
            self.ejecutando = False

    def _initialize_process_inputs(self):
        if not config.ENABLE_REAL_I2C_GPIO:
            return
        self.safety_inputs = SafetyInputs(
            emergency_callback=self._physical_estop,
            door_callback=self._physical_door_changed,
        )
        if self.safety_inputs.puerta_cerrada():
            self.sensor_puerta = _SimulatedDoorSensor(True)
        else:
            self.sensor_puerta = _SimulatedDoorSensor(False)
        self.sensor_optico = CameraOpticalSensor(
            pin=config.GPIO_OPTICO,
            bounce_time=config.BOUNCE_OPTICO,
        )

    def _close_process_inputs(self):
        if not config.ENABLE_REAL_I2C_GPIO:
            return
        for sensor in (self.sensor_puerta, self.sensor_optico):
            device = getattr(sensor, "sensor", None)
            if device is not None:
                try:
                    device.close()
                    sensor.sensor = None
                except (GPIOZeroError, OSError, RuntimeError, ValueError) as exc:
                    logging.error("No se pudo liberar un sensor GPIO: %s", exc)

    def _precheck(self):
        state = config.EstadoLiofilizadora.PRE_CHECK
        self.progreso_etapa.emit(state.name, 0, 1)

        self.outputs.apagar_por_seguridad()
        checks = [
            ("puerta cerrada", self.sensor_puerta.esta_cerrada()),
            ("PCF8575 en estado seguro", self.outputs.state_mask == config.PCF8575_SAFE_STATE),
        ]
        if self.safety_inputs is not None:
            checks.append(
                ("E-Stop normal", not self.safety_inputs.estop_activo())
            )
        physical_mode = self.operation_mode == config.MODO_OPERACION_REAL
        if physical_mode:
            checks.extend([
                ("PCF8575 físico disponible", not self.outputs.simulation_only),
                ("RS485 físico conectado", not self.vfd.simulation_only),
                ("DAQ RS485 habilitado", config.ENABLE_REAL_RS485_DAQ),
                (
                    "secuencia de proceso real habilitada",
                    config.ENABLE_REAL_PROCESS_SEQUENCE,
                ),
                (
                    "sensor real de puerta disponible",
                    getattr(self.sensor_puerta, "sensor", None) is not None,
                ),
                (
                    "sensor óptico real disponible",
                    getattr(self.sensor_optico, "sensor", None) is not None,
                ),
            ])
            if not self.vfd.simulation_only:
                for slave_id, name in (
                    (config.SLAVE_ID_TAMBOR, "VFD tambor"),
                    (config.SLAVE_ID_VENTILADOR, "VFD ventilador"),
                ):
                    result = self.vfd.verificar_configuracion_vfd(slave_id)
                    checks.append((f"{name} en modo remoto", result["valid"]))
                    if result.get("error"):
                        self.alerta_emitida.emit(
                            f"{name}: {result['error']}"
                        )
            first_process_state = self._PROCESS_STATES[0]
            required_inputs = config.PROCESS_CRITICAL_INPUTS_BY_PHASE.get(
                first_process_state,
                (),
            )
            missing_inputs = self.measurement_store.missing(
                required_inputs,
                config.PROCESS_MEASUREMENT_MAX_AGE_S,
            )
            checks.extend(
                (f"variable real {name}", name not in missing_inputs)
                for name in sorted(required_inputs)
            )
            if missing_inputs:
                self.alerta_emitida.emit(
                    "Variables críticas ausentes, inválidas o vencidas: "
                    + ", ".join(sorted(missing_inputs))
                )
        else:
            checks.extend([
                ("VFD tambor simulado", self.vfd.simulation_only),
                ("VFD ventilador simulado", self.vfd.simulation_only),
            ])
        failed = [name for name, result in checks if not result]
        if failed:
            self.alerta_emitida.emit(
                "Autodiagnóstico falló: " + ", ".join(failed)
            )
            return False

        for slave_id in (
            config.SLAVE_ID_TAMBOR,
            config.SLAVE_ID_VENTILADOR,
        ):
            self.vfd.fijar_frecuencia(slave_id, 0.0)
            self.vfd.enviar_comando(slave_id, config.CMD_STOP)

        if not self.outputs.simulation_only and not self.outputs.habilitar_ss(True):
            self.alerta_emitida.emit("No fue posible habilitar la línea S/S.")
            return False

        self.progreso_etapa.emit(state.name, 1, 1)
        return True

    def _ensure_phase_measurements(self, state):
        if self.operation_mode != config.MODO_OPERACION_REAL:
            return
        required_inputs = config.PROCESS_CRITICAL_INPUTS_BY_PHASE.get(state, ())
        missing_inputs = self.measurement_store.missing(
            required_inputs,
            config.PROCESS_MEASUREMENT_MAX_AGE_S,
        )
        if missing_inputs:
            raise RuntimeError(
                f"Etapa {state.name}: variables críticas ausentes, inválidas "
                f"o vencidas: {', '.join(missing_inputs)}"
            )

    def _confirm_stage(self, state):
        field, label, unit = self._CONFIRMATION_FIELDS[state]
        recipe = config.RECETA_DEFAULT[state]
        default_value = float(recipe[field])
        self.confirmado = False
        self._confirmed_value = None
        self.solicitar_confirmacion.emit(
            recipe["nombre"],
            label,
            default_value,
            unit,
        )

        while self.ejecutando and not self._stop_requested:
            if not self._door_interlock_ok():
                self.alerta_emitida.emit(
                    "Puerta abierta durante el proceso; se detienen las salidas."
                )
                self._stop_requested = True
                return False
            with self._confirmation_lock:
                confirmed = self.confirmado
                accepted = self._confirmed_value
            if confirmed:
                if accepted is None:
                    self.alerta_emitida.emit(
                        f"Confirmación sin valor para {recipe['nombre']}."
                    )
                    return False
                self.valor_confirmado = accepted
                return True
            self.msleep(25)
        return False

    def _set_state(self, state):
        self.estado_actual = state
        self.estado_cambiado.emit(state.name)

    def _phase_duration(self, state):
        if (
            config.MODO_DEMO_RAPIDO
            and self.operation_mode != config.MODO_OPERACION_REAL
        ):
            fast_values = config.RECETA_DEMO_RAPIDO.get(state, {})
            return int(
                fast_values.get("duracion_s", fast_values.get("timeout_s", 5))
            )
        if self.operation_mode == config.MODO_OPERACION_REAL:
            recipe = config.RECETA_DEFAULT[state]
            duration = recipe.get(
                "duracion_s",
                recipe.get("mantenimiento_s", recipe.get("timeout_s", 0)),
            )
            return int(duration or 0)
        return 0

    def _run_phase_duration(self, state):
        duration_s = self._phase_duration(state)
        if duration_s <= 0:
            self._ensure_phase_measurements(state)
            self.progreso_etapa.emit(state.name, 1, 1)
            return not self._stop_requested

        started_at = time.monotonic()
        duration_ms = duration_s * 1000
        last_progress = -1
        while self.ejecutando and not self._stop_requested:
            if (
                self.safety_inputs is not None
                and self.safety_inputs.estop_activo()
            ):
                self._stop_requested = True
                raise RuntimeError("E-STOP activado durante la fase.")
            self._ensure_phase_measurements(state)
            if not self._door_interlock_ok():
                self._set_heater(False)
                raise RuntimeError("Interlock: puerta abierta durante el proceso.")
            elapsed_ms = min(
                int((time.monotonic() - started_at) * 1000),
                duration_ms,
            )
            progress = min(100, elapsed_ms * 100 // duration_ms)
            if progress != last_progress:
                self.progreso_etapa.emit(state.name, progress, 100)
                last_progress = progress

            if self._heater_on and not self._heater_interlock_ok():
                self._set_heater(False)
                raise RuntimeError(
                    "Calentador desconectado por baja frecuencia de ventilador."
                )
            if elapsed_ms >= duration_ms:
                self.progreso_etapa.emit(state.name, 100, 100)
                return True
            self.msleep(100)
        return False

    def _apply_phase(self, state):
        recipe = config.RECETA_DEFAULT[state]
        self._set_fan_frequency(recipe.get("frecuencia_m2_hz", 0.0))
        self._set_drum_frequency(recipe.get("frecuencia_m1_hz", 0.0))

        if state == config.EstadoLiofilizadora.WARMUP_BOMBA:
            self.outputs.set_relay(config.RELAY_VACUUM_VALVE, False)
            self.outputs.set_relay(config.RELAY_VACUUM_PUMP, True)
        elif state == config.EstadoLiofilizadora.EVACUACION_VACIO:
            if not self.outputs.relay_activo(config.RELAY_VACUUM_PUMP):
                raise RuntimeError("Bomba apagada al iniciar evacuación.")
            self.outputs.set_relay(config.RELAY_N2_VALVE, False)
            self.outputs.set_relay(config.RELAY_VACUUM_VALVE, True)
        elif state == config.EstadoLiofilizadora.INERTIZACION_N2:
            if self.outputs.relay_activo(config.RELAY_VACUUM_VALVE):
                raise RuntimeError("No se permite N2 con la válvula de vacío abierta.")
            if self.outputs.relay_activo(config.RELAY_VACUUM_PUMP):
                raise RuntimeError("No se permite N2 con la bomba de vacío succionando.")
            self.outputs.set_relay(config.RELAY_N2_VALVE, True)
        elif state == config.EstadoLiofilizadora.CONGELACION_IQF:
            self._set_compressor(True)
        elif state == config.EstadoLiofilizadora.SECADO_SECUNDARIO:
            if not self._heater_interlock_ok():
                raise RuntimeError("Interlock: ventilador por debajo de frecuencia mínima.")
            self._set_heater(True)
        elif state == config.EstadoLiofilizadora.ENFRIAMIENTO_FINAL:
            self._set_heater(False)
            self._set_compressor(False)
            self._set_fan_frequency(recipe["frecuencia_m2_hz"])
        elif state == config.EstadoLiofilizadora.POSICIONAMIENTO_TAMBOR:
            self._position_drum(recipe)

    def _position_drum(self, recipe):
        self.sensor_optico.reiniciar()
        search_hz = recipe["frecuencia_busqueda_m1_hz"]
        approach_hz = recipe["frecuencia_aproximacion_m1_hz"]
        if self.simulation_only:
            self._set_drum_frequency(search_hz)
            self._set_drum_frequency(approach_hz)
            self.sensor_optico.simular_marca()
            self._stop_drum()
            return

        timeout_s = recipe.get("timeout_s", config.DRUM_POSITION_TIMEOUT_S)
        deadline = time.time() + timeout_s
        try:
            self._set_drum_frequency(search_hz)
            next_pulse = self.sensor_optico.obtener_vueltas() + 1
            if not self._wait_for_optical_pulse(next_pulse, deadline):
                raise RuntimeError("Timeout buscando la marca óptica del tambor.")

            self._set_drum_frequency(approach_hz)
            next_pulse = self.sensor_optico.obtener_vueltas() + 1
            if not self._wait_for_optical_pulse(next_pulse, deadline):
                raise RuntimeError("Timeout en el posicionamiento fino del tambor.")
        finally:
            self._stop_drum()

    def _wait_for_optical_pulse(self, pulse_count, deadline):
        while self.ejecutando and not self._stop_requested:
            if not self._door_interlock_ok():
                raise RuntimeError("Puerta abierta durante posicionamiento del tambor.")
            if self.sensor_optico.obtener_vueltas() >= pulse_count:
                return True
            remaining_ms = int((deadline - time.time()) * 1000)
            if remaining_ms <= 0:
                return False
            self.msleep(min(25, remaining_ms))
        return False

    def _door_interlock_ok(self):
        if not config.ENABLE_REAL_I2C_GPIO:
            return True
        if self.safety_inputs is not None:
            return self.safety_inputs.puerta_cerrada()
        return self.sensor_puerta.esta_cerrada()

    def _physical_estop(self):
        self._stop_requested = True
        self.ejecutando = False
        self.alerta_emitida.emit("E-STOP físico activado.")
        self._set_state(config.EstadoLiofilizadora.FALLA_EMERGENCIA)

    def _physical_door_changed(self, closed):
        if not closed:
            self.alerta_emitida.emit(
                "Puerta abierta: se requiere parada segura."
            )

    def _set_drum_frequency(self, frequency_hz):
        self.vfd.fijar_frecuencia(config.SLAVE_ID_TAMBOR, frequency_hz)
        if frequency_hz > 0:
            self.vfd.enviar_comando(config.SLAVE_ID_TAMBOR, config.CMD_RUN_FWD)
        else:
            self.vfd.enviar_comando(config.SLAVE_ID_TAMBOR, config.CMD_STOP)

    def _stop_drum(self):
        self.vfd.enviar_comando(config.SLAVE_ID_TAMBOR, config.CMD_STOP)

    def _set_fan_frequency(self, frequency_hz):
        self.vfd.fijar_frecuencia(config.SLAVE_ID_VENTILADOR, frequency_hz)
        if frequency_hz > 0:
            self.vfd.enviar_comando(config.SLAVE_ID_VENTILADOR, config.CMD_RUN_FWD)
        else:
            self.vfd.enviar_comando(config.SLAVE_ID_VENTILADOR, config.CMD_STOP)

    def _stop_fan(self):
        self.vfd.enviar_comando(config.SLAVE_ID_VENTILADOR, config.CMD_STOP)

    def _heater_interlock_ok(self):
        fan_frequency = self.vfd.leer_frecuencia_salida(
            config.SLAVE_ID_VENTILADOR
        )
        return (
            fan_frequency is not None
            and fan_frequency >= config.HEATER_MIN_FAN_FREQUENCY_HZ
        )

    def _set_heater(self, enabled):
        if enabled and not self._heater_interlock_ok():
            raise RuntimeError("Interlock de calentador no satisfecho.")
        self.outputs.set_relay(config.RELAY_INERT_GAS_HEATER, enabled)
        self._heater_on = enabled

    def _set_compressor(self, enabled):
        now = time.time()
        was_on = self._compressor_on
        if enabled and not self._compressor_on and self._last_compressor_off_at is not None:
            elapsed = now - self._last_compressor_off_at
            if elapsed < config.COMPRESSOR_MIN_OFF_TIME_S:
                raise RuntimeError(
                    "Interlock anti-ciclo corto del compresor."
                )
        self.outputs.set_relay(config.RELAY_HEAT_PUMP_COMPRESSOR, enabled)
        self._compressor_on = enabled
        if was_on and not enabled:
            self._last_compressor_off_at = now

    def _close_vacuum_safely(self):
        self.outputs.set_relay(config.RELAY_VACUUM_VALVE, False)
        delay_ms = round(config.ANTI_SUCKBACK_DELAY_S * 1000)
        elapsed_ms = 0
        while elapsed_ms < delay_ms:
            step_ms = min(25, delay_ms - elapsed_ms)
            self.msleep(step_ms)
            elapsed_ms += step_ms
        self.outputs.set_relay(config.RELAY_VACUUM_PUMP, False)
        return not self._stop_requested

    def _run_defrost_cycle(self):
        self.subestado_actual = config.SubEstadoLiofilizadora.DEFROST_ALTERNADO
        self.estado_cambiado.emit(self.subestado_actual.value)
        recipe = config.RECETA_DEFAULT[self.subestado_actual]
        fast = config.RECETA_DEMO_RAPIDO.get(self.subestado_actual, {})
        active_s = fast.get("tiempo_activo_s", recipe["tiempo_activo_s"])
        drain_s = fast.get("tiempo_escurrido_s", recipe["tiempo_escurrido_s"])

        self.outputs.set_relay(config.RELAY_COOLER_1_DEFROST, False)
        self.outputs.set_relay(config.RELAY_COOLER_2_DEFROST, True)
        if not self._wait_seconds(active_s):
            return False
        self.outputs.set_relay(config.RELAY_CONDENSATE_DRAIN, True)
        if not self._wait_seconds(drain_s):
            return False
        self.outputs.set_relay(config.RELAY_CONDENSATE_DRAIN, False)
        self.outputs.set_relay(config.RELAY_COOLER_2_DEFROST, False)
        self.outputs.set_relay(config.RELAY_COOLER_1_DEFROST, True)
        self.subestado_actual = None
        return True

    def _wait_seconds(self, seconds):
        deadline = time.time() + seconds
        while self.ejecutando and not self._stop_requested:
            remaining_ms = int((deadline - time.time()) * 1000)
            if remaining_ms <= 0:
                return True
            self.msleep(min(100, remaining_ms))
        return False

    def _safe_shutdown(self):
        errors = []
        if (
            self._stop_requested
            or self.estado_actual == config.EstadoLiofilizadora.FALLA_EMERGENCIA
        ):
            try:
                self.outputs.habilitar_ss(False)
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"corte de S/S: {exc}")

        try:
            self.outputs.set_relay(config.RELAY_VACUUM_VALVE, False)
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"válvula de vacío: {exc}")
        delay_ms = round(config.ANTI_SUCKBACK_DELAY_S * 1000)
        while delay_ms > 0:
            step_ms = min(delay_ms, 50)
            self.msleep(step_ms)
            delay_ms -= step_ms

        for channel, label in (
            (config.RELAY_VACUUM_PUMP, "bomba de vacío"),
            (config.RELAY_N2_VALVE, "válvula N2"),
            (config.RELAY_INERT_GAS_HEATER, "calentador"),
            (config.RELAY_HEAT_PUMP_COMPRESSOR, "compresor"),
        ):
            try:
                self.outputs.set_relay(channel, False)
            except (OSError, RuntimeError, ValueError) as exc:
                errors.append(f"{label}: {exc}")
        self._heater_on = False
        self._compressor_on = False

        try:
            self.vfd.comando_parada_todos()
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"parada de variadores: {exc}")
        try:
            if hasattr(self.outputs, "apagar_por_seguridad"):
                self.outputs.apagar_por_seguridad()
            else:
                self.outputs.habilitar_ss(False)
                self.outputs.apagar_todo()
        except (OSError, RuntimeError, ValueError) as exc:
            errors.append(f"estado seguro de salidas: {exc}")
        if errors:
            message = "Fallo durante el apagado seguro: " + "; ".join(errors)
            logging.error(message)
            self.alerta_emitida.emit(message)

    def detener(self):
        self._stop_requested = True
        self.ejecutando = False
        self.alerta_emitida.emit("Parada solicitada.")
        if not self.isRunning():
            self._set_state(config.EstadoLiofilizadora.FALLA_EMERGENCIA)
