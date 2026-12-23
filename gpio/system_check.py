# -*- coding: utf-8 -*-
"""Prechecks compartidos por el arranque seguro del proceso."""

import config


def system_precheck(outputs=None, vfd=None, safety_inputs=None, measurement_store=None):
    """Devuelve (ok, dict errores) sin escribir salidas ni abrir procesos."""
    errors = []
    checks = {}

    if outputs is not None:
        safe = outputs.state_mask == config.PCF8575_SAFE_STATE
        checks["pcf8575_safe"] = safe
        if not safe:
            errors.append("PCF8575 no está en estado seguro.")

    if safety_inputs is not None:
        estop_active = safety_inputs.estop_activo()
        door_closed = safety_inputs.puerta_cerrada()
        checks["estop_normal"] = not estop_active
        checks["door_closed"] = door_closed
        if estop_active:
            errors.append("E-Stop activo o cable abierto.")
        if not door_closed:
            errors.append("Puerta abierta.")

    if config.ENABLE_VACUUM_SENSOR:
        checks["vacuum_sensor"] = False
        if measurement_store is not None:
            missing = measurement_store.missing(
                ("presion_mbar",),
                config.PROCESS_MEASUREMENT_MAX_AGE_S,
            )
            checks["vacuum_sensor"] = not missing
            if missing:
                errors.append("Sensor de vacío ausente, inválido o vencido.")
    else:
        checks["vacuum_manual_mode"] = True
        checks["vacuum_sensor"] = True

    if config.ENABLE_REAL_RS485_VFD:
        if vfd is None or vfd.simulation_only:
            checks["vfd_real"] = False
            errors.append("Variadores reales habilitados pero no conectados.")
        else:
            checks["vfd_real"] = True
    else:
        checks["vfd_real"] = True

    return not errors, {"checks": checks, "errors": errors}
