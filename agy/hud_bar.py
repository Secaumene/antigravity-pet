"""Qt port of agy-hud-bar: a small always-on-top telemetry card.

A narrow vertical card, one metric per row: ⚡ tok/s, the 5-hour and weekly
quota (each with a bar), cache hit rate, context used.

It either rides along under/above the pet ("attached") or floats freely where
the user drops it ("floating"), e.g. next to Antigravity's composer.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QAction, QActionGroup, QColor, QMouseEvent, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QVBoxLayout,
    QWidget,
)

from app.i18n import tr
from .telemetry import LiveSnapshot, format_reset_countdown, format_tokens

TAIL = 9  # height of the dialog tail that points at the pet
APPEARANCES = {
    "dialog": ("对话框（指向桌宠的漫画卡片）", ""),
    "capsule": ("暗紫星夜胶囊", "background:rgba(32,24,58,238);border:1px solid rgba(167,139,250,145);"),
    "seamless": ("无边框融合（透明底）", "background:rgba(15,23,42,136);border:1px solid rgba(255,255,255,28);"),
    "glass": ("轻透紫雾毛玻璃", "background:rgba(32,24,58,192);border:1px solid rgba(196,181,253,115);"),
}
SOURCE_NAMES = {
    "ls": "语言服务实时",
    "pet_live": "AGY 桌宠插件实时",
    "hud_live": "Token Meter 侧边栏",
    "cli": "AGY CLI 本地实时",
    "ssh_cli": "SSH AGY CLI 远程实时",
    "transcript": "本地会话日志（离线）",
}


def _rgb(hex_color: str) -> str:
    return f"color:{hex_color};"


class QuotaBar(QWidget):
    """A thin rounded bar showing how much of a quota window is left."""

    def __init__(self) -> None:
        super().__init__()
        self.setFixedSize(64, 6)
        self.fraction: float | None = None
        self.color = QColor("#34D399")
        self._seamless = False

    def set_seamless(self, seamless: bool) -> None:
        flag = bool(seamless)
        if flag != self._seamless:
            self._seamless = flag
            self.update()

    def set_value(self, percent: float | None, color: str) -> None:
        self.fraction = None if percent is None else max(0.0, min(1.0, percent / 100.0))
        self.color = QColor(color)
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 54 if self._seamless else 34))
        painter.drawRoundedRect(QRectF(self.rect()), 3, 3)
        if self.fraction:
            fill = QRectF(0, 0, self.width() * self.fraction, self.height())
            painter.setBrush(self.color)
            painter.drawRoundedRect(fill, 3, 3)


class HudBar(QWidget):
    settings_changed = Signal()
    hover_changed = Signal(bool)

    def __init__(
        self,
        *,
        settings: dict,
        on_open_meter: Callable[[], None],
        on_refresh: Callable[[], None],
        on_pin: Callable[[str], None],
        on_hide: Callable[[], None],
    ) -> None:
        super().__init__(
            None,
            Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowTitle("AGY HUD")
        self.settings = settings
        self._on_open_meter = on_open_meter
        self._on_refresh = on_refresh
        self._on_pin = on_pin
        self._on_hide = on_hide
        self._drag_from: QPoint | None = None
        self._conversations: list[tuple[str, str]] = []
        self._pet_rect: QRect | None = None
        self.hovered: bool = False
        self.menu_open: bool = False

        self._tail_dir: str | None = None  # "down" (HUD above pet), "up" (below) or None
        self._outer = QVBoxLayout(self)
        self._outer.setContentsMargins(0, 0, 0, 0)
        outer = self._outer
        self.pill = QFrame()
        self.pill.setObjectName("pill")
        outer.addWidget(self.pill)
        self.card = self._build_card()
        outer.addWidget(self.card)
        # One metric per row; the quota is two rows (5-hour, weekly) with bars.
        grid = QGridLayout(self.pill)
        grid.setContentsMargins(10, 6, 10, 7)
        grid.setHorizontalSpacing(6)
        grid.setVerticalSpacing(3)

        self.dot = QLabel("●")
        self.speed = QLabel("— tok/s")
        self.quota_5h = QLabel("—")
        self.quota_week = QLabel("—")
        self.quota_5h_bar = QuotaBar()
        self.quota_week_bar = QuotaBar()
        self.cache = QLabel("—%")
        self.context = QLabel("—")
        self._last_snapshot: LiveSnapshot | None = None
        self._pill_muted_labels: list[QLabel] = []
        self._pill_shadow_labels: list[QLabel] = [self.speed, self.quota_5h, self.quota_week, self.cache, self.context]
        head = QHBoxLayout()
        head.setSpacing(4)
        head.addWidget(self.dot)
        bolt = self._muted("⚡", "#38BDF8")
        self._pill_shadow_labels.append(bolt)
        head.addWidget(bolt)
        head.addWidget(self.speed)
        head.addStretch(1)
        grid.addLayout(head, 0, 0, 1, 3)
        self._pill_week_cap = self._muted(tr("hud.cap.week"))
        self._pill_5h_cap = self._muted("5h")
        for row, (cap, bar, value) in enumerate(
            ((self._pill_5h_cap, self.quota_5h_bar, self.quota_5h), (self._pill_week_cap, self.quota_week_bar, self.quota_week)),
            start=1,
        ):
            self._pill_muted_labels.append(cap)
            self._pill_shadow_labels.append(cap)
            grid.addWidget(cap, row, 0)
            grid.addWidget(bar, row, 1, Qt.AlignmentFlag.AlignVCenter)
            grid.addWidget(value, row, 2, Qt.AlignmentFlag.AlignRight)
            value.setStyleSheet(_rgb("#9CA3AF") + "font-weight:600;")
        self._pill_cache_cap = self._muted(tr("hud.cap.cache"))
        self._pill_ctx_cap = self._muted(tr("hud.cap.context"))
        for row, (cap, value) in enumerate(((self._pill_cache_cap, self.cache), (self._pill_ctx_cap, self.context)), start=3):
            self._pill_muted_labels.append(cap)
            self._pill_shadow_labels.append(cap)
            grid.addWidget(cap, row, 0)
            grid.addWidget(value, row, 1, 1, 2, Qt.AlignmentFlag.AlignRight)
        for label, color in ((self.speed, "#E5E7EB"), (self.cache, "#2DD4BF"), (self.context, "#C4B5FD")):
            label.setStyleSheet(_rgb(color) + "font-weight:600;")
        self.dot.setStyleSheet("color:#6B7280;font-size:8px;")
        self.setStyleSheet("QLabel{font-family:'Segoe UI','Microsoft YaHei UI';font-size:12px;background:transparent;border:none;}")
        self.apply_appearance()
        self.pill.setToolTip(tr("hud.loading"))

    # ----- construction helpers ---------------------------------------------

    @staticmethod
    def _muted(text: str, color: str = "#9CA3AF") -> QLabel:
        label = QLabel(text)
        label.setStyleSheet(_rgb(color))
        return label

    def _build_card(self) -> QFrame:
        card = QFrame()
        card.setObjectName("card")
        card.setFixedWidth(290)
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 7, 12, 8)
        layout.setSpacing(3)
        head = QHBoxLayout()
        head.setSpacing(5)
        self.card_dot = QLabel("●")
        self.card_title = QLabel(tr("hud.waiting"))
        self.card_title.setStyleSheet("color:#12395b;font-weight:700;font-size:11px;")
        self.card_model = QLabel("")
        self.card_model.setStyleSheet("color:#6b7f95;font-size:10px;")
        head.addWidget(self.card_dot)
        head.addWidget(self.card_title, 1)
        layout.addLayout(head)
        layout.addWidget(self.card_model)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(1)
        self.card_values: dict[str, QLabel] = {}
        self._card_captions: dict[str, QLabel] = {}
        captions = (("speed", "hud.card.speed"), ("cache", "hud.card.cache"), ("context", "hud.card.context"))
        for index, (key, i18n_key) in enumerate(captions):
            cap = QLabel(tr(i18n_key))
            cap.setStyleSheet("color:#6b7f95;font-size:11px;")
            self._card_captions[key] = cap
            value = QLabel("—")
            value.setStyleSheet("color:#12395b;font-weight:700;font-size:12px;")
            self.card_values[key] = value
            grid.addWidget(cap, index // 2, (index % 2) * 2)
            grid.addWidget(value, index // 2, (index % 2) * 2 + 1)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.addLayout(grid)
        # Two quota rows: 5-hour window above, weekly below.
        quota = QGridLayout()
        quota.setHorizontalSpacing(6)
        quota.setVerticalSpacing(1)
        for row, (key, i18n_key) in enumerate((("quota_5h", "hud.card.quota_5h"), ("quota_week", "hud.card.quota_week"))):
            cap = QLabel(tr(i18n_key))
            cap.setStyleSheet("color:#6b7f95;font-size:11px;")
            self._card_captions[key] = cap
            value = QLabel("—")
            value.setStyleSheet("color:#12395b;font-weight:700;font-size:12px;")
            reset = QLabel("")
            reset.setStyleSheet("color:#8a9bb0;font-size:10px;")
            self.card_values[key] = value
            self.card_values[key + "_reset"] = reset
            quota.addWidget(cap, row, 0)
            quota.addWidget(value, row, 1)
            quota.addWidget(reset, row, 2, Qt.AlignmentFlag.AlignRight)
        quota.setColumnStretch(2, 1)
        layout.addLayout(quota)
        return card

    def retranslate(self) -> None:
        self._pill_week_cap.setText(tr("hud.cap.week"))
        self._pill_cache_cap.setText(tr("hud.cap.cache"))
        self._pill_ctx_cap.setText(tr("hud.cap.context"))
        for key, i18n_key in (
            ("speed", "hud.card.speed"),
            ("cache", "hud.card.cache"),
            ("context", "hud.card.context"),
            ("quota_5h", "hud.card.quota_5h"),
            ("quota_week", "hud.card.quota_week"),
        ):
            if key in self._card_captions:
                self._card_captions[key].setText(tr(i18n_key))
        if self._last_snapshot is not None:
            self.update_snapshot(self._last_snapshot)
        else:
            self.card_title.setText(tr("hud.waiting"))
            self.pill.setToolTip(tr("hud.loading"))
            self.card.setToolTip(self.pill.toolTip())
            self.adjustSize()

    @property
    def dialog(self) -> bool:
        return self.settings.get("hud_appearance", "capsule") == "dialog"

    def _sync_tail_margins(self) -> None:
        top = TAIL if self.dialog and self._tail_dir == "up" else 0
        bottom = TAIL if self.dialog and self._tail_dir == "down" else 0
        self._outer.setContentsMargins(0, top, 0, bottom)

    def paintEvent(self, _event) -> None:
        if not self.dialog:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        body = QRectF(self.card.geometry()).adjusted(0.5, 0.5, -0.5, -0.5)
        path = QPainterPath()
        path.addRoundedRect(body, 10, 10)
        if self._tail_dir in {"up", "down"} and self._pet_rect is not None:
            tip_x = min(max(self._pet_rect.center().x() - self.x(), body.left() + 18), body.right() - 18)
            if self._tail_dir == "down":
                base_y, tip_y = body.bottom() - 1, body.bottom() + TAIL - 1
            else:
                base_y, tip_y = body.top() + 1, body.top() - TAIL + 1
            tail = QPainterPath()
            tail.addPolygon(QPolygonF([QPointF(tip_x - 8, base_y), QPointF(tip_x + 8, base_y), QPointF(tip_x, tip_y)]))
            path = path.united(tail)
        painter.setPen(QPen(QColor("#a78bfa"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(QColor(255, 253, 251, 252))
        painter.drawPath(path)

    def apply_appearance(self) -> None:
        key = self.settings.get("hud_appearance", "capsule")
        style = APPEARANCES.get(key, APPEARANCES["capsule"])[1]
        is_seamless = key == "seamless"
        self.pill.setVisible(not self.dialog)
        self.card.setVisible(self.dialog)
        self.card.setStyleSheet("QFrame#card{background:transparent;border:none;}")
        self._sync_tail_margins()
        self.pill.setStyleSheet(f"QFrame#pill{{{style}border-radius:9px;}}")
        self.quota_5h_bar.set_seamless(is_seamless)
        self.quota_week_bar.set_seamless(is_seamless)
        caption_color = "#E2E8F0" if is_seamless else "#9CA3AF"
        for label in self._pill_muted_labels:
            label.setStyleSheet(_rgb(caption_color))
        self.speed.setStyleSheet(_rgb("#F8FAFC" if is_seamless else "#E5E7EB") + "font-weight:600;")
        for label in self._pill_shadow_labels:
            if is_seamless:
                shadow = QGraphicsDropShadowEffect(label)
                shadow.setBlurRadius(4)
                shadow.setOffset(0, 1)
                shadow.setColor(QColor(0, 0, 0, 190))
                label.setGraphicsEffect(shadow)
            else:
                label.setGraphicsEffect(None)
        locked = self.settings.get("hud_mode") == "floating" and self.settings.get("hud_locked", False)
        self.setCursor(Qt.CursorShape.ArrowCursor if locked else Qt.CursorShape.SizeAllCursor)
        self.adjustSize()

    # ----- data ---------------------------------------------------------------

    def update_snapshot(self, snap: LiveSnapshot | None) -> None:
        self._last_snapshot = snap
        if snap is None:
            self.dot.setStyleSheet("color:#6B7280;font-size:8px;")
            self.card_dot.setStyleSheet("color:#9ca3af;font-size:8px;")
            self.card_title.setText(tr("hud.not_running"))
            self.pill.setToolTip(tr("hud.waiting_tip"))
            self.card.setToolTip(self.pill.toolTip())
            return
        self._conversations = snap.conversations
        self.dot.setStyleSheet(f"color:{'#22D3EE' if snap.running else '#34D399'};font-size:8px;")
        rate = snap.display_rate
        self.speed.setText(f"{rate:.1f} tok/s" if rate else "— tok/s")

        is_seamless = self.settings.get("hud_appearance", "capsule") == "seamless"
        none_color = "#CBD5E1" if is_seamless else "#9CA3AF"
        for label, bar, kind in ((self.quota_5h, self.quota_5h_bar, "5h"), (self.quota_week, self.quota_week_bar, "week")):
            q, _reset = snap.quota_for(kind)
            label.setText(f"{q:.0f}%" if q is not None else "—")
            color = none_color if q is None else "#F87171" if q <= 15 else "#FBBF24" if q <= 35 else "#34D399"
            label.setStyleSheet(_rgb(color) + "font-weight:600;")
            bar.set_value(q, color)
        self.cache.setText(f"{snap.cache_hit_pct:.1f}%")
        pct = snap.context_pct
        self.context.setText(f"{format_tokens(snap.context_used_tokens)} · {pct:.0f}%")
        ctx_color = "#F87171" if pct >= 80 else "#FBBF24" if pct >= 55 else "#C4B5FD"
        self.context.setStyleSheet(_rgb(ctx_color) + "font-weight:600;")

        self._update_card(snap)

        def fmt_rate(value: float | None) -> str:
            return f"{value:.1f} tok/s" if value else "—"

        ttft = f"{snap.latest_ttft_ms / 1000:.2f}s" if snap.latest_ttft_ms else "—"
        quota_lines = []
        for kind, caption in (("5h", tr("hud.quota_5h_name")), ("week", tr("hud.quota_week_name"))):
            q, reset = snap.quota_for(kind)
            if q is None:
                quota_lines.append(f"{caption} —")
            else:
                countdown = format_reset_countdown(reset)
                quota_lines.append(f"{caption} {q:.1f}%" + (f" ({countdown})" if countdown else ""))
        quota_detail = " | ".join(quota_lines)
        mode = tr("hud.mode.pinned") if self.settings.get("pinned_conversation") else tr("hud.mode.auto")
        source_label = tr(f"hud.source.{snap.source}") if snap.source in SOURCE_NAMES else snap.source
        self.pill.setToolTip(
            "\n".join(
                (
                    tr("hud.tip.session", title=snap.title, mode=mode),
                    tr("hud.tip.model", selected=snap.selected_model_label, last=snap.last_step_model_label),
                    "────────────────────────────",
                    tr("hud.tip.speed", latest=self.speed.text(), avg=fmt_rate(snap.avg_decode_tps), e2e=fmt_rate(snap.latest_e2e_tps), ttft=ttft),
                    tr("hud.tip.quota", detail=quota_detail),
                    tr("hud.tip.cache", pct=snap.cache_hit_pct),
                    tr("hud.tip.context", used=snap.context_used_tokens, limit=snap.context_limit_tokens, pct=pct),
                    tr("hud.tip.total", total=format_tokens(snap.cumulative_total_tokens)),
                    tr("hud.tip.source", source=source_label),
                    "────────────────────────────",
                    tr("hud.tip.footer"),
                )
            )
        )
        self.card.setToolTip(self.pill.toolTip())
        self.adjustSize()
        if self._pet_rect is not None:
            self.follow_pet(
                self._pet_rect,
                getattr(self, "_sprite_top", None),
                prefer_above=getattr(self, "_prefer_above", False),
            )

    def _update_card(self, snap: LiveSnapshot) -> None:
        self.card_dot.setStyleSheet(f"color:{'#0ea5e9' if snap.running else '#10b981'};font-size:8px;")
        title = (snap.title or tr("hud.cur_session")).strip()
        metrics = self.card_title.fontMetrics()
        prefix = tr("hud.running_prefix") if snap.running else ""
        self.card_title.setText(metrics.elidedText(prefix + title, Qt.TextElideMode.ElideRight, 238))
        pinned = tr("hud.pinned_tag") if self.settings.get("pinned_conversation") else ""
        self.card_model.setText(f"{snap.model_for_form or tr('hud.unknown_model')} {pinned}".strip())
        rate = snap.display_rate
        self.card_values["speed"].setText(f"{rate:.1f} tok/s" if rate else "—")
        for key, kind in (("quota_5h", "5h"), ("quota_week", "week")):
            quota, reset = snap.quota_for(kind)
            self.card_values[key].setText(f"{quota:.0f}%" if quota is not None else "—")
            quota_color = "#9ca3af" if quota is None else "#dc2626" if quota <= 15 else "#d97706" if quota <= 35 else "#059669"
            self.card_values[key].setStyleSheet(f"color:{quota_color};font-weight:700;font-size:12px;")
            self.card_values[key + "_reset"].setText(format_reset_countdown(reset) if quota is not None else tr("hud.no_data"))
        self.card_values["cache"].setText(f"{snap.cache_hit_pct:.1f}%")
        pct = snap.context_pct
        self.card_values["context"].setText(f"{format_tokens(snap.context_used_tokens)}·{pct:.0f}%")
        ctx_color = "#dc2626" if pct >= 80 else "#d97706" if pct >= 55 else "#7c3aed"
        self.card_values["context"].setStyleSheet(f"color:{ctx_color};font-weight:700;font-size:12px;")

    # ----- positioning ------------------------------------------------------

    @property
    def attached(self) -> bool:
        return self.settings.get("hud_mode", "attached") != "floating"

    def follow_pet(self, pet_rect: QRect, sprite_top: int | None = None, *, prefer_above: bool = False) -> None:
        """Sit just below the pet; if the pet stands on the screen edge, sit
        above ``sprite_top`` (the caller moves it above the speech bubble while
        one is showing)."""
        self._pet_rect = QRect(pet_rect)
        self._sprite_top = sprite_top
        self._prefer_above = prefer_above
        if not self.attached:
            if self._tail_dir is not None:
                self._tail_dir = None
                self._sync_tail_margins()
                self.adjustSize()
                self.update()
            return
        screen = QApplication.screenAt(pet_rect.center()) or QApplication.primaryScreen()
        area = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        below = pet_rect.bottom() + 2
        # Decide the side first so the size includes the tail on that side.
        place_below = not prefer_above and below + self.height() + TAIL <= area.bottom()
        tail_dir = "up" if place_below else "down"
        if tail_dir != self._tail_dir:
            self._tail_dir = tail_dir
            self._sync_tail_margins()
            self.adjustSize()
        x = pet_rect.center().x() - self.width() // 2
        if place_below:
            y = below
        else:
            top = sprite_top if sprite_top is not None else pet_rect.top()
            y = top - self.height() - 2
            would_overlap = QRect(x, y, self.width(), self.height()).intersects(pet_rect)
            if y < area.top() or would_overlap:
                side_left = pet_rect.left() - self.width() - 8
                side_right = pet_rect.right() + 8
                if side_left >= area.left() or side_right + self.width() - 1 <= area.right():
                    self._tail_dir = None
                    self._sync_tail_margins()
                    self.adjustSize()
                    x = side_left if side_left >= area.left() else side_right
                    y = max(area.top() + 4, min(pet_rect.top(), area.bottom() - self.height() + 1))
        x = max(area.left(), min(x, area.right() - self.width() + 1))
        y = max(area.top(), min(y, area.bottom() - self.height() + 1))
        if (x, y) != (self.x(), self.y()):
            self.move(x, y)
        if self.dialog:
            self.update()  # the tail tracks the pet's centre

    def restore_floating_position(self) -> None:
        x, y = self.settings.get("hud_x"), self.settings.get("hud_y")
        screen = QApplication.primaryScreen()
        area = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)
        if isinstance(x, int) and isinstance(y, int) and area.adjusted(-60, -10, 0, 0).contains(QPoint(x, y)):
            self.move(x, y)
        else:
            self.move(area.center().x() - self.width() // 2, area.bottom() - 78)

    # ----- mouse ------------------------------------------------------------

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and not self.attached and not self.settings.get("hud_locked"):
            self._drag_from = event.globalPosition().toPoint() - self.pos()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_from is not None:
            self.move(event.globalPosition().toPoint() - self._drag_from)

    def mouseReleaseEvent(self, _event: QMouseEvent) -> None:
        if self._drag_from is not None:
            self._drag_from = None
            self.settings["hud_x"], self.settings["hud_y"] = self.x(), self.y()
            self.settings_changed.emit()

    def enterEvent(self, event) -> None:
        self.hovered = True
        self.hover_changed.emit(True)
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:
        self.hovered = False
        self.hover_changed.emit(False)
        super().leaveEvent(event)

    def hideEvent(self, event) -> None:
        self.hovered = False
        super().hideEvent(event)

    def mouseDoubleClickEvent(self, _event: QMouseEvent) -> None:
        self._on_open_meter()

    def contextMenuEvent(self, event) -> None:
        menu = QMenu(self)

        def toggle(text: str, checked: bool, callback: Callable[[], None]) -> QAction:
            action = menu.addAction(text)
            action.setCheckable(True)
            action.setChecked(checked)
            action.triggered.connect(callback)
            return action

        toggle(tr("hud.menu.attached"), self.attached, lambda: self._set_mode("attached"))
        toggle(tr("hud.menu.floating"), not self.attached, lambda: self._set_mode("floating"))
        if self.attached:
            toggle(tr("hud.menu.hover_only"), bool(self.settings.get("hud_hover_only", False)), self._toggle_hover_only)
        menu.addSeparator()
        pinned = self.settings.get("pinned_conversation", "")
        toggle(tr("hud.menu.auto_follow"), not pinned, lambda: self._on_pin(""))
        if self._conversations:
            sub = menu.addMenu(tr("hud.menu.pin_session"))
            for cid, title in self._conversations:
                act = sub.addAction(title or cid[:8])
                act.setCheckable(True)
                act.setChecked(cid == pinned)
                act.triggered.connect(lambda _c=False, value=cid: self._on_pin(value))
        menu.addSeparator()
        style = menu.addMenu(tr("hud.menu.appearance"))
        group = QActionGroup(style)
        for key in APPEARANCES:
            act = style.addAction(tr(f"hud.appearance.{key}"))
            act.setCheckable(True)
            act.setChecked(self.settings.get("hud_appearance", "capsule") == key)
            group.addAction(act)
            act.triggered.connect(lambda _c=False, value=key: self._set_appearance(value))
        if not self.attached:
            toggle(tr("hud.menu.lock_pos"), bool(self.settings.get("hud_locked")), self._toggle_lock)
        menu.addAction(tr("hud.menu.open_meter"), self._on_open_meter)
        menu.addAction(tr("hud.menu.refresh"), self._on_refresh)
        menu.addSeparator()
        menu.addAction(tr("hud.menu.hide"), self._on_hide)
        self.menu_open = True
        try:
            menu.exec(event.globalPos())
        finally:
            self.menu_open = False
            self.hover_changed.emit(self.hovered)

    def _set_mode(self, mode: str) -> None:
        self.settings["hud_mode"] = mode
        if mode == "floating":
            if not isinstance(self.settings.get("hud_x"), int):
                self.settings["hud_x"], self.settings["hud_y"] = self.x(), self.y()
            self.restore_floating_position()
        elif self._pet_rect is not None:
            self.follow_pet(self._pet_rect)
        self.apply_appearance()
        self.settings_changed.emit()

    def _set_appearance(self, key: str) -> None:
        self.settings["hud_appearance"] = key
        self.apply_appearance()
        self.settings_changed.emit()

    def _toggle_lock(self) -> None:
        self.settings["hud_locked"] = not bool(self.settings.get("hud_locked"))
        self.apply_appearance()
        self.settings_changed.emit()

    def _toggle_hover_only(self) -> None:
        new_val = not bool(self.settings.get("hud_hover_only", False))
        self.settings["hud_hover_only"] = new_val
        if new_val:
            self.settings["hud_enabled"] = True
            self.hovered = False
        self.settings_changed.emit()
