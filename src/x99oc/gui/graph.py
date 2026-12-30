"""A short history of the fastest core clock and the temperature."""

from collections import deque

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QWidget

SAMPLES = 120
SERIES = (("Fastest core (MHz)", "#2f81f7", 0, 5000), ("Temperature (°C)", "#e5534b", 0, 100))


class Graph(QWidget):
    def __init__(self):
        super().__init__()
        self.history: deque[tuple[float, float | None]] = deque(maxlen=SAMPLES)
        self.setMinimumHeight(140)

    def add(self, mhz: float, temperature: float | None) -> None:
        self.history.append((mhz, temperature))
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        width, height = self.width(), self.height() - 20
        painter.setPen(QPen(QColor(128, 128, 128, 90), 1))
        for i in range(5):
            y = 20 + i * (height - 1) / 4
            painter.drawLine(0, int(y), width, int(y))
        x = 4
        for index, (label, colour, low, high) in enumerate(SERIES):
            values = [sample[index] for sample in self.history]
            last = next((v for v in reversed(values) if v is not None), None)
            text = f"{label}: {'-' if last is None else round(last)}  [0-{high}]"
            painter.setPen(QColor(colour))
            painter.drawText(x, 14, text)
            x += painter.fontMetrics().horizontalAdvance(text) + 24
            painter.setPen(QPen(QColor(colour), 2, Qt.PenStyle.SolidLine))
            points = [
                QPointF(
                    width * (i + SAMPLES - len(values)) / (SAMPLES - 1),
                    20 + (height - 1) * (1 - (min(max(v, low), high) - low) / (high - low)),
                )
                for i, v in enumerate(values)
                if v is not None
            ]
            painter.drawPolyline(QPolygonF(points))
