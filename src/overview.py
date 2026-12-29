"""在线窗口和离线检查共用的只读 Qt 总览，以及待核验记录的查看和逐笔归档窗口。"""
from html import escape

from PySide6.QtCore import QObject, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QPainter, QPen
from shiboken6 import isValid
from PySide6.QtWidgets import (QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QScrollArea, QSizePolicy, QTextEdit, QVBoxLayout, QWidget)
from ok.ui.qt.kit import Button, Card, Label, Pill, SettingGroup, SettingRow, icon, theme
from ok.ui.qt.kit.theme import set_style_property

from src.rounds import ROUND
from src.daily import DONE, READY, STATES, TODO, UNKNOWN
from src.daily_flow.journal import (ARCHIVE_DIR_NAME, PendingArchiveError, archive_pending_record,
                                    KEPT, blocks_all_inputs, blocking_records, classify_block, list_pending_records, read_error_text)
from src.daily_flow.failure import ResultView
from src.daily_flow.journal_parse import VINE_SHOP
from src.daily_flow.report import record_summary
from src.daily_flow.roam_topup import advise_from_observation

PENDING_LINK = 'ok-sp:pending-records'
DETAIL_LINK, COPY_LINK = 'ok-sp:toggle-detail', 'ok-sp:copy-detail'  # #149：展开、复制脱敏详情
NO_RECORD_NOW = '现在没有待核验记录，重复领取不受保护。请先在游戏内核对，确认前不要再启动。'
PENDING_ENTRY = '查看与归档待核验记录'
PENDING_PAGE_TITLE = '待核验记录'
UNREADABLE_ENTRY = '待核验记录无法读取，点此查看'
_manager = None  # 唯一的管理窗口。独立顶层窗口，不随结果弹窗关闭或被新结果替换而销毁。
_prompt = None  # 最近一次任务受阻提示（#143）
_queued = None  # 确认归档期间到达的最新一条受阻通知，确认结束后再显示
_pages = []  # 主界面的常驻入口页（#143），归档后立即刷新
_seen = set()  # 玩家已经看到的记录和读取错误：提醒、页面、详情窗口列过的都算，不再提醒


def _status(journal=None):
    """(记录, 读取错误)。读不出时给出可操作说明，不当作零笔。"""
    try:
        return list_pending_records(journal), ''
    except (OSError, ValueError) as error:
        return [], read_error_text(error)


def _keys(records, error=''):
    return {('error', error)} if error else {(record.file_name, record.digest) for record in records}


def _error_lines(error):
    """读取错误分成一句结论和后面的处理办法。"""
    summary, stop, hint = error.partition('。')
    return summary + stop, hint


def _on_screen(widget):
    return widget is not None and isValid(widget) and widget.isVisible() and not widget.window().isMinimized()


def _center(dialog, window=None):
    """摆到助手主窗口（或指定窗口）正中。弹窗都不挂父窗口，Qt 自己只会放在屏幕正中；主窗口最小化时就放在那里。"""
    window = window or next((page.window() for page in _pages if isValid(page)), None)
    if _on_screen(window):
        dialog.adjustPosition(window)


def refresh_pages():
    _pages[:] = [page for page in _pages if isValid(page)]
    for page in _pages:
        page.refresh()


def open_pending_manager(journal=None, lease_manager=None, select=None, clear_selection=False):
    """打开或前置唯一的待核验记录窗口。已打开时只刷新并前置，不关闭正在进行的确认。

    select 为记录文件名时选中该笔（受阻提示和总览里的单笔链接）；clear_selection 时不预选任何一笔
    （受阻提示认不出是哪一笔时的「查看全部记录」）。"""
    global _manager
    if _manager is not None and isValid(_manager):
        if _manager.confirm_box is None:
            _manager.refresh()
            if select:
                _manager.select_record(select)
            elif clear_selection:
                _manager.clear_selection()
        _manager.show()
        _manager.raise_()
        _manager.activateWindow()
        return _manager
    dialog = PendingRecordsDialog(None, journal, lease_manager)
    dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    dialog.finished.connect(_forget_manager)
    _manager = dialog
    if select:
        dialog.select_record(select)
    elif clear_selection:
        dialog.clear_selection()
    _center(dialog)
    dialog.show()
    return dialog


def _open_record(record, journal, lease_manager):
    manager = open_pending_manager(journal, lease_manager, record.file_name)
    if manager.confirm_box is None and manager.selected() not in (None, record):
        manager.clear_selection()
        manager.detail.setText('记录已变化，请在游戏内重新核对，再选择要处理的记录。')
    return manager


def _forget_manager(_result=None):
    global _manager
    _manager = None


def pending_count(journal=None) -> int | None:
    """只读统计待核验记录。读取出错时返回 None，由调用方给出入口。"""
    records, error = _status(journal)
    return None if error else len(records)


def add_pending_entry(layout, journal=None, lease_manager=None):
    """有待核验记录或读不出时在结果窗口底部加入口按钮（只读打开管理窗口）。确实没有记录时不加，返回 None。"""
    count = pending_count(journal)
    if count == 0:
        return None
    button = Button(UNREADABLE_ENTRY if count is None else f'{PENDING_ENTRY}（{count} 笔）', 'alert', 'primary')
    theme.install(button)  # 结果窗口本身是系统样式，只给按钮套上
    button.clicked.connect(lambda: open_pending_manager(journal, lease_manager))
    layout.addWidget(button, 0, Qt.AlignmentFlag.AlignRight)
    return button


def attach_pending_entry(layout, journal=None, lease_manager=None):
    """结果窗口的入口：布局里的总览已显示链接时不重复添加。"""
    for index in range(layout.count()):
        widget = layout.itemAt(index).widget()
        if isinstance(widget, Overview) and PENDING_ENTRY in widget.toPlainText():
            return None
    return add_pending_entry(layout, journal, lease_manager)


class PendingWatch(QObject):
    """启动时和之后定时只读检查待核验记录；有玩家还没看过的记录时弹出不抢焦点的提示。

    只在没有任务持有窗口租约时提示，避免运行中弹窗遮挡游戏。待核验页或详情窗口开着时不弹，已弹出的也收起；
    提示、页面或详情窗口里列过的记录不再提示。详情窗口不会自己刷新，期间新来的记录等它关掉再提示。
    咖啡和红藤商店记录不阻止一键日常，任务也不会报错，所以要靠这里给出入口。
    """

    def __init__(self, parent=None, journal=None, lease_manager=None, interval_ms=15000):
        super().__init__(parent)
        self.journal = journal
        self.lease_manager = lease_manager
        self.notice = None
        self.page = None  # 主界面常驻入口页；每次检查都刷新
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.check)
        self.timer.start(interval_ms)
        QTimer.singleShot(0, self.check)

    def lease_busy(self) -> bool:
        from src.daily_flow.window_lease import default_lease_manager
        manager = self.lease_manager or default_lease_manager()
        # 只读查看，不去取租约，避免恰好与任务启动争抢。
        return manager.held

    def check(self):
        if self.lease_busy():
            self.close_notice()
            return None
        records, error = _status(self.journal)  # 只读
        if self.page is not None and isValid(self.page):
            self.page.refresh(records, error)
        if not error:  # 恢复读取后，下次再读不出要重新提示
            _seen.difference_update([key for key in _seen if key[0] == 'error'])
        records = [r for r in records if blocks_all_inputs(r)]
        if not (records or error) or _on_screen(self.page) or _on_screen(_manager):
            self.close_notice()
            return None
        if _keys(records, error) <= _seen:
            return None
        return self.show_notice(records, error)

    def close_notice(self):
        if self.notice is not None and isValid(self.notice):
            self.notice.close()

    def show_notice(self, records, error=''):
        self.close_notice()
        _seen.update(_keys(records, error))
        notice = PopupWindow(PENDING_PAGE_TITLE)
        notice.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        notice.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        if error:
            notice.add_state('danger', *_error_lines(error))
        else:
            notice.add_state('warning', f'有 {len(records)} 笔待核验记录，会阻止对应的自动领取。',
                             '\n'.join(dict.fromkeys(record.title for record in records)))
            notice.add_note('\n'.join(dict.fromkeys(record.check_hint() for record in records if record.archivable))
                            + '\n关闭本提示不会丢记录，可在主界面左侧「待核验记录」找到。')
        button = Button(PENDING_ENTRY, variant='primary')
        button.clicked.connect(lambda: (open_pending_manager(self.journal, self.lease_manager), notice.close()))
        notice.add_buttons(button)
        self.notice = notice
        _center(notice)
        notice.show()
        return notice


def _tone(record):
    return 'warning' if record.archivable else 'danger'


def _effect(record):
    """对玩家的影响。只有异常和来源不明的记录会挡住下一次运行。"""
    if blocks_all_inputs(record):
        return record.scope
    return ('这一局不再买东西，助手开下一局就恢复。' if record.kind == VINE_SHOP
            else '这一轮不再重复领，下次运行照常做。')


def _instructions(record):
    if record.archivable:
        hint = record.check_hint()
        if not blocks_all_inputs(record):
            hint = hint.removesuffix('能确认结果后再归档；不能确认时保留记录。')
            hint += '不用手动归档，开下一局后自己收起来。' if record.kind == VINE_SHOP else '不用手动归档，下次运行会自己收起来。'
        return '核对方法', hint
    reason = record.refusal
    if record.unreadable:
        reason += '请检查 configs 的读取权限，解除文件占用后刷新。'
    elif record.status == '记录格式异常' and '维护者' not in reason:
        reason += '请保留原记录并联系维护者。'
    return '不能归档', reason


def _source(record):
    """操作和时间，例如「mail:mail-1 · 2026-12-24 20:03」。"""
    return ' · '.join(filter(None, (record.operation, record.created_at.replace('T', ' ')[:16])))


def _row(title, text, control=None):
    row = SettingRow(title, text, control)
    for label in (row.title_label, row.description_label):
        label.setTextFormat(Qt.TextFormat.PlainText)
    return row


class PopupWindow(QDialog):
    """提醒、归档确认框和受阻提示共用的窗口：上面一块结论，中间几行说明，最下面一排按钮。不挂父窗口。
    文字换行后要多高，窗口至少就有多高，缩到最小也不截字。"""

    def __init__(self, title):
        super().__init__(None)
        self.setWindowTitle(title)
        self.setMinimumWidth(500)
        self.resize(500, 0)
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(24, 20, 24, 20)
        self.column.setSpacing(14)
        theme.install(self)

    def add_state(self, tone, summary, hint):
        card = StateCard(_row(summary, hint))
        card.set_tone(tone)
        self.column.addWidget(card)

    def add_rows(self, *rows):
        group = SettingGroup()
        for row in rows:
            group.add_row(row)
        self.column.addWidget(group)

    def add_note(self, text):
        note = Label(text, 'secondary', word_wrap=True)
        note.setTextFormat(Qt.TextFormat.PlainText)
        self.column.addWidget(note)
        return note

    def add_buttons(self, *buttons):
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addStretch(1)
        for button in buttons:
            row.addWidget(button)
        self.column.addSpacing(4)
        self.column.addStretch()  # 窗口拉高时空在这里；展开的诊断排在它前面占
        self.column.addLayout(row)
        self.fit()

    def fit(self):
        self.setMinimumHeight(self.column.totalMinimumHeightForWidth(self.width()))

    def event(self, event):
        if event.type() in (event.Type.Resize, event.Type.LayoutRequest):
            self.fit()
        return super().event(event)


class ConfirmBox(PopupWindow):
    """归档前的最后一次确认。只有选「已核对，归档」才算确认；刚打开时选中的是「取消」，Esc 和关窗也是取消。

    不用框架自带的 Dialog 和 confirm()：它们要挂在别的窗口里，窗口没了也跟着没了，而且回车就是确定。
    """

    def __init__(self, record):
        super().__init__('确认归档这一笔记录')
        self.add_state('warning', '请确认已在游戏内核对这笔记录。',
                       '\n'.join(filter(None, (record.title, _source(record), f'记录文件 {record.file_name}'))))
        self.add_rows(_row('归档后解除的保护', record.scope),
                      _row('归档不代表到账', f'不会领取、重跑或计入已核验。\n原记录移入 configs/{ARCHIVE_DIR_NAME} 保留。'))
        archive = Button('已核对，归档', variant='primary')
        archive.clicked.connect(self.accept)
        cancel = Button('取消')
        cancel.clicked.connect(self.reject)
        self.add_buttons(archive, cancel)
        cancel.setDefault(True)
        cancel.setFocus()


class PendingRecordsDialog(QDialog):
    """只读列出待核验记录；玩家选中一笔并再次确认后才归档该笔。关闭或取消不改变任何文件。"""

    def __init__(self, parent=None, journal=None, lease_manager=None):
        super().__init__(parent)
        self.journal = journal
        self.lease_manager = lease_manager
        self.records = []
        self.read_error = ''
        self.confirm_box = None
        self.setWindowTitle('待核验记录')
        self.resize(720, 520)
        self.setMinimumSize(560, 480)  # 再小会截掉详情里的核对方法
        layout = QVBoxLayout(self)
        layout.setContentsMargins(28, 20, 28, 20)
        layout.setSpacing(12)
        layout.addWidget(Label(PENDING_PAGE_TITLE, 'title'))
        layout.addWidget(Label('点了领取却没看清到没到账的记在这里，不影响下次运行。再次运行时会自己收起来，想先核对也可以手动归档。'
                               f'归档只是把记录移入 configs/{ARCHIVE_DIR_NAME} 保存，不会领取、重跑或记为到账。', 'secondary', word_wrap=True))
        self.list = QListWidget()
        self.list.setObjectName('shotList')  # 框架的列表样式：圆角行、悬停和选中底色
        self.list.setIconSize(QSize(18, 18))
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.currentRowChanged.connect(self.show_detail)
        self.list.itemSelectionChanged.connect(self.show_detail)  # 高亮取消时当前行不变，也要更新
        self.list.installEventFilter(self)
        layout.addWidget(self.list, 2)
        card = Card(look='inset')
        card.setMinimumHeight(130)  # 放得下一笔记录的详情，换选时列表不跳动
        inside = QVBoxLayout(card)
        inside.setContentsMargins(18, 14, 18, 14)
        self.detail = Label(word_wrap=True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setAlignment(Qt.AlignmentFlag.AlignTop)
        inside.addWidget(self.detail)
        layout.addWidget(card, 1)
        self.status = Label(word_wrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.refresh_button = Button('刷新', 'refresh', 'subtle')
        self.refresh_button.clicked.connect(self.refresh)
        self.archive_button = Button('已人工核对，归档所选记录…', variant='primary')
        self.archive_button.clicked.connect(self.archive_selected)
        close = Button('关闭')
        close.clicked.connect(self.reject)
        buttons.addWidget(self.refresh_button)
        buttons.addStretch(1)
        buttons.addWidget(self.archive_button)
        buttons.addWidget(close)
        layout.addLayout(buttons)
        theme.install(self)
        self.refresh()

    def refresh(self):
        """重读记录。只保留内容未变的原选择；它已不在（例如刚归档）或首次打开时不选任何一笔，
        不自动落到下一笔上（PR #153 复核）。读取失败时不显示任何可归档项，也不说成「没有记录」。"""
        previous = self.selected()
        self.records, self.read_error = _status(self.journal)
        _seen.update(_keys(self.records, self.read_error))
        if self.read_error:
            self.status.setText(self.read_error)
        elif self.status.text().startswith('无法读取待核验记录'):
            self.status.clear()  # 恢复读取后去掉旧的读取错误
        self.list.blockSignals(True)
        try:
            self.list.clear()
            for record in self.records:
                item = QListWidgetItem(icon('alert', _tone(record)), f'{record.title} · {record.status}')
                item.setSizeHint(QSize(0, 44))
                self.list.addItem(item)
            rows = [row for row, record in enumerate(self.records)
                    if record == previous]
            self.pick(rows[0] if rows else -1)
        finally:
            self.list.blockSignals(False)
        self.list.setVisible(bool(self.records))
        self.list.setMaximumHeight(len(self.records)*44 + 14)  # 列表只占几行的高度，其余留给详情
        self.status.setVisible(self.status.text() not in ('', self.read_error))  # 读取错误已写在详情里
        self.show_detail()

    def pick(self, row):
        """选中并高亮第 row 笔，-1 为不选。不选时必须用 setCurrentIndex 明说：只写 setCurrentRow(-1) 的话，
        窗口打开或切回来、列表得到焦点时，Qt 会把第一笔设为当前行又不高亮。"""
        self.list.setCurrentIndex(self.list.model().index(row, 0))

    def eventFilter(self, watched, event):
        """用 Tab 进入列表算玩家选了第一笔；窗口打开或切回来时列表也会得到焦点，那不算。"""
        if (watched is self.list and event.type() == event.Type.FocusIn and self.selected() is None
                and event.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason)):
            self.pick(0)
        return super().eventFilter(watched, event)

    def clear_selection(self):
        self.pick(-1)
        self.show_detail()

    def select_record(self, file_name) -> bool:
        """选中该文件名的记录。已不在时不选任何一笔，并说明所指的记录已不在。"""
        for row, record in enumerate(self.records):
            if record.file_name == file_name:
                self.list.setCurrentRow(row)
                self.show_detail()
                return True
        self.clear_selection()
        if not self.read_error:
            self.detail.setText(f'要查看的记录 {file_name} 已不在列表中（可能已核验或归档）。'
                                '其余记录见上面的列表，请在游戏内核对后再选择处理。')
        return False

    def selected(self):
        """玩家选中的那一笔，只认高亮的：当前行可能没有高亮，看不出选了哪一笔。"""
        rows = [self.list.row(item) for item in self.list.selectedItems()]
        return self.records[rows[0]] if rows else None

    def show_detail(self, _row=None):
        record = self.selected()
        self.archive_button.setEnabled(record is not None and record.archivable)
        set_style_property(self.detail, 'tone', 'danger' if self.read_error else None)
        if record is None:  # 详情只写选中的那一笔；没选中时不留别的记录的详情
            self.detail.setText(self.read_error or ('请在上面选择一笔记录查看详情。先在游戏内核对，再决定是否归档。'
                                                    if self.records else '当前没有待核验记录。'))
            return
        lines = [record_summary(record), '状态：' + record.status, '影响：' + _effect(record),
                 '：'.join(_instructions(record))]
        self.detail.setText('\n'.join(lines))

    def ask_confirm(self, record) -> bool:
        # 堆上创建、不挂父窗口：任何窗口在确认期间被关闭或销毁都不会连带删除正在运行的确认框。
        box = ConfirmBox(record)
        box.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.confirm_box = box
        _center(box, self)
        try:
            answer = box.exec()  # 确认框自己被销毁时返回的也是取消
        finally:
            if isValid(self):
                self.confirm_box = None
            if isValid(box):
                box.deleteLater()
            if _queued is not None:  # 确认期间到达的受阻通知，确认结束后补上
                QTimer.singleShot(0, show_queued_prompt)
        return isValid(self) and answer == QDialog.DialogCode.Accepted

    def archive_selected(self) -> bool:
        """归档所选那一笔，成功返回 True。取消、拒绝或失败返回 False，记录保持原样。"""
        record = self.selected()
        if record is None or not record.archivable:
            return False
        confirmed = self.ask_confirm(record)
        if not isValid(self):  # 确认期间窗口已被销毁：不归档。
            return False
        if not confirmed:
            self.status.setText('已取消，记录保持原样。')
            self.status.show()
            return False
        result = None
        try:
            result = archive_pending_record(record, confirmed=True, journal=self.journal,
                                            lease_manager=self.lease_manager)
        except PendingArchiveError as error:
            message = '未归档：' + str(error)
        except OSError as error:  # 兜底：归档函数已把文件错误转为 PendingArchiveError，这里只防界面崩溃
            message = f'未归档：出现文件错误（{type(error).__name__}），保护以原位记录和保护标记为准；请刷新后核对。'
        else:
            message = (f'已归档 {result.file_name}，原记录保存为 {ARCHIVE_DIR_NAME}/{result.archived_name}。'
                       '这不代表到账。')
        self.refresh()
        self.status.setText(message)
        self.status.show()
        refresh_pages()
        return result is not None


class BlockedPrompt(PopupWindow):
    """任务因待核验记录受阻时的提示：简短原因，直达那一笔记录（#143）。

    「查看详情」打开管理窗口并选中该笔；「我已核对，归档此笔」只归档提示里这一笔，仍要在管理窗口的
    确认框里再按「已核对，归档」；「取消」或关窗不改任何文件。只读列出记录，不迁移、不解除保护。
    """

    def __init__(self, message, journal=None, lease_manager=None, task='', result=None):
        super().__init__('任务受阻：待核验记录')
        self.journal = journal
        self.lease_manager = lease_manager
        records, error = _status(journal)
        found = classify_block(message)
        related = blocking_records(message, records)
        # 只有报错写明了记录文件、那一笔还在且读得出，才把它当作原因并允许归档；否则只给「查看全部记录」。
        # 读不出的那一笔（占用、没有权限）当作认不出，和能读但格式不对的记录区分开（PR #153 复核）。
        unreadable = related[0] if related and related[0].unreadable else None
        self.target = related[0] if related and not error and unreadable is None else None
        self.records_count = len(records)
        self.read_error = error
        if error:
            reason = error
        elif (self.target or found.kind == KEPT) and records and not any(map(blocks_all_inputs, records)):
            reason = ('这一笔买卖没看清结果，没有重复点。这一局不再买东西，助手开下一局就恢复。'
                      if self.target and self.target.kind == VINE_SHOP else
                      '这一笔没看清到没到账，已经记下，没有重复点。不用手动归档，下次运行照常做。')
        elif found.kind == KEPT:
            reason = ('本次操作结果不明，已保留待核验记录，用来防止重复领取。请先在游戏内核对这笔操作是否已生效，'
                      '再到「待核验记录」中处理；核对前不要归档。')
        elif self.target is not None:
            reason = '原因：' + self.target.short_reason.replace('：', '\n', 1)  # 哪一类记录一行，操作和时间一行
        elif unreadable is not None:
            reason = (f'报错所指的记录 {unreadable.file_name} 无法读取（可能被其他程序或杀毒软件占用，或没有读取权限）。'
                      '请检查 configs 目录和该文件的读取权限，处理后查看全部记录并刷新。记录保持原样，保护仍有效。')
        elif found.file_name:
            reason = (f'报错所指的记录 {found.file_name} 没有找到（可能已核验或归档）。'
                      '保护以记录文件为准，请查看全部记录。')
        else:
            reason = '有待核验记录阻止了这次操作，但无法确定是哪一笔。请查看全部记录，在游戏内逐笔核对。'
        self.add_state('danger' if error or unreadable else 'warning', f'{task or "任务"}已停止。', reason)
        rows = []
        if self.target is not None:
            rows = [_row('影响', _effect(self.target)), _row(*_instructions(self.target))]
        if result is not None:
            rows.append(self._result_row(result))
        if rows:
            self.add_rows(*rows)
        if result is not None:
            self.column.addWidget(self.full, 1)
        self.note = self.add_note('取消或关闭本窗口不会改动记录；之后可在主界面左侧「待核验记录」找到。')
        self.detail_button = Button('查看详情' if self.target is not None else '查看全部记录', variant='primary')
        self.detail_button.clicked.connect(self.view_details)
        buttons = [self.detail_button]
        self.archive_button = None
        if self.target is not None:
            self.archive_button = Button('我已核对，归档此笔')
            self.archive_button.setEnabled(self.target.archivable)
            self.archive_button.clicked.connect(self.archive_target)
            buttons.append(self.archive_button)
        self.cancel_button = Button('取消')
        self.cancel_button.clicked.connect(self.reject)
        self.add_buttons(*buttons, self.cancel_button)
        self.cancel_button.setDefault(True)
        self.cancel_button.setFocus()

    def _result_row(self, result):
        """本次停止的统一说明（#149）：首行、首次原因，可展开和复制。只读，放在同一窗口里不另弹窗。"""
        self.full = QTextEdit()
        self.full.setReadOnly(True)
        self.full.setPlainText(result.detail)
        self.full.setMinimumHeight(170)
        self.full.hide()
        self.expand_button = Button('展开诊断', size='small')
        self.copy_button = Button('复制诊断', size='small')

        def expand():
            self.full.setVisible(self.full.isHidden())
            self.expand_button.setText('展开诊断' if self.full.isHidden() else '收起诊断')
            self.fit()
            if self.full.isHidden():
                self.resize(self.width(), self.minimumHeight())  # 收起后不留空白

        def copy():
            QApplication.clipboard().setText(f'{result.headline}\n\n{result.detail}')
            self.copy_button.setText('已复制')
        self.expand_button.clicked.connect(expand)
        self.copy_button.clicked.connect(copy)
        both = QWidget()
        both.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Maximum)
        pair = QHBoxLayout(both)
        pair.setContentsMargins(0, 0, 0, 0)
        pair.setSpacing(8)
        pair.addWidget(self.expand_button)
        pair.addWidget(self.copy_button)
        row = _row(result.headline, f'首次原因：{result.first}' if result.first else '', both)
        self.outcome = row.description_label
        return row

    def warn(self, text):
        self.note.setText(text)
        set_style_property(self.note, 'tone', 'warning')

    def view_details(self):
        if self.target is None:
            return open_pending_manager(self.journal, self.lease_manager, clear_selection=True)
        return _open_record(self.target, self.journal, self.lease_manager)

    def archive_target(self):
        target = self.target
        if target is None or not target.archivable:
            return False
        manager = self.view_details()
        if manager.confirm_box is not None:
            self.warn('详情窗口正在确认另一笔，请先完成或取消。记录保持原样。')
            return False
        current = manager.selected()
        # 只归档提示里这一笔：文件名和内容摘要都要与提示时一致，换过或已处理就不弹确认。
        if current is None or current.file_name != target.file_name or current.digest != target.digest:
            self.warn('记录已变化或已处理，未归档；请在详情中刷新后重新核对。')
            return False
        done = manager.archive_selected()
        if isValid(self):
            if done:
                self.close()
            else:
                self.warn('未归档：' + manager.status.text())
        return done


def show_blocked_prompt(message, journal=None, lease_manager=None, task='', result=None):
    """显示（或替换为）最新的受阻提示。只读。

    与待核验记录无关的报错不提示；认不出是哪一笔、又确实没有记录时也不提示（读不出时照常提示）。
    正在确认归档时不替换提示，把最新一条留到确认结束后再显示。"""
    global _prompt, _queued
    if not classify_block(message).kind:
        return None
    if confirming():
        _queued = (message, journal, lease_manager, task, result)
        return _prompt if _prompt is not None and isValid(_prompt) else None
    _queued = None
    prompt = BlockedPrompt(message, journal, lease_manager, task, result)
    if prompt.target is None and not prompt.records_count and not prompt.read_error:
        prompt.deleteLater()
        return None
    if _prompt is not None and isValid(_prompt):
        _prompt.close()
    prompt.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
    prompt.finished.connect(lambda _result=None, closed=prompt: _forget_prompt(closed))
    _prompt = prompt
    _center(prompt)
    prompt.show()
    return prompt


def show_queued_prompt():
    """确认结束后显示期间到达的最新一条受阻通知。"""
    if _queued is None or confirming():
        return None
    return show_blocked_prompt(*_queued)


def confirming() -> bool:
    return _manager is not None and isValid(_manager) and _manager.confirm_box is not None


def _forget_prompt(closed=None):
    global _prompt
    if closed is None or _prompt is closed:  # 被替换掉的旧提示关闭时不清掉新的
        _prompt = None


class StateCard(Card):
    """待核验页顶部的一行结论。没有记录时是普通卡片，有记录或读不出时整块带警示底色。颜色在画的时候取，换主题后重画。"""

    def __init__(self, row):
        super().__init__(look='inset')
        self.tone = 'success'
        layout = QHBoxLayout(self)
        layout.setContentsMargins(56, 4, 0, 4)  # 左边留给图标
        layout.addWidget(row)
        theme.changed.connect(self.update)

    def set_tone(self, tone):
        self.tone = tone
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        fill, line = theme.color(self.tone), theme.color(self.tone)
        fill.setAlphaF(.12)
        line.setAlphaF(.4)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(fill)
        if self.tone != 'success':
            painter.setPen(QPen(line, 1))
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(.5, .5, -.5, -.5), 9.5, 9.5)
        painter.setPen(Qt.PenStyle.NoPen)
        badge = QRectF(18, (self.height()-40)/2, 40, 40)
        painter.drawEllipse(badge)
        name = 'check' if self.tone == 'success' else 'alert'
        icon(name, self.tone, 2).paint(painter, badge.adjusted(10, 10, -10, -10).toRect())
        painter.end()


class PendingPage(QWidget):
    """主界面左侧的常驻入口（#143）：关闭提示或重启后仍能找到。只读显示，归档在管理窗口里做。"""

    def __init__(self, journal=None, lease_manager=None, parent=None):
        super().__init__(parent)
        self.setObjectName('ok_sp_pending_records')
        self.journal = journal
        self.lease_manager = lease_manager
        self.refresh_button = Button('刷新', 'refresh', 'subtle', 'small')
        self.refresh_button.clicked.connect(lambda: self.refresh())
        self.open_button = Button(PENDING_ENTRY, variant='primary')
        self.open_button.clicked.connect(lambda: open_pending_manager(self.journal, self.lease_manager))
        header = QHBoxLayout()
        header.setSpacing(12)
        header.addWidget(Label(PENDING_PAGE_TITLE, 'display'), 1)
        header.addWidget(self.refresh_button)
        row = SettingRow('', ' ', self.open_button)  # 说明留空时框架会藏掉那一行，先占位；文字由 refresh 填
        self.summary, self.hint = row.title_label, row.description_label
        for label in (self.summary, self.hint):
            label.setTextFormat(Qt.TextFormat.PlainText)
        self.state = StateCard(row)
        self.records = SettingGroup()  # 每笔记录一行
        self._shown = []
        view = QWidget()
        view.setObjectName('scrollContents')
        column = QVBoxLayout(view)
        column.setContentsMargins(28, 20, 28, 28)
        column.setSpacing(8)
        column.addLayout(header)
        column.addWidget(Label('点了领取却没看清到没到账的记在这里。收起来只是移走记录，不代表奖励已到账。',
                               'secondary', word_wrap=True))
        column.addSpacing(4)
        column.addWidget(self.state)
        column.addSpacing(4)
        column.addWidget(self.records)
        column.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(view)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(scroll)
        theme.install(self)
        _pages.append(self)
        self.refresh()

    def refresh(self, records=None, error=None):
        if records is None and error is None:
            records, error = _status(self.journal)
        records = records or []
        if error:
            tone, (summary, hint) = 'danger', _error_lines(error)
        elif records and not any(map(blocks_all_inputs, records)):
            tone, summary = 'success', f'有 {len(records)} 笔没看清结果，不影响下次运行。'
            hint = '不用手动归档，再次运行时会自己收起来。想核对就进游戏看一眼，怎么看写在详情里。'
        elif records:
            tone, summary = 'warning', f'当前有 {len(records)} 笔待核验记录，会阻止对应的自动领取。'
            hint = '清空日志或重启不会解除。每笔怎么核对写在详情里，归档前还会再确认一次。'
        else:
            tone, summary, hint = 'success', '当前没有待核验记录。', '自动领取不受影响，这里不用处理。'
        self.state.set_tone(tone)
        self.summary.setText(summary)
        self.hint.setText(hint)
        self.open_button.setVisible(bool(records))
        self.records.setVisible(bool(records))
        if records != self._shown:  # 定时刷新时内容没变就不重建
            self._shown = list(records)
            for row in self.records.rows:
                row.setParent(None)
                row.deleteLater()
            self.records.rows.clear()
            for record in records:
                self.records.add_row(_row(record.title, '\n'.join(filter(None, (_effect(record), _source(record)))),
                                          Pill(record.status, _tone(record))))
        if _on_screen(self):
            _seen.update(_keys(records, error))

    def records_text(self):
        return '\n'.join(label.text() for row in self.records.rows for label in row.findChildren(QLabel))

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()


class Overview(QTextEdit):
    def __init__(self):
        super().__init__()
        self.setReadOnly(True)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse
                                     | Qt.TextInteractionFlag.LinksAccessibleByMouse)
        self.setStyleSheet('QTextEdit {background:#ffffff;color:#203041;border:1px solid #d9e0e6;padding:5px;}')
        self._linked_records = {}
        self.pending_journal = None  # 测试用；默认读取 configs 下的记录
        self.resume_store = None     # 测试用；默认只读检查 configs/daily-resume.json（无文件时不展示）
        self._result, self._expanded, self._copied = None, False, False

    def mouseReleaseEvent(self, event):
        href = self.anchorAt(event.position().toPoint())
        super().mouseReleaseEvent(event)
        link, _, name = href.partition('#')
        if link == PENDING_LINK and event.button() == Qt.MouseButton.LeftButton:
            if name:
                self.open_pending_manager(None, None, name)
            else:
                self.open_pending_manager()
        elif href in (DETAIL_LINK, COPY_LINK) and event.button() == Qt.MouseButton.LeftButton:
            self.toggle_detail() if href == DETAIL_LINK else self.copy_detail()

    def toggle_detail(self):
        self._expanded = not self._expanded
        self._render()

    def copy_detail(self):
        """复制首行和脱敏详情，与窗口显示同源。"""
        QApplication.clipboard().setText(f'{self._result.headline}\n\n{self._result.detail}')
        self._copied = True
        self._render()

    def _render(self):
        bar = self.verticalScrollBar()
        position = bar.value()
        self._show(self._result)
        bar.setValue(position)

    def _head(self, result):
        """统一首行、展开和复制链接（#149）。没有首行的结果（只读查看等）不加。"""
        if not getattr(result, 'headline', ''):
            return []
        lines = [f'<p><b>{escape(result.headline)}</b></p>',
                 f'<p><a href="{DETAIL_LINK}">{"收起详情" if self._expanded else "展开详情"}</a>　'
                 f'<a href="{COPY_LINK}">{"已复制" if self._copied else "复制诊断"}</a></p>']
        if result.first and not self._expanded:
            lines.insert(1, f'<p>首次原因：{escape(result.first)}</p>')
        if result.pending and pending_count(self.pending_journal) == 0:
            lines.insert(1, f'<p>{NO_RECORD_NOW}</p>')
        if self._expanded:
            lines.append('<p>' + escape(result.detail).replace('\n', '<br>') + '</p>')
        return lines

    def _resume_preview_html(self) -> str:
        """结果页只读断点恢复预览（#376）：无断点文件时不显示，存在时只读展示且绝不自动开跑。"""
        from src.daily_flow.daily_resume import CheckpointStore, DEFAULT_CHECKPOINT_PATH
        from src.daily_resume_dialog import format_resume_html, inspect_resume, journal_for

        store = self.resume_store or CheckpointStore(DEFAULT_CHECKPOINT_PATH)
        if not store.exists():
            return ''
        journal = self.pending_journal if self.pending_journal is not None else journal_for(store.path)
        model = inspect_resume(store, journal=journal)
        html = format_resume_html(model)
        return '<hr>' + html if html else ''

    def _pending_entry(self):
        return (f'<p><a href="{PENDING_LINK}">{PENDING_ENTRY}</a>　'
                '<small>不影响下次运行，到时会自己收起来，不代表到账。</small></p>')

    def _record_link(self, name):
        """首行所指那一笔记录的直达链接；已不在列表里时不给。"""
        records, _ = _status(self.pending_journal)
        for record in records:
            if record.file_name == name:
                self._linked_records[name] = record
                return [f'<p><a href="{PENDING_LINK}#{escape(name)}">{escape(record.short_reason)}</a></p>']
        return []

    def open_pending_manager(self, journal=None, lease_manager=None, select=None):
        if select in self._linked_records:
            return _open_record(self._linked_records[select], journal or self.pending_journal, lease_manager)
        return open_pending_manager(journal or self.pending_journal, lease_manager, select)

    def show_observation(self, result):
        self._result, self._expanded, self._copied = result, False, False
        self._show(result)

    def _footprint_advice_html(self, result, *, pending: bool = False) -> str:
        """在结果展示中附加只读足迹缺口建议（#377）：只复用已有只读数据，不推测未知进度，不启用消费补做。"""
        advice = advise_from_observation(result, pending=pending)
        if advice is None:
            return ''
        parts = [f'<p><b>足迹缺口建议（只读）</b><br>{escape(advice.summary)}']
        for line in advice.suggestions:
            parts.append(f'<br>· {escape(line)}')
        if advice.note:
            parts.append(f'<br><small>{escape(advice.note)}</small>')
        parts.append('</p>')
        return '<hr>' + ''.join(parts)

    def _show(self, result):
        self._linked_records.clear()
        if isinstance(result, ResultView) and result.page != '一键日常':  # 独立活动（#149）
            lines = [f'<h3>{escape(result.page)}</h3>', *self._head(result), *self._record_link(result.record)]
            if pending_count(self.pending_journal) != 0:
                lines.append('<hr>' + self._pending_entry())
            self.setHtml(''.join(lines))
            return
        if result.page == UNKNOWN:
            self.setPlainText(result.report())
            return
        if result.page == '一键日常':
            labels = {'completed': '已核验', 'skipped_no_work': '无可领奖励', 'skipped_pending': '已跳过',
                      'skipped_cooldown': '冷却中', 'partial': '部分完成', 'unconfirmed': '未确认',
                      'not_implemented': '缺少适配', 'not_authorized': '未启用', 'pending': '未执行',
                      'uncertain': '待核账', 'not_returned': '未返回', 'failed': '已停止'}
            lines = ['<h3>一键日常</h3>', *self._head(result), escape(result.note), '<hr>']
            hints = dict(getattr(result, 'hints', ()))
            waiting = {}  # 未开始且原因相同的项目合并成一行
            blocked = any(row.group == '记录' and row.value == 'uncertain' for row in result.items)
            not_started = []
            for row in result.items:
                if blocked and row.group == '记录':
                    lines.append(f'<p><b>{escape(row.name)}</b><br>{escape(row.evidence)}</p>')
                    continue
                if blocked and row.value == 'pending':
                    not_started.append(escape(row.name))
                    continue
                if row.value == 'pending':
                    if row.evidence in waiting:
                        at, names = waiting[row.evidence]
                        names.append(escape(row.name))
                        lines[at] = (f'<p><b>未开始（{len(names)} 项）</b><br>' + '、'.join(names)
                                     + f'<br>{escape(row.evidence)}</p>')
                        continue
                    waiting[row.evidence] = len(lines), [escape(row.name)]
                state = labels.get(row.value, row.value)
                color = '#147052' if row.value == 'completed' else '#7a4323'
                lines.append(f'<p><b>{escape(row.name)}</b>　'
                             f'<span style="color:{color}">{escape(state)}</span>'
                             f'<br>{escape(row.evidence)}'
                             + (f'<br>{escape(hints[row.name])}' if row.name in hints else '') + '</p>')
            if not_started:
                lines.append(f'<p><b>未开始（{len(not_started)} 项）</b><br>' + '、'.join(not_started) + '</p>')
            resume_html = self._resume_preview_html()
            if resume_html:
                lines.append(resume_html)
            if isinstance(result, ResultView):
                names = result.locked_files or (result.record,)
            else:
                names = [classify_block(row.evidence).file_name for row in result.items if row.group == '记录']
            if blocked or any(names):
                records, error = _status(self.pending_journal)
                if error:
                    lines.append(f'<p>{escape(error)}</p>')
                for record in records:
                    if record.file_name not in names:
                        continue
                    self._linked_records[record.file_name] = record
                    lines.append(f'<p><a href="{PENDING_LINK}#{escape(record.file_name)}">'
                                 f'{escape(record.short_reason)}</a><br><small>影响：{escape(_effect(record))}</small></p>')
            has_pending = (any(row.value == 'uncertain' for row in result.items)
                           or pending_count(self.pending_journal) != 0)
            advice_html = self._footprint_advice_html(result, pending=blocked or has_pending)
            if advice_html:
                lines.append(advice_html)
            if has_pending:
                lines.append('<hr>' + self._pending_entry())
            self.setHtml(''.join(lines))
            return
        colors = {READY: '#a14e00', TODO: '#1758a0', DONE: '#147052', UNKNOWN: '#576673'}
        if result.source == '地产专查':
            colors.update({'读数': '#1758a0', '预览': '#576673'})
        summary = '&nbsp; &nbsp; '.join(
            f'<b style="color:{colors[s]}">{s} {sum(row.state == s for row in result.items)}</b>'
            for s in STATES)
        lines = [f'<b>{escape(result.page)}</b> · {escape(result.source)} &nbsp; &nbsp; {summary}']
        if result.note:
            lines.append('<br>' + escape(result.note))
        lines.append('<table cellspacing="0" cellpadding="3" width="100%">'
                     '<tr bgcolor="#e7eef6"><td width="14%">状态</td><td width="40%">项目</td>'
                     '<td width="23%">进度或数值</td><td>识别依据</td></tr>')
        for i, row in enumerate(result.items):
            bg = '#f4f7fa' if i % 2 else '#ffffff'
            lines.append(f'<tr bgcolor="{bg}"><td><b style="color:{colors[row.state]}">{row.state}</b></td>'
                         f'<td>{escape(row.name)}</td><td>{escape(row.value)}</td>'
                         f'<td>{escape(row.evidence)}</td></tr>')
        scope = '仅汇总本轮各页最后稳定画面。' if result.page == ROUND else '仅统计本帧列出的项目。'
        footer = scope + '已领取只表示界面标记。'
        if result.source == '地产专查':
            footer = '左右两栏用 / 分隔，? 表示缺少读数。已领取仅表示画面核验通过。'
        lines.append('</table><small>' + footer + '</small>')
        advice_html = self._footprint_advice_html(result, pending=pending_count(self.pending_journal) != 0)
        if advice_html:
            lines.append(advice_html)
        self.setHtml(''.join(lines))
