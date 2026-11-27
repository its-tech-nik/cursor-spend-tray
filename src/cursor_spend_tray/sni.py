"""Plasma StatusNotifierItem that keeps Activate(x, y) click coordinates.

Qt's QSystemTrayIcon D-Bus backend always returns empty geometry() and never
surfaces the x/y Plasma passes on Activate. We register our own SNI so popup
placement can follow the tray icon (top or bottom panel).

Icon delivery notes (Plasma 6):
- ``IconThemePath`` must end with ``/icons`` or Plasma's custom KIconLoader is
  ignored (see plasma-workspace StatusNotifierItemSource).
- ``IconName`` must NOT share a hyphen-prefix with the packaged hicolor id
  ``cursor-spend-tray``. KIconLoader strips suffixes, so names like
  ``cursor-spend-tray-3`` resolve to the static bars glyph in
  ``/usr/share/icons/hicolor/.../cursor-spend-tray.png``.
"""

from __future__ import annotations

import logging
import os
import tempfile
from pathlib import Path

from PyQt6.QtCore import (
    QObject,
    QPoint,
    pyqtClassInfo,
    pyqtProperty,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtDBus import QDBusAbstractAdaptor, QDBusConnection, QDBusMessage
from PyQt6.QtGui import QIcon, QPixmap

log = logging.getLogger(__name__)

_SNI_PATH = "/StatusNotifierItem"
_SNI_IFACE = "org.kde.StatusNotifierItem"
_WATCHER_SERVICE = "org.kde.StatusNotifierWatcher"
_WATCHER_PATH = "/StatusNotifierWatcher"
_WATCHER_IFACE = "org.kde.StatusNotifierWatcher"

# Must not share a hyphen-prefix with the packaged hicolor icon name.
_ICON_BASE = "cst-auto-pct"


@pyqtClassInfo("D-Bus Interface", _SNI_IFACE)
class _StatusNotifierAdaptor(QDBusAbstractAdaptor):
    def __init__(self, item: StatusNotifierItem) -> None:
        super().__init__(item)
        self.setAutoRelaySignals(True)

    def _item(self) -> StatusNotifierItem:
        return self.parent()  # type: ignore[return-value]

    @pyqtProperty(str)
    def Category(self) -> str:
        return "ApplicationStatus"

    @pyqtProperty(str)
    def Id(self) -> str:
        return self._item().item_id

    @pyqtProperty(str)
    def Title(self) -> str:
        return self._item().title

    @pyqtProperty(str)
    def Status(self) -> str:
        return "Active"

    @pyqtProperty(int)
    def WindowId(self) -> int:
        return 0

    @pyqtProperty(bool)
    def ItemIsMenu(self) -> bool:
        # Left click must call Activate(x, y) so we receive icon coordinates.
        return False

    @pyqtProperty(str)
    def IconName(self) -> str:
        return self._item().icon_name

    @pyqtProperty(str)
    def IconThemePath(self) -> str:
        return self._item().icon_theme_path

    @pyqtProperty(str)
    def OverlayIconName(self) -> str:
        return ""

    @pyqtProperty(str)
    def AttentionIconName(self) -> str:
        return ""

    @pyqtProperty(str)
    def AttentionMovieName(self) -> str:
        return ""

    @pyqtProperty("QVariant")
    def ToolTip(self):
        # Spec: (sa(iiay)ss) — icon-name, icon-pixmap[], title, description
        item = self._item()
        return ["", [], item.tooltip_title, item.tooltip]

    @pyqtSlot(int, int)
    def Activate(self, x: int, y: int) -> None:
        self._item().handle_activate(x, y)

    @pyqtSlot(int, int)
    def SecondaryActivate(self, x: int, y: int) -> None:
        # Plasma: typically middle-click on the tray icon.
        self._item().handle_secondary_activate(x, y)

    @pyqtSlot(int, int)
    def ContextMenu(self, x: int, y: int) -> None:
        self._item().handle_context_menu(x, y)

    @pyqtSlot(int, str)
    def Scroll(self, _delta: int, _orientation: str) -> None:
        return

    @pyqtSlot(str)
    def ProvideXdgActivationToken(self, _token: str) -> None:
        return


class StatusNotifierItem(QObject):
    """Tray icon via org.kde.StatusNotifierItem (Plasma-compatible)."""

    activated = pyqtSignal(QPoint)
    secondary_activated = pyqtSignal(QPoint)
    context_menu_requested = pyqtSignal(QPoint)

    def __init__(
        self,
        title: str = "Cursor Spend",
        item_id: str = "cursor-spend-tray",
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.title = title
        self.item_id = item_id
        self.tooltip_title = title
        self.tooltip = title
        # Temp theme root …/<tmp>/icons  (Plasma requires the leaf dir name "icons").
        self._theme_root = Path(tempfile.mkdtemp(prefix="cursor-spend-tray-theme-"))
        self._icon_dir = self._theme_root / "icons"
        self._icon_dir.mkdir()
        self.icon_theme_path = str(self._icon_dir)
        self.icon_name = _ICON_BASE
        self._icon_file = self._icon_dir / f"{self.icon_name}.png"
        self._icon_gen = 0
        self._registered = False
        self._bus = QDBusConnection.sessionBus()
        self._adaptor = _StatusNotifierAdaptor(self)

    def show(self) -> None:
        if self._registered:
            return
        if not self._bus.isConnected():
            raise RuntimeError("No D-Bus session bus; cannot register tray icon.")

        if not self._bus.registerObject(
            _SNI_PATH,
            self,
            QDBusConnection.RegisterOption.ExportAdaptors,
        ):
            raise RuntimeError(f"Failed to register {_SNI_PATH} on D-Bus.")

        service = self._bus.baseService()
        msg = QDBusMessage.createMethodCall(
            _WATCHER_SERVICE,
            _WATCHER_PATH,
            _WATCHER_IFACE,
            "RegisterStatusNotifierItem",
        )
        msg.setArguments([service])
        reply = self._bus.call(msg)
        if reply.type() == QDBusMessage.MessageType.ErrorMessage:
            msg.setArguments([f"{service}{_SNI_PATH}"])
            reply = self._bus.call(msg)
            if reply.type() == QDBusMessage.MessageType.ErrorMessage:
                self._bus.unregisterObject(_SNI_PATH)
                raise RuntimeError(
                    f"StatusNotifierWatcher register failed: {reply.errorMessage()}"
                )

        self._registered = True
        log.info("Registered StatusNotifierItem %s%s", service, _SNI_PATH)

    def hide(self) -> None:
        if not self._registered:
            return
        self._bus.unregisterObject(_SNI_PATH)
        self._registered = False

    def set_icon(self, icon: QIcon) -> None:
        sizes = icon.availableSizes()
        pix = icon.pixmap(sizes[0]) if sizes else icon.pixmap(64, 64)
        if pix.isNull():
            pix = QPixmap(64, 64)
            pix.fill()
        # Rotate IconName + file so Plasma reloads instead of caching the old glyph.
        self._icon_gen = (self._icon_gen + 1) % 10000
        self.icon_name = f"{_ICON_BASE}-{self._icon_gen}"
        new_file = self._icon_dir / f"{self.icon_name}.png"
        if not pix.save(str(new_file), "PNG"):
            log.warning("Failed to write tray icon to %s", new_file)
            return
        old = self._icon_file
        self._icon_file = new_file
        if old != new_file and old.exists():
            try:
                old.unlink()
            except OSError:
                pass
        os.utime(self._icon_file, None)
        if self._registered:
            self._emit(_SNI_IFACE, "NewIcon")
            self._emit(_SNI_IFACE, "NewIconThemePath")

    def set_tooltip(self, text: str, title: str | None = None) -> None:
        self.tooltip = text
        self.tooltip_title = title if title is not None else self.title
        if self._registered:
            self._emit(_SNI_IFACE, "NewToolTip")

    def handle_activate(self, x: int, y: int) -> None:
        log.info("SNI Activate at %s,%s", x, y)
        self.activated.emit(QPoint(x, y))

    def handle_secondary_activate(self, x: int, y: int) -> None:
        log.info("SNI SecondaryActivate at %s,%s", x, y)
        self.secondary_activated.emit(QPoint(x, y))

    def handle_context_menu(self, x: int, y: int) -> None:
        log.info("SNI ContextMenu at %s,%s", x, y)
        self.context_menu_requested.emit(QPoint(x, y))

    def _emit(self, iface: str, name: str) -> None:
        self._bus.send(QDBusMessage.createSignal(_SNI_PATH, iface, name))

    def cleanup(self) -> None:
        self.hide()
        try:
            if self._icon_file.exists():
                self._icon_file.unlink()
            self._icon_dir.rmdir()
            self._theme_root.rmdir()
        except OSError:
            pass
