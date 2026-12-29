"""新界面的小控件：按钮、开关、分段、加减、下拉、小菜单和设置行。

都是自己画的，动画走 motion 的共用时钟，停稳后不再重画。设置仍然直接写进任务原来的配置。
"""
from functools import lru_cache
from math import ceil, hypot
import re
from time import perf_counter

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (QBrush, QColor, QFont, QFontMetricsF, QGuiApplication, QLinearGradient, QPainter, QPen,
                           QPixmap, QRadialGradient, QTextLayout, QTextOption, QTransform)
from PySide6.QtWidgets import QAbstractButton, QApplication, QLineEdit, QSizePolicy, QWidget
import shiboken6

from ok.ui.qt.kit import theme
from ok.ui.qt.kit.labels import Label
from src.look import glass
from src.look.icons import icon
from src.look.motion import LEAD, LIGHT, OUT, PAGE, POP, TRAIL, Spring, animations, clock, cut, mix

CENTER, LEFT = Qt.AlignCenter, Qt.AlignLeft | Qt.AlignVCenter
TIGHT, SWITCH, MENU, GONE = (.24, .9), (.32, .74), (.32, .78), (.18, 1.)


# ---- 画的时候共用的几样 ----

@lru_cache(maxsize=64)
def font(px, weight=400):
    made = QFont()
    made.setFamilies(['Segoe UI Variable Text', 'Segoe UI', 'Microsoft YaHei UI', 'PingFang SC'])
    screen = QGuiApplication.primaryScreen()
    made.setPointSizeF(px * 72 / (screen.logicalDotsPerInch() if screen else 96))
    made.setWeight(QFont.Weight(weight))
    return made


@lru_cache(maxsize=1024)
def wide(text, px, weight=400):
    return QFontMetricsF(font(px, weight)).horizontalAdvance(text)


@lru_cache(maxsize=1024)
def short(text, px, weight, room):
    """放不下就在末尾省略。"""
    return QFontMetricsF(font(px, weight)).elidedText(text, Qt.ElideRight, max(1., room))


@lru_cache(maxsize=512)
def lines(text, px, weight, room, most=2):
    """按宽度折行，最多 most 行，还放不下就省略。最后一行太短时把上一行匀过来一点。"""
    def cut_at(width):
        layout, out = QTextLayout(text, font(px, weight)), []
        layout.setTextOption(QTextOption(Qt.AlignLeft))
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            at = line.textStart()
            if len(out) == most - 1:
                out.append(short(text[at:], px, weight, width))
                break
            out.append(text[at:at + line.textLength()].rstrip())
        layout.endLayout()
        return out

    made = cut_at(room)
    if len(made) == 2 and wide(made[1], px, weight) < room * .3:
        made = cut_at(max(room * .5, wide(text, px, weight) * .62))
    return tuple(made)


_TONES = {}


def tone(name):
    """取颜色。一帧里要问很多次，同一套颜色只解析一遍。"""
    key = name, glass.state['set'], theme.is_dark()
    if key not in _TONES:
        _TONES[key] = QColor(theme.color(name))
    return QColor(_TONES[key])


def base():
    """小控件的底。纯白那套里白底看不出来，换成淡灰蓝。"""
    return tone('tile' if glass.state['set'] == glass.PLAIN and not glass.dark() else 'high')


def blend(a, b, t):
    t = cut(t)
    return QColor.fromRgbF(*(cut(mix(x, y, t)) for x, y in zip(a.getRgbF(), b.getRgbF())))


def gradient(rect, top='pill', bottom='pill_end'):
    brush = QLinearGradient(0, rect.top(), 0, rect.bottom())
    brush.setColorAt(0, tone(top))
    brush.setColorAt(1, tone(bottom))
    return brush


def solid(p, rect, r, brush):
    p.setPen(Qt.NoPen)
    p.setBrush(brush)
    p.drawRoundedRect(rect, r, r)


def soft_shadow(p, rect, r, drop=5, spread=9, alpha=.20):
    """小块底下的影子，几圈叠出来。"""
    base = QColor(0, 0, 0) if glass.dark() else QColor(24, 30, 62)
    p.setPen(Qt.NoPen)
    for i in range(spread, 0, -2):
        base.setAlphaF(alpha * 2 / spread * (1 - i / (spread + 2)) * 1.6)
        p.setBrush(base)
        p.drawRoundedRect(rect.adjusted(-i, drop - i, i, drop + i), r + i, r + i)


def symbol(p, name, color, size, x, y, dpr, *, scale=1., turn=0.):
    """以 (x, y) 为中心画一个图标。"""
    if scale <= .01 or p.opacity() <= .003:
        return
    fade = p.opacity()
    if color.alphaF() < 1:
        p.setOpacity(fade * color.alphaF())
    image = icon(name, color.name(), size, dpr)
    if scale == 1 and not turn:
        p.drawPixmap(QPointF(x - size / 2, y - size / 2), image)
    else:
        p.save()
        p.translate(x, y)
        p.rotate(turn)
        p.scale(scale, scale)
        p.drawPixmap(QPointF(-size / 2, -size / 2), image)
        p.restore()
    p.setOpacity(fade)


def tile(p, rect, r, name, size, on, dpr):
    """图标块：on 从 0 到 1，亮底从中间长出来，图标跟着换色。"""
    solid(p, rect, r, tone('tile'))
    fade, k = p.opacity(), cut(on)
    if k > .002:
        p.setOpacity(fade * k)
        s = mix(.7, 1, on)
        c = rect.center()
        big = QRectF(0, 0, rect.width() * s, rect.height() * s)
        big.moveCenter(c)
        solid(p, big, r * s, gradient(big))
    c = rect.center()
    for color, strength in ((tone('text_secondary'), 1 - k), (tone('ink'), k)):
        if strength > .002:
            p.setOpacity(fade * strength)
            symbol(p, name, color, size, c.x(), c.y(), dpr)
    p.setOpacity(fade)


class Ink:
    """水波：从点下去的位置铺开，松手后淡掉。last 是刚才按的哪一块：对话框从那里长出来。"""
    last = None, None, 0.

    def __init__(self, widget, spill=None):
        self.widget, self.spill, self.drops = widget, spill or widget.update, []

    def start(self, pos, rect=None):
        if not animations() or clock.still:
            return
        rect = QRectF(rect or self.widget.rect())
        menu = isinstance(self.widget, Menu)  # 点的是小菜单，就算在打开它的按钮上
        who, spot = (self.widget.anchor, self.widget.anchor.rect()) if menu else (self.widget, rect)
        Ink.last = who, QRectF(spot), perf_counter()
        pos = QPointF(pos)
        reach = hypot(max(pos.x() - rect.left(), rect.right() - pos.x()),
                      max(pos.y() - rect.top(), rect.bottom() - pos.y())) * 1.25
        drop = [pos, reach, Spring(.12, (.62, 1.), heard=[self.spill]), Spring(1, (.55, 1.), heard=[self.spill]), rect, clock.at]
        self.drops = [d for d in self.drops if d[3].x > .01][-3:] + [drop]
        drop[2].aim(1)

    def end(self):
        for drop in self.drops:
            if drop[3].to:
                wait = max(0., .14 - (clock.at - drop[5]))
                clock.after(wait, lambda d=drop: d[3].aim(0))

    def draw(self, p, path, color, strength=.11):
        """path 是水波能铺到的范围。"""
        fade = p.opacity()
        for pos, reach, grow, dim, _, _ in self.drops:
            if dim.x <= .004:
                continue
            brush = QRadialGradient(pos, max(1., reach * grow.x))
            ink = QColor(color)
            ink.setAlphaF(cut(strength * dim.x))
            brush.setColorAt(0, ink)
            brush.setColorAt(.72, ink)
            ink.setAlphaF(0)
            brush.setColorAt(1, ink)
            p.setPen(Qt.NoPen)
            p.setBrush(brush)
            p.drawPath(path)
        p.setOpacity(fade)


def ripple(widget, spill=None):
    """spill 是只重画一小块时用的，不给就整个重画。"""
    return Ink(widget, spill)


def press(widget, spill=None):
    """按下的深浅：0 松开，1 按住。画的时候交给 squeeze。"""
    return Spring(0, TIGHT, heard=[spill or widget.update])


def squeeze(p, rect, held, amount=.03):
    if held.x:
        c = QRectF(rect).center()
        k = 1 - amount * held.x
        p.translate(c)
        p.scale(k, k)
        p.translate(-c)


class Roll:
    """换字：新的滑进来，旧的滑出去。"""

    def __init__(self, host, text='', feel=PAGE):
        self.text, self.old, self.way = text, '', 1
        self.s = Spring(1, feel, heard=[host.update])

    def put(self, text, way=1, animate=True):
        if text == self.text:
            return False
        self.old, self.text, self.way = self.text, text, way
        self.s.jump(0 if animate else 1)
        if animate:
            self.s.aim(1)
        return True

    def draw(self, p, rect, flags, color, far=12):
        p.setPen(color)
        x = self.s.x
        if x == 1 and not self.s.v:
            p.drawText(rect, int(flags) | Qt.TextSingleLine, self.text)
            return
        fade = p.opacity()
        p.save()
        p.setClipRect(rect.adjusted(-2, 0, 2, 0), Qt.IntersectClip)
        for text, move, strength in ((self.old, -x * self.way * far, 1 - x * 2), (self.text, (1 - x) * self.way * far, x * 1.4 - .2)):
            if text and strength > .003:
                p.setOpacity(fade * cut(strength))
                p.drawText(rect.translated(0, move), int(flags) | Qt.TextSingleLine, text)
        p.restore()


class Drawn:
    """自画控件的公共部分：整块变淡、键盘焦点圈。"""

    shade, by_key = 1., False

    def focusInEvent(self, event):
        self.by_key = event.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason, Qt.ShortcutFocusReason)
        super().focusInEvent(event)
        self.update()

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        self.update()

    def set_shade(self, value):
        self.shade = value
        self.update()

    def start(self):
        p = QPainter(self)
        p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing | QPainter.SmoothPixmapTransform)
        p.setOpacity(self.shade)
        return p

    def ring(self, p, rect, r):
        if self.hasFocus() and self.by_key:
            p.setBrush(Qt.NoBrush)
            p.setPen(QPen(tone('track_on'), 2))
            p.drawRoundedRect(QRectF(rect).adjusted(1, 1, -1, -1), r - 1, r - 1)


class Cast(Drawn):
    """有影子的控件。影子落在自己外面，借背后那一层来画：halo(p) 用的是父控件的坐标。"""
    FAR, kept = 54, None

    def cast(self):
        if self.parentWidget():
            self.parentWidget().installEventFilter(self)

    def around(self):
        if self.parentWidget():
            self.parentWidget().update(self.geometry().adjusted(-self.FAR, -self.FAR, self.FAR, self.FAR))

    def event(self, event):
        if event.type() in (QEvent.Move, QEvent.Resize, QEvent.Show, QEvent.Hide):
            self.around()
            if event.type() == QEvent.Move and self.parentWidget():
                self.parentWidget().update(QRect(event.oldPos(), self.size()).adjusted(-self.FAR, -self.FAR, self.FAR, self.FAR))
        return super().event(event)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Paint and obj is self.parentWidget() and not self.isHidden():
            area = self.reach(event.region())
            if area:
                with QPainter(obj) as p:
                    p.drawPixmap(area.topLeft(), self._shadow(area))
        return False

    def reach(self, region):
        """影子落在父控件的哪一块；和正要重画的地方不沾边就是 None。"""
        far = self.FAR
        area = self.geometry().adjusted(-far, -far, far, far).intersected(self.parentWidget().rect())
        return area if region.intersects(area) else None

    def mood(self):
        """影子现在的样子由什么决定；没变就用上次画好的。"""

    def _shadow(self, area):
        """影子先画成一张图。离父控件边上不够远的那几边，在剩下的距离里淡到没有，免得被齐齐切断。"""
        me, d = QRectF(self.geometry()), self.devicePixelRatioF()
        key = QRectF(area).translated(-me.topLeft()), me.size(), d, glass.state['set'], glass.dark(), self.mood()
        if self.kept and self.kept[0] == key:
            return self.kept[1]
        image = QPixmap(ceil(area.width() * d), ceil(area.height() * d))
        image.setDevicePixelRatio(d)
        image.fill(Qt.transparent)
        box = QRectF(area)
        with QPainter(image) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
            p.translate(-box.topLeft())
            p.save()
            self.halo(p)
            p.restore()
            p.setCompositionMode(QPainter.CompositionMode_DestinationIn)
            for start, end, strip in (
                    (box.topLeft(), QPointF(me.left(), box.top()), box.adjusted(0, 0, me.left() - box.right(), 0)),
                    (box.topRight(), QPointF(me.right(), box.top()), box.adjusted(me.right() - box.left(), 0, 0, 0)),
                    (box.topLeft(), QPointF(box.left(), me.top()), box.adjusted(0, 0, 0, me.top() - box.bottom())),
                    (box.bottomLeft(), QPointF(box.left(), me.bottom()), box.adjusted(0, me.bottom() - box.top(), 0, 0))):
                if 0 < (end - start).manhattanLength() < self.FAR:
                    fade = QLinearGradient(start, end)
                    for at in (0, .2, .4, .6, .8, 1):
                        fade.setColorAt(at, QColor.fromRgbF(0, 0, 0, at * at * (3 - 2 * at)))
                    p.fillRect(strip, fade)
        self.kept = key, image
        return image

    def outside(self, p, rect, r):
        """只留 rect 外面那一圈。"""
        far = self.FAR
        p.setClipPath(glass.shape(rect.adjusted(-far, -far, far, far), 1).subtracted(glass.shape(rect, r)), Qt.IntersectClip)


# ---- 按钮 ----

class Pill(Cast, QAbstractButton):
    """按钮。go 主按钮，stop 停止，round 圆玻璃，glass 玻璃胶囊，soft 小按钮。"""

    TALL = dict(go=44, stop=44, round=44, glass=36, soft=28)
    ICON = dict(go=14, stop=14, round=20, glass=12, soft=12)
    TEXT = dict(go=(14.5, 600), stop=(14.5, 600), round=(13, 400), glass=(13, 400), soft=(12.5, 400))

    def __init__(self, kind, text='', symbol=None, parent=None, least=96):
        """least 是主按钮最窄多宽：会换字的给足，换字时就不会忽宽忽窄。"""
        super().__init__(parent)
        self.kind, self.symbol, self.before, self.least = kind, symbol, None, least
        self.say = Roll(self, text)
        self.turn = Spring(kind == 'stop', (.36, .85), heard=[self.update, self.around])
        self.swap = Spring(1, (.34, .80), heard=[self.update])
        self.over = Spring(0, LIGHT, heard=[self.update])
        self.width_, self.own = Spring(0, PAGE, .05, heard=[self._fit]), None
        self.held, self.ink = press(self), ripple(self)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.setAccessibleName(text)
        self.width_.jump(self._need())
        if kind != 'soft':
            self.cast()
        self.pressed.connect(self._press)
        self.released.connect(self._release)

    def set(self, text=None, symbol=None, kind=None):
        if kind and kind != self.kind:
            self.turn.aim(kind == 'stop')
            self.kind = kind
        if symbol and symbol != self.symbol:
            self.before, self.symbol = self.symbol, symbol
            self.swap.jump(0)
            self.swap.aim(1)
        if text is not None and self.say.put(text):
            self.setAccessibleName(text)
        need = self._need()
        if need != self.width_.to:
            self.width_.aim(need) if self.isVisible() else self.width_.jump(need)
        self.update()

    def _need(self):
        size, text = self.TALL[self.kind], self.say.text
        if self.kind == 'round':
            return size
        w = wide(text, *self.TEXT[self.kind]) if text else 0
        mark = self.ICON[self.kind] if self.symbol else 0
        if self.kind in ('go', 'stop'):
            return max(self.least, ceil(19 + mark + (9 if mark else 0) + w + 24))
        if self.kind == 'glass':
            return ceil((11 + mark + 5 if mark else 15) + w + 15)
        return ceil(12 + (mark + 6 if mark else 0) + w + 12)

    def _fit(self):
        """大小跟着字走；放它的那一层另外给了大小时照给的来。"""
        if self.own is None or self.size() == self.own:
            self.own = QSize(round(self.width_.x), self.TALL[self.kind])
            self.resize(self.own)
            self.updateGeometry()

    def sizeHint(self):
        return QSize(round(self.width_.to), self.TALL[self.kind])

    def _press(self):
        self.held.aim(1)
        self.ink.start(self.mapFromGlobal(self.cursor().pos()) if self.underMouse() else self.rect().center())

    def _release(self):
        self.held.aim(0, POP)
        self.ink.end()

    def enterEvent(self, event):
        self.over.aim(1)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.over.aim(0)
        super().leaveEvent(event)

    def hideEvent(self, event):
        self.held.jump(0)
        self.over.jump(0)
        self.ink.drops = []
        super().hideEvent(event)

    def mood(self):
        return self.kind in ('go', 'stop') and round(cut(self.turn.x), 2)

    def halo(self, p):
        rect = QRectF(self.geometry())
        r = rect.height() / 2
        p.save()
        self.outside(p, rect, r)
        if self.kind in ('go', 'stop'):
            glow, strength = tone('go_end'), (.32 if glass.dark() else .36) * (1 - cut(self.turn.x))
            if strength > .004:
                p.setPen(Qt.NoPen)
                for i in range(24, 0, -1):
                    glow.setAlphaF(cut(strength * .08 * (1 - i / 26)))
                    p.setBrush(glow)
                    p.drawRoundedRect(rect.adjusted(-i, 7 - i, i, 7 + i), r + i, r + i)
        else:
            glass.plate(p, rect, 'pill', self.devicePixelRatioF(), radius=r)
        p.restore()

    def paintEvent(self, event):
        rect, dpr, kind = QRectF(self.rect()), self.devicePixelRatioF(), self.kind
        r = rect.height() / 2
        with self.start() as p:
            if not self.isEnabled():
                p.setOpacity(self.shade * .4)
            path = glass.shape(rect, r)
            if kind in ('round', 'glass'):
                p.setClipPath(path)
            squeeze(p, rect, self.held)
            over = cut(self.over.x)
            if kind in ('go', 'stop'):
                k, fade = cut(self.turn.x), p.opacity()
                p.setPen(Qt.NoPen)
                if k < 1:
                    p.setOpacity(fade * (1 - k))
                    p.setBrush(gradient(rect, 'go', 'go_end'))
                    p.drawPath(path)
                    shine = QLinearGradient(0, 0, 0, rect.height())
                    shine.setColorAt(0, QColor(255, 255, 255, 120 if glass.dark() else 74))
                    shine.setColorAt(.35, QColor(255, 255, 255, 0))
                    p.setPen(QPen(QBrush(shine), 1))
                    p.setBrush(QColor(255, 255, 255, round(22 * over)))
                    p.drawRoundedRect(rect.adjusted(.5, .5, -.5, -.5), r, r)
                    p.setPen(Qt.NoPen)
                if k > 0:
                    p.setOpacity(fade * k)
                    p.setBrush(tone('bad_soft'))
                    p.drawPath(path)
                    if over:
                        p.setOpacity(fade * k * over * .5)
                        p.drawPath(path)
                p.setOpacity(fade)
                color = blend(tone('on_go'), tone('danger'), k)
            elif kind == 'soft':
                solid(p, rect, r, base())
                if over:
                    solid(p, rect, r, blend(QColor(0, 0, 0, 0), tone('tile'), over))
                color = tone('text')
            else:
                glass.plate(p, rect, 'pill', dpr, radius=r, lit=.35 * over)
                color = blend(tone('text_secondary'), tone('text'), over if kind == 'round' else 1)
            self.ink.draw(p, path, color, .14)
            self._words(p, rect, color, dpr)
            self.ring(p, rect, r)

    def _words(self, p, rect, color, dpr):
        size, (px, weight), text = self.ICON[self.kind], self.TEXT[self.kind], self.say.text
        y, w = rect.center().y(), wide(text, px, weight) if text else 0
        if self.kind == 'round':
            x = rect.center().x()
        else:
            mark = size + dict(go=9, stop=9, glass=5, soft=6)[self.kind] if self.symbol else 0
            left, tail = (rect.width() - w - mark) / 2, self.symbol == 'next'    # 「下一步」的箭头放在字后面
            x = rect.width() - left - size / 2 if tail else left + size / 2
            p.setFont(font(px, weight))
            box = QRectF(left + (0 if tail else mark), 0, w + 4, rect.height())
            self.say.draw(p, box, LEFT, color, 10)
        if not self.symbol:
            return
        k, fade = cut(self.swap.x), p.opacity()
        if self.before and k < 1:
            p.setOpacity(fade * cut(1 - k * 1.8))
            symbol(p, self.before, color, size, x, y, dpr, scale=mix(1, .5, k))
        p.setOpacity(fade * cut(k * 1.6 - .2) if self.before else fade)
        symbol(p, self.symbol, color, size, x, y, dpr, scale=mix(.5, 1, self.swap.x) if self.before else 1)
        p.setOpacity(fade)


# ---- 开关 ----

def draw_switch(p, x, y, k, held=0.):
    """42×25 的开关，k 是滑到哪了，held 是按住多少。"""
    solid(p, QRectF(x, y, 42, 25), 12.5, blend(tone('track'), tone('track_on'), k))
    long = 19 + 6 * held
    left = x + 3 + (36 - long) * mix(0, 1, k)
    p.setPen(Qt.NoPen)
    for grow, alpha in ((1.6, 14), (.6, 26)):
        p.setBrush(QColor(0, 0, 0, alpha))
        p.drawRoundedRect(QRectF(left - grow, y + 4.4 - grow, long + 2 * grow, 19 + 2 * grow), 9.5 + grow, 9.5 + grow)
    solid(p, QRectF(left, y + 3, long, 19), 9.5, tone('knob'))


class Toggle(Drawn, QAbstractButton):
    def __init__(self, on=False, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(42, 25)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.k, self.held = Spring(on, SWITCH, heard=[self.update]), press(self)
        self.setChecked(on)
        self.k.jump(on)
        self.grip = None
        self.toggled.connect(self._follow)

    def _follow(self, *_):
        on = self.isChecked()
        if self.k.to != on or self.k.x != on:
            self.k.aim(on) if self.isVisible() else self.k.jump(on)

    def checkStateSet(self):
        super().checkStateSet()
        self._follow()

    def show_as(self, on):
        """只改显示，不发信号。"""
        if on != self.isChecked():
            self.blockSignals(True)
            self.setChecked(on)
            self.blockSignals(False)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.grip = [event.position().x(), self.k.x, False]
            self.held.aim(1)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self.grip and (self.grip[2] or abs(event.position().x() - self.grip[0]) > 4):
            self.grip[2] = True
            self.k.jump(cut(self.grip[1] + (event.position().x() - self.grip[0]) / 17))
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        grip, self.grip = self.grip, None
        self.held.aim(0, POP)
        if grip and grip[2]:                     # 拖着滑块走的，看松手时靠哪边
            self.setDown(False)
            on = self.k.x > .5
            if on != self.isChecked():
                self.setChecked(on)
            else:
                self.k.aim(on)
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        with self.start() as p:
            draw_switch(p, 0, 0, cut(self.k.x, -.06, 1.06), cut(self.held.x))
            self.ring(p, self.rect(), 12.5)


# ---- 分段 ----

class Segments(Cast, QWidget):
    """几选一。滑块前面那条边快、后面那条边慢；选中的字色只在滑块盖到的地方变。"""
    picked = Signal(int)

    def __init__(self, options, current=0, height=32, width=None, parent=None):
        super().__init__(parent)
        self.tab = height == 42
        self.high, self.fixed, self.current = height, width, current
        self.px = 13.5 if self.tab else 12.5
        self.pad = 5 if self.tab else 3
        self.a, self.b = (Spring(0, TRAIL, .05, heard=[self.update]) for _ in 'ab')
        self.w = Spring(0, PAGE, .05, heard=[self._fit])
        self.ink, self.over, self.down, self.options, self.rolls = ripple(self), -1, -1, [], []
        self.setMouseTracking(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.set_options(options)
        if self.tab:
            self.cast()

    def _fit(self):
        self.setFixedSize(round(self.w.x), self.high)
        if self.tab and self.parentWidget():
            self.parentWidget().update()

    def set_options(self, options):
        """换几格的字；字变了会滚过去，格数变了宽度跟着变。"""
        options, show = [str(o) for o in options], self.isVisible()
        if options == self.options:
            return
        self.options, n = options, max(1, len(options))
        self.rolls = (self.rolls + [Roll(self, o) for o in options[len(self.rolls):]])[:len(options)]
        for roll, text in zip(self.rolls, options):
            roll.put(text, 1, show)
        if self.tab and not self.fixed:
            cells = [92.] * n
        elif self.fixed:
            cells = [(self.fixed - 2 * self.pad) / n] * n
        else:
            cells = [float(max(32, ceil(wide(o, self.px, 600)) + 22)) for o in self.options]
        self.edges = [self.pad + sum(cells[:i]) for i in range(n + 1)]
        self.current = min(self.current, n - 1)
        for spring, to in zip((self.w, self.a, self.b), (self.edges[-1] + self.pad, *self._ends(self.current))):
            if spring.to != to:
                spring.aim(to) if show else spring.jump(to)
        self.update()

    def _ends(self, i):
        return (self.edges[i], self.edges[i + 1]) if i >= 0 else (self.pad, self.pad)

    def set_current(self, i, animate=True):
        ahead, self.current = i > self.current, i
        a, b = self._ends(i)
        if animate and self.isVisible():
            self.a.aim(a, TRAIL if ahead else LEAD)
            self.b.aim(b, LEAD if ahead else TRAIL)
        else:
            self.a.jump(a)
            self.b.jump(b)

    def _pick(self, i):
        if 0 <= i < len(self.options) and i != self.current:
            self.set_current(i)
            self.picked.emit(i)

    def _hit(self, x):
        return next((i for i in range(len(self.options)) if self.edges[i] <= x < self.edges[i + 1]), -1)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.down = self._hit(event.position().x())
            self.ink.start(event.position())
            self._pick(self.down)

    def mouseMoveEvent(self, event):
        i = self._hit(event.position().x())
        if self.down >= 0 and i >= 0:            # 按着滑过去也算选
            self._pick(i)
        if i != self.over:
            self.over = i
            self.update()

    def mouseReleaseEvent(self, event):
        self.down = -1
        self.ink.end()

    def leaveEvent(self, event):
        self.over = -1
        self.update()

    def keyPressEvent(self, event):
        step = {Qt.Key_Left: -1, Qt.Key_Right: 1}.get(event.key())
        if step is None:
            return super().keyPressEvent(event)
        self._pick(self.current + step)

    def halo(self, p):
        rect = QRectF(self.geometry())
        p.save()
        self.outside(p, rect, self.high / 2)
        glass.plate(p, rect, 'pill', self.devicePixelRatioF(), radius=self.high / 2)
        p.restore()

    def paintEvent(self, event):
        rect, r = QRectF(self.rect()), self.high / 2
        with self.start() as p:
            if self.tab:
                p.setClipPath(glass.shape(rect, r))
                glass.plate(p, rect, 'pill', self.devicePixelRatioF(), radius=r)
            else:
                solid(p, rect, r, base())
            self.ink.draw(p, glass.shape(rect, r), tone('text'), .07)
            low = min(self.a.x, self.b.x - 20)
            thumb = QRectF(low, self.pad, max(20, self.b.x - low), self.high - 2 * self.pad)
            tr = thumb.height() / 2

            def words(color, weight):
                p.setFont(font(self.px, weight))
                for i, roll in enumerate(self.rolls):
                    cell = QRectF(self.edges[i], 0, self.edges[i + 1] - self.edges[i], self.high)
                    roll.draw(p, cell, CENTER, tone('text') if i == self.over and weight == 400 else color)

            words(tone('text_secondary'), 400)
            if self.current >= 0:
                p.save()
                p.setClipPath(glass.shape(rect, r), Qt.IntersectClip)
                soft_shadow(p, thumb, tr, 2, 7, .22 if glass.dark() else .13)
                p.restore()
                solid(p, thumb, tr, gradient(thumb))
                p.save()
                p.setClipPath(glass.shape(thumb, tr), Qt.IntersectClip)
                words(tone('ink'), 600)
                p.restore()
            self.ring(p, rect, r)


# ---- 加减 ----

class Stepper(Drawn, QWidget):
    """数字：两边加减，按住连着加；点中间可以直接输入。"""
    changed = Signal(object)

    def __init__(self, value, low, high, step, say=str, parent=None, height=36):
        super().__init__(parent)
        self.value, self.low, self.top, self.step_, self.say_ = value, low, high, step, say
        self.high, self.px = height, 13 if height == 36 else 12.5
        self.knob = (32., 30.) if height == 36 else (28., 26.)
        self.text = Roll(self, say(value))
        self.w = Spring(0, PAGE, .05, heard=[self._fit])
        self.dims = [Spring(1, LIGHT, heard=[self.update]) for _ in 'ab']
        self.ink, self.over, self.held, self.turns, self.edit = ripple(self), 0, 0, 0, None
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.TabFocus)
        self.w.jump(self._need())
        self._limits(False)

    def _need(self):
        return max(34, ceil(wide(self.text.text, self.px)) + 6)

    def _fit(self):
        self.setFixedSize(round(self.w.x + 2 * self.knob[0] + 6), self.high)

    def sizeHint(self):
        return QSize(round(self.w.to + 2 * self.knob[0] + 6), self.high)

    def _limits(self, animate=True):
        for spring, on in zip(self.dims, (self.value > self.low, self.value < self.top)):
            spring.aim(1 if on else .28) if animate else spring.jump(1 if on else .28)

    def set_value(self, value, way=None):
        if value == self.value and self.text.text == self.say_(value):
            return
        way = way or (1 if value > self.value else -1)
        self.value = value
        self.text.put(self.say_(value), way, self.isVisible())
        self.w.aim(self._need()) if self.isVisible() else self.w.jump(self._need())
        self._limits(self.isVisible())

    def turn(self, way, times=1):
        value = self.value + way * self.step_ * times
        if times > 1:                            # 连着加快起来以后，落在整数格上
            value = round(value / (self.step_ * times)) * self.step_ * times
        value = max(self.low, min(self.top, value))
        if isinstance(value, float):
            value = round(value, 4)
        if value != self.value:
            self.set_value(value, way)
            self.changed.emit(value)

    def _side(self, x):
        return -1 if x < self.knob[0] + 3 else 1 if x > self.width() - self.knob[0] - 3 else 0

    def _keep(self, mark):
        if self.held and self.turns == mark and self.isVisible():
            self.turns += 1
            self.turn(self.held, 5 if self.turns > 14 else 1)
            clock.after(.075, lambda: self._keep(mark + 1))

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        side = self._side(event.position().x())
        if not side:
            return self._type()
        self.held, self.turns = side, 0
        x = self.knob[0] / 2 + 3 if side < 0 else self.width() - self.knob[0] / 2 - 3
        self.ink.start(event.position(), QRectF(x - 16, 3, 32, self.high - 6))
        self.turn(side)
        clock.after(.42, lambda: self._keep(0))

    mouseDoubleClickEvent = mousePressEvent

    def mouseReleaseEvent(self, event):
        self.held, self.turns = 0, -1
        self.ink.end()
        self.update()

    def mouseMoveEvent(self, event):
        side = self._side(event.position().x())
        self.setCursor(Qt.PointingHandCursor if side else Qt.IBeamCursor)
        if side != self.over:
            self.over = side
            self.update()

    def leaveEvent(self, event):
        self.over = 0
        self.update()

    def hideEvent(self, event):
        self.held, self.turns = 0, -1
        super().hideEvent(event)

    def keyPressEvent(self, event):
        way = {Qt.Key_Left: -1, Qt.Key_Down: -1, Qt.Key_Right: 1, Qt.Key_Up: 1}.get(event.key())
        if way is None:
            return super().keyPressEvent(event)
        self.turn(way)

    def _type(self):
        if self.edit:
            return
        self.edit = edit = QLineEdit(str(self.value), self)
        edit.setAlignment(CENTER)
        edit.setFont(font(self.px))
        edit.setStyleSheet(f'QLineEdit {{background: transparent; border: none; padding: 0; color: {tone("text").name()};'
                           f' selection-background-color: {tone("track_on").name()}}}')
        edit.setGeometry(round(self.knob[0] + 1), 0, round(self.width() - 2 * self.knob[0] - 2), self.high)

        def done():
            if self.edit is not edit:
                return
            self.edit = None
            edit.hide()
            edit.deleteLater()
            try:
                value = float(edit.text()) if isinstance(self.value, float) else int(float(edit.text()))
            except (ValueError, OverflowError):
                return self.update()
            value = max(self.low, min(self.top, value))
            if value != self.value:
                self.set_value(value)
                self.changed.emit(value)
            self.update()

        edit.editingFinished.connect(done)
        edit.show()
        edit.setFocus()
        edit.selectAll()
        self.update()

    def paintEvent(self, event):
        rect, dpr, (kw, kh) = QRectF(self.rect()), self.devicePixelRatioF(), self.knob
        with self.start() as p:
            solid(p, rect, self.high / 2, base())
            fade = p.opacity()
            for side, name, dim, x in ((-1, 'minus', self.dims[0], 3), (1, 'more', self.dims[1], rect.width() - 3 - kw)):
                p.setOpacity(fade * cut(dim.x))
                spot = QRectF(x, (self.high - kh) / 2, kw, kh)
                if self.over == side and dim.to == 1:
                    solid(p, spot, kh / 2, tone('tile'))
                if self.ink.drops and self.ink.drops[-1][4].contains(spot.center()):
                    self.ink.draw(p, glass.shape(spot, kh / 2), tone('text'), .16)
                symbol(p, name, tone('text'), 15 if self.high == 36 else 14, spot.center().x(), spot.center().y(), dpr,
                       scale=.88 if self.held == side else 1)
            p.setOpacity(fade)
            if not self.edit:
                p.setFont(font(self.px))
                self.text.draw(p, QRectF(kw + 3, 0, rect.width() - 2 * kw - 6, self.high), CENTER, tone('text'), 12)
            self.ring(p, rect, self.high / 2)


# ---- 小菜单和下拉 ----

# 毛玻璃上再盖一层，字才看得清
VEIL = {(glass.PLAIN, True): (30, 32, 40, 70), (glass.PLAIN, False): (250, 251, 255, 120),
        (glass.BLEND, True): (17, 22, 36, 120), (glass.BLEND, False): (250, 252, 255, 140)}


def frosted(p, path, rect, frost):
    """把抹匀的底图贴进这个形状里。"""
    image, source = frost
    brush = QBrush(image)
    fit = QTransform()
    fit.translate(rect.x(), rect.y())
    fit.scale(rect.width() / source.width(), rect.height() / source.height())
    fit.translate(-source.x(), -source.y())
    brush.setTransform(fit)
    p.setPen(Qt.NoPen)
    p.setBrush(brush)
    p.drawPath(path)


def behind(win, rect, cover=None):
    """窗口里这一块现在的样子，抹成毛玻璃。cover 是要先藏起来的控件。"""
    rect = QRect(rect)
    area = rect.adjusted(-30, -30, 30, 30).intersected(win.rect())
    shot = win.grab(area)

    def paint(p):
        p.fillRect(QRectF(rect).adjusted(-40, -40, 40, 40), QColor(glass.FLAT[glass.dark()]))
        p.drawPixmap(QPointF(area.topLeft()), shot)

    return glass.frost(paint, QRectF(rect), win.devicePixelRatioF())


class Menu(QWidget):
    """从按钮旁边长出来的小菜单，画在主窗口里面。items 是文字，或 (文字, 画图标的函数)。picked 收到第几项。"""

    PAD, ROW, ROUND, EDGE = 6, 38, 22, 56

    def __init__(self, anchor, items, current=-1, picked=None, side=False):
        super().__init__(anchor.window())
        self.anchor, self.current, self.picked, self.side = anchor, current, picked, side
        self.items = [(i, None) if isinstance(i, str) else tuple(i) for i in items]
        self.grow = Spring(0, MENU, heard=[self._grown])
        self.a, self.b = (Spring(0, TRAIL, .05, heard=[self.update]) for _ in 'ab')
        self.glow = Spring(0, LIGHT, heard=[self.update])
        self.slide = Spring(0, PAGE, .05, heard=[self.update])
        self.over, self.opened, self.chosen, self.frost, self.was = -1, False, False, None, None
        self.ink = ripple(self)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_NoSystemBackground)
        self.hide()

    def popup(self):
        win = self.window() if self.parentWidget() is None else self.parentWidget()
        mark = 34 if any(draw for _, draw in self.items) else 0
        self.mark = mark
        w = max(150, ceil(max(wide(text, 13.5) for text, _ in self.items)) + mark + 14 + 12 + 18 + 15 + 2 * self.PAD)
        h = len(self.items) * self.ROW + 2 * self.PAD
        spot = QRect(self.anchor.mapTo(win, QPoint()), self.anchor.size())
        room = win.height() - 24
        self.full, h = h, min(h, room)
        if self.side:
            x, y = spot.right() + 14, min(spot.bottom() - h, win.height() - 14 - h)
            self.origin = QPointF(0, h - 20)
            self.way = 0
        else:
            x = max(12, min(spot.right() - w + 1, win.width() - 12 - w))
            under = spot.bottom() + 9 + h <= win.height() - 12
            y = spot.bottom() + 9 if under else spot.top() - 8 - h
            self.way = 1 if under else -1
            self.origin = QPointF(cut(spot.right() - 20 - x, 20, w - 20), 0 if under else h)
        y = max(12, y)
        self.box = QRectF(self.EDGE, self.EDGE, w, h)
        rect = QRect(int(x), int(y), w, h)
        self.frost = behind(win, rect)
        self.setGeometry(rect.adjusted(-self.EDGE, -self.EDGE, self.EDGE, self.EDGE))
        self.was = QApplication.focusWidget()
        self.show()
        self.raise_()
        self.setFocus(Qt.PopupFocusReason)
        if self.current >= 0:
            self._hover(self.current, False)
            low = max(0, self.full - h)
            self.slide.jump(cut((self.current + .5) * self.ROW - h / 2, 0, low))
        self._open(True)

    def _open(self, on):
        if on == self.opened:
            return
        self.opened = on
        self.setAttribute(Qt.WA_TransparentForMouseEvents, not on)
        app = QApplication.instance()
        app.installEventFilter(self) if on else app.removeEventFilter(self)
        self.grow.aim(1 if on else 0, MENU if on else GONE)
        if not on and self.was and shiboken6.isValid(self.was) and self.hasFocus():
            self.was.setFocus(Qt.OtherFocusReason)

    def close(self):
        self._open(False)
        return True

    def toggle(self):
        self._open(not self.opened)

    def _grown(self):
        if not self.opened and self.grow.x < .02:
            self.hide()
            self.deleteLater()
            return
        self.update()

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind == QEvent.MouseButtonPress and isinstance(obj, QWidget) and obj is not self:
            on_anchor = shiboken6.isValid(self.anchor) and (obj is self.anchor or self.anchor.isAncestorOf(obj))
            if not on_anchor and not self.isAncestorOf(obj):
                self.close()
        elif kind == QEvent.Resize and obj is self.parentWidget() or kind == QEvent.Hide and obj is self.anchor:
            self.close()
        elif kind == QEvent.WindowDeactivate and obj is self.parentWidget():
            self.close()
        return False

    def _hit(self, pos):
        y = pos.y() - self.box.top() - self.PAD + self.slide.x
        i = int(y // self.ROW)
        inside = self.box.adjusted(0, self.PAD, 0, -self.PAD).contains(pos)
        return i if inside and 0 <= i < len(self.items) else -1

    def _hover(self, i, animate=True):
        if i == self.over:
            return
        before, self.over = self.over, i
        if i < 0:
            return self.glow.aim(0)
        a, b = i * self.ROW, (i + 1) * self.ROW
        if not animate or not self.glow.to:
            self.a.jump(a)
            self.b.jump(b)
        else:
            down = i > before
            self.a.aim(a, TRAIL if down else LEAD)
            self.b.aim(b, LEAD if down else TRAIL)
        self.glow.aim(1) if animate else self.glow.jump(1)

    def mouseMoveEvent(self, event):
        i = self._hit(event.position())
        self.setCursor(Qt.PointingHandCursor if i >= 0 else Qt.ArrowCursor)
        self._hover(i)

    def leaveEvent(self, event):
        self._hover(-1)

    def mousePressEvent(self, event):
        i = self._hit(event.position())
        if i >= 0:
            self._hover(i)
            y = self.box.top() + self.PAD + i * self.ROW - self.slide.x
            self.ink.start(event.position(), QRectF(self.box.left() + self.PAD, y, self.box.width() - 2 * self.PAD, self.ROW))
        elif not self.box.contains(event.position()):
            self.close()

    def mouseReleaseEvent(self, event):
        self.ink.end()
        self._choose(self._hit(event.position()))

    def _choose(self, i):
        if i < 0 or self.chosen:
            return
        self.chosen, self.current = True, i
        self.update()
        if self.picked:
            self.picked(i)
        clock.after(.09, self.close)

    def wheelEvent(self, event):
        low = max(0, self.full - self.box.height())
        if low:
            self.slide.aim(cut(self.slide.to - event.angleDelta().y() / 120 * 60, 0, low))
        event.accept()

    def keyPressEvent(self, event):
        key = event.key()
        if key == Qt.Key_Escape:
            self.close()
        elif key in (Qt.Key_Up, Qt.Key_Down):
            n = len(self.items)
            start = self.over if self.over >= 0 else (self.current if self.current >= 0 else -1 if key == Qt.Key_Down else 0)
            self._hover((start + (1 if key == Qt.Key_Down else -1)) % n)
        elif key in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self._choose(self.over)
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        x, dpr, box = self.grow.x, self.devicePixelRatioF(), self.box
        night = glass.dark()
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing | QPainter.SmoothPixmapTransform)
            p.setOpacity(cut(x * 1.6))
            at = box.topLeft() + self.origin
            s = mix(.86, 1, x)
            p.translate(at.x(), at.y() - (1 - x) * 12 * self.way)
            p.scale(s, s)
            p.translate(-at)
            path = glass.shape(box, self.ROUND)
            frosted(p, path, box, self.frost)
            p.setBrush(QColor(*VEIL[glass.state['set'], night]))
            p.drawPath(path)
            glass.plate(p, box, 'window', dpr, radius=self.ROUND)
            inner = box.adjusted(self.PAD, self.PAD, -self.PAD, -self.PAD)
            p.setClipRect(inner)
            p.translate(inner.left(), inner.top() - self.slide.x)
            fade = p.opacity()
            if self.glow.x > .003:
                p.setOpacity(fade * cut(self.glow.x))
                hot = QRectF(0, self.a.x, inner.width(), max(4., self.b.x - self.a.x))
                solid(p, hot, min(16, hot.height() / 2), tone('tile'))
                p.setOpacity(fade)
            if self.ink.drops:
                p.save()
                p.translate(-inner.left(), -inner.top() + self.slide.x)
                self.ink.draw(p, glass.shape(self.ink.drops[-1][4], 16), tone('text'), .12)
                p.restore()
            p.setFont(font(13.5))
            for i, (text, draw) in enumerate(self.items):
                y = i * self.ROW
                if draw:
                    draw(p, QRectF(11, y + 10, 18, 18))
                p.setPen(tone('text'))
                p.drawText(QRectF(14 + (self.mark and 24), y, inner.width() - 40, self.ROW), LEFT, text)
                if i == self.current:
                    symbol(p, 'tick', tone('track_on'), 15, inner.width() - 20, y + self.ROW / 2, dpr)


class Select(Drawn, QAbstractButton):
    """下拉。箭头和菜单用同一个进度，半路再点会原路收回。"""
    picked = Signal(int)

    def __init__(self, options, index=0, parent=None, height=36):
        super().__init__(parent)
        self.high, self.px, self.menu = height, 13 if height == 36 else 12.5, None
        self.options, self.index = [str(o) for o in options], index
        self.text = Roll(self, self._say())
        self.w = Spring(0, PAGE, .05, heard=[self._fit])
        self.over, self.held, self.ink = Spring(0, LIGHT, heard=[self.update]), press(self), ripple(self)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.w.jump(self._need())
        self.clicked.connect(self.open)

    def _say(self):
        return self.options[self.index] if 0 <= self.index < len(self.options) else '请选择'

    def _need(self):
        return min(190, ceil(wide(self.text.text, self.px))) + (16 if self.high == 36 else 14) + 8 + 12 + 12

    def _fit(self):
        self.setFixedSize(round(self.w.x), self.high)

    def sizeHint(self):
        return QSize(round(self.w.to), self.high)

    def set_index(self, i):
        if i == self.index:
            return
        way, self.index = (1 if i > self.index else -1), i
        self.text.put(self._say(), way, self.isVisible())
        self.w.aim(self._need()) if self.isVisible() else self.w.jump(self._need())

    def set_options(self, options, index=0):
        self.options, self.index = [str(o) for o in options], -2
        self.set_index(index)

    def open(self):
        if self.menu is not None and shiboken6.isValid(self.menu) and self.menu.grow.x > .02:
            self.menu.toggle()
            return
        self.menu = Menu(self, self.options, self.index, self._choose)
        self.menu.grow.heard.append(self.update)
        self.menu.popup()

    def _choose(self, i):
        if i != self.index:
            self.set_index(i)
            self.picked.emit(i)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.held.aim(1)
            self.ink.start(event.position())
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        self.held.aim(0, POP)
        self.ink.end()
        super().mouseReleaseEvent(event)

    def enterEvent(self, event):
        self.over.aim(1)

    def leaveEvent(self, event):
        self.over.aim(0)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Down, Qt.Key_Return, Qt.Key_Enter):
            return self.open()
        super().keyPressEvent(event)

    def paintEvent(self, event):
        rect, r, dpr = QRectF(self.rect()), self.high / 2, self.devicePixelRatioF()
        grown = self.menu.grow.x if self.menu is not None and shiboken6.isValid(self.menu) else 0
        with self.start() as p:
            squeeze(p, rect, self.held)
            solid(p, rect, r, base())
            lit = max(cut(self.over.x), cut(grown))
            if lit:
                solid(p, rect, r, blend(QColor(0, 0, 0, 0), tone('tile'), lit * .7))
            self.ink.draw(p, glass.shape(rect, r), tone('text'), .12)
            p.setFont(font(self.px))
            left = 16 if self.high == 36 else 14
            room = rect.width() - left - 32
            if self.text.s.x == 1 and wide(self.text.text, self.px) > room + 1:
                p.setPen(tone('text'))
                p.drawText(QRectF(left, 0, room, self.high), LEFT, short(self.text.text, self.px, 400, room))
            else:
                self.text.draw(p, QRectF(left, 0, room + 4, self.high), LEFT, tone('text'))
            symbol(p, 'down', tone('text_secondary'), 12, rect.width() - 18, r, dpr, turn=180 * cut(grown))
            self.ring(p, rect, r)


# ---- 多选 ----

class Chips(Drawn, QWidget):
    """可以选几个的一排小块。放不下就换行。"""
    changed = Signal(object)

    def __init__(self, options, chosen=(), parent=None, height=34):
        super().__init__(parent)
        self.options, self.high = [str(o) for o in options], height
        self.on = {o: Spring(o in (chosen or ()), POP, heard=[self.update]) for o in self.options}
        self.spots, self.over, self.down, self.ink = [], -1, -1, ripple(self)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.TabFocus)
        self.at = 0

    def chosen(self):
        return [o for o in self.options if self.on[o].to]

    def set_chosen(self, chosen):
        for o, spring in self.on.items():
            if spring.to != (o in chosen):
                spring.aim(o in chosen) if self.isVisible() else spring.jump(o in chosen)

    def _flow(self, width):
        spots, x, y = [], 0, 0
        for o in self.options:
            w = min(width, ceil(wide(o, 13)) + 28)
            if x and x + w > width:
                x, y = 0, y + self.high + 8
            spots.append(QRectF(x, y, w, self.high))
            x += w + 8
        return spots

    def heightForWidth(self, width):
        spots = self._flow(width)
        return round(spots[-1].bottom()) if spots else self.high

    def hasHeightForWidth(self):
        return True

    def resizeEvent(self, event):
        self.spots = self._flow(self.width())

    def _hit(self, pos):
        return next((i for i, spot in enumerate(self.spots) if spot.contains(pos)), -1)

    def _flip(self, i):
        if i >= 0:
            spring = self.on[self.options[i]]
            spring.aim(0 if spring.to else 1, OUT if spring.to else POP)
            self.changed.emit(self.chosen())

    def mousePressEvent(self, event):
        self.down = self._hit(event.position())
        if self.down >= 0:
            self.ink.start(event.position(), self.spots[self.down])

    def mouseReleaseEvent(self, event):
        self.ink.end()
        if self.down >= 0 and self._hit(event.position()) == self.down:
            self._flip(self.down)
        self.down = -1

    def mouseMoveEvent(self, event):
        i = self._hit(event.position())
        if i != self.over:
            self.over = i
            self.setCursor(Qt.PointingHandCursor if i >= 0 else Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, event):
        self.over = -1
        self.update()

    def keyPressEvent(self, event):
        step = {Qt.Key_Left: -1, Qt.Key_Right: 1}.get(event.key())
        if step:
            self.at = (self.at + step) % max(1, len(self.options))
            self.update()
        elif event.key() in (Qt.Key_Space, Qt.Key_Return):
            self._flip(self.at)
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event):
        with self.start() as p:
            fade, r = p.opacity(), self.high / 2
            for i, (option, spot) in enumerate(zip(self.options, self.spots)):
                k = self.on[option].x
                solid(p, spot, r, base())
                if i == self.over:
                    solid(p, spot, r, tone('tile'))
                if k > .003:
                    p.setOpacity(fade * cut(k))
                    s = mix(.86, 1, k)
                    big = QRectF(0, 0, spot.width() * s, spot.height() * s)
                    big.moveCenter(spot.center())
                    solid(p, big, r * s, gradient(big))
                    p.setOpacity(fade)
                if self.ink.drops and self.ink.drops[-1][4] == spot:
                    self.ink.draw(p, glass.shape(spot, r), tone('text'), .12)
                p.setFont(font(13))
                p.setPen(blend(tone('text_secondary'), tone('ink'), k))
                p.drawText(spot, CENTER, short(option, 13, 400, spot.width() - 20))
                if self.hasFocus() and i == self.at:
                    self.ring(p, spot, r)


# ---- 一项设置 ----

# 键名里的字 → (单位, 0 怎么说)
SAY = (('精力预算', '', '仅单场'), ('预留精力', '', '不预留'), ('体力药', ' 瓶', '不用'), ('最多做几个', ' 个', '不限制'),
       ('部分领取次数', ' 次', None), ('领取次数', ' 次', '不领奖'), ('失败重挑战', ' 次', '不重打'), ('抓几个', ' 个', None),
       ('几个人', ' 人', None), ('几件', ' 件', None), ('至少留', '', '不留'), ('最多花', '', '不限制'),
       ('降低档数', ' 档', None), ('（秒）', ' 秒', None), ('（场）', ' 场', None), ('次数', ' 次', None))
BIG = (('精力', 30), ('（秒）', 60), ('古董币', 10000))
_NOTE = re.compile(r'^(.+?)（([^（）]+)）$')


def tr(text):
    from ok import og
    app = getattr(og, 'app', None)
    done = app.tr(text) if app is not None else text
    return done if isinstance(done, str) else text


def words(task, key):
    """设置的名字和一句说明。键名括号里的话挪到说明里，单位和「0 表示什么」由数字自己说。"""
    title = tr(str(key))
    note = tr(str((getattr(task, 'config_description', None) or {}).get(key) or ''))
    match = _NOTE.match(title)
    if match:
        title = match[1].strip()
        extra = [part for part in re.split('[，,]', match[2]) if part and part not in ('秒', '场') and not part.startswith('0')]
        extra = '，'.join(part for part in extra if part not in note)
        note = '。'.join(part for part in (extra, note) if part)
    return title, note


def brief(option):
    """选项里括号后面的话先不写。"""
    match = _NOTE.match(option)
    return match[1].strip() if match else option


def number(key, value, spec, default):
    """数字的范围、步长和写法。"""
    spec = spec if isinstance(spec, dict) else {}
    low = spec.get('min', 0 if not default else 1 if default > 0 else -999999)
    high = spec.get('max', 99999999)
    step = spec.get('step') or next((n for word, n in BIG if word in key), .1 if isinstance(default, float) else 1)
    unit, zero = next(((u, z) for word, u, z in SAY if word in key), ('', None))

    def say(v):
        if v == 0 and zero:
            return zero
        text = f'{v:g}' if isinstance(v, float) else f'{v:,}'.replace(',', ' ') if abs(v) >= 10000 else str(v)
        return text + unit

    return low, high, step, say


class ListSummary(Label):
    """保留完整名单，窗口变宽或重新选人时从原文计算省略位置。"""

    def __init__(self, text):
        super().__init__(text, 'secondary')
        self.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def setText(self, text):
        self.full = text
        self.setToolTip(text)
        self._fit()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        super().setText(self.fontMetrics().elidedText(self.full, Qt.ElideRight, self.contentsRect().width()))


class Field(QWidget):
    """一项设置：左边名字，右边控件。背后的玻璃由放它的那一层画，这里只画字和图标。"""
    changed = Signal(str)

    def __init__(self, task, key, kind='card', symbol='gear', text=None, name=None, parent=None):
        super().__init__(parent)
        self.task, self.key, self.kind, self.symbol = task, key, kind, symbol
        title, note = words(task, key)
        plain = (getattr(task, 'config_description', None) or {}).get(key)
        self.name, self.text = name or title, note if text in (None, plain) else text
        self.lit = Spring(1, POP, heard=[self.update])
        self.faint = Spring(1, LIGHT, heard=[self._shade])
        self.over = Spring(0, LIGHT, heard=[self.update])
        self.ink, self.editor, self.below, self.dimmed = ripple(self), None, False, False
        self.control = self._make()
        self.control.setParent(self)
        self.control.setAccessibleName(self.name)
        self.control.installEventFilter(self)
        self.control.show()
        self.setAccessibleName(self.name)
        self.setMinimumHeight(44 if kind == 'line' else 76)
        tip = (getattr(task, 'config_tooltip', None) or {}).get(key) or self.text
        if tip:
            self.setToolTip(tr(str(tip)))
        if isinstance(self.control, (Toggle, Select)):
            self.setCursor(Qt.PointingHandCursor)

    # 控件

    def _make(self):
        from ok.core.config_schema import resolve_config_type
        task, key, line = self.task, self.key, self.kind == 'line'
        spec = (task.config_type or {}).get(key)
        config = task.config
        default = config.get_default(key) if hasattr(config, 'get_default') else task.default_config.get(key)
        value, high = config.get(key), 32 if line else 36
        kind = resolve_config_type(spec, default)
        if kind == 'drop_down' and not isinstance(default, list):
            self.choices = list(spec['options'])
            texts = [tr(str(o)) for o in self.choices]
            at = self.choices.index(value) if value in self.choices else -1
            small = [brief(t) for t in texts]
            if line and len(small) <= 3 and sum(wide(t, 12.5, 600) + 22 for t in small) <= 182:
                control = Segments(small, at)
            else:
                control = Select(small if line else texts, at, height=high)
            control.picked.connect(lambda i: self._write(self.choices[i]))
            return control
        if kind == 'multi_selection':
            self.choices = list(spec['options'])
            self.below = True
            control = Chips([tr(str(o)) for o in self.choices], [tr(str(o)) for o in value or ()], height=30 if line else 34)
            control.changed.connect(lambda _: self._write([o for o in self.choices if control.on[tr(str(o))].to]))
            return control
        if not kind and isinstance(default, bool):
            control = Toggle(bool(value))
            self.lit.jump(bool(value))
            control.toggled.connect(self._write)
            return control
        if not kind and isinstance(default, (int, float)):
            low, top, step, say = number(key, value, spec, default)
            control = Stepper(value if isinstance(value, (int, float)) else default, low, top, step, say, height=high)
            control.changed.connect(self._write)
            return control
        from ok.ui.qt.tasks.config_editors import ListEditor, config_editor
        self.editor = editor = config_editor(task.config_type, task.config_description, config, key, value, task)
        editor.setParent(self)
        editor.hide()
        editor.value_changed.connect(lambda _: self.changed.emit(self.key))
        control = editor.control
        editor._control_box.removeWidget(control)
        if isinstance(editor, ListEditor):
            old = editor.list_label
            editor.list_label = ListSummary(old.text())
            control.layout().replaceWidget(old, editor.list_label)
            old.hide()
            old.deleteLater()
            editor.modify_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        return control

    def _write(self, value):
        if self.task.config.get(self.key) != value:
            self.task.config[self.key] = value
        if isinstance(self.control, Toggle):
            self.lit.aim(bool(value), POP if value else OUT)
        self.changed.emit(self.key)

    def refresh(self):
        """别处改了同一项设置时，重新读一遍。"""
        value, control = self.task.config.get(self.key), self.control
        if self.editor is not None:
            self.editor.update_value()
        elif isinstance(control, Toggle):
            control.show_as(bool(value))
            if self.lit.to != bool(value):
                self.lit.aim(bool(value), POP if value else OUT) if self.isVisible() else self.lit.jump(bool(value))
        elif isinstance(control, Segments):
            at = self.choices.index(value) if value in self.choices else -1
            if at != control.current:
                control.set_current(at)
        elif isinstance(control, Select):
            control.set_index(self.choices.index(value) if value in self.choices else -1)
        elif isinstance(control, Stepper):
            control.set_value(value)
        elif isinstance(control, Chips):
            control.set_chosen([tr(str(o)) for o in value or ()])

    def set_dim(self, dim):
        if dim != self.dimmed:
            self.dimmed = dim
            self.control.setEnabled(not dim)
            self.setAttribute(Qt.WA_TransparentForMouseEvents, dim)
            self.faint.aim(.42 if dim else 1) if self.isVisible() else self.faint.jump(.42 if dim else 1)

    def _shade(self):
        if hasattr(self.control, 'set_shade'):
            self.control.set_shade(self.faint.x)
        self.update()

    # 排版

    def _wide(self):
        """占一整行、放在字下面的控件。"""
        return self.below

    def preferred_height(self, width):
        base = 44 if self.kind == 'line' else 76
        if self._wide():
            pad = 20 if self.kind == 'line' else 34
            return base + self.control.heightForWidth(round(width - pad)) + (10 if self.kind == 'line' else 18)
        if self.editor is not None:
            self._editor_width(width)
            c = self.control
            need = c.heightForWidth(c.width()) if c.hasHeightForWidth() else c.sizeHint().height()
            return max(base, max(need, c.minimumHeight()) + (12 if self.kind == 'line' else 26))
        return base

    def sizeHint(self):
        w = self.width() or 400
        return QSize(w, round(self.preferred_height(w)))

    def _editor_width(self, width):
        """框架自带的那几种：输入框给够宽，其余按内容，别把左边的字挤没了。"""
        most = min(360, width * .52) if self.kind == 'card' else min(180, width * .60)
        if isinstance(getattr(self.editor, 'list_label', None), ListSummary):
            self.control.setFixedWidth(round(most))
            return
        typed = isinstance(self.control, QLineEdit) or self.control.findChild(QLineEdit) is not None
        self.control.setFixedWidth(round(min(most, 260 if typed else max(90, self.control.sizeHint().width()))))

    def place(self):
        c, line = self.control, self.kind == 'line'
        w, h = self.width(), self.height()
        if self._wide():
            x = 10 if line else 16
            c.setGeometry(x, 44 if line else 76, w - 2 * x, max(1, c.heightForWidth(w - 2 * x)))
            return
        if self.editor is not None:
            self._editor_width(w)
            need = c.heightForWidth(c.width()) if c.hasHeightForWidth() else c.sizeHint().height()
            c.resize(c.width(), max(need, c.minimumHeight()))
        c.move(w - (8 if line else 18) - c.width(), round((h - c.height()) / 2))

    def resizeEvent(self, event):
        self.place()

    def eventFilter(self, obj, event):
        if obj is self.control and event.type() == QEvent.Resize and not self.below:
            c = self.control
            c.move(self.width() - (8 if self.kind == 'line' else 18) - c.width(), round((self.height() - c.height()) / 2))
            self.update()
        return False

    # 点整块等于点控件

    def enterEvent(self, event):
        if isinstance(self.control, (Toggle, Select)):
            self.over.aim(1)

    def leaveEvent(self, event):
        self.over.aim(0)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and isinstance(self.control, (Toggle, Select)):
            self.ink.start(event.position())
            self.control.held.aim(1)
        else:
            event.ignore()

    def mouseReleaseEvent(self, event):
        control = self.control
        if event.button() == Qt.LeftButton and isinstance(control, (Toggle, Select)):
            self.ink.end()
            control.held.aim(0, POP)
            if self.rect().contains(event.position().toPoint()):
                control.click()
        else:
            event.ignore()

    # 画

    def parts(self):
        """图标、名字、说明各在哪里，过渡动画按这个对位。"""
        w, line = self.width(), self.kind == 'line'
        top = 44 if line else 76 if self.below else self.height()
        left = 12 if line else 73
        right = w - 12 if self.below else self.control.x() - (10 if line else 15)
        if line:
            return dict(name=QRectF(left, 0, right - left, top))
        if not self.text:
            name, text = QRectF(left, 0, right - left, top), QRectF()
        else:
            tall = 18 * len(lines(self.text, 12.5, 400, max(40, int(right - left))))
            y = (top - 22 - tall) / 2
            name, text = QRectF(left, y, right - left, 22), QRectF(left, y + 22, right - left, tall)
        return dict(icon=QRectF(16, (top - 42) / 2, 42, 42), name=name, text=text)

    def draw(self, p, only=('icon', 'name', 'text')):
        spots, line = self.parts(), self.kind == 'line'
        fade = p.opacity()
        p.setOpacity(fade * self.faint.x)
        if 'icon' in only and 'icon' in spots:
            tile(p, spots['icon'], 15, self.symbol, 21, self.lit.x, self.devicePixelRatioF())
        if 'name' in only:
            px, weight = (13, 400) if line else (14.5, 600)
            p.setFont(font(px, weight))
            p.setPen(tone('text'))
            p.drawText(spots['name'], LEFT, short(self.name, px, weight, spots['name'].width()))
        if 'text' in only and spots.get('text'):
            p.setFont(font(12.5))
            p.setPen(tone('text_secondary'))
            box = spots['text']
            for i, line in enumerate(lines(self.text, 12.5, 400, max(40, int(box.width())))):
                p.drawText(QRectF(box.x(), box.y() + 18 * i, box.width() + 2, 18), LEFT, line)
        p.setOpacity(fade)

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHints(QPainter.Antialiasing | QPainter.TextAntialiasing | QPainter.SmoothPixmapTransform)
            path = glass.shape(QRectF(self.rect()), 14 if self.kind == 'line' else 26)
            if self.over.x > .003:
                hot = tone('text')
                hot.setAlphaF(.045 * cut(self.over.x))
                p.fillPath(path, hot)
            self.ink.draw(p, path, tone('text'), .07)
            self.draw(p)
