"""Barra visual para la lectura EOP en el rango operativo de 0 a 10 V."""

from PyQt5.QtCore import Qt, QRectF
from PyQt5.QtGui import QColor, QPainter, QPainterPath
from PyQt5.QtWidgets import QWidget


class EOPGauge(QWidget):
    """Muestra el nivel EOP como una barra horizontal segmentada."""

    MIN_VOLTS = 0.0
    MAX_VOLTS = 10.0
    ZONES = (
        (0.0, 0.25, QColor("#e53935")),
        (0.25, 0.75, QColor("#fdd835")),
        (0.75, 1.0, QColor("#43a047")),
    )

    def __init__(self, parent=None):
        super().__init__(parent)
        self._fraction = None
        self.setMinimumHeight(22)
        self.setMaximumHeight(30)
        self.setAccessibleName("Indicador EOP")
        self.setAccessibleDescription("Barra horizontal de 0 a 10 voltios")

    def set_value(self, volts):
        if volts is None:
            self._fraction = None
            self.setAccessibleDescription("Lectura EOP no disponible")
        else:
            fraction = (float(volts) - self.MIN_VOLTS) / (self.MAX_VOLTS - self.MIN_VOLTS)
            self._fraction = max(0.0, min(1.0, fraction))
            self.setAccessibleDescription(f"Lectura EOP: {self._fraction * 100:.0f}%")
        self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing)
            rect = QRectF(self.rect().adjusted(1, 3, -1, -3))
            radius = rect.height() / 2

            # Fondo neutro para lecturas no disponibles; de otro modo las zonas
            # permanecen visibles para indicar los umbrales de color.
            painter.setPen(Qt.NoPen)
            if self._fraction is None:
                painter.setBrush(QColor("#59636f"))
                painter.drawRoundedRect(rect, radius, radius)
                return

            painter.save()
            clip_path = QPainterPath()
            clip_path.addRoundedRect(rect, radius, radius)
            painter.setClipPath(clip_path)
            for start, end, color in self.ZONES:
                zone = rect.adjusted(round(rect.width() * start), 0,
                                     -round(rect.width() * (1.0 - end)), 0)
                muted = QColor(color)
                muted.setAlpha(95)
                painter.setBrush(muted)
                painter.drawRect(zone)

            filled_width = round(rect.width() * self._fraction)
            if filled_width > 0:
                fill_clip = QRectF(rect.x(), rect.y(), filled_width, rect.height())
                painter.setClipRect(fill_clip, Qt.IntersectClip)
                for start, end, color in self.ZONES:
                    zone = rect.adjusted(round(rect.width() * start), 0,
                                         -round(rect.width() * (1.0 - end)), 0)
                    painter.setBrush(color)
                    painter.drawRect(zone)
            painter.restore()

            painter.setPen(QColor("#94a3b8"))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(rect, radius, radius)
        finally:
            painter.end()
