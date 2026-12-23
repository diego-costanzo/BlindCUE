"""In-memory QQuickImageProvider for BlindCUE QML output surfaces.

Serves Layer 0 (Tappo / calibration pattern), static images, mirrored
Pre-Viz frames, surface alpha masks and crossfade ghost snapshots directly
from RAM without disk I/O or base64 serialization.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QImage
from PySide6.QtQuick import QQuickImageProvider


class BlindCueImageProvider(QQuickImageProvider):
    """Thread-safe in-memory ``image://blindcue/<slot>?rev=<n>`` provider."""

    def __init__(self) -> None:
        super().__init__(QQuickImageProvider.ImageType.Image)
        self._lock = threading.Lock()
        self._images: dict[str, QImage] = {}
        self._rev: int = 0
        self._empty_pixel = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
        self._empty_pixel.fill(Qt.GlobalColor.transparent)

    def set_image(self, slot: str, image: QImage | None) -> str:
        """Store *image* under *slot* and return a cache-busted QML URL.

        If *image* is ``None`` or null, clears *slot* and returns ``""``.
        """
        with self._lock:
            if image is None or image.isNull():
                self._images.pop(slot, None)
                return ""
            self._images[slot] = image
            self._rev += 1
            return f"image://blindcue/{slot}?rev={self._rev}"

    def clear_slot(self, slot: str) -> None:
        """Remove *slot* from memory."""
        with self._lock:
            self._images.pop(slot, None)

    def has_image(self, slot: str) -> bool:
        """Return True when *slot* holds a valid non-null QImage."""
        with self._lock:
            img = self._images.get(slot)
            return img is not None and not img.isNull()

    def get_image(self, slot: str) -> QImage:
        """Return the stored QImage for *slot*, or a null QImage if missing."""
        with self._lock:
            img = self._images.get(slot)
            return img if img is not None else QImage()

    def clear_all(self) -> None:
        """Release all stored images."""
        with self._lock:
            self._images.clear()

    def requestImage(
        self,
        id_str: str,
        size: QSize,
        requested_size: QSize,
    ) -> QImage:
        """Serve the QImage stored for *id_str* (stripping ``?rev=...``)."""
        slot = id_str.split("?", 1)[0]
        with self._lock:
            img = self._images.get(slot)
        if img is None or img.isNull():
            result = self._empty_pixel
        else:
            result = img
            if (
                requested_size is not None
                and requested_size.width() > 0
                and requested_size.height() > 0
                and (
                    requested_size.width() != result.width()
                    or requested_size.height() != result.height()
                )
            ):
                result = result.scaled(
                    requested_size,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )

        if size is not None:
            size.setWidth(result.width())
            size.setHeight(result.height())
        return result
