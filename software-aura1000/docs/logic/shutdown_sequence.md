# Secuencia de apagado seguro (`shutdown_sequence.py`)

`ShutdownSequence` apaga módulos, aplica el estado seguro global y, si la cámara continúa bajo vacío, inicia y espera el venteo. Registra resultados en `ShutdownLog`; emite `sequence_error(str)` si hay fallas y `sequence_completed()` al terminar el proceso.

## Orden del proceso

1. Crear el registro e intentar habilitar y confirmar `DRIVER_ENABLE`.
2. Si se confirma, llamar a `shutdown()` en venteo, vacío principal y Soft Vacuum, en ese orden. Un error de subsistema se registra y no impide intentar los restantes.
3. Ejecutar `Hardware.shutdown_state(result_callback=...)` para dejar módulos y salidas en estado seguro. La salida del menú de mantenimiento conserva `DRIVER_ENABLE` y `FILAMENT_ENABLE` activos; el apagado general mantiene su comportamiento de estado inicial.
4. Leer `ATM_SWITCH`. Si indica vacío, habilitar y confirmar `DRIVER_ENABLE` si hace falta, iniciar el venteo y esperar `vent_completed`. Al terminar, aplicar nuevamente el estado seguro global. Si indica atmósfera, no iniciar el venteo.
5. Si falla la lectura de atmósfera, la habilitación del driver o el venteo, registrar el error y volver a intentar el estado seguro global cuando sea posible.
6. Cerrar el log, emitir los errores agregados si existen y emitir finalización. La secuencia queda pendiente durante el venteo.

No hay salida de widget aquí: `ShutdownController` recibe las señales y `ApplicationController` resuelve la interfaz/cierre. Las señales físicas afectadas dependen del mapa `DIGITALSIGNALS` y `ANALOG_OUTPUTS`; el detalle y lectura de retorno están documentados en [Hardware](../services/hardware.md).

La finalización de software no garantiza por sí sola que los actuadores hayan alcanzado su posición segura. Revisar el log y validar en el equipo.
