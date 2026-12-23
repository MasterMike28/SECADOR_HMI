# -*- coding: utf-8 -*-
"""Prueba interactiva aislada de un variador GTAKE GK610."""

import argparse
import os
import sys
import threading
import time

from minimalmodbus import Instrument, MODE_RTU
from minimalmodbus import ModbusException
import serial

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import config


def read_one(instrument, register):
    return instrument.read_register(
        register,
        number_of_decimals=0,
        functioncode=3,
        signed=False,
    )


def main():
    parser = argparse.ArgumentParser(
        description="Prueba segura de un GK610 por RS485. No inicia hasta confirmar."
    )
    parser.add_argument(
        "--slave",
        type=int,
        choices=(1, 2),
        default=None,
        help="ID esclavo: 1 tambor o 2 ventilador.",
    )
    args = parser.parse_args()

    slave_id = args.slave
    if slave_id is None:
        selection = input("Seleccione ID 1 (tambor) o 2 (ventilador): ").strip()
        if selection not in ("1", "2"):
            parser.error("Seleccione 1 o 2.")
        slave_id = int(selection)

    instrument = Instrument(
        config.RS485_PORT,
        slave_id,
        mode=MODE_RTU,
    )
    instrument.serial.baudrate = config.BAUDRATE
    instrument.serial.bytesize = config.RS485_BYTESIZE
    instrument.serial.parity = "N"
    instrument.serial.stopbits = config.RS485_STOPBITS
    instrument.serial.timeout = config.RS485_TIMEOUT
    instrument.clear_buffers_before_each_transaction = True

    try:
        bus_dc = read_one(instrument, config.REG_GK610_DC_BUS)
        status = read_one(instrument, config.REG_GK610_STATUS)
        print(f"Bus DC: {bus_dc} V")
        print(f"Estado 0x6300: 0x{status:04X}")

        try:
            instrument.write_register(
                config.REG_GK610_FREQ_SET,
                500,
                number_of_decimals=0,
                functioncode=6,
                signed=False,
            )
            print("Registro 0x6203 aceptó 500 (5.0 Hz).")
        except ModbusException as exc:
            print(
                "0x6203 respondió "
                f"{exc}. Probando 0x6201 con 1000 (10 %)..."
            )
            instrument.write_register(
                0x6201,
                1000,
                number_of_decimals=0,
                functioncode=6,
                signed=False,
            )

        confirmation = input(
            "ADVERTENCIA: verificar carga aislada y área segura. "
            "Escriba RUN para enviar marcha y 5.0 Hz: "
        ).strip()
        if confirmation != "RUN":
            print("Prueba cancelada antes de marcha.")
            return

        instrument.write_register(
            config.REG_GK610_CONTROL,
            config.CMD_RUN_FWD,
            number_of_decimals=0,
            functioncode=6,
            signed=False,
        )
        print("Variador iniciado. Presione Enter o Ctrl+C para detener.")
        stop_requested = threading.Event()
        def wait_for_enter():
            try:
                input()
            except EOFError:
                return
            stop_requested.set()
        enter_thread = threading.Thread(target=wait_for_enter, daemon=True)
        enter_thread.start()
        while not stop_requested.is_set():
            try:
                frequency = read_one(instrument, config.REG_GK610_FREQ_OUT)
                current = read_one(instrument, config.REG_GK610_CURRENT)
                print(
                    f"Frecuencia salida: {frequency * 0.01:.2f} Hz; "
                    f"Corriente: {current * 0.1:.1f} A",
                    flush=True,
                )
            except (ModbusException, serial.SerialException, OSError) as exc:
                print(f"Error de lectura: {exc}")
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nCtrl+C recibido.")
    except (ModbusException, serial.SerialException, OSError, ValueError) as exc:
        print(f"Error de prueba: {exc}")
    finally:
        try:
            instrument.write_register(
                config.REG_GK610_CONTROL,
                config.CMD_STOP,
                number_of_decimals=0,
                functioncode=6,
                signed=False,
            )
            print("CMD_STOP enviado en finally.")
        except (ModbusException, serial.SerialException, OSError, ValueError) as exc:
            print(f"No se pudo enviar CMD_STOP: {exc}")
        instrument.serial.close()


if __name__ == "__main__":
    main()
