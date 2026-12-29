"""主窗口的外框：题头、左边的导航、整窗的底、换颜色，还有各页里框架自带控件的样子。"""
from functools import lru_cache
from math import hypot
from time import monotonic, time

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap, QRegion
from PySide6.QtWidgets import QAbstractButton, QAbstractScrollArea, QLabel, QSizePolicy, QVBoxLayout, QWidget

from ok.ui.qt.kit import theme
from src.config import child_selected
from src.look import glass, popups, style
from src.look.controls import (CENTER, VEIL, Drawn, Ink, Menu, behind, blend, draw_switch, font, frosted, gradient,
                               soft_shadow, solid, symbol, tile, tone)
from src.look.motion import LEAD, LIGHT, OUT, PAGE, POP, SLIDE, TRAIL, Spring, animations, clock, cut, mix
from src.look.patching import restore

NAV = (('任务', 'grid'), ('日志', 'log'), ('待核验', 'shield'), ('打轴', 'bars'), ('抽卡', 'star'), ('路线', 'pin'),
       ('工坊', 'box'), ('设置', 'gear'), ('更多', 'dots'))
FOOT = '设置', '更多'
LIST = 270
SMOOTH = QPainter.Antialiasing | QPainter.TextAntialiasing | QPainter.SmoothPixmapTransform


def watch(widget, callback):
    """先于控件处理事件，callback 返回真就不再往下传。"""

    class Watch(QObject):
        def eventFilter(self, obj, event):
            return bool(callback(obj, event))

    eye = Watch(widget)
    widget.installEventFilter(eye)
    return eye


# ---- 整窗的底 ----

class Ground:
    """底色加几块玻璃，合成一张图存着。窗口大小停稳 120 毫秒才重算底色，拉动时先贴旧的。"""

    def __init__(self, win):
        self.win = win
        self.sky = self.made = self.picture = self.key = None
        self.wide = Spring(1, PAGE, heard=[self.follow])
        self.wait = QTimer(win, singleShot=True, interval=120)
        self.wait.timeout.connect(win.update)

    def turn(self):
        """任务页只有左边清单是玻璃，其他页是一整块。"""
        wide = not hasattr(self.win.stack.currentWidget(), 'desk')
        self.wide.aim(wide) if self.win.isVisible() else self.wide.jump(wide)

    def follow(self):
        """玻璃伸缩时只重画它和它的影子，停稳了再整窗画一次。"""
        win = self.win
        if self.wide.x != self.wide.to:
            win.update(QRect(win.stack.mapTo(win, QPoint()), win.stack.size()).adjusted(0, -18, 20, 20))
        else:
            win.update()

    def plates(self):
        win = self.win
        page = QRectF(win.stack.mapTo(win, QPoint()), win.stack.size())
        page.setWidth(mix(LIST, page.width(), self.wide.x))
        return QRectF(win.dock.mapTo(win, QPoint()), win.dock.size()), page

    def draw(self, p):
        """在窗口坐标里画出整张底，毛玻璃也用它。"""
        win = self.win
        dpr, size, plates = win.devicePixelRatioF(), (win.width(), win.height()), self.plates()
        look, busy = (glass.state['set'], glass.dark(), dpr), self.wait.isActive()
        if not self.made or self.made[0] != look or self.made[1] != size and not busy:
            self.sky, self.made = glass.sky(*size, dpr, *look[:2]), (look, size)
        if busy:
            return self.compose(p, plates, dpr)
        key = look, size, tuple(r.getRect() for r in plates)
        if key != self.key:
            self.picture = QPixmap(round(size[0] * dpr), round(size[1] * dpr))
            self.picture.setDevicePixelRatio(dpr)
            with QPainter(self.picture) as q:
                q.setRenderHints(SMOOTH)
                self.compose(q, plates, dpr)
            self.key = key
        p.drawPixmap(0, 0, self.picture)

    def compose(self, p, plates, dpr):
        rect = self.win.rect()
        if glass.state['set'] == glass.PLAIN:
            p.fillRect(rect, QColor(glass.FLAT[glass.dark()]))
        elif self.made[1] == (rect.width(), rect.height()):
            p.drawPixmap(0, 0, self.sky)
        else:
            p.drawPixmap(QRectF(rect), self.sky, QRectF(self.sky.rect()))
        for rect in plates:
            glass.plate(p, rect, 'panel', dpr)


# ---- 左边的导航 ----

def dock_label(p, text, icon, color, height, dpr, weight=400):
    """紧凑布局仍留一行字，实在放不下时才只画图标。"""
    if height < 38:
        return symbol(p, icon, color, min(21, height - 2), 0, 0, dpr)
    compact = height < 46
    symbol(p, icon, color, 17 if compact else 21, 0, -8 if compact else -10.5, dpr)
    p.setFont(font(11 if compact else 11.5, weight))
    p.setPen(color)
    p.drawText(QRectF(-33, 1 if compact else 4, 66, 18), CENTER, text)


class AppreciationButton(Drawn, QAbstractButton):
    """赞赏是按钮。用方向键切换页面时不会打开弹窗。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.setText('赞赏')
        self.setFocusPolicy(Qt.StrongFocus)
        self.setToolTip('微信赞赏')
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(self.open_dialog)
        theme.changed.connect(self.update)

    def open_dialog(self):
        from src.appreciation import show_appreciation
        show_appreciation(self)

    def paintEvent(self, _):
        with self.start() as p:
            self.ring(p, self.rect(), 20)
            p.translate(QRectF(self.rect()).center())
            color = tone('text' if self.underMouse() else 'text_secondary')
            if self.isDown():
                p.scale(.93, .93)
            dock_label(p, self.text(), 'heart', color, self.height(), self.devicePixelRatioF())


class Dock(QWidget):
    """选中的亮块用两根弹簧，走在前面的一边快、后面的一边慢；字和图标在亮块底下是一种颜色，外面是另一种。"""

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.setFixedWidth(84)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.TabFocus)
        self.setAccessibleName('导航')
        self.appreciation = AppreciationButton(self)
        self.names, self.keys, self.rest, self.marked = [], {}, {}, set()
        self.now = self.under = self.held = self.menu = self.going = None
        here = [self.update]
        self.top, self.bottom = Spring(0, LEAD, .05, here), Spring(0, LEAD, .05, here)
        self.hover = {name: Spring(0, LIGHT, .004, here) for name, _ in NAV}
        self.size_ = {name: Spring(1, POP, .0005, here) for name, _ in NAV}
        self.ink = Ink(self)
        theme.changed.connect(self.update)

    def layout_spots(self):
        """给底部赞赏按钮留出一格。窗口矮时和页面入口一起压小。"""
        n, foot = len(self.names) + 1, [x for x in self.names if x in FOOT]
        h = max(20., min(66., (self.height() - 16 - 4 * (n - 1)) / n))
        bottom = self.height() - 8 - len(foot) * (h + 4)
        spots, y = {}, 8.
        for name in self.names:
            if foot and name == foot[0]:
                y = bottom + 4
            spots[name] = QRectF(9, y, 66, h)
            y += h + 4
        return spots, QRectF(9, bottom - h, 66, h)

    def spots(self):
        return self.layout_spots()[0]

    def sync(self):
        """照框架的导航重新对一遍有哪些页、现在在哪一页。没对应上的放进「更多」。"""
        nav = self.win.navigation
        self.keys, self.rest = {}, {}
        for key in nav.keys():
            title = nav.item(key).text()
            title = '通知' if title == 'Notification' else title
            name = next((n for n, _ in NAV[:-1] if title.startswith((n, '创意' + n)) and n not in self.keys), None)
            if name:
                self.keys[name] = key
            else:
                self.rest[key] = title
        self.names = [n for n, _ in NAV if n in self.keys or n == '更多' and self.rest]
        now = nav.current_key()
        self.now = next((n for n, key in self.keys.items() if key == now), '更多' if now in self.rest else None)
        self.follow()

    def follow(self, animate=True):
        spots, button = self.layout_spots()
        self.appreciation.setGeometry(button.toRect())
        spot = spots.get(self.now)
        if spot is None:
            return self.update()
        if not animate or not self.isVisible() or self.bottom.to == 0:
            self.top.jump(spot.top())
            self.bottom.jump(spot.bottom())
        elif spot.top() != self.top.to:
            down = spot.top() > self.top.to
            self.top.aim(spot.top(), TRAIL if down else LEAD)
            self.bottom.aim(spot.bottom(), LEAD if down else TRAIL)
        self.update()

    def resizeEvent(self, _):
        self.follow(False)

    def at(self, pos):
        return next((name for name, spot in self.spots().items() if spot.contains(pos)), None)

    def point(self, name):
        if name != self.under:
            for which in (self.under, name):
                if which:
                    self.hover[which].aim(which == name)
            self.under = name
            self.setCursor(Qt.PointingHandCursor if name else Qt.ArrowCursor)
            self.setToolTip('、'.join(self.rest.values()) if name == '更多' else '')

    def mouseMoveEvent(self, event):
        self.point(self.at(event.position()))

    def leaveEvent(self, _):
        self.point(None)

    def mousePressEvent(self, event):
        name = self.at(event.position()) if event.button() == Qt.LeftButton else None
        if name:
            self.held = name
            self.size_[name].aim(.93, OUT)
            self.ink.start(event.position(), self.spots()[name])

    def mouseReleaseEvent(self, event):
        name, self.held = self.held, None
        if name:
            self.size_[name].aim(1, POP)
            self.ink.end()
            if self.at(event.position()) == name:
                self.pick(name)

    def keyPressEvent(self, event):
        step = {Qt.Key_Up: -1, Qt.Key_Down: 1}.get(event.key())
        if step and self.now in self.names:
            name = self.names[(self.names.index(self.now) + step) % len(self.names)]
            self.pick(name)
        elif event.key() in (Qt.Key_Return, Qt.Key_Space) and self.now == '更多':
            self.pick('更多')
        else:
            super().keyPressEvent(event)

    def pick(self, name):
        opened = self.menu is not None and self.menu.opened
        if opened:
            self.menu.close()
        if name != '更多':
            return self.go(name, self.keys[name])
        if opened:
            return
        keys = list(self.rest)
        now = self.win.navigation.current_key()
        self.menu = Menu(self, [(self.rest[key] + (' ·有更新' if key in self.marked else ''), None) for key in keys],
                         keys.index(now) if now in keys else -1,
                         lambda i: self.go('更多', keys[i]), side=True)
        self.menu.destroyed.connect(self.forget)
        self.menu.popup()

    def go(self, name, key):
        """亮块马上走；换页要给两页拍照，跟在后面一小段一小段做。路上再点就改去新点的那一页。"""
        clock.drop(self.going)
        page = self.win._pages.get(key)
        if page is None:
            return self.sync()
        if not animations() or clock.still:
            if hasattr(page, 'is_built') and not page.is_built():
                page.page()  # 框架对首次显示的空页会等导航动画结束才搭
            return self.win.switch_to(page)
        self.now = name
        self.follow()
        self.going = self.leave(key, page)
        clock.work(self.going)

    def leave(self, key, page):
        stack = self.win.stack
        if self.win._pages.get(key) is not page:
            return self.sync()
        if hasattr(page, 'is_built') and not page.is_built():  # 还没备好：旧的一页留着，搭好了再换，不露空底
            page.page()
            yield
        before = stack.currentWidget()
        old = (yield from last(stack)) if page is not before else None
        if self.win._pages.get(key) is not page or stack.currentWidget() is not before:
            return self.sync()
        stack.leaving = old
        try:
            self.win.switch_to(page)
        finally:
            stack.leaving = None

    def way(self, before, after):
        """从一页到另一页是往下走（1）还是往上走（-1）。"""
        a, b = (next((n for n, key in self.keys.items() if page and key == page.objectName()), '更多')
                for page in (before, after))
        return 1 if a not in self.names or b not in self.names or self.names.index(b) >= self.names.index(a) else -1

    def forget(self, *_):
        self.menu = None

    def mark(self, key, on):
        (self.marked.add if on else self.marked.discard)(key)
        self.update()

    def item(self, p, name, spot, color, weight):
        size, dpr = self.size_[name].x, self.devicePixelRatioF()
        p.save()
        p.translate(spot.center())
        p.scale(size, size)
        dock_label(p, name, dict(NAV)[name], color, spot.height(), dpr, weight)
        if any(key in self.marked for key in (self.rest if name == '更多' else [self.keys.get(name)])):
            solid(p, QRectF(9, -23, 7, 7), 3.5, tone('live'))
        p.restore()

    def paintEvent(self, _):
        spots = self.spots()
        with QPainter(self) as p:
            p.setRenderHints(SMOOTH)
            for name, spot in spots.items():
                over = self.hover[name].x
                self.item(p, name, spot, blend(tone('text_secondary'), tone('text'), over), 400)
            if self.ink.drops:
                self.ink.draw(p, glass.shape(self.ink.drops[-1][4], 23), tone('text'))
            if self.now not in spots:
                return
            long = self.bottom.x - self.top.x
            thin = min(5., abs(long - spots[self.now].height()) * .05)
            mark = QRectF(9 + thin / 2, self.top.x, 66 - thin, max(8., long))
            r = min(23., mark.height() / 2)
            soft_shadow(p, mark, r, 4, 10, .16)
            solid(p, mark, r, gradient(mark))
            if self.hasFocus():
                p.setPen(QPen(tone('track_on'), 2))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(mark.adjusted(-2.5, -2.5, 2.5, 2.5), r + 2.5, r + 2.5)
            p.setClipPath(glass.shape(mark, r))
            for name, spot in spots.items():
                if spot.intersects(mark):
                    self.item(p, name, spot, tone('ink'), 600)
            if self.ink.drops:
                self.ink.draw(p, glass.shape(self.ink.drops[-1][4], 23), tone('ink'))


# ---- 换颜色 ----

@lru_cache(maxsize=8)
def preview(name, night, w, h, dpr):
    """一套颜色的小样：底、一条导航、几块玻璃。"""
    colors = style.TOKENS[name, night]
    picture = QPixmap(round(w * dpr), round(h * dpr))
    picture.setDevicePixelRatio(dpr)
    sky = glass.sky.__wrapped__(w, h, dpr, name, night)
    body = QColor(255, 255, 255, (34 if name == glass.PLAIN else 46) if night else (0 if name == glass.PLAIN else 150))
    if name == glass.PLAIN and not night:
        body = QColor('#e9ecf4')
    with QPainter(picture) as p:
        p.setRenderHints(SMOOTH)
        p.drawPixmap(QRectF(0, 0, w, h), sky, QRectF(sky.rect()))
        solid(p, QRectF(8, 9, 13, h - 18), 6.5, body)
        solid(p, QRectF(10, 11, 9, 9), 4, QColor(colors['pill']))
        solid(p, QRectF(29, 12, 34, 5), 2.5, QColor(colors['text']))
        for i in range(4):
            box = QRectF(29 + 49 * (i % 2), 25 + 23 * (i // 2), 43, 18)
            solid(p, box, 8, body)
            if not i:
                solid(p, box, 8, QColor(255, 255, 255, 40 if night else 150))
                solid(p, QRectF(box.right() - 13, box.top() + 5, 8, 8), 4, QColor(colors['track_on']))
    return picture


class Looks(Menu):
    """四套颜色。点了就换，小窗留着，方便挨个比。"""

    W, H, GAP = 134, 76, 12

    def __init__(self, anchor):
        super().__init__(anchor, [name for name, _, _ in glass.SETS], self.which())
        self.lift = [Spring(0, LIGHT, heard=[self.update]) for _ in glass.SETS]

    @staticmethod
    def which():
        now = glass.state['set'], glass.dark()
        return next(i for i, (_, name, night) in enumerate(glass.SETS) if (name, night) == now)

    def popup(self):
        win = self.parentWidget()
        w, h = 2 * self.W + 3 * self.GAP, 2 * (self.H + 28) + 2 * self.GAP - 4
        spot = QRect(self.anchor.mapTo(win, QPoint()), self.anchor.size())
        x, y = min(spot.right() + 60, win.width() - 14) - w, spot.bottom() + 9
        self.origin, self.way = QPointF(spot.center().x() - x, 0), 1
        self.box = QRectF(self.EDGE, self.EDGE, w, h)
        self.place = QRect(int(x), int(y), w, h)
        self.frost = behind(win, self.place)
        self.setGeometry(self.place.adjusted(-self.EDGE, -self.EDGE, self.EDGE, self.EDGE))
        self.show()
        self.raise_()
        self.setFocus(Qt.PopupFocusReason)
        self._open(True)

    def cells(self):
        at = self.box.topLeft() + QPointF(self.GAP, self.GAP)
        return [QRectF(at.x() + (self.W + self.GAP) * (i % 2), at.y() + (self.H + 28) * (i // 2), self.W, self.H)
                for i in range(4)]

    def _hit(self, pos):
        return next((i for i, cell in enumerate(self.cells()) if cell.adjusted(0, 0, 0, 24).contains(pos)), -1)

    def _hover(self, i, animate=True):
        if i != self.over:
            self.over = i
            for n, lift in enumerate(self.lift):
                lift.aim(n == i)

    def mousePressEvent(self, event):
        i = self._hit(event.position())
        if i >= 0:
            self.ink.start(event.position(), self.cells()[i])
        if not self.box.contains(event.position()):
            self.close()

    def _choose(self, i):
        if i < 0 or i == self.current:
            return
        self.current = i
        spot = QPointF(self.pos()) + (self.cells()[i].center() if self.over != i else
                                      QPointF(self.mapFromGlobal(self.cursor().pos())))
        repaint(self.parentWidget(), *glass.SETS[i][1:], spot, self)

    def keyPressEvent(self, event):
        step = {Qt.Key_Left: -1, Qt.Key_Right: 1, Qt.Key_Up: -2, Qt.Key_Down: 2}.get(event.key())
        if step:
            self._choose((self.current + step) % 4)
        else:
            super().keyPressEvent(event)

    def again(self):
        """颜色换了，背后的毛玻璃跟着换。"""
        self.setUpdatesEnabled(False)
        self.hide()
        self.frost = behind(self.parentWidget(), self.place)
        self.show()
        self.setUpdatesEnabled(True)

    def paintEvent(self, _):
        x, dpr, box = self.grow.x, self.devicePixelRatioF(), self.box
        with QPainter(self) as p:
            p.setRenderHints(SMOOTH)
            p.setOpacity(cut(x * 1.6))
            at = box.topLeft() + self.origin
            s = mix(.86, 1, x)
            p.translate(at.x(), at.y() - (1 - x) * 12)
            p.scale(s, s)
            p.translate(-at)
            path = glass.shape(box, 26)
            frosted(p, path, box, self.frost)
            p.setBrush(QColor(*VEIL[glass.state['set'], glass.dark()]))
            p.drawPath(path)
            glass.plate(p, box, 'window', dpr, radius=26)
            for i, (cell, (word, name, night)) in enumerate(zip(self.cells(), glass.SETS)):
                p.save()
                s = 1 + .025 * self.lift[i].x
                p.translate(cell.center())
                p.scale(s, s)
                p.translate(-cell.center())
                soft_shadow(p, cell, 17, 3, 8, .14 + .10 * self.lift[i].x)
                shape = glass.shape(cell, 17)
                p.setClipPath(shape)
                p.drawPixmap(cell.topLeft(), preview(name, night, self.W, self.H, dpr))
                if self.ink.drops and self.ink.drops[-1][4] == cell:
                    self.ink.draw(p, shape, QColor('#ffffff' if night else '#3f48b4'), .18)
                p.setClipping(False)
                p.setBrush(Qt.NoBrush)
                on = i == self.current
                p.setPen(QPen(tone('track_on') if on else tone('edge'), 2 if on else 1))
                p.drawRoundedRect(cell.adjusted(-1, -1, 1, 1) if on else cell.adjusted(.5, .5, -.5, -.5), 17, 17)
                p.restore()
                p.setFont(font(12.5, 600 if on else 400))
                p.setPen(tone('text' if on else 'text_secondary'))
                p.drawText(QRectF(cell.left() + 3, cell.bottom() + 4, 90, 20), Qt.AlignLeft | Qt.AlignVCenter, word)
                if on:
                    symbol(p, 'tick', tone('track_on'), 14, cell.right() - 11, cell.bottom() + 14, dpr)


class Cover(QWidget):
    """换颜色时盖在最上面：旧画面上开一个圆，新画面从里面铺开。"""

    def __init__(self, win, before, after, at, previous):
        super().__init__(win)
        self.win, self.before, self.after, self.at = win, before, after, at
        self.previous = previous
        self.reach = hypot(max(at.x(), win.width() - at.x()), max(at.y(), win.height() - at.y())) + 4
        self.s = Spring(0, (.45, 1.), .002, [self.step])
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setGeometry(win.rect())
        self.show()
        self.raise_()
        self.s.aim(1)

    def step(self):
        self.update() if self.s in clock.moving else self.stop()

    def stop(self):
        if self.win.cover is self:
            self.win.cover = None
        clock.moving.pop(self.s, None)
        self.s.heard = []
        self.hide()
        self.deleteLater()

    def paintEvent(self, _):
        with QPainter(self) as p:
            p.setRenderHints(SMOOTH)
            p.drawPixmap(0, 0, self.before)
            hole, r = QPainterPath(), self.reach * self.s.x
            hole.addEllipse(self.at, r, r)
            p.setClipPath(hole)
            p.drawPixmap(0, 0, self.after)


def spread(win, change, at):
    """换颜色，从点的地方铺开。途中再点，就从当时的画面接着来。"""
    from ok.ui.qt.kit.tabs import TabStrip
    show = animations() and win.isVisible() and not clock.still
    previous, cover = style.current(), getattr(win, 'cover', None)
    before = win.grab() if show else None
    change()
    if show:
        for strip in win.findChildren(TabStrip):
            slide = strip._indicator
            if isinstance(slide, Slide) and slide.is_animating():
                slide.a.jump(slide.a.to)
                slide.b.jump(slide.b.to)
        if cover and cover.previous == style.current():
            cover.previous = previous
            cover.s.aim(1 - cover.s.to)
            return
    if cover:
        cover.stop()
    if show:
        win.cover = Cover(win, before, win.grab(), QPointF(at), previous)


def repaint(win, name, night, at, menu=None):
    """换成四套里的一套。"""
    def change():
        style.choose(name, night)
        if menu is not None:
            menu.again()

    spread(win, change, at)


class LookButton(QAbstractButton):
    """题头上的「外观」。"""

    def __init__(self, win):
        super().__init__(win.title_bar)
        self.win, self.menu = win, None
        self.setFixedSize(38, 34)
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.TabFocus)
        self.setAccessibleName('外观')
        self.setToolTip('外观')
        self.over = Spring(0, LIGHT, heard=[self.update])
        self.clicked.connect(self.open)

    def open(self):
        if self.menu is not None and self.menu.opened:
            return self.menu.close()
        self.menu = Looks(self)
        self.menu.destroyed.connect(self.forget)
        self.menu.popup()

    def forget(self, *_):
        self.menu = None

    def enterEvent(self, _):
        self.over.aim(1)

    def leaveEvent(self, _):
        self.over.aim(0)

    def paintEvent(self, _):
        with QPainter(self) as p:
            p.setRenderHints(SMOOTH)
            p.setOpacity(cut(self.over.x))
            solid(p, QRectF(self.rect()), 12, tone('tile'))
            p.setOpacity(1)
            color = blend(tone('text_secondary'), tone('text'), self.over.x)
            symbol(p, 'half', color, 17, 19, 17, self.devicePixelRatioF())
            if self.hasFocus():
                p.setPen(QPen(tone('track_on'), 1.5))
                p.setBrush(Qt.NoBrush)
                p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 11, 11)


# ---- 题头 ----

class Capsules:
    """题头上几个按钮垫的胶囊玻璃。画在窗口上，影子才不会被按钮自己的方框切断。"""

    def __init__(self, win):
        self.win, self.all = win, []

    def add(self, widget):
        over, ink = Spring(0, LIGHT, heard=[self.update]), Ink(widget)
        self.all.append((widget, over))

        def event(_, event):
            kind = event.type()
            if kind == QEvent.Enter:
                over.aim(1)
            elif kind == QEvent.Leave:
                over.aim(0)
            elif kind == QEvent.MouseButtonPress:
                ink.start(event.position())
            elif kind == QEvent.MouseButtonRelease:
                ink.end()
            elif kind in (QEvent.Move, QEvent.Resize, QEvent.Show, QEvent.Hide):
                self.update()
            elif kind == QEvent.Paint and ink.drops:
                with QPainter(widget) as p:
                    p.setRenderHints(SMOOTH)
                    ink.draw(p, glass.shape(QRectF(widget.rect()), 17), tone('text'))

        watch(widget, event)

    def update(self):
        self.win.update(0, 0, self.win.width(), 116)

    def draw(self, p):
        for widget, over in self.all:
            if widget.isVisible() and widget.width() > 8:
                rect = QRectF(widget.mapTo(self.win, QPoint()), widget.size())
                glass.plate(p, rect, 'pill', self.win.devicePixelRatioF(), radius=17, lit=.4 * over.x)


def portrait(win):
    """题头最左边是软件自己的头像，按当前屏幕的清晰度画。"""
    label = win.title_bar.icon_label

    def paint(_, event):
        if event.type() == QEvent.Paint:
            with QPainter(label) as p:
                p.drawPixmap(0, 0, win.windowIcon().pixmap(label.size(), label.devicePixelRatioF()))
            return True

    label.setFixedSize(36, 36)
    watch(label, paint)


def header(win):
    """品牌、版本、连接状态、正在运行、启动、外观、窗口按钮，都放进一行题头。"""
    from ok.core.events import communicate
    bar, title = win.run_bar, win.title_bar
    row = title.layout()
    title.setFixedHeight(64)
    row.setContentsMargins(22, 0, 14, 0)
    row.setSpacing(12)
    for at, stretch in ((3, 0), (4, 1), (5, 0)):
        row.setStretch(at, stretch)
    title.title_label.setObjectName('brand')
    title.badge_label.setMaximumWidth(96)
    title.badge_label.setToolTip(title.badge_label.text())
    portrait(win)
    row.insertWidget(6, LookButton(win))
    for button in (title.minimize_button, title.maximize_button, title.close_button):
        button.setFixedSize(38, 34)

    bar.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    title.content.addWidget(bar)
    line = bar.layout()
    line.setContentsMargins(8, 0, 0, 0)
    line.setSpacing(9)
    pill, live, launch = bar.connection_pill, bar.cancel_task_button, bar.executor_button
    pill.shown, pill.pending, pill.changed = ('正在连接', ''), None, monotonic()
    bar.popover.connection_pill = pill
    bar.connection_error = None

    def notice(message, title=None, error=False, *_):
        if error and '游戏权限高于助手' in message:
            remember_error(bar, message)
            bar.refresh()

    communicate.notification.connect(notice)
    bar.destroyed.connect(lambda: communicate.notification.disconnect(notice))
    pill.setFixedHeight(34)
    pill.layout().setSpacing(9)
    pill.layout().setContentsMargins(15, 0, 13, 0)
    launch.setFixedHeight(34)
    launch.setObjectName('launch')
    bar.message_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
    line.setStretchFactor(bar.message_label, 3)
    # 「正在运行」紧跟在连接状态后面，点它就停
    line.removeWidget(live)
    line.insertWidget(1, live)
    live.setObjectName('live')
    live.set_icon(None)
    live.setToolTip('点击停止当前任务')
    live.setFixedHeight(34)
    dot = QLabel()
    dot.setFixedSize(16, 16)
    live.layout().insertWidget(0, dot)
    live.layout().addWidget(bar.task_label)
    live.layout().addWidget(bar.elapsed_label)
    live.layout().setContentsMargins(13, 0, 15, 0)
    live.layout().setSpacing(9)
    pill.dot.setFixedSize(16, 16)

    def dots(label, event):
        if event.type() == QEvent.Paint:
            on = label is dot
            with QPainter(label) as p:
                p.setRenderHints(SMOOTH)
                solid(p, QRectF(0, 0, 16, 16), 8, tone('live_soft' if on else 'ok_soft' if pill.connected else 'tile'))
                solid(p, QRectF(4, 4, 8, 8), 4, tone('live' if on else 'success' if pill.connected else 'text_tertiary'))
            return True

    for label in (dot, pill.dot):
        watch(label, dots)

    def arrow(label, event):
        """箭头和连接面板用同一个进度转。"""
        if event.type() == QEvent.Paint:
            bed = getattr(bar.popover, 'bed', None)
            with QPainter(label) as p:
                p.setRenderHints(SMOOTH)
                symbol(p, 'down', tone('text_secondary'), 13, 7, 7, label.devicePixelRatioF(),
                       turn=180 * cut(bed.grow.x) if bed else 0)
            return True

    watch(pill.chevron, arrow)
    watch(pill, lambda _, event: popups.ready(bar.popover) if event.type() == QEvent.Enter else None)
    bar.popover.heard = [pill.chevron.update]
    win.capsules = Capsules(win)
    for widget in (pill, live, launch):
        win.capsules.add(widget)

    def fit():
        """「正在运行」从连接状态旁边长出来，做完再收回去。"""
        x = cut(bar.grow.x)
        live.setVisible(bar.grow.to == 1 or x > .02)
        live.setMaximumWidth(16777215 if x == 1 else max(1, round(live.sizeHint().width() * x)))

    bar.grow = Spring(0, SLIDE, .002, [fit])
    bar.timer.stop()

    def seen(_, event):
        if event.type() == QEvent.Hide:
            bar.timer.stop()
        elif event.type() == QEvent.Show:
            bar.refresh()

    watch(bar, seen)
    bar.live = live
    bar.refresh()


def remember_error(bar, error):
    """只保留已知原因。换窗、刷新设备或重新启动后作废。"""
    from ok import og
    bar.connection_error = None
    for part, reason in (('游戏权限高于助手', '请以管理员运行助手'), ('多个游戏窗口', '请只留一个游戏窗口'),
                         ('未取得画面', '截不到画面，请刷新'), ('截图失败', '截不到画面，请刷新'),
                         ('未找到游戏窗口', '没找到游戏窗口'), ('另一个助手', '请只开一个助手'),
                         ('启动器', '请检查启动器'), ('启动入口', '请检查启动器')):
        if part in (error or ''):
            dm = og.device_manager
            bar.connection_error = (getattr(dm.hwnd_window, 'hwnd', 0), dm.get_preferred_device(), reason)
            break


def starting(original):
    def receive(bar, done, error, seconds_left):
        remember_error(bar, error)
        return original(bar, done, error, seconds_left)
    return receive


def connection(bar, manager, device, executor):
    """窗口变化也会把 connected 写成真。只核对已有的截图连接，不在界面线程取帧。"""
    window = getattr(manager, 'hwnd_window', None)
    hwnd = getattr(window, 'hwnd', 0)
    if bar._state.starting:
        return '正在连接', ''
    if bar.connection_error:
        previous, record, reason = bar.connection_error
        if previous == hwnd and record is device:
            return reason, ''
        bar.connection_error = None
    if child_selected(manager):
        # 子会话的 exists 会向另一端发请求，只读最近一次查询结果，避免用到宿主窗口。
        info = getattr(window, '_info', {})
        if info.get('exists') and manager.capture_method:
            return '游戏已连接', f"{info.get('width')}×{info.get('height')}" if info.get('width') else ''
        return '请检查子会话', ''
    if hwnd and window.exists:
        if not window.pos_valid:
            return '请还原游戏窗口', ''
        capture = manager.capture_method
        if (device and device.get('connected') and capture and capture.hwnd_window is window
                and getattr(capture, 'capture_hwnd', 0) in (0, hwnd) and capture.connected()):
            return '游戏已连接', str(device.get('resolution') or '').replace('x', '×')
        if manager.handler.executing == manager.do_refresh:
            return '正在连接', ''
    # OK 先结束控制器的等待，启用的启动任务等过首帧才接着报告进度。
    if not executor.paused and any(t.enable_after_start and t.enabled for t in executor.onetime_tasks):
        return '正在连接', ''
    return ('截不到画面，请刷新' if hwnd and window.exists else '没找到游戏窗口'), ''


def show_connection(pill, result, now):
    """连续两秒相同才显示结果。等待期间沿用同一个文字、圆点和尺寸。"""
    if pill.pending != result:
        pill.pending, pill.since = result, now
    if result != pill.shown and now - pill.changed >= 2:
        if result[0] == '正在连接' or now - pill.since >= 2:
            pill.shown, pill.changed = result, now
        elif pill.shown[0] == '游戏已连接' and result[0] != '游戏已连接':
            pill.shown, pill.changed = ('正在连接', ''), now
    name, size = pill.shown
    pill.connected = name == '游戏已连接'
    pill.name_label.setText(name)
    pill.resolution_label.setText(size)
    pill.resolution_label.setVisible(bool(size))
    pill.setToolTip({'截不到画面，请刷新': '请还原游戏窗口，点这里打开连接面板，再点刷新。',
                     '请以管理员运行助手': '游戏权限高于助手。请退出助手后以管理员身份运行。',
                     '没找到游戏窗口': '请打开游戏并保持窗口可见。若游戏已打开，请用连接自检检查窗口和权限。'}.get(name, ''))
    return pill.pending != pill.shown or name == '正在连接'


def panel_status(panel):
    if pill := getattr(panel, 'connection_pill', None):
        panel.status_pill.setText(pill.shown[0])
        panel.status_pill.set_tone('success' if pill.connected else 'neutral')


def status(bar):
    """框架刷新运行条之后，换成题头里的说法。空闲且连接状态稳定后停表。"""
    from ok import og
    from ok.ui.qt.shell.run_bar import format_elapsed
    from ok.ui.qt.tasks.tasks_page import display_name
    from src.start_queue import live_on

    if not hasattr(bar, 'live'):
        return
    state, pill, button = bar._state, bar.connection_pill, bar.executor_button
    device = og.device_manager and og.device_manager.get_preferred_device()
    result = connection(bar, og.device_manager, device, og.executor)
    pending = show_connection(pill, result, monotonic())
    panel_status(bar.popover)
    pill.capture_chip.hide()
    pill.interaction_chip.hide()
    bar.ring.hide()
    task = state.task
    if not task and state.button == 'pause' and not state.message and og.executor.active_trigger_task_count():
        current = og.executor.current_task
        task = current if current and current.running else None
    button.set_variant('secondary')
    button.set_icon(None)
    button.set_hint('')
    if state.button == 'start' and og.config.get('game_name'):
        button.setText('启动' + og.config['gui_title' if pill.connected else 'game_name'])
    else:
        button.setText(state.button_text.replace('启动 ', '启动'))
    # 连上了游戏、又没有开着的实时辅助，点它什么也不会发生，先收起来。
    idle = state.button in ('start', 'pause') and pill.connected and not live_on(og.executor)
    button.setVisible(task is None and not idle)
    bar.message_label.setToolTip(state.message)
    if result[0] == '正在连接':
        bar.message_label.hide()
    if task:
        bar.task_label.setText(display_name(task))
        bar.elapsed_label.setText(format_elapsed(time() - task.start_time) if task.start_time else '00:00')
    bar.task_label.setVisible(task is not None or bar.grow.x > .02)
    bar.elapsed_label.setVisible(task is not None or bar.grow.x > .02)
    if bar.grow.to != bool(task):
        bar.grow.aim(bool(task)) if bar.isVisible() else bar.grow.jump(bool(task))
    else:
        bar.live.setVisible(bool(task) or bar.grow.x > .02)
    # 框架刷新时先显示图标和标签，整排立刻被撑宽；上面藏掉以后要等下一轮才收回。这里一次排好，不让它闪一下。
    for box in (pill, button, bar):
        box.layout().activate()
    if (task or pending) and bar.isVisible() and not bar.window().isMinimized():
        if not bar.timer.isActive():
            bar.timer.start()
    else:
        bar.timer.stop()


def window_button(button, _event):
    """最小化、最大化、关闭。"""
    from ok.ui.qt.kit.icons import icon as kit_icon
    from PySide6.QtCore import QSize
    if not hasattr(button, 'over'):
        button.over = Spring(0, LIGHT, heard=[button.update])
    hot, shut = button.underMouse() or button._native_hover, button.kind == 'close'
    if button.over.to != hot:
        button.over.aim(hot)
    x, rect = cut(button.over.x), QRectF(button.rect())
    with QPainter(button) as p:
        p.setRenderHints(SMOOTH)
        p.setOpacity(x * (.7 if button.isDown() else 1))
        solid(p, rect, 12, tone('bad_soft' if shut else 'tile'))
        p.setOpacity(1)
        color = blend(tone('text_secondary'), tone('danger' if shut else 'text'), x)
        image = kit_icon(button._icon_name, color.name(), 1.5).pixmap(QSize(14, 14), button.devicePixelRatioF())
        p.drawPixmap(QPointF((rect.width() - 14) / 2, (rect.height() - 14) / 2), image)


# ---- 接到主窗口上 ----

def dress(win):
    """题头、导航和底都换成新的。中途出错由调用者 undress。"""
    win.cover = None
    win.stack.old_policy = win.stack.sizePolicy()
    win.stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
    nav, body = win.navigation, win.body.layout()
    pages = body.itemAt(body.count() - 1).layout()
    win.dock = dock = Dock(win)
    header(win)
    pages.replaceWidget(nav, dock)
    nav.hide()
    pages.setSpacing(16)
    pages.setContentsMargins(20, 4, 20, 20)
    badge = nav.set_badge

    def marked(key, on):
        badge(key, on)
        dock.mark(key, on)

    nav.set_badge = marked
    win.ground = ground = Ground(win)
    win.look_paint = ground.draw

    def paint(_, event):
        kind = event.type()
        if kind == QEvent.Resize:
            if ground.picture:
                ground.wait.start()
            if win.cover is not None:
                win.cover.stop()
        elif kind == QEvent.WindowStateChange:
            win.run_bar.refresh()
        elif kind == QEvent.Paint:
            with QPainter(win) as p:
                p.setRenderHints(SMOOTH)
                ground.draw(p)  # 整张不透明，不用先铺底色
                win.capsules.draw(p)
            return True

    win.look_eye = watch(win, paint)
    ground.connection = win.stack.currentChanged.connect(ground.turn)
    restore(win, lambda: win.stack.currentChanged.disconnect(ground.connection))
    turned(win)
    ground.turn()
    trial = QPixmap(8, 8)  # 先画一遍，画不出来就当作没接上
    with QPainter(trial) as p:
        ground.draw(p)
    dock.grab()


def started(win):
    """等框架做完启动准备，再开始数空闲时间。"""
    from src.look.ahead import Ahead
    win.ahead = Ahead(win, shots)


def stop_turns(win):
    stack = win.stack
    if hasattr(win, 'ahead'):
        win.__dict__.pop('ahead').stop()
    if hasattr(win, 'dock'):
        clock.drop(win.dock.going)
    if getattr(stack, 'flow', None) is not None:
        stack.flow.stop()
    for name in ('flow', 'leaving', 'way'):
        stack.__dict__.pop(name, None)
    if hasattr(stack, 'old_policy'):
        stack.setSizePolicy(stack.__dict__.pop('old_policy'))
    if getattr(win, 'cover', None) is not None:
        win.cover.stop()
    if hasattr(win, 'ground'):
        ground = win.ground
        ground.wait.stop()
        clock.moving.pop(ground.wide, None)
        if hasattr(ground, 'connection'):
            stack.currentChanged.disconnect(ground.connection)


def undress(win):
    """换回框架原来的题头、运行条和导航。"""
    from ok.ui.qt.kit.theme import set_style_property
    from ok.ui.qt.kit.window import TitleBar
    from ok.ui.qt.shell.run_bar import RunBar
    from ok.ui.qt.kit.feedback import set_toast_anchor
    for layer in (getattr(win, 'cover', None), getattr(win.stack, 'flow', None)):
        if layer:
            layer.stop()
    if hasattr(win, 'look_eye'):
        win.removeEventFilter(win.look_eye)
    stop_turns(win)
    for name in ('look_paint', 'ground', 'cover', 'capsules'):
        win.__dict__.pop(name, None)
    for twin in win.findChildren(popups.Twin):
        twin.finish()
        twin.hide()
        twin.deleteLater()
    nav, body = win.navigation, win.body.layout()
    nav.__dict__.pop('set_badge', None)
    pages = body.itemAt(body.count() - 1).layout()
    dock = win.__dict__.pop('dock', None)
    if dock is not None:
        pages.removeWidget(dock)
        dock.hide()
        dock.deleteLater()
    if pages.indexOf(nav) < 0:
        pages.insertWidget(0, nav)
    nav.show()
    pages.setSpacing(0)
    pages.setContentsMargins(0, 0, 0, 0)
    old, bar = win.title_bar, win.run_bar
    bar.dispose()
    title = win.title_bar = TitleBar(win)
    set_style_property(title, 'fused', True)
    title.set_title(old.title_label.text())
    title.set_badge(old.badge_label.text())
    title.set_icon(win.windowIcon())
    win.layout().insertWidget(0, title)
    theme.install(title)
    win.run_bar = RunBar(win.exit_event)
    body.insertWidget(0, win.run_bar)
    set_toast_anchor(win, title, gap=0)
    for widget in (bar, old):
        widget.hide()
        widget.deleteLater()


def turned(win):
    """页面增减、换页之后，导航跟上，滚动条提示补上。"""
    if not hasattr(win, 'dock'):
        return
    win.dock.sync()
    flow = getattr(win.stack, 'flow', None)
    if flow is not None and flow.page is not win.stack.currentWidget():
        flow.stop()
    if hasattr(win, 'ahead'):
        win.ahead.sync()
    page = win.stack.currentWidget()
    if page is not None and not hasattr(page, 'desk'):
        for area in page.findChildren(QAbstractScrollArea):
            if not area.property('scrollHint'):
                scroll_hint(area)


def scroll_hint(area, bars=None):
    """滚动条只在鼠标移上来或正在滚动时出现。"""
    from ok.ui.qt.kit.theme import set_style_property
    timer = QTimer(area, singleShot=True, interval=650)
    if bars is None:
        bars = area.verticalScrollBar(), area.horizontalScrollBar()
    before = [bar.property('active') for bar in bars]
    area.setProperty('scrollHint', True)

    def update():
        on = area.underMouse() or timer.isActive()
        for bar in bars:
            if bool(bar.property('active')) != on:
                set_style_property(bar, 'active', on)

    def scroll():
        if area.isVisible():
            timer.start()
            update()

    timer.timeout.connect(update)
    for bar in bars:
        bar.valueChanged.connect(scroll)
    eye = watch(area, lambda _, e: update() if e.type() in (QEvent.Enter, QEvent.Leave) else None)

    def undo():
        timer.stop()
        timer.deleteLater()
        area.removeEventFilter(eye)
        area.setProperty('scrollHint', None)
        for bar, value in zip(bars, before):
            bar.valueChanged.disconnect(scroll)
            set_style_property(bar, 'active', value)

    restore(area, undo)


# ---- 换页 ----

def shots(widget):
    """给一页拍照，透明底。大的分几条拍，每条之前停一下。高度取 4 的倍数，放大 125%～200% 都落在整像素上。"""
    ratio, w, h = widget.devicePixelRatioF(), widget.width(), widget.height()
    image = QPixmap(widget.size() * ratio)
    image.setDevicePixelRatio(ratio)
    image.fill(Qt.transparent)
    tall = max(4, int(600_000 / ratio ** 2 / max(w, 1)) // 4 * 4)
    for top in range(0, h, tall):
        yield
        widget.render(image, QPoint(0, top), QRegion(0, top, w, tall), QWidget.DrawChildren)
    return image


def last(stack):
    """换页之前最后的样子。还在换就用换到一半的画面。"""
    flow, page = getattr(stack, 'flow', None), stack.currentWidget()
    if flow is not None:
        return flow.grab()
    return (yield from shots(page)) if page else None


def at_once(job):
    """不分段，一次做完。"""
    while True:
        try:
            next(job)
        except StopIteration as done:
            return done.value


class Flow(QWidget):
    """换页时盖在页面上：旧的一页很快淡掉，新的一页从走向的那一侧滑进来。点得再快也只看最后一次。"""

    def __init__(self, stack, old, way):
        super().__init__(stack)
        self.page = stack.currentWidget()
        self.stack, self.old, self.way, self.new = stack, old, way, None
        self.s, self.gone = Spring(0, PAGE, .002, [self.step]), Spring(1, OUT, .01, [self.update])
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WA_OpaquePaintEvent)
        self.setGeometry(stack.rect())
        self.show()
        self.raise_()
        self.gone.aim(0)
        self.job = self.fill()
        clock.work(self.job)

    def fill(self):
        self.new = yield from shots(self.stack.currentWidget())
        self.s.aim(1)

    def step(self):
        self.stop() if self.s.x == 1 and not self.s.v else self.update()

    def stop(self):
        clock.drop(self.job)
        for spring in (self.s, self.gone):
            clock.moving.pop(spring, None)
            spring.heard = []
        if self.stack.flow is self:
            self.stack.flow = None
        self.hide()
        self.deleteLater()

    def paintEvent(self, _):
        win, x = self.window(), self.s.x
        with QPainter(self) as p:
            p.setRenderHints(SMOOTH)
            at = self.mapTo(win, QPoint())
            p.save()
            p.translate(-at)
            win.look_paint(p)
            p.restore()
            if self.old is not None and self.gone.x > .01:
                p.setOpacity(cut(self.gone.x))
                p.drawPixmap(QPointF(0, -10 * self.way * (1 - self.gone.x)), self.old)
            if self.new is not None:
                p.setOpacity(cut(x * 1.25))
                p.drawPixmap(QPointF(0, 18 * self.way * (1 - x)), self.new)


def main_stack(stack):
    win = stack.window()
    return hasattr(win, 'look_paint') and stack is getattr(win, 'stack', None)


def set_index(original):
    def run(stack, index):
        if main_stack(stack) and stack.isVisible() and index != stack.currentIndex() and not clock.still and animations():
            stack.way = stack.window().dock.way(stack.currentWidget(), stack.widget(index))
            if getattr(stack, 'leaving', None) is None:
                stack.leaving = at_once(last(stack))
        original(stack, index)
    return run


def enter(original):
    def run(stack, sign):
        if not main_stack(stack):
            return original(stack, sign)
        page, old, stack.leaving = stack.currentWidget(), getattr(stack, 'leaving', None), None
        if page is None or not stack.isVisible() or page.property('skip_transition') or not animations() or clock.still:
            return
        stack.flow = Flow(stack, old, getattr(stack, 'way', 1))
    return run


def settle(original):
    def run(stack):
        flow = getattr(stack, 'flow', None)
        if flow is not None:
            flow.stop()
        original(stack)
    return run


# ---- 框架自带的控件 ----

class Slide:
    """分段控件里的亮块，接替框架的 SlidingIndicator。"""

    def __init__(self, host):
        self.host, self.target = host, None
        self.a, self.b = (Spring(0, LEAD, .05, [host.update]) for _ in 'ab')

    def item(self):
        return self.target

    def is_animating(self):
        return self.a in clock.moving or self.b in clock.moving

    def set_item(self, item, animate=True):
        if item is self.target:
            return
        jump = not animate or self.target is None or item is None or not self.host.isVisible()
        self.target = item
        if item is None:
            return self.host.update()
        box = item.geometry()
        left, right = box.left(), box.right() + 1
        if jump:
            self.a.jump(left)
            self.b.jump(right)
        else:
            ahead = left > self.a.to
            self.a.aim(left, TRAIL if ahead else LEAD)
            self.b.aim(right, LEAD if ahead else TRAIL)

    def rect(self):
        return None

    def mark(self):
        """亮块现在在哪。"""
        item = self.target
        if item is None or not item.isVisibleTo(self.host):
            return None
        box = item.geometry()
        if not self.is_animating():
            for spring, x in ((self.a, box.left()), (self.b, box.right() + 1)):
                spring.x = spring.to = float(x)
        elif self.b.to != box.right() + 1 or self.a.to != box.left():
            self.a.aim(box.left())
            self.b.aim(box.right() + 1)
        return QRectF(self.a.x, box.top(), max(4., self.b.x - self.a.x), box.height())

    def draw(self):
        mark = self.mark()
        if mark is None:
            return
        with QPainter(self.host) as p:
            p.setRenderHints(SMOOTH)
            r = min(mark.width(), mark.height()) / 2
            soft_shadow(p, mark, r, 2, 5, .12)
            solid(p, mark, r, gradient(mark))


def segments(strip):
    if strip._look == 'pill':
        original = strip._indicator
        strip._indicator = Slide(strip)

        def undo():
            slide = strip._indicator
            clock.moving.pop(slide.a, None)
            clock.moving.pop(slide.b, None)
            strip._indicator = original
            original.set_item(slide.item(), animate=False)

        restore(strip, undo)


def strip_paint(original):
    def paint(strip, event):
        original(strip, event)
        if isinstance(strip._indicator, Slide):
            strip._indicator.draw()
    return paint


def tab_text(original):
    """分段里的字：亮块盖到哪，哪里才换颜色，不会字先变了亮块还没到。"""
    def paint(label, event):
        strip = label.parentWidget().parentWidget()
        slide = getattr(strip, '_indicator', None)
        mark = slide.mark() if isinstance(slide, Slide) else None
        if mark is None:
            return original(label, event)
        rect = QRectF(label.rect())
        lit, dim = glass.shape(mark.translated(-label.mapTo(strip, QPoint())), min(mark.width(), mark.height()) / 2), QPainterPath()
        dim.addRect(rect)
        with QPainter(label) as p:
            p.setRenderHints(SMOOTH)
            for path, color, weight in ((dim.subtracted(lit), 'text_secondary', 400), (lit, 'ink', 600)):
                p.setClipPath(path)
                p.setFont(font(13, weight))
                p.setPen(tone(color))
                p.drawText(rect, CENTER, label.text())
    return paint


def switch_paint(button, _event):
    s = button.__dict__.get('slide')
    if s is None:
        s = button.slide = Spring(button.isChecked(), (.32, .74), heard=[button.update])
    if s.to != button.isChecked():
        s.aim(button.isChecked())  # 不发信号改的（例如重置），也滑过去
    with QPainter(button) as p:
        p.setRenderHints(SMOOTH)
        p.setOpacity(1 if button.isEnabled() else .45)
        draw_switch(p, 0, 0, s.x, 1. if button.isDown() else 0.)
        if button.hasFocus() and button._keyboard_focus:
            p.setPen(QPen(tone('link'), 1.5))
            p.setBrush(Qt.NoBrush)
            p.drawRoundedRect(QRectF(.75, .75, 40.5, 23.5), 11.75, 11.75)


def switch_slide(button, checked):
    s = button.__dict__.get('slide')
    if s is not None:
        s.aim(checked) if button.isVisible() else s.jump(checked)
    button.update()


def button_ink(button):
    button.ink = Ink(button)
    button.setProperty('short', button.maximumHeight() < 34)  # 矮的按钮用小一点的圆角
    button.pressed.connect(lambda: button.ink.start(button.mapFromGlobal(button.cursor().pos()) if button.underMouse()
                                                    else QPointF(button.rect().center())))
    button.released.connect(lambda: button.ink.end())


def button_paint(original):
    """按下时从手指那一点散开水波。"""
    def paint(button, event):
        original(button, event)
        if getattr(button, 'ink', None) and button.ink.drops:
            with QPainter(button) as p:
                p.setRenderHints(SMOOTH)
                rect = QRectF(button.rect())
                main = button.variant == 'primary'
                button.ink.draw(p, glass.shape(rect, min(17., rect.height() / 2)), tone('on_go' if main else 'text'), .12)
    return paint


def popup(original):
    def show(combo):
        combo._popup_animation.setDuration(180 if animations() else 0)
        original(combo)
    return show


# ---- 其他页面 ----

def placeholder(parent, name, text):
    """空着的时候放一个图标和一句话。"""
    layout = QVBoxLayout(parent)
    layout.setAlignment(Qt.AlignCenter)
    layout.setSpacing(14)
    mark = QLabel()
    mark.setFixedSize(56, 56)

    def draw(label, event):
        if event.type() == QEvent.Paint:
            with QPainter(label) as p:
                p.setRenderHints(SMOOTH)
                tile(p, QRectF(label.rect()), 20, name, 26, 0, label.devicePixelRatioF())
            return True

    watch(mark, draw)
    words = QLabel(text)
    words.setProperty('role', 'secondary')
    layout.addWidget(mark, 0, Qt.AlignCenter)
    layout.addWidget(words, 0, Qt.AlignCenter)
    return mark, words


def logs(page):
    margins, width = page.layout().contentsMargins(), page.level_combo.width()
    page.layout().setContentsMargins(28, 22, 28, 22)
    page.level_combo.setFixedWidth(124)
    empty = placeholder(page.view.viewport(), 'log', '运行助手后，日志会显示在这里。')

    def refresh():
        for widget in empty:
            widget.setVisible(page.view.document().isEmpty() and not page.is_filtered())

    def undo():
        page.view.textChanged.disconnect(refresh)
        page.layout().setContentsMargins(margins)
        page.level_combo.setFixedWidth(width)
        for widget in empty:
            widget.hide()
            widget.deleteLater()

    restore(page, undo)
    page.view.textChanged.connect(refresh)
    refresh()


def diagnosis(page):
    view = page.view
    width, text = view.minimumWidth(), view.placeholder

    def undo():
        view.setMinimumWidth(width)
        view.placeholder = text
        for widget in page.empty:
            widget.hide()
            widget.deleteLater()
        del page.empty

    restore(page, undo)
    view.setMinimumWidth(200)
    page.empty = placeholder(view, 'poster', view.placeholder)
    view.placeholder = ''


def diagnosis_pick(page):
    for widget in getattr(page, 'empty', ()):
        widget.setVisible(page.current_shot() is None)


def screenshot(original):
    def paint(view, event):
        if view.placeholder or view.image_size():
            original(view, event)
    return paint


def notification(page):
    if page.section.title_label.text() == 'Notification':
        restore(page, lambda: page.section.title_label.setText('Notification'))
        page.section.title_label.setText('通知')


def appearance(page):
    """「窗口材质」在新界面里不起作用，这一行改成选底色。"""
    from ok.ui.qt.kit import TabStrip
    from ok.ui.qt.kit.cards import SettingRow
    old = getattr(page, 'backdrop_tabs', None)
    row = old.parentWidget() if old is not None else None
    tabs = TabStrip()
    for name, text in ((glass.PLAIN, '纯色'), (glass.BLEND, '渐变')):
        tabs.add_tab(name, text)
    tabs.set_current(glass.state['set'])
    if isinstance(row, SettingRow):
        title, description = row.title_label.text(), row.description_label.text()
        row.title_label.setText('背景')
        row.description_label.setText('纯色是纯黑或纯白，渐变是夜空和晴空。右上角的「外观」也能换。')
        row.set_control(tabs)
    else:
        group = page.theme_tabs.parentWidget().parentWidget().parentWidget()
        added = group.add_row(
            SettingRow('背景', '纯色是纯黑或纯白，渐变是夜空和晴空。右上角的「外观」也能换。', tabs, control_width=360))
    page.base_tabs = tabs

    def pick(name):
        if name != glass.state['set']:
            win = page.window()
            repaint(win, name, glass.dark(), tabs.mapTo(win, tabs.rect().center()))

    def follow():
        from ok.ui.qt.common.config import cfg
        tabs.set_current(glass.state['set'])
        page.theme_tabs.set_current(cfg.theme_mode)

    def undo():
        theme.changed.disconnect(follow)
        tabs.current_changed.disconnect(pick)
        if isinstance(row, SettingRow):
            row.title_label.setText(title)
            row.description_label.setText(description)
            row.set_control(old)
            old.show()
            tabs.deleteLater()
        else:
            group.rows.remove(added)
            added.hide()
            added.deleteLater()
        del page.base_tabs

    restore(page, undo)
    tabs.current_changed.connect(pick)
    theme.changed.connect(follow)


def file_updates(page):
    """日志文件和截图目录有变化时才刷新，不用每秒去看一次。"""
    from pathlib import Path
    from PySide6.QtCore import QFileSystemWatcher
    from ok.ui.qt.shell import diagnostics

    page.timer.stop()
    if hasattr(page, 'files'):
        return
    log = getattr(page, 'log_file', None)
    location = log or diagnostics.screenshot_folder()
    if not location:
        return
    path = Path(location)
    page.files = QFileSystemWatcher(page)

    def changed(*args):
        watched = page.files.files() + page.files.directories()
        for target in (path.parent, path):
            if target.exists() and str(target) not in watched:
                page.files.addPath(str(target))
        if args and page.isVisible():
            page.poll() if log else page.refresh()

    def undo():
        files = page.files
        del page.files
        files.blockSignals(True)
        files.deleteLater()
        if page.isVisible():
            page.timer.start()

    restore(page, undo)
    page.files.fileChanged.connect(changed)
    page.files.directoryChanged.connect(changed)
    changed()


def patches():
    """要改框架的哪些地方：(换掉, 所属, 名字, 怎么换)，(之后再做, 所属, 名字, 做什么)。"""
    from ok.ui.qt.debug.diagnosis_page import DiagnosisPage, ScreenshotView
    from ok.ui.qt.kit.buttons import Button
    from ok.ui.qt.kit.inputs import ComboBox
    from ok.ui.qt.MainWindow import MainWindow
    from ok.ui.qt.kit.labels import Label
    from ok.ui.qt.kit.motion import AnimatedStackedWidget
    from ok.ui.qt.kit.switch import Switch
    from ok.ui.qt.kit.tabs import TabStrip, _TabText
    from ok.ui.qt.kit.window import ContentLayer, WindowButton
    from ok.ui.qt.settings.GlobalConfigTab import GlobalConfigTab
    from ok.ui.qt.settings.settings_page import SettingsPage
    from ok.ui.qt.shell.log_page import LogPage
    from ok.ui.qt.shell.connection import ConnectionPopover
    from ok.ui.qt.shell.run_bar import RunBar
    change = [
        (RunBar, '_on_starting', starting),
        (ContentLayer, 'paintEvent', lambda _: lambda layer, event: None),
        (WindowButton, 'paintEvent', lambda _: window_button),
        (AnimatedStackedWidget, 'setCurrentIndex', set_index),
        (AnimatedStackedWidget, '_enter', enter),
        (AnimatedStackedWidget, '_settle', settle),
        (Switch, 'HEIGHT', lambda _: 25),
        (Switch, 'paintEvent', lambda _: switch_paint),
        (Switch, '_animate', lambda _: switch_slide),
        (TabStrip, 'paintEvent', strip_paint),
        (_TabText, 'paintEvent', tab_text),
        (Button, 'paintEvent', button_paint),
        (ComboBox, 'showPopup', popup),
        (ScreenshotView, 'paintEvent', screenshot)]
    after = [
        (ConnectionPopover, '_refresh_device_state', panel_status),
        (RunBar, 'refresh', status), (TabStrip, '__init__', segments), (Button, '__init__', button_ink),
        (LogPage, '__init__', logs), (DiagnosisPage, '__init__', diagnosis), (DiagnosisPage, 'refresh', diagnosis_pick),
        (GlobalConfigTab, '__init__', notification), (SettingsPage, '_add_appearance', appearance),
        (MainWindow, '_start_background_checks', started),
        (Label, '__init__', lambda _: clock.breathe()),
        (LogPage, 'showEvent', file_updates), (DiagnosisPage, 'showEvent', file_updates)]
    return change, after
