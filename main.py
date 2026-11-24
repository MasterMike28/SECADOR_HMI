import sys
import logging
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox
from ui.main_window import MainWindow
from gpio.pcf8575 import PCF8575HardwareController

# Configuración de logs en consola
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)


class _HardwareStartupWorker(QThread):
    completed = Signal(object, str)

    def run(self):
        try:
            outputs = PCF8575HardwareController()
        except (OSError, RuntimeError, ValueError) as exc:
            self.completed.emit(None, str(exc))
            return
        self.completed.emit(outputs, "")


def main():
    app = QApplication(sys.argv)
    startup_label = QLabel(
        "Inicializando GPIO 18 en nivel seguro y preparando PCF8575…"
    )
    startup_label.setStyleSheet(
        "background-color: #111827; color: #F9FAFB; padding: 18px;"
    )
    startup_label.show()

    app_state = {}
    startup_worker = _HardwareStartupWorker()

    def show_main_window(outputs, error):
        startup_label.close()
        if error:
            logging.error(
                "No se pudo inicializar el controlador PCF8575/S/S: %s", error
            )
            QMessageBox.critical(
                None,
                "Error de seguridad I2C/GPIO",
                "No se pudo establecer el estado seguro de las salidas: "
                f"{error}",
            )
            app.exit(1)
            return

        try:
            window = MainWindow(hardware_outputs=outputs)
        except (OSError, RuntimeError, ValueError) as exc:
            logging.exception("No se pudo crear la ventana principal.")
            outputs.close()
            QMessageBox.critical(
                None,
                "Error de inicialización",
                f"No se pudo iniciar la HMI: {exc}",
            )
            app.exit(1)
            return

        app_state["window"] = window
        window.show()

    startup_worker.completed.connect(show_main_window)
    startup_worker.start()
    app_state["startup_worker"] = startup_worker
    return app.exec()

if __name__ == "__main__":
    sys.exit(main())
