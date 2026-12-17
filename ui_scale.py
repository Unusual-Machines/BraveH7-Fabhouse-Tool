"""Screen-relative sizing, so the UI fits machines smaller than the dev box.

Every size in this app was picked against a 1080p screen. On a 1366x768 or
1280x720 laptop several of them were larger than the screen itself — and when
the oversized value is a *minimum* size, the user cannot drag the window back:
the bottom simply sits off-screen, buttons and all.

Two tools, deliberately separate:

* ``sp()`` scales a design-time pixel value. The factor is the screen height
  over a 1080p baseline, clamped to ``(_MIN_SCALE, 1.0)`` — so on 1080p and
  above it returns the value unchanged and nothing moves, and it only ever
  shrinks. Scaling *up* on a 4K panel would make the app balloon, since Qt
  already handles HiDPI through the device pixel ratio.
* ``clamp_to_screen()`` is the backstop for whole windows: it caps the minimum
  size as well as the current size, because a minimum past the screen edge is
  the failure that cannot be recovered from.

Nothing here may be called at import time: ``Frontend.constants`` is imported
by ``Backend.model_cache`` long before a ``QApplication`` exists, and querying
screens without one returns nothing. Call these when building widgets. With no
application yet they fall back to a 1080p assumption rather than raising.
"""

from __future__ import annotations

from PySide6.QtCore import QRect
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QWidget

_BASE_HEIGHT_PX = 1080.0
# 0.62 keeps a 720p screen usable without shrinking text to nothing.
_MIN_SCALE = 0.62
_FALLBACK = QRect(0, 0, 1920, 1080)


def available_geometry(widget: QWidget | None = None) -> QRect:
    """Usable area (taskbar excluded) of the screen ``widget`` is on."""
    if QGuiApplication.instance() is None:
        return _FALLBACK
    screen = None
    if widget is not None:
        screen = widget.screen()
    if screen is None:
        screen = QGuiApplication.primaryScreen()
    if screen is None:
        return _FALLBACK
    geometry = screen.availableGeometry()
    if geometry.width() <= 0 or geometry.height() <= 0:
        return _FALLBACK
    return geometry


def scale(widget: QWidget | None = None) -> float:
    """1.0 on 1080p and larger, shrinking towards ``_MIN_SCALE`` below that."""
    height = available_geometry(widget).height()
    return max(_MIN_SCALE, min(1.0, height / _BASE_HEIGHT_PX))


def sp(pixels: float, widget: QWidget | None = None) -> int:
    """Scale one design-time pixel value for this screen."""
    return max(1, int(round(pixels * scale(widget))))


def clamp_to_screen(
    widget: QWidget,
    *,
    width_frac: float = 0.92,
    height_frac: float = 0.90,
) -> None:
    """Fit a window to its screen without squashing it below its content.

    Two failure modes, and it has to avoid both:

    * A minimum larger than the screen strands the bottom of the window
      off-display, and Qt will not shrink below a minimum, so the user cannot
      drag it back. Hence the cap.
    * Shrinking to the screen without asking what the content needs clips it.
      An explicit ``setMinimumSize`` *overrides* the layout's own minimum in
      Qt, so capping the minimum and then resizing to the old size silently
      cut the bottom off the log window — 520px of window for 651px of
      content. So grow to ``minimumSizeHint`` first, and only then cap.

    When the content genuinely needs more than the screen, the screen wins:
    a window you can see and move beats one sized correctly and unreachable.
    """
    avail = available_geometry(widget)
    max_w = max(240, int(avail.width() * width_frac))
    max_h = max(200, int(avail.height() * height_frac))

    needed = widget.minimumSizeHint()
    need_w = max(widget.minimumWidth(), needed.width())
    need_h = max(widget.minimumHeight(), needed.height())

    widget.setMinimumSize(min(need_w, max_w), min(need_h, max_h))
    widget.resize(
        min(max(widget.width(), need_w), max_w),
        min(max(widget.height(), need_h), max_h),
    )


def centre_on_screen(widget: QWidget, *, vertical_only: bool = False) -> None:
    """Centre ``widget`` in its screen's usable area, then nudge it fully on.

    ``vertical_only`` keeps the horizontal position, which is what a window
    that just grew or shrank vertically wants: it stays put sideways instead
    of jumping across the display.
    """
    avail = available_geometry(widget)
    frame = widget.frameGeometry()

    y = avail.y() + max(0, (avail.height() - frame.height()) // 2)
    x = frame.x() if vertical_only else avail.x() + max(
        0, (avail.width() - frame.width()) // 2
    )

    # Even centred, a window taller than the screen would hang off the bottom.
    x = min(max(x, avail.x()), max(avail.x(), avail.right() - frame.width() + 1))
    y = min(max(y, avail.y()), max(avail.y(), avail.bottom() - frame.height() + 1))
    widget.move(x, y)
