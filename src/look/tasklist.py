"""左边的任务列表：按用途分组，右边是运行键或开关。背后的玻璃由窗口底图画，这里只画字、图标和选中的那一格。"""
from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QLinearGradient, QPainter, QPen
from PySide6.QtWidgets import QToolTip, QWidget

from ok.ui.qt.tasks.tasks_page import display_name, task_active
from src import task_registry as registry
from src.look import glass
from src.look.controls import LEFT, SWITCH, blend, draw_switch, font, press, ripple, short, solid, symbol, tile, tone, tr, wide
from src.look.motion import LEAD, LIGHT, PAGE, POP, TRAIL, Spring, clock, cut, mix
from src.task_settings import assist_hint

TRIAL = '（实验）'
IDLE = '先点右上角「启动ok-sp助手」'      # 实时辅助开着、助手还没启动时，写在组名右边
WIDE, SIDE, TOP = 270, 12, 14
LOOSE, TIGHT = (44, 38, 28), (39, 30, 24)    # 行高、组名高、第一个组名高：放得下时，和最挤的时候


def symbol_of(task):
    item = registry.definition(task)
    return item.icon if item and item.icon else 'dots'


def title_of(task):
    """(名字, 是不是实验功能)"""
    name = display_name(task)
    return (name[:-len(TRIAL)], True) if name.endswith(TRIAL) else (name, False)


class Row:
    """一行：任务、位置，和它自己的几根弹簧。"""

    def __init__(self, view, task, live):
        self.task, self.live, self.y, self.lead = task, live, 0, 0
        self.name, self.trial = title_of(task)
        heard = [lambda: view.touch(self)]
        self.on, self.run = Spring(0, (.30, 1.), heard=heard), Spring(0, (.34, .80), heard=heard)
        self.hot, self.k = Spring(0, LIGHT, heard=heard), Spring(0, SWITCH, heard=heard)


class TaskList(QWidget):
    picked = Signal(object)
    play = Signal(object)
    switched = Signal(object, bool)

    def __init__(self, page):
        super().__init__(page)
        self.setFixedWidth(WIDE)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAccessibleName('任务列表')
        self.rows, self.heads, self.chosen, self.busy = [], [], None, False
        self.a, self.b = (Spring(0, TRAIL, .05, heard=[self._marked]) for _ in 'ab')
        self.mark = 0., 0.
        self.slide = Spring(0, PAGE, .05, heard=[self.update])
        self.idle = Spring(0, LIGHT, heard=[self.update])
        self.over, self.zone, self.down, self.last = None, False, None, None
        self.held, self.ink = press(self, self._spill), ripple(self, self._spill)
        self.parts, self.row, self.long, self.deep = [], LOOSE[0], 0, 0

    # 只重画动了的那几行

    def touch(self, row):
        self.update(0, int(row.y - self.slide.x) - 1, WIDE, self.row + 3)

    def _spill(self):
        if self.last:
            self.touch(self.last)

    def _marked(self):
        a, b = min(self.mark[0], self.a.x), max(self.mark[1], self.b.x)
        self.mark = self.a.x, self.b.x
        self.update(0, int(a - self.slide.x) - 8, WIDE, int(b - a) + 18)

    # 内容

    def rebuild(self, onetime, triggers):
        old = {row.task: row for row in self.rows}
        self.parts = [(title, [old.get(task) or Row(self, task, live) for task, live in items])
                      for title, items in registry.grouped(onetime, triggers)]
        self.rows = [row for _, rows in self.parts for row in rows]
        self.over = self.down = None
        self._lay()
        self.refresh(False)
        if self.chosen is not None:
            self.select(self.chosen, False)

    def _lay(self):
        """按能用的高度排：放得下时每行 44，放不下就一起缩，缩到最挤还不够才滚动。"""
        loose, tight = (2 * TOP + first + (len(self.parts) - 1) * head + len(self.rows) * row for row, head, first in (LOOSE, TIGHT))
        k = cut((self.height() - tight) / max(1, loose - tight))
        self.row, head, first = (int(mix(low, high, k) + 1e-6) for low, high in zip(TIGHT, LOOSE))
        self.heads, y = [], TOP
        for title, rows in self.parts:
            high = head if self.heads else first
            self.heads.append((title, y + high - 24 + ((LOOSE[1] - head) * .4 if self.heads else 0)))
            y += high
            for i, row in enumerate(rows):
                row.y, row.lead = y, 0 if i else high
                y += self.row
        self.long = y + TOP
        self.deep = max(0, self.long - self.height())
        if self.slide.to > self.deep:
            self.slide.jump(self.deep)
        row = self._chosen()
        if row:
            self.a.jump(row.y)
            self.b.jump(row.y + self.row)
        self.update()

    def _chosen(self):
        return next((row for row in self.rows if row.task is self.chosen), None)

    def refresh(self, animate=True):
        """运行状态和开关跟着任务走。"""
        show = animate and self.isVisible()
        busy = False
        for row in self.rows:
            if row.live:
                spring, on = row.k, bool(row.task.enabled)
            else:
                spring, on = row.run, bool(task_active(row.task))
                busy = busy or on
            if spring.to != on:
                spring.aim(on) if show else spring.jump(on)
        idle = any(row.live and assist_hint(row.task) for row in self.rows)
        if self.idle.to != idle:
            self.idle.aim(idle) if show else self.idle.jump(idle)
        if busy != self.busy:
            self.busy = busy
            self.update()

    def select(self, task, animate=True):
        row = next((r for r in self.rows if r.task is task), None)
        ahead = row is not None and row.y > self.a.to
        first = self.chosen is None or not any(r.on.to for r in self.rows)
        self.chosen = task
        show = animate and self.isVisible()
        for r in self.rows:
            on = r is row
            if r.on.to != on:
                r.on.aim(on) if show else r.on.jump(on)
        if row is None:
            return
        if show and not first:
            self.a.aim(row.y, TRAIL if ahead else LEAD)
            self.b.aim(row.y + self.row, LEAD if ahead else TRAIL)
        else:
            self.a.jump(row.y)
            self.b.jump(row.y + self.row)
        self._reveal(row, show)

    # 滚动

    def _reveal(self, row, animate=True):
        """选中的那行看不见时才滚过去；一组的第一行连组名一起露出来。"""
        to, high = self.slide.to, self.height()
        if row.y - 10 < to:
            to = row.y - max(row.lead, 10) - (TOP if row.lead else 0)
        elif row.y + self.row + 10 > to + high:
            to = row.y + self.row + TOP - high
        to = cut(to, 0, self.deep)
        if to != self.slide.to:
            self.slide.aim(to) if animate else self.slide.jump(to)

    def resizeEvent(self, event):
        """窗口高度变了直接排好，不做动画。还没露面时从最上面开始。"""
        row, high = self._chosen(), event.oldSize().height()
        fresh = not self.isVisible()
        seen = row and (fresh or self.slide.to <= row.y and row.y + self.row <= self.slide.to + high)
        if fresh:
            self.slide.jump(0)
        self._lay()
        if seen:
            self._reveal(row, False)

    def wheelEvent(self, event):
        if self.deep:
            self.slide.aim(cut(self.slide.to - (event.pixelDelta().y() or event.angleDelta().y() / 120 * 66), 0, self.deep))
            event.accept()

    # 鼠标和键盘

    def _hit(self, pos):
        """(哪一行, 是不是点在右边的键上)"""
        y = pos.y() + self.slide.x
        row = next((r for r in self.rows if r.y <= y < r.y + self.row), None)
        if row is None or not SIDE <= pos.x() <= WIDE - SIDE:
            return None, False
        return row, pos.x() > WIDE - SIDE - (60 if row.live else 44)

    def mouseMoveEvent(self, event):
        row, zone = self._hit(event.position())
        if row is not self.over:
            for r, on in ((self.over, 0), (row, 1)):
                if r is not None:
                    r.hot.aim(on)
            self.over = row
        if zone != self.zone:
            self.zone = zone
            if row:
                self.touch(row)
        self.setCursor(Qt.PointingHandCursor if row else Qt.ArrowCursor)

    def leaveEvent(self, event):
        if self.over is not None:
            self.over.hot.aim(0)
        self.over, self.zone = None, False

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        row, zone = self._hit(event.position())
        self.down = (row, zone) if row else None
        if row:
            self.last = row
            self.held.aim(1)
            if not zone:
                self.ink.start(event.position() + QPointF(0, self.slide.x), QRectF(SIDE, row.y, WIDE - 2 * SIDE, self.row))

    def mouseReleaseEvent(self, event):
        self.held.aim(0, POP)
        self.ink.end()
        down, self.down = self.down, None
        if not down or self._hit(event.position()) != down:
            return
        row, zone = down
        if not zone:
            self.picked.emit(row.task)
        elif row.live:
            self._switch(row)
        else:
            self.play.emit(row.task)

    def _switch(self, row):
        on = not row.k.to
        row.k.aim(on)
        self.switched.emit(row.task, bool(on))

    def keyPressEvent(self, event):
        key, tasks = event.key(), [row.task for row in self.rows]
        if key in (Qt.Key_Up, Qt.Key_Down) and tasks:
            at = tasks.index(self.chosen) if self.chosen in tasks else -1
            self.picked.emit(tasks[int(cut(at + (1 if key == Qt.Key_Down else -1), 0, len(tasks) - 1))])
        elif key in (Qt.Key_Return, Qt.Key_Enter) and self.chosen in tasks:
            self.picked.emit(self.chosen)
        elif key == Qt.Key_Space and self.chosen in tasks:
            row = self.rows[tasks.index(self.chosen)]
            self._switch(row) if row.live else self.picked.emit(row.task)
        else:
            super().keyPressEvent(event)

    def event(self, event):
        if event.type() == QEvent.ToolTip:
            row, zone = self._hit(QPointF(event.pos()))
            text = ''
            if row and zone and not row.live:
                text = '停止' if row.run.to else '运行'
            elif row:
                text = row.live and assist_hint(row.task) or tr(str(getattr(row.task, 'description', '') or ''))
            QToolTip.showText(event.globalPos(), text, self) if text else QToolTip.hideText()
            return True
        return super().event(event)

    # 画

    def paintEvent(self, event):
        dpr = self.devicePixelRatioF()
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing | QPainter.SmoothPixmapTransform)
            if self.deep:
                p.setClipPath(glass.shape(QRectF(self.rect()).adjusted(1, 1, -1, -1), 29))
            p.translate(0, -self.slide.x)
            if self.chosen is not None and self.rows:
                self._mark(p)
            p.setFont(font(12))
            for (title, y), (_, rows) in zip(self.heads, self.parts):
                p.setOpacity(self._near(y, y + 18))
                p.setPen(tone('text_tertiary'))
                p.drawText(QRectF(26, y, 200, 18), LEFT, title)
                if self.idle.x > .01 and any(row.live for row in rows):
                    p.setOpacity(p.opacity() * cut(self.idle.x))
                    p.setPen(tone('text_secondary'))
                    p.setFont(font(11))
                    p.drawText(QRectF(26, y, WIDE - 26 - 24, 18), Qt.AlignRight | Qt.AlignVCenter, IDLE)
                    p.setFont(font(12))
            for row in self.rows:
                if event.region().intersects(QRect(0, int(row.y - self.slide.x), WIDE, self.row)):
                    p.setOpacity(self._near(row.y + 7, row.y + 37))
                    if p.opacity() > .01:
                        self._row(p, row, dpr)

    def _near(self, top, bottom):
        """放不下要滚动时，靠近上下边的慢慢淡出去。"""
        if not self.deep:
            return 1.
        top, bottom = top - self.slide.x, bottom - self.slide.x
        above = cut((bottom - 12) / 34) if self.slide.x > .5 else 1.
        below = cut((self.height() - 8 - top) / 34) if self.slide.x < self.deep - .5 else 1.
        return above * below

    def _mark(self, p):
        a, b = self.a.x, self.b.x
        if b - a < 12:
            a, b = (a + b) / 2 - 6, (a + b) / 2 + 6
        rect = QRectF(SIDE + .5, a + .5, WIDE - 2 * SIDE - 1, b - a - 1)
        r = min(18, rect.height() / 2)
        solid(p, rect, r, tone('high'))
        shine = QLinearGradient(0, rect.top(), 0, rect.bottom())
        edge = tone('edge')
        shine.setColorAt(0, edge)
        for at, share in ((.18, .28), (1, .16)):
            faint = QColor(edge)
            faint.setAlphaF(edge.alphaF() * share)
            shine.setColorAt(at, faint)
        p.setPen(QPen(QBrush(shine), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect, r, r)
        if self.hasFocus() and self.focusReason_ in (Qt.TabFocusReason, Qt.BacktabFocusReason):
            p.setPen(QPen(tone('track_on'), 2))
            p.drawRoundedRect(rect.adjusted(.5, .5, -.5, -.5), r, r)

    focusReason_ = Qt.OtherFocusReason

    def focusInEvent(self, event):
        self.focusReason_ = event.reason()
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.update()

    def _row(self, p, row, dpr):
        y, on, hot = row.y, cut(row.on.x), cut(row.hot.x)
        held = self.held.x if self.down and self.down[0] is row else 0
        spot = QRectF(SIDE, y, WIDE - 2 * SIDE, self.row)
        if self.ink.drops and self.ink.drops[-1][4] == spot:
            self.ink.draw(p, glass.shape(spot, 18), tone('text'), .10)
        p.save()
        if held and not self.down[1]:
            c = spot.center()
            p.translate(c)
            p.scale(1 - .02 * held, 1 - .02 * held)
            p.translate(-c)
        tile(p, QRectF(SIDE + 8, y + (self.row - 30) / 2, 30, 30), 11, symbol_of(row.task), 17, on, dpr)
        left, right = SIDE + 49, WIDE - SIDE - (58 if row.live else 46)
        weight = 600 if on > .5 else 400
        p.setFont(font(14, weight))
        p.setPen(blend(tone('text_secondary'), tone('text'), max(on, hot)))
        tag = wide('实验', 10.5) + 12 if row.trial else 0
        name = short(row.name, 14, weight, right - left - tag)
        p.drawText(QRectF(left, y, right - left, self.row), LEFT, name)
        if row.trial:
            box = QRectF(left + wide(name, 14, weight) + 7, y + (self.row - 15) / 2, tag - 2, 15)
            if box.right() <= right + 4:
                solid(p, box, 7.5, tone('tile'))
                p.setFont(font(10.5))
                p.setPen(tone('text_tertiary'))
                p.drawText(box, Qt.AlignCenter, '实验')
        p.restore()
        if row.live:
            draw_switch(p, WIDE - SIDE - 52, y + (self.row - 25) / 2, cut(row.k.x, -.06, 1.06), held if self.down and self.down[1] else 0)
        else:
            self._play(p, row, QPointF(WIDE - SIDE - 24, y + self.row / 2), max(on, hot), held, dpr)

    def _play(self, p, row, c, lit, held, dpr):
        """运行键：平时淡一点，指着或选中时亮起来；运行时变成停止。"""
        run, fade = cut(row.run.x), p.opacity()
        quiet = self.busy and not row.run.to
        pointed = row is self.over and self.zone
        shown = mix(.55, 1, lit) if not quiet else mix(.25, .7, lit)
        shown = max(shown, run)
        if lit > .01 or run > .01:
            p.setOpacity(fade * max(lit * (.5 if quiet else 1), run))
            size = 14 * (1 - (.08 * held if self.down and self.down[1] else 0))
            base = QRectF(c.x() - size, c.y() - size, 2 * size, 2 * size)
            solid(p, base, size, blend(tone('tile'), tone('bad_soft'), run))
            if pointed:
                solid(p, base, size, tone('tile'))
        color = blend(tone('text'), tone('danger'), run)
        if run < 1:
            p.setOpacity(fade * shown * cut(1 - run * 1.7))
            symbol(p, 'play', color, 12, c.x() + .8, c.y(), dpr, scale=mix(1, .5, run))
        if run > 0:
            p.setOpacity(fade * cut(run * 1.7 - .5))
            symbol(p, 'stop', color, 12, c.x(), c.y(), dpr, scale=mix(.5, 1, row.run.x))
        p.setOpacity(fade)
