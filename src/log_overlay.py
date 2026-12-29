"""游戏画面左侧的中文日志小窗（仿 BetterGI）。只显示，不发送任何输入。

小窗鼠标可穿透、不抢焦点，WindowFromPoint 会跳过它，不影响输入前的遮挡检查；助手截的是游戏窗口本身，也不会截到它。
开关在「高级」设置的「日志小窗」，也可按 F8；标题行右侧按当前状态提示快捷键（overlay_keys）。任何出错都只关掉小窗，不影响任务。
玩家必须知道的事（分辨率不对）用 alert() 在画面上方显示大字，开关关着也显示。
"""
import logging
import re
import threading
import time
from collections import deque

SWITCH = '日志小窗'
MAX_LINES = 7
ASK = '请移动一下鼠标'  # 等玩家动手的提示：标黄，玩家动之前不收起
QUIET_AFTER = 8.  # 实时辅助这么多秒没有新消息就收成一条淡标题，不挡剧情
ROW = .0496  # 行高占小窗宽度的比例
FIGHT = '战斗中：'  # 战斗计数只占一行，原地更新
_PRESSED = {'右键派发次数': '化解', 'Shift 派发次数': '闪避', 'F 追击次数': '追击', '支援技次数': '支援技'}
_fight = {}  # 本场已按的次数
INFO, GOOD, WARN, BAD = 'info', 'good', 'warn', 'bad'

# 每帧都在刷的读数和内部诊断，不进小窗
_HIDDEN = {'识别页面', '当前页面', '当前页', '主界面复核', '识别依据', '识别状态', '识别文字块数', '余额', '普通收益',
           '里程碑可领', '冷却秒数', '剩余秒数', '执行报告', '目标窗口', '交互方式', '战斗识别', '结论', '结果统计',
           '旅馆定位', '旅馆停止前证据',
           '化解提示段数', '闪避提示段数', '普攻释放', '历练预计消耗', '操作模式检查', '技能回执', '上次操作意图', 'Log', 'Error'}
_HIDDEN_WORDS = ('诊断', '统计', '权限级别', '耗时')
_HIDDEN_VALUES = ('鼠标回中', '转向后指引未连续确认')
_ACTIONS = {'Esc': '按 Esc 返回', 'reward_esc': '按 Esc 返回', 'mail_entry': '打开邮件', '可获得奖励': '领取里程碑奖励',
            'rep_entry': '打开履迹', 'rep_level': '选择声望等级', 'rep_claim': '领取声望奖励',
            'menu_arrow': '打开主菜单第二页', 'menu_back': '返回主菜单第一页',
            'achievement_entry': '打开成就', 'achievement_claim': '领取成就奖励',
            '当前可领取': '领取地产收益'}
_CHINESE = re.compile(r'[\u4e00-\u9fff]')
_LINE = re.compile(r'(?P<source>[^:\s]+):(?P<text>.*)', re.S)

_lock = threading.Lock()
_lines = deque(maxlen=60)   # (时间, 等级, 文字)
_state = {'module': '', 'since': None, 'ended': None, 'version': 0}
_alert = ((), 0.)           # 醒目提醒的各行和到期时刻，见 alert()
_alert_seen = False         # 提醒现在是否真的在屏幕上


def translate(source, text, level=logging.INFO):
    """把一条助手日志变成 (等级, 中文短句)；不值得显示时返回 None。"""
    text = text.strip()
    if text.startswith('info_set '):
        key, _, value = _split_info(text[len('info_set '):])
        if (key in _HIDDEN or any(w in key for w in _HIDDEN_WORDS) or not value
                or value.startswith(_HIDDEN_VALUES)
                or key == '旅馆寻路' and re.match(r'第 \d+ 处第 \d+ 个方向：', value)):
            return None
        if key == '当前模块':
            return GOOD, f'▶ 开始：{value}'
        if key == '加载进度':
            return INFO, value
        if key == '本次操作':
            value = _ACTIONS.get(value, value)
            return (INFO, value if value in _ACTIONS.values() else f'点击「{value}」') if _CHINESE.search(value) else None
        if key.startswith('结果 · '):
            return _grade(value), f'{key[5:]}：{value}'
        if value == '看到战斗，接手' or key == '战斗结果':
            _fight.clear()
        if held := re.match(r'先让开：检测到按键或鼠标(?:持续)?按下（([^）]+)），停止输入', value):
            return WARN, f'先让开：松开{held[1]}后自动继续。没按住就按一下再松开'
        if key in _PRESSED and value.isdigit():
            name, count = _PRESSED[key], int(value)
            if count <= _fight.get(name, 0):
                _fight.clear()  # 次数变小：已经是另一场
            _fight[name] = count
            return INFO, FIGHT + '，'.join(f'{n} {_fight[n]} 次' for n in _PRESSED.values() if n in _fight)
        if key == '取帧过慢' or key == '操作模式' and ('不会自动' in value or '要自己来' in value):
            return WARN, f'{key}：{value}'
        if key.endswith('导航'):
            return INFO, f'{key[:-2]}：{value}'
        return (_grade(value) if '结果' in key or key in ('状态', '操作模式') else INFO, f'{key}：{value}') if _CHINESE.search(key) else None
    if re.search(r' - (partial|failed|skipped|unknown|uncertain|blocked)：', text):
        return None  # 「结果 · X」已经显示过同一条
    if level >= logging.ERROR:
        if text == 'cant find a usable windows capture':  # 先开助手、后开游戏时，框架每次都这样报
            return INFO, '还没截到游戏画面。没开游戏时都会这样，开好后自动连上'
        first = re.sub(r' exception stopped.*', ' 出错，已停止', text.splitlines()[0]) if text else ''
        return BAD, first if _CHINESE.search(first) else '出错：' + first
    # 其余只要任务自己写的中文说明，不要框架的英文启动日志
    if source.endswith('Task') and _CHINESE.search(text) and not text.startswith('vine_score_audit') and '识别诊断' not in text:
        return (WARN if level >= logging.WARNING else INFO), re.sub(r'\s*hwnd=\d+', '', text.splitlines()[0])
    return None


def _split_info(text):
    """「结果 · 城市地产 已完成：…」这类键名自带空格，按已知前缀拆，其余按第一个空格拆。"""
    match = re.match(r'(结果 · .+?) ((?:已完成|已跳过|未开始|未完成|待核验|部分完成|失败).*)', text, re.S)
    if match:
        return match[1], ' ', match[2].split('\n')[0]
    name = next((k for k in _PRESSED if text.startswith(k+' ')), None)
    if name:  # 「Shift 派发次数」自己带空格
        return name, ' ', text[len(name)+1:].strip()
    key, sep, value = text.partition(' ')
    return key, sep, value.strip().split('\n')[0]


def _grade(text):
    if text.startswith('先让开') or ASK in text:  # 玩家自己在操作，或等玩家动一下鼠标，不是出错
        return WARN
    if re.match(r'已完成|已跳过|全部完成|看到战斗，接手|战斗结束|剧情结束|已识别目标完成|简化模式已开启|已是简化模式|已切换并复核'
                r'|[^｜]+ · 本轮结束｜(?:已核验|已结束)：', text):
        return GOOD
    if re.search(r'失败|待核验|不明|出错', text):
        return BAD
    return WARN if re.search(r'未完成|未开始|停止', text) else INFO


def push(text, grade=INFO, last=False):
    """任意线程可调用。与上一条相同的只刷新时间。last：这一轮到此结束。"""
    with _lock:
        if _lines and (_lines[-1][2] == text or text.startswith(FIGHT) and _lines[-1][2].startswith(FIGHT)):
            _lines[-1] = (time.time(), grade, text)
        else:
            _lines.append((time.time(), grade, text))
        if text.startswith('▶ 开始：'):
            _state.update(module=text[5:], since=time.time(), ended=None)
        elif last or text.startswith('任务结果：') and _state['module']:
            _state.update(module='本轮结束', ended=time.time())
        _state['version'] += 1


def alert(lines, seconds=2.):
    """在游戏画面上方用大字显示几行 (等级, 文字)，暂时代替小窗平时的内容；「日志小窗」关着也显示。

    任意线程可调用。到时间自己收起，要一直显示就反复调用。返回提醒现在是否真的在屏幕上（游戏可能被别的窗口盖住）。"""
    global _alert
    _alert = tuple(lines), time.monotonic()+seconds
    return _alert_seen


def alerting():
    lines, until = _alert
    return lines if time.monotonic() < until else ()


def alert_box(w, h, rows, em):
    """提醒在 w×h 客户区里的 (左, 上, 宽, 高)，任何比例都能用。em 是最长一行占几个字宽；字不小于 18 像素，放不下才缩。"""
    font = min(max(18, 30*min(w/1920, h/1080)), w*.94/(em+2), h*.3/(rows*1.6+.8))
    width, height = round(font*(em+2)), round(font*(rows*1.6+.8))
    return (w-width)//2, round(h*.1), width, height


def reset(title=''):
    """新一轮任务开始：清空旧内容，标题先写任务名。"""
    with _lock:
        _lines.clear()
        _fight.clear()
        _state.update(module=title, since=time.time(), ended=None)
        _state['version'] += 1


def _task_name(class_name):
    from ok import og
    tasks = getattr(getattr(og, 'executor', None), 'onetime_tasks', None) or ()
    return next((t.name for t in tasks if type(t).__name__ == class_name), class_name)


class _Feed(logging.Handler):
    task = ''  # 这一轮跑的任务；一键日常里接着跑的那些任务，结果不算这一轮结束

    def emit(self, record):
        try:
            message = record.getMessage()
            start = re.match(r'TaskExecutor:get (?:queued|one enabled) onetime_task (.+)', message)
            if start:
                self.task = _task_name(start[1])
                reset(self.task)
                push('任务启动：' + self.task, GOOD)
                return
            match = _LINE.match(message)
            found = match and translate(match['source'], match['text'], record.levelno)
            if found:
                # 启动日志用任务名，结果日志用类名。
                last = found[1].startswith('结果：') and _task_name(match['source']) == self.task
                push(found[1], found[0], last)
        except Exception:
            pass  # 小窗不能影响日志本身


def _build_widget(hwnd_of_game, enabled, keys):
    import os
    import win32con
    import win32gui
    import win32process
    from PySide6.QtCore import QRectF, Qt, QTimer
    from PySide6.QtGui import QColor, QFont, QFontMetricsF, QPainter, QPen
    from PySide6.QtWidgets import QWidget

    colors = {INFO: '#F2F5FA', GOOD: '#3BE27F', WARN: '#FFC53D', BAD: '#FF4D4F'}

    class LogOverlay(QWidget):
        def __init__(self):
            super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                             | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowTransparentForInput
                             | Qt.WindowType.WindowDoesNotAcceptFocus | Qt.WindowType.NoDropShadowWindowHint)
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
            self.setWindowTitle('ok-sp 日志小窗')
            self.notice = ()  # 正在显示的醒目提醒
            self.rect_now = None
            self.painted = None
            self.timer = QTimer(self)
            self.timer.timeout.connect(self.follow)
            self.timer.start(80)  # 加上按键轮询的 40 ms，给绘制留出时间

        def follow(self):
            global _alert_seen
            try:
                self.notice = alerting()
                place = self._place()
                _alert_seen = bool(self.notice and place)
                if place is None:
                    if self.isVisible():
                        self.hide()
                    self.rect_now = None
                    return
                if not self.isVisible():
                    self.show()
                hwnd = int(self.winId())
                if win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):
                    # 「显示桌面」或截图工具会把小窗一起最小化或藏起来，Qt 不知情，之后只剩一条空底不再画字。
                    # 收起再按正常状态重新显示，让 Qt 重建画面。
                    self.hide()
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
                    self.setWindowState(Qt.WindowState.WindowNoState)
                    self.show()
                    self.rect_now = self.painted = None
                if place != self.rect_now or win32gui.GetWindowRect(hwnd) != place:
                    x, y, r, b = place
                    win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, x, y, r-x, b-y,
                                          win32con.SWP_NOACTIVATE | win32con.SWP_NOOWNERZORDER)
                    self.rect_now = place
                mark = self.notice or (_state['version'], int(time.time()), self._hint(), self._quiet(),
                                       keys.opening())  # 每秒刷新一次计时
                if mark != self.painted:
                    self.painted = mark
                    self.update()
            except Exception:
                self.timer.stop()
                self.hide()

        def _hint(self):
            from src.overlay_keys import ASSIST, HOLD, assisting, running_task
            running = running_task() is not None
            busy = running or assisting()
            close = ('关闭小窗', 'F8')
            now = time.monotonic()
            if keys.stop_feedback:
                requested, finished = keys.stop_feedback
                if finished is None or now - requested < .25:
                    return '正在停下…', (close,)
                if not busy and now - finished < 1.5 and not keys.opening():
                    return '已停止', (close,)
            if busy:
                return '' if running else ASSIST, (('', '按 F10 停止'), close)
            since = keys.logic.since
            if since:
                elapsed = now - since
                progress = '松开即可开始' if elapsed >= HOLD else f'继续按住 {int(elapsed/HOLD*100)}%'
                return progress, (close,)
            return keys.next_name(), (('', '长按 F10 开始'), close)

        def _quiet(self):
            from src.overlay_keys import assisting, running_task
            return (bool(_lines) and ASK not in _lines[-1][2] and time.time()-_lines[-1][0] > QUIET_AFTER
                    and running_task() is None and assisting())

        def _place(self):
            """小窗的屏幕物理像素位置；游戏没开、最小化、被别的窗口盖住或开关关掉时不显示。

            醒目提醒不看开关，也不看比例；刚点完开始时助手自己的窗口盖着游戏，照样显示在上面。"""
            if not self.notice and not enabled():
                return None
            game = hwnd_of_game()
            if not game or not win32gui.IsWindow(game) or win32gui.IsIconic(game) or not win32gui.IsWindowVisible(game):
                return None
            _, _, w, h = win32gui.GetClientRect(game)
            x, y = win32gui.ClientToScreen(game, (0, 0))
            if self.notice:
                font = QFont('Microsoft YaHei UI')
                font.setPixelSize(100)
                font.setWeight(QFont.Weight.DemiBold)
                wide = max(QFontMetricsF(font).horizontalAdvance(text) for _, text in self.notice)
                left, top, width, height = alert_box(w, h, len(self.notice), wide/100)
                place = (x+left, y+top, x+left+width, y+top+height)
            elif w < 640 or h < 360:
                return None
            else:
                # 占画面三成宽；1080p 及更小的窗口按比例缩字会看不清，适当加宽。
                width = round(max(w*.30, min(w*.36, 660)))
                # 放在左侧任务文字和队伍头像之间：行数最多时下沿也不压到头像。
                left, top = x + round(w*.012), y + round(min(h*.47, h*.705-width*ROW*(MAX_LINES+1.7)))
                rows = 0 if self._quiet() else min(len(_lines), MAX_LINES)  # 有几行占几行，没有内容时只留标题行
                place = (left, top, left + width, top + round(width*ROW*(rows+1.7 if rows else 1.4)))
            center = ((place[0]+place[2])//2, (place[1]+place[3])//2)
            top = win32gui.GetAncestor(win32gui.WindowFromPoint(center), win32con.GA_ROOT)
            ours = self.notice and win32process.GetWindowThreadProcessId(top)[1] == os.getpid()
            return place if top == game or ours else None

        def _paint_alert(self):
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = self.width(), self.height()
            unit = h / (len(self.notice)*1.6+.8)  # 字高，与 alert_box 对应
            edge = max(1., unit*.07)
            painter.setPen(QPen(QColor(colors[self.notice[0][0]]), edge))
            painter.setBrush(QColor(12, 16, 26, 235))
            painter.drawRoundedRect(QRectF(0, 0, w, h).adjusted(edge, edge, -edge, -edge), unit*.4, unit*.4)
            font = QFont('Microsoft YaHei UI')
            font.setPixelSize(max(9, round(unit)))
            for i, (grade, text) in enumerate(self.notice):
                font.setWeight(QFont.Weight.DemiBold if i == 0 else QFont.Weight.Normal)
                painter.setFont(font)
                painter.setPen(QColor(colors[grade]))
                painter.drawText(QRectF(unit, unit*(.4+1.6*i), w-unit, unit*1.6),
                                 int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), text)
            painter.end()

        def paintEvent(self, _event):
            if self.notice:
                self._paint_alert()
                return
            quiet = self._quiet()
            with _lock:
                lines = [] if quiet else list(_lines)[-MAX_LINES:]
                module, since, ended = _state['module'], _state['since'], _state['ended']
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            w, h = self.width(), self.height()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(12, 16, 26, 22 if quiet else 58))
            radius = w*.012
            painter.drawRoundedRect(QRectF(0, 0, w, h), radius, radius)
            row = w * ROW
            faint = .55 if quiet else 1
            painter.setOpacity(faint)
            edge = max(1, round(row*.045))

            def write(rect, align, words):
                # 底色很淡，靠一层轻阴影保证亮画面里也看得清；不加粗，免得字显得重。
                ink = painter.pen().color()
                painter.setPen(QColor(0, 0, 0, 110))
                for dx, dy in ((edge, edge), (0, edge)):
                    painter.drawText(rect.translated(dx, dy), align, words)
                painter.setPen(ink)
                painter.drawText(rect, align, words)

            pad = row * .55
            font = QFont('Microsoft YaHei UI')
            font.setPixelSize(max(9, round(row*.62)))
            flags = int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
            head = QRectF(pad, row*.2, w-2*pad, row)
            painter.setFont(font)
            painter.setPen(QColor('#8FB8FF'))
            clock = ''
            if since:
                spent = int((ended or time.time()) - since)
                clock = f'{spent//60:02d}:{spent%60:02d}'
            right = w - pad
            title_metrics = QFontMetricsF(font)
            if clock:
                write(head, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight), clock)
                right -= title_metrics.horizontalAdvance('00:00') + row*.5
            # 从右往左画：说明文字 + 键帽
            name, hints = self._hint()
            small = QFont(font)
            small.setPixelSize(max(8, round(row*.5)))
            small_metrics = QFontMetricsF(small)
            painter.setFont(small)
            center = int(Qt.AlignmentFlag.AlignCenter)
            for label, key in reversed(hints):
                cap = QRectF(0, head.top()+row*.16, small_metrics.horizontalAdvance(key)+row*.44, row*.68)
                cap.moveRight(right)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(143, 184, 255, 46))
                painter.drawRoundedRect(cap, row*.14, row*.14)
                painter.setPen(QColor('#DCE8FF'))
                write(cap, center, key)
                width = small_metrics.horizontalAdvance(label)
                painter.setPen(QColor('#C9D2E0'))
                write(QRectF(cap.left()-row*.22-width, head.top(), width+1, row), flags, label)
                right = cap.left() - row*.22 - width - row*.5
            painter.setFont(font)
            painter.setPen(QColor('#8FB8FF'))
            title = (name if len(hints) == 1 or (name and hints[0][1] == '按 F10 停止') else f'正在开启：{name}' if keys.opening()
                     else module or (f'准备中：{name}' if name else '准备中'))
            write(head, flags, title_metrics.elidedText(title, Qt.TextElideMode.ElideRight, right-pad))
            if not lines:
                painter.end()
                return
            metrics = QFontMetricsF(font)
            stamp_width = metrics.horizontalAdvance('00:00:00  ')
            for i, (when, grade, text) in enumerate(lines):
                top = row*(1.5+i)
                newest = i == len(lines)-1
                painter.setOpacity(1 if newest else .8)
                marked = grade != INFO  # 绿成功、黄提醒、红失败：行首加色条
                if marked:
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(colors[grade]))
                    painter.drawRoundedRect(QRectF(pad*.35, top+row*.2, row*.14, row*.6), row*.07, row*.07)
                painter.setFont(font)
                painter.setPen(QColor('#C2CAD6'))
                write(QRectF(pad, top, stamp_width, row), flags, time.strftime('%H:%M:%S', time.localtime(when)))
                painter.setPen(QColor(colors[grade]))
                room = w-2*pad-stamp_width
                write(QRectF(pad+stamp_width, top, room, row), flags,
                      metrics.elidedText(text, Qt.TextElideMode.ElideRight, room))
            painter.end()

    return LogOverlay()


_widget = None


def install():
    """主窗口显示后在 Qt 主线程调用一次。"""
    global _widget
    if _widget is not None:
        return _widget
    from ok import og

    def game():
        window = getattr(getattr(og, 'device_manager', None), 'hwnd_window', None)
        return getattr(window, 'hwnd', 0)

    try:
        options = og.global_config.get_config('高级')
    except Exception:
        options = {}
    logging.getLogger('ok').addHandler(_Feed(logging.INFO))

    def active():
        import os
        import win32gui
        import win32process
        front = win32gui.GetForegroundWindow()
        return bool(front) and (front == game() or win32process.GetWindowThreadProcessId(front)[1] == os.getpid())

    def enabled():
        return options.get(SWITCH) is True

    def toggle():
        options[SWITCH] = not enabled()

    from src.overlay_keys import Hotkeys
    keys = Hotkeys(toggle, enabled)
    _widget = _build_widget(game, enabled, keys)
    keys.run(active)
    return _widget
