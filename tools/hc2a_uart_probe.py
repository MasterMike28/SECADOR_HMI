# -*- coding: utf-8 -*-
"""Captura pasiva de datos UART del sensor Rotronic HC2A."""

import argparse
import time

import serial


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=(
            "Lee y muestra bytes recibidos desde un HC2A; no transmite "
            "comandos ni controla actuadores."
        ),
        epilog=(
            "Cableado de recepción: HC2A pin 4 TXD -> Raspberry Pi GPIO15/RXD "
            "(pin físico 10), HC2A pin 2 GND -> Pi GND. "
            "Alimentación HC2A pin 1 V+ a 3.3 V (pin físico 1)."
        ),
    )
    parser.add_argument(
        "--port",
        default="/dev/serial0",
        help="Puerto UART de la Raspberry (por defecto: /dev/serial0).",
    )
    parser.add_argument(
        "--seconds",
        type=float,
        default=20.0,
        help="Duración de la captura en segundos (por defecto: 20).",
    )
    args = parser.parse_args(argv)
    if args.seconds <= 0:
        parser.error("--seconds debe ser mayor que cero.")

    received_bytes = 0
    print(
        f"Escuchando {args.port} a 19200 baud, 8N1, "
        f"durante {args.seconds:g} s. Modo solo lectura."
    )
    try:
        with serial.Serial(
            port=args.port,
            baudrate=19200,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.25,
        ) as uart:
            deadline = time.monotonic() + args.seconds
            while time.monotonic() < deadline:
                data = uart.read(max(1, min(uart.in_waiting or 1, 256)))
                if not data:
                    continue
                received_bytes += len(data)
                text = data.decode("ascii", errors="backslashreplace")
                print(f"RX {data.hex(' ')} | {text!r}", flush=True)
    except (serial.SerialException, OSError, ValueError) as exc:
        parser.exit(1, f"No se pudo leer el UART {args.port}: {exc}\n")

    if received_bytes:
        print(f"Captura terminada: {received_bytes} bytes recibidos.")
    else:
        print(
            "No llegaron bytes durante la captura. El HC2A podría requerir "
            "una consulta RoASCII; esta prueba es pasiva y no transmite."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
