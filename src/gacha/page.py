"""「抽卡总结」页：一键导入游戏里的破幕记录，看总览、保底和每个五星。导入由任务去做，页面在后台线程里等结果。"""
import threading
import time

from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QRectF, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPixmap, QRegion
from PySide6.QtWidgets import QBoxLayout, QFrame, QGridLayout, QHBoxLayout, QScrollArea, QVBoxLayout, QWidget

from ok.ui.qt.kit import Button, ComboBox, Label, TabStrip, confirm, show_toast
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.theme import theme
from src.gacha import PROBLEMS, TITLE, GachaError
from src.gacha.board import GAP, Empty, Hero, Pools, Records, Steps
from src.gacha.importer import Result, run
from src.gacha.paint import Floor, Painted, begin, block, fresh, paint
from src.gacha.poster import Share
from src.gacha.records import Store
from src.gacha.stats import POOLS, short, summarize
from src.look.controls import Menu, Pill, Segments, Select
from src.look.icons import icon
from src.look.motion import OUT, PAGE, Spring, animations, clock, cut

SIDE, EDGE = 264, 30  # 左边卡池列表的宽度，页边
CRYSTALS = 160  # 一抽的水晶


class Notice(Painted):
    """导入没成功时的一条：出了什么事、接下来怎么做。出现时把下面的内容推开。"""

    def __init__(self):
        super().__init__()
        self.what, self.todo = Label('', 'strong'), Label('', 'secondary', word_wrap=True)
        self.tall = Spring(0, PAGE, .3, [self._fit])
        row = QHBoxLayout(self)
        row.setContentsMargins(58, 13, 22, 13)
        row.setSpacing(12)
        row.addWidget(self.what)
        row.addWidget(self.todo, 1)
        self.hide()

    def tell(self, what, todo):
        self.what.setText(what)
        self.todo.setText(todo)
        fresh_one = self.isHidden()
        self.show()
        high = self._need()
        if fresh_one and self.isVisible():
            self.tall.jump(0)
            self.tall.aim(high)
            self.play()
        else:
            self.tall.jump(high)

    def _need(self):
        return max(54, self.layout().totalHeightForWidth(self.width()))

    def _fit(self):
        self.setFixedHeight(max(1, round(self.tall.x)))

    def resizeEvent(self, _event):
        if self.tall.x == self.tall.to and self.isVisible() and self._need() != self.tall.to:
            self.tall.jump(self._need())

    def plates(self):
        return [(QRectF(self.rect()), 0, dict(kind='tile', radius=22))] if self.height() > 8 else []

    def paintEvent(self, _event):
        with begin(self) as painter:
            tile = QRectF(14, self.height()/2-16, 32, 32)
            block(painter, tile, 11, 'bad_soft')
            dpr = self.devicePixelRatioF()
            painter.drawPixmap(tile.center()-QPointF(8, 8), icon('bang', paint('danger').name(), 16, dpr))


class Ghost(QWidget):
    """换内容时，旧的样子盖在上面很快淡掉。鼠标直接穿过去。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.picture, self.out = None, Spring(0, OUT, .01, [self._step])
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hide()

    def play(self, picture, area):
        self.picture = picture
        self.setGeometry(area)
        self.show()
        self.raise_()
        self.out.jump(1)
        self.out.aim(0)

    def _step(self):
        if self.out.x < .02:
            self.picture = None
            self.hide()
        self.update()

    def paintEvent(self, _event):
        if self.picture:
            with begin(self) as painter:
                painter.setOpacity(cut(self.out.x))
                painter.drawPixmap(QPointF(0, -10*(1-self.out.x)), self.picture)


def picture(widget, area):
    """这一块现在的样子，透明底。"""
    ratio = widget.devicePixelRatioF()
    image = QPixmap(area.size()*ratio)
    image.setDevicePixelRatio(ratio)
    image.fill(Qt.GlobalColor.transparent)
    widget.render(image, QPoint(), QRegion(area), QWidget.RenderFlag.DrawChildren)
    return image


class GachaPage(QWidget):
    progress = Signal(object, int, int)  # 卡池、第几页、已读几条
    finished = Signal(object)

    def __init__(self, store=None, importer=run, parent=None):
        super().__init__(parent)
        self.setObjectName('ok_sp_gacha')
        self.store, self._import = store or Store(), importer
        self.uid, self._stop = '', None  # _stop 有值就是正在导入
        self.new = fresh()  # 装上新界面时用新控件，没有就用框架原来的
        self._build()
        self.progress.connect(self._show_progress)
        self.finished.connect(self._done)
        theme.install(self)
        self.reload()

    # 搭页面 --------------------------------------------------------------
    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(self.scroll)
        self.content = Floor()
        self.content.setObjectName('scrollContents')
        self.scroll.setWidget(self.content)
        self.ghost, self.cover = Ghost(self.content), Ghost(self)
        page = QVBoxLayout(self.content)
        page.setContentsMargins(EDGE, 20, EDGE, 30)
        page.setSpacing(GAP)
        page.addLayout(self._header())
        self.notice = Notice()
        self.what, self.todo = self.notice.what, self.notice.todo
        page.addWidget(self.notice)
        self.hero = Hero()
        self.hero.clicked.connect(self._explain)
        page.addWidget(self.hero)
        page.addWidget(self._body())
        self.empty_title, self.empty_text = Label('', 'display'), Label('', 'secondary')
        self.empty_button = self._main_button()
        self.empty = self.empty_steps = Empty(self.empty_title, self.empty_text, self.empty_button)
        page.addWidget(self.empty, 1)
        page.addStretch(0)
        self.content.parts = self.notice, self.hero, self.records
        self.scroll.verticalScrollBar().valueChanged.connect(self._follow)

    def _header(self):
        self.when = Label('', 'secondary')
        self.when.setMinimumWidth(1)  # 日期写得长时不把整页撑宽
        self.button = self._main_button()
        if self.new:
            self.account = Select([])
            self.account.picked.connect(lambda index: self._switch_account(self.account.options[index]))
            self.share, self.more, self.menu = Pill('glass', '保存图片'), Pill('round', symbol='dots'), None
            self.more.setToolTip('更多')
            self.more.clicked.connect(self._more)
            self.tools = self.account, self.share, self.more, self.button
            self.content.halos = self.share, self.more, self.button
        else:
            self.account = ComboBox()
            self.account.setMinimumWidth(150)
            self.account.currentTextChanged.connect(self._switch_account)
            self.folder, self.remove = Button('', 'folder', 'subtle'), Button('', 'trash', 'subtle')
            self.folder.setToolTip('打开存放记录的文件夹')
            self.folder.clicked.connect(self._open_folder)
            self.remove.setToolTip('删除这个账号的记录')
            self.remove.clicked.connect(self._remove)
            self.share = Button('保存图片', 'image')
            self.tools = self.account, self.folder, self.remove, self.share, self.button
        self.share.setToolTip('把总览和限定池的五星存成一张图')
        self.share.clicked.connect(self._share)
        words = QVBoxLayout()
        words.setSpacing(2)
        words.addWidget(Label(TITLE, 'display' if self.new else 'title'))
        words.addWidget(self.when)
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addLayout(words, 1)
        for widget in self.tools:
            row.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
        self.steps = Steps()
        header = QVBoxLayout()
        header.setSpacing(8)
        header.addLayout(row)
        header.addWidget(self.steps)
        return header

    def _main_button(self):
        button = Pill('go', '一键导入', 'play', least=126) if self.new else Button()
        button.clicked.connect(self._press)
        return button

    def _tabs(self, pairs, picked):
        """两个里选一个：新界面用自画的分段，没装上时用框架的页签。"""
        if self.new:
            tabs = Segments([text for _, text in pairs])
            tabs.picked.connect(lambda index: picked(pairs[index][0]))
            return tabs
        tabs = TabStrip()
        for key, text in pairs:
            tabs.add_tab(key, text)
        tabs.set_current(pairs[0][0])
        tabs.current_changed.connect(picked)
        return tabs

    def _body(self):
        self.body = QWidget()
        self.side = QWidget()  # 占住左边整列，里面的卡池列表跟着滚动
        self.pools, self.records = Pools(self.side), Records()
        self.pools.picked.connect(self._pick)
        self.order = self._tabs((('pool', '按卡池'), ('time', '按时间')),
                                lambda key: self._swap(lambda: self.records.fill(by_time=key == 'time'), self.records))
        self.look = self._tabs((('list', '列表'), ('cards', '卡片')),
                               lambda key: self._swap(lambda: self.records.fill(cards=key == 'cards'), self.records))
        head = QHBoxLayout()
        head.setSpacing(10)
        head.addWidget(Label('出金记录', 'subtitle'), 1)
        head.addWidget(self.order)
        head.addWidget(self.look)
        right = QVBoxLayout()
        right.setSpacing(12)
        right.addLayout(head)
        right.addWidget(self.records)
        right.addStretch(1)
        self.body_line = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.body)
        self.body_line.setContentsMargins(0, 4, 0, 0)
        self.body_line.setSpacing(18)
        self.body_line.addWidget(self.side)
        self.body_line.addLayout(right, 1)
        return self.body

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()

    def _fit(self):
        """按宽度换排法：窄的时候卡池列表排到上面，总数排到称号下面。"""
        width = self.width()-2*EDGE
        across, down = QBoxLayout.Direction.LeftToRight, QBoxLayout.Direction.TopToBottom
        self.hero.fit(width)
        if not self.new:
            self.share.setText('保存图片' if width >= 680 else '')  # 再窄就只留图标
        beside = width >= 760
        self.body_line.setDirection(across if beside else down)
        self.pools.set_columns(1 if beside else 3)
        high = self.pools.height()
        self.side.setFixedWidth(SIDE if beside else width)
        self.side.setMinimumHeight(high)
        self.side.setMaximumHeight(16777215 if beside else high)
        self.pools.setFixedWidth(self.side.width())
        self._follow()

    def _follow(self, *_):
        """往下看记录时，左边的卡池列表留在眼前。"""
        self.records.close_detail(True)
        room = self.side.height()-self.pools.height()
        passed = self.scroll.verticalScrollBar().value()-self.side.mapTo(self.content, QPoint()).y()+GAP
        fits = self.pools.height()+2*GAP < self.scroll.viewport().height()
        self.pools.move(0, max(0, min(room, passed)) if fits else 0)

    # 进场 ----------------------------------------------------------------
    def event(self, event):
        if event.type() == QEvent.Type.ParentChange and self.new and self.parentWidget():
            self.parentWidget().setProperty('skip_transition', True)  # 换到这一页时由自己一条一条进场
        return super().event(event)

    def showEvent(self, event):
        super().showEvent(event)
        if event.spontaneous():
            return
        holder = self.parentWidget()
        old = getattr(holder.parentWidget() if holder else None, 'leaving', None)  # 上一页最后的样子
        if self.new and old:
            self.cover.play(old, QRect(QPoint(), old.deviceIndependentSize().toSize()))
        self._enter()

    def _enter(self):
        for first, part in enumerate((self.empty, self.hero, self.pools, self.records)):
            part.play(first)

    def _swap(self, change, *parts):
        """换内容：旧的快速淡出，新的一条一条滑进来。半路再换就从头来。"""
        area = QRect()
        for part in parts:
            if part.isVisible():
                area |= part.visibleRegion().boundingRect().translated(part.mapTo(self.content, QPoint()))
        area = area.adjusted(-EDGE, -GAP, EDGE, GAP).intersected(self.content.rect())
        moving = self.isVisible() and not clock.still and animations() and not area.isEmpty()
        before = picture(self.content, area) if moving else None
        change()
        for first, part in enumerate(parts):
            part.play(first)
        if before:
            self.ghost.play(before, area)

    # 显示 ----------------------------------------------------------------
    def reload(self, uid=''):
        """从本机重新读。uid 是想看的账号，没有就留在当前账号，再没有就看最近导入的。"""
        accounts = self.store.accounts()
        self.uid = next((one for one in (uid, self.uid) if one in accounts), accounts[0] if accounts else '')
        if self.new:
            self.account.set_options(accounts, accounts.index(self.uid) if accounts else -1)
        else:
            self.account.blockSignals(True)
            self.account.clear()
            self.account.addItems(accounts)
            self.account.setCurrentText(self.uid)
            self.account.blockSignals(False)
        self._swap(self._show, self.empty, self.hero, self.pools, self.records)

    def _show(self):
        try:
            pulls, saved = self.store.load(self.uid) if self.uid else ([], 0)
            partial = self.store.partial(self.uid) if self.uid else {}
        except GachaError as error:
            pulls, saved, partial = [], 0, {}
            self._tell(error.problem)
        self.saved = saved
        self.summary = summary = summarize(pulls, partial)
        some = bool(self.uid)
        for widget in (*self.tools, self.hero, self.body):
            widget.setVisible(some)
        if self.new and len(self.account.options) < 2:
            self.account.hide()  # 只有一个账号时不用选，写在标题下面
        self.empty.setVisible(not some)
        self.hero.fill(summary)
        self.pools.fill(summary)
        self.records.fill(summary)
        self._idle()

    def _idle(self):
        """不在导入时的文字和按钮。"""
        words = [f'上次导入 {moment(self.saved)}'] if self.saved else []
        if self.new and self.uid and self.account.isHidden():
            words.append(f'UID {self.uid}')
        self.when.setText(' · '.join(words))
        self.empty_title.setText('我的抽卡记录')
        self.empty_text.setText('打开游戏，点一下就能导入。记录只存在这台电脑上')
        self._set_buttons('一键导入', 'download', 'primary')
        self.steps.set(-1)
        self.empty_steps.set(-1)

    def _set_buttons(self, text, sign, variant, usable=True):
        for button in (self.button, self.empty_button):
            button.setText(text)
            button.setEnabled(usable)
            if self.new:
                main = variant == 'primary'
                button.set(text, 'play' if main else 'stop', 'go' if main else 'stop')
                continue
            button.set_icon(sign)
            button.set_variant(variant)
            button.setFixedWidth(116)  # 换字会清掉宽度，所以每次重设，旁边的东西才不挪位置

    def _tell(self, problem, extra=''):
        what, todo = problem
        self.notice.tell(what, todo+extra)

    def _pick(self, key):
        def change():
            self.order.setVisible(not key)  # 只看一个卡池时本来就是按时间排的
            self.records.fill(only=key)
            bar = self.scroll.verticalScrollBar()
            bar.setValue(min(bar.value(), self.body.y()-GAP))
        self._swap(change, self.records)

    def _explain(self):
        """点大卡：这些数怎么算的，每个卡池平均多少抽，一共折合多少水晶。"""
        summary = self.summary
        note = (f'{summary.note}。限定池 UP 占比包含保底。平均每个 UP 的抽数计入歪掉的抽数，'
                '不含当前未完成的保底。')
        table = [(stats.pool.name, f'{stats.total} 抽', f'每金 {short(stats.average)} 抽' if stats.golds else '')
                 for stats in summary.pools]
        total = f'按每抽 {CRYSTALS} 折合 {summary.total*CRYSTALS:,} 水晶'
        if self.new:
            self.hero.open(note, table, total)
            return
        dialog = Dialog(self, summary.title, note, cancel_text='关闭')
        grid = QGridLayout()
        grid.setHorizontalSpacing(28)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        for line, (name, count, each) in enumerate(table):
            for column, label in enumerate((Label(name), Label(count, 'strong'), Label(each, 'secondary'))):
                grid.addWidget(label, line, column, Qt.AlignmentFlag.AlignRight if column else Qt.AlignmentFlag.AlignLeft)
        dialog.body.addLayout(grid)
        dialog.body.addWidget(Label(total, 'secondary'))
        dialog.ok_button.hide()
        self._open(dialog)

    def _share(self):
        self._open(Share(self, self.summary, self.uid))

    def _open(self, dialog):
        """弹窗关掉就删，不留在窗口里。"""
        for closed in (dialog.accepted, dialog.rejected):
            closed.connect(dialog.deleteLater)
        dialog.open()
        dialog.cancel_button.setFocus()

    def _more(self):
        """不常用的两样收在这里。"""
        if self.menu is not None and self.menu.opened:
            self.menu.close()
            return
        self.menu = Menu(self.more, ['打开记录文件夹', '删除这个账号的记录'],
                         picked=lambda index: clock.after(.12, (self._open_folder, self._remove)[index]))
        self.menu.destroyed.connect(self._forget)
        self.menu.popup()

    def _forget(self, *_):
        self.menu = None

    def _open_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.store.folder.resolve())))

    def _switch_account(self, uid):
        self.uid = uid
        self.notice.hide()
        self._swap(self._show, self.hero, self.pools, self.records)

    def _remove(self):
        if confirm(self, '删除这个账号的抽卡记录？',
                   f'UID {self.uid} 的 {self.summary.total} 条记录会从这台电脑上删掉。游戏里只能查到最近半年，更早的找不回来。',
                   '删除', danger=True):
            self.notice.hide()
            try:
                self.store.delete(self.uid)
            except GachaError as error:
                self._tell(error.problem)
                return
            self.reload()

    # 导入 ----------------------------------------------------------------
    def _press(self):
        if self._stop:  # 正在导入，这一下是取消：等任务停下来
            self._stop.set()
            self._set_buttons('正在取消', 'x', 'secondary', usable=False)
            return
        self._stop = threading.Event()
        self.notice.hide()
        self.empty_title.setText('正在导入')
        self._set_buttons('取消', 'x', 'secondary')
        self._lock(True)
        self._show_progress(None, 0, 0)
        threading.Thread(target=self._work, args=(self._stop,), name='GachaImport', daemon=True).start()

    def _lock(self, on):
        """导入时不能换账号、不能删记录。"""
        for widget in (self.account, self.more if self.new else self.remove):
            widget.setEnabled(not on)

    def _work(self, stop):
        result = Result(problem=PROBLEMS['start'])
        try:
            result = self._import(self.store, self.progress.emit, stop)
        finally:  # 出了没想到的错，按钮也要恢复
            self.finished.emit(result)

    def _show_progress(self, pool, number, count):
        text, steps = (self.when, self.steps) if self.uid else (self.empty_text, self.empty_steps)
        text.setText(f'正在读取{pool.name} · 第 {number} 页 · {count} 条' if pool else '正在打开游戏里的破幕记录')
        steps.set(POOLS.index(pool) if pool else 0, count)

    def _done(self, result):
        self._stop = None
        self._lock(False)
        self.reload(result.uid)
        added = sum(result.added.values())
        if result.problem == PROBLEMS['stopped']:
            show_toast(self, result.problem[0])
        elif result.problem:
            self._tell(result.problem, f'读完的 {added} 条已经存好。' if added else '')
        else:
            text = f'导入完成，新增 {added} 条' if added else '已经是最新的，没有新记录'
            if result.skipped:
                text += f'。{result.skipped}'
            show_toast(self, text, tone='success')

    def dispose(self):
        """关软件时让后台线程停下。"""
        if self._stop:
            self._stop.set()


def moment(stamp):
    """今天的只写几点，其余写日期。"""
    when, now = time.localtime(stamp), time.localtime()
    at = time.strftime('%H:%M', when)
    if when[:3] == now[:3]:
        return f'今天 {at}'
    year = f'{when.tm_year} 年 ' if when.tm_year != now.tm_year else ''
    return f'{year}{when.tm_mon} 月 {when.tm_mday} 日 {at}'
