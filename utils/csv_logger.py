# -*- coding: utf-8 -*-
"""Registro histórico de lotes con escritura incremental y flush."""

import csv
import os
from datetime import datetime
import threading

import config


CSV_COLUMNS = (
    "timestamp_iso",
    "etapa",
    "temp_prod_c",
    "temp_gas_c",
    "temp_enf1_c",
    "temp_enf2_c",
    "rotronic1_temp_c",
    "rotronic1_hr_pct",
    "rotronic2_temp_c",
    "rotronic2_hr_pct",
    "oxigeno_pct",
    "vacio_manual_ok",
    "freq_m1_hz",
    "curr_m1_a",
    "freq_m2_hz",
    "curr_m2_a",
    "reles_mask_hex",
    "estop_activo",
    "alarma",
)


class BatchCSVLogger:
    def __init__(self, data_dir=None):
        self.data_dir = data_dir or config.DATA_DIR
        os.makedirs(self.data_dir, exist_ok=True)
        self._lock = threading.Lock()
        self.file = None
        self.writer = None
        self.path = None

    def start(self, lote_name):
        name = "".join(
            char if char.isalnum() or char in "-_." else "_"
            for char in lote_name.strip()
        ).strip("._") or "lote"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.path = os.path.join(self.data_dir, f"lote_{name}_{stamp}.csv")
        with self._lock:
            self.file = open(
                self.path,
                "w",
                newline="",
                encoding="utf-8",
            )
            self.writer = csv.DictWriter(
                self.file,
                fieldnames=CSV_COLUMNS,
                extrasaction="ignore",
            )
            self.writer.writeheader()
            self.file.flush()
        return self.path

    def log(self, values):
        if self.file is None or self.writer is None:
            return None
        row = {column: values.get(column) for column in CSV_COLUMNS}
        row.setdefault(
            "timestamp_iso",
            datetime.now().astimezone().isoformat(timespec="seconds"),
        )
        with self._lock:
            self.writer.writerow(row)
            self.file.flush()
        return self.path

    def close(self):
        with self._lock:
            if self.file is not None:
                self.file.flush()
                os.fsync(self.file.fileno())
                self.file.close()
            self.file = None
            self.writer = None

    def export_to_usb(self, source_path=None):
        if source_path is None:
            source_path = self.path
        if not source_path or not os.path.isfile(source_path):
            return None, "No hay un CSV válido para exportar."
        for mount_root in config.USB_EXPORT_MOUNT_DIRS:
            if not os.path.isdir(mount_root):
                continue
            for name in os.listdir(mount_root):
                mount = os.path.join(mount_root, name)
                if os.path.ismount(mount):
                    destination = os.path.join(mount, os.path.basename(source_path))
                    with open(source_path, "rb") as source, open(destination, "wb") as target:
                        target.write(source.read())
                    os.sync()
                    return destination, ""
        return None, "No se detectó un pendrive montado en /media o /mnt."
