"""QR Code (ISO/IEC 18004) Generator for BlindCUE powered by ``qrcode`` (pure-Python, BSD license).

Uses ``qrcode`` matrix / SVG factories directly without requiring ``pillow`` (PIL).
Runs 100% natively on Linux, macOS, and Windows for instant LAN pairing URLs.
"""

from __future__ import annotations

import io

import qrcode  # type: ignore[import-untyped]
import qrcode.constants  # type: ignore[import-untyped]
import qrcode.image.svg  # type: ignore[import-untyped]
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap


def _build_qr(text: str, quiet_zone: int = 0) -> qrcode.QRCode:
    """Create and populate a ``qrcode.QRCode`` instance (Error Correction Level M)."""
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=max(0, int(quiet_zone)),
    )
    qr.add_data(text.encode("utf-8"))
    qr.make(fit=True)
    return qr


def encode_qr_matrix(text: str) -> list[list[int]]:
    """Encode text into a 2D matrix of binary modules (1 for black, 0 for white)."""
    qr = _build_qr(text, quiet_zone=0)
    return [[1 if cell else 0 for cell in row] for row in qr.get_matrix()]


def generate_qr_svg(text: str, quiet_zone: int = 2) -> bytes:
    """Generate an SVG byte payload using ``qrcode`` pure-Python SVG factory (no Pillow needed)."""
    qr = _build_qr(text, quiet_zone=quiet_zone)
    img_svg = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    stream = io.BytesIO()
    img_svg.save(stream)
    return stream.getvalue()


def generate_qr_pixmap(text: str, size: int = 200, quiet_zone: int = 2) -> QPixmap:
    """Generate a high-contrast ``QPixmap`` QR code using ``qrcode`` without requiring Pillow."""
    matrix = encode_qr_matrix(text)
    dim = len(matrix)
    qz = max(0, int(quiet_zone))
    total_dim = dim + 2 * qz

    scale = max(4, size // max(1, total_dim))
    img_size = total_dim * scale

    image = QImage(img_size, img_size, QImage.Format.Format_RGB32)
    image.fill(QColor("#ffffff"))

    painter = QPainter(image)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor("#000000"))

    for r, row in enumerate(matrix):
        for c, val in enumerate(row):
            if val == 1:
                x = (c + qz) * scale
                y = (r + qz) * scale
                painter.drawRect(x, y, scale, scale)

    painter.end()
    return QPixmap.fromImage(image).scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )
