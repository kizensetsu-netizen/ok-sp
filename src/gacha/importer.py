"""一键导入：打开游戏里的「破幕记录」，逐个卡池、逐页认字，读完一个存一个，最后回到大世界。
没能读到头的卡池，读到的也留下，写明停在哪一页、还差几条；下次再从头读。
下拉框里没有的卡池跳过，以前读过的记录留着。

破幕页上有花货币的按钮。那里只点「破幕记录」图标，页名、按钮和图标连着两张画面都认出来才点；
其余点击都在记录页里：下拉框、下拉框里的卡池、右翻页。"""
from dataclasses import dataclass, field
from threading import Event
from types import SimpleNamespace

from src.daily_flow.reconnect import monotonic
from src.daily_flow.frame_gate import FrameGate, read_frame
from src.daily_flow.key_runtime import check_key_runtime
from src.daily_flow.modules.bounty_ui import menu_entry
from src.daily_flow.modules.reward_types import HOME, MENU
from src.daily_flow.window_retry import INTERRUPTIONS, WindowRetry, WindowTemporarilyBlocked
from src.gacha import PROBLEMS, PROGRESS, GachaError, record_ui as ui
from src.gacha.records import fragments
from src.gacha.sheets import Reading, Unclear as _Unclear
from src.gacha.stats import POOLS, missing
from src.resolution import supported_size

SECOND, STAGE, BOX = '主菜单第二页', '破幕', '破幕记录'
BEAT = .7       # 两次翻页至少隔几秒。实测 10 秒里翻 16 次没事，第 18 次就提示「网络繁忙」
COOL = 10       # 提示「网络繁忙」后歇几秒再翻
TRIES = 3       # 一个卡池最多读几遍
STUCK, LOAD, OPEN = 3, 8, 15    # 点了几秒还没动静算没点上；动了以后最多等几秒显示完；换页面最多等几秒
BLANK, UNREAD, REFUSED = '没有显示出来', '没有认清', '游戏一直提示「网络繁忙」'


@dataclass
class Result:
    uid: str = ''
    read: dict = field(default_factory=dict)   # 卡池 id → 这次读了几条
    added: dict = field(default_factory=dict)  # 卡池 id → 其中几条是新的
    problem: tuple = ()                        # (出了什么事, 该怎么做)；空的就是全部读完
    skipped: str = ''                          # 下拉框里没有的卡池；空的就是五个都在


class _Absent(Exception):
    """下拉框已经打开，里面没有要选的这一项。"""


class Order:
    """页面交给任务的一次导入：存到哪、怎么报进度；任务把结果放回来。"""

    def __init__(self, store, progress=lambda pool, page, count: None):
        self.store, self.progress, self.result = store, progress, Result()
        self.begun, self.over = Event(), Event()


def run(store, progress, stop):
    """页面在后台线程里调用：让任务去游戏里读，等它读完、停下或被取消。progress(卡池, 第几页, 已读几条)。"""
    from ok import og
    from src.start_queue import busy
    controller, task = og.app.start_controller, og.executor.get_task_by_class_name('GachaTask')
    if controller.starting or busy(og.executor):
        return Result(problem=PROBLEMS['busy'])
    order = task.order = Order(store, progress)
    controller.start(task)
    told = False
    while not order.over.wait(.2):
        if stop.is_set() and not told:
            told = controller.cancel_task(task) or task.disable() or True
        if not (order.begun.is_set() or controller.starting or task.enabled):
            # 没能进入游戏时，任务已经写好原因
            order.result.problem = order.result.problem or PROBLEMS['stopped' if told else 'start']
            break
    return order.result


class GachaRun:
    """一次导入。每一步都等画面确认才走下一步；等不到就抛出，由任务写明停在哪里。"""

    def __init__(self, task, native, lease, order):
        self.task, self.native, self.lease, self.order = task, native, lease, order
        self.gate, self.table = FrameGate(), None   # table 是刚读过那一页的表格
        self.beat, self.asked = BEAT, 0.            # 翻页的间隔；上次是什么时候翻的
        waiter = SimpleNamespace(info_set=task.info_set, sleep=self.pause)
        self.reading, self.acting = WindowRetry(waiter), WindowRetry(waiter)

    def run(self):
        """逐个卡池读完并存好，返回一句话。有卡池没读全就先读其余的，最后说明是哪一个、停在哪；读到的都已经留下。"""
        task, store, result, missed, part, skipped = self.task, self.order.store, self.order.result, [], False, []
        read_uid = lambda frame: ui.uid(frame, task)
        try:
            self.say('打开破幕记录')
            self.open_box()
            no_uid = '破幕记录里没有读出 UID'
            uid = result.uid = self.wait(read_uid, 10, no_uid)
            pulls, before = store.load(uid)[0], store.partial(uid)  # 存着的文件坏了就在这里停，不覆盖它
            for pool in POOLS:
                old = before.get(pool.id)
                try:
                    reading, refused = self.read_pool(pool, [pull for pull in pulls if pull['pool'] == pool.id], old)
                except _Absent:
                    skipped.append(pool)  # 不写入，这一池以前的记录原样留着
                    self.say(f'{pool.name}没有这个卡池，已跳过')
                    continue
                fresh, gap = reading.pulls(), reading.gap
                if self.wait(read_uid, 10, no_uid) != uid:
                    raise RuntimeError('破幕记录里的 UID 前后不一致')
                if gap:
                    kept = store.keep(uid, pool.id, fresh, gap)
                    if kept and old:
                        saved = store.partial(uid)[pool.id]
                        fresh, gap = saved['pulls'], saved['gap']
                    missed.append(stopped(pool, gap, len(fresh), None if kept else old))
                    if refused:   # 最后一次仍被拒绝，即使前一遍读得更多也停下
                        if gap['why'] != REFUSED:
                            missed.append(f'停在「{pool.name}」第 {refused} 页')
                        raise RuntimeError('游戏一直提示「网络繁忙」：'+'；'.join(missed))
                    part = part or bool(fresh or not kept)
                    continue
                result.added[pool.id] = store.add(uid, fresh, pool.id) if fresh or old else 0
                left = store.partial(uid).get(pool.id) if old else None
                if left:
                    page = max(1, -(-len(reading.rows)//ui.LINES))
                    missed.append(stopped(pool, dict(page=page, why='少了上次暂存的记录'), 0, left))
                    part = True
                    continue
                result.read[pool.id] = len(reading.rows)
            if any(result.read.values()):
                store.add(uid, ())  # 能看的都看过了，才更新上次导入的时间。这一笔是空的，不改已有记录
        except (RuntimeError, GachaError):
            if INTERRUPTIONS.hard_stop is None:
                self.retreat()
            raise
        self.leave()
        names = '、'.join(f'「{pool.name}」（{ui.POOLS[pool.id]}）' for pool in skipped)
        note = f'{names}没有这个卡池，已跳过' if skipped else ''
        result.skipped = note
        tail = f'。{note}' if note else ''
        if part:
            raise RuntimeError('有卡池没有读全：'+'；'.join(missed)+tail)
        if missed:
            raise RuntimeError('有卡池没有读出来：'+'；'.join(missed)+tail)
        if not any(result.read.values()):
            raise GachaError('empty')
        added = sum(result.added.values())
        if not skipped:
            return f'抽卡记录导入完成，新增 {added} 条'
        return f'抽卡记录导入完成，新增 {added} 条。{names}没有这个卡池，已跳过'

    # ---- 读一个卡池 ----
    def read_pool(self, pool, saved, old):
        """读到最后一页，或者翻到存过的。有一处对不上就从头再读，最多 TRIES 遍；同一页两遍都没认清，再读也一样，就不读了。
        返回读得最多的那一遍和最后一次被拒绝的页码（没被拒绝是 0）。"""
        name, best, before = ui.POOLS[pool.id], None, None
        # 上次只补全了较新的几页，翻到它们时还得往下找暂存的旧组。
        pieces = fragments(old) if old else ()
        earliest = min((piece['pulls'][0]['time'] for piece in pieces if piece['pulls']), default=None)
        for again in range(TRIES):
            reading, number, total = Reading(pool.id, saved), 1, 0
            try:
                if again:
                    self.reset(name, why != BLANK)
                page = self.first(name)
                while True:
                    total = page.total
                    done = reading.add(page.rows, page.number == total, page.number)
                    self.say(f'{pool.name} 第 {page.number} 页 · {len(reading.rows)} 条')
                    self.order.progress(pool, page.number, len(reading.rows))
                    if done and (page.number == total or not earliest or page.rows[-1].time <= earliest):
                        return reading, 0
                    number = page.number+1
                    page = self.turn(page)
            except _Unclear as error:
                why = str(error)
            reading.stop(number, total, why)
            if best is None or len(reading.rows) >= len(best.rows):
                best = reading
            if why.endswith(UNREAD) and before == (number, why):
                break
            before = number, why
        return best, number if why == REFUSED else 0

    def reset(self, name, tired):
        """被拒绝过一次后，页码会和内容错开，换到别的卡池再回来才复位。tired：先歇一会儿，之后翻慢一点。"""
        self.still_open()
        if tired:
            self.beat = 2*BEAT
            for _ in range(COOL*2):
                self.fresh()
                self.task.sleep(.5)
        for other in ui.POOLS.values():
            if other == name:
                continue
            try:
                self.settle(self.pick(other))
                return
            except _Absent:
                continue

    def first(self, name):
        """这个卡池的第一页。一条都没有的，隔一秒再看还是这样、页码也对得上，才当它是空的。"""
        page = self.settle(self.pick(name))
        if page is not None and not page.rows:
            self.task.sleep(1)
            page = page if self.settle(None) == page else None
        if page is None:
            raise _Unclear(self.trouble())
        if (page.number != 1 or page.pool != name) if page.rows else page.total > 1:
            raise _Unclear('不是要读的那一页')
        return page

    def pick(self, name):
        """在下拉框里选卡池，返回换之前的表格。已经选着的再选一次游戏没有反应，所以不用动，返回 None。
        列表开了、里面却没有这一项，抛出 _Absent。一个名字都没读到，仍是「没有打开卡池列表」。"""
        task = self.task
        listed = lambda frame: ui.options(frame, task)
        chosen = lambda frame: now if (now := ui.chosen(frame, task)) in ui.POOLS.values() else None
        now = self.wait(chosen, 5, '破幕记录里没有认出正在看的卡池')
        if now == name:
            return None
        old = ui.table(self.fresh()).copy()
        shut = lambda frame: chosen(frame) == now and not listed(frame)
        # 跳过上一池时列表还开着，直接用它，避免先关再开。
        found = self.wait(listed, 0)
        if not found:
            found = self.act(lambda: self.click('field', ui.FIELD), shut, listed, '没有打开卡池列表')
        point = found.get(name)
        if point is None:
            raise _Absent()
        self.act(lambda: self.click('pool', point), lambda frame: listed(frame).get(name) == point,
                 lambda frame: chosen(frame) == name and not listed(frame), '没有换到要读的卡池')
        return old

    def turn(self, page):
        """翻到下一页。没点上就再点；页码动了内容没动，是翻得太快被游戏拒绝了。"""
        for _ in range(TRIES):
            old = self.table
            self.task.sleep(max(0., self.asked+self.beat-monotonic()))
            if not same(ui.table(self.fresh()), old):   # 点之前确认还是刚读的那一页
                raise _Unclear('还没翻就变了')
            self.asked = monotonic()
            after = self.send(lambda: self.click('next', ui.NEXT)) and self.settle(old)
            if not after and not same(ui.table(self.fresh()), old):     # 这才动，或者新的一页还没认出来：再等一会儿
                after = self.settle(None)
                if not after:
                    raise _Unclear(self.trouble())
            if after:
                if same(self.table, old):   # 淡出后又原样回来
                    break
                if (after.number, after.total, after.pool) != (page.number+1, page.total, page.pool):
                    raise _Unclear('的页码对不上')
                return after
            if self.settle(None) != page:
                break
        raise _Unclear('没有翻过去')

    def trouble(self):
        """眼前这一页为什么一直不算数：没显示出来，还是有一处没认清。"""
        doubt = ui.doubt(self.fresh(), self.task)
        return f'的{doubt}{UNREAD}' if doubt else BLANK

    def settle(self, old):
        """等表格从 old 变成别的、连着两张画面一样，再认这一页。一直没动静或认不清时返回 None。"""
        start, moved, last = monotonic(), old is None, None
        while monotonic() < start+(LOAD if moved else STUCK):
            frame = self.fresh()
            if self.gate.resumed:
                last = None
            table = ui.table(frame)
            moved = moved or not same(table, old)
            if moved and last is not None and same(table, last) and (page := ui.page(frame, self.task)):
                self.table = table.copy()
                return page
            if monotonic() > start+1:
                if ui.busy(frame, self.task):
                    raise _Unclear(REFUSED)
                if not ui.box(frame, self.task):
                    self.still_open()
            last = table.copy()
            self.task.sleep(.05)
        return None

    def still_open(self):
        """记录页中途被关掉就停。"""
        if not self.wait(self.at(BOX), 2):
            raise RuntimeError('破幕记录中途关掉了')

    # ---- 走到记录页，再回大世界 ----
    def place(self, frame):
        """现在在哪；其他画面为 None。"""
        page = self.task.main_page(frame, 'detective')
        if page:
            return page
        return (BOX if ui.box(frame, self.task) else STAGE if ui.stage(frame, self.task) else
                SECOND if menu_entry(frame, self.task) else None)

    def at(self, *places):
        return lambda frame: here if (here := self.place(frame)) in places else None

    def open_box(self):
        """从大世界、主菜单、破幕页或记录页本身走到「破幕记录」。"""
        task = self.task
        here = self.wait(self.place, 15, '没有认出大世界、主菜单或破幕页，没有读抽卡记录')
        if here == BOX:     # 可能停在后面几页，退出去重开就是第一页
            here = self.act(self.back, self.at(BOX), self.at(STAGE), '没有退回破幕页')
        if here == HOME:
            here = self.act(self.back, lambda frame: task.in_world(frame, 'detective'),
                            self.at(MENU, SECOND), '没有打开主菜单')
        if here == SECOND:
            here = self.act(lambda: self.click('menu', ui.MENU_FIRST), self.at(SECOND), self.at(MENU), '主菜单没有翻回第一页')
        if here == MENU:
            entry = lambda frame: task.in_menu(frame, 'detective') and ui.entry(frame, task)
            point = self.wait(entry, 5, '主菜单里没找到「破幕」')
            here = self.act(lambda: self.click('stage', point), entry, self.at(STAGE), '没有打开破幕页')
        if here == STAGE:
            icon = self.wait(lambda frame: ui.stage(frame, task), 5, '破幕页上没找到「破幕记录」图标')
            self.act(lambda: self.click('records', icon), lambda frame: ui.stage(frame, task), self.at(BOX), '没有打开破幕记录')

    def leave(self):
        """一页页退回大世界。"""
        others = {HOME, MENU, SECOND, STAGE, BOX}
        while (here := self.wait(self.place, 15, '导入后没有回到大世界')) != HOME:
            self.act(self.back, self.at(here), self.at(*others-{here}), '导入后没有回到大世界')

    def retreat(self):
        """中途停下后退回大世界。每层都要连着两张新画面认准，才按一次 Esc，再等它换页；页面没动最多补按一次。
        认不出在哪、有过接管或急停时，不再按键。"""
        here = None
        try:
            here, layers = self.wait(self.place, 2), 4
            while here in (MENU, SECOND, STAGE, BOX) and layers and INTERRUPTIONS.hard_stop is None:
                layers -= 1
                others = self.at(*{HOME, MENU, SECOND, STAGE, BOX}-{here})
                for _ in range(2):      # 刚切页时游戏会吞掉按键：原来的页面确认还在，才补按
                    self.back()
                    after = self.wait(others, 1.5)
                    if after or INTERRUPTIONS.hard_stop is not None or not self.wait(self.at(here), .5):
                        break
                here = after
        except RuntimeError:
            pass
        if here != HOME and INTERRUPTIONS.hard_stop is None:
            self.say('没能退回大世界，请自己按 Esc 返回')

    # ---- 共用 ----
    def guard(self):
        self.lease.assert_valid()
        check_key_runtime(self.task)
        self.native.check()
        window = self.task.executor.method.hwnd_window
        if (not supported_size(self.native.size) or window is not self.native.hwnd_window
                or window.hwnd != self.native.target):
            raise RuntimeError('导入抽卡记录时窗口或客户区变化')

    def pause(self, seconds):
        """等窗口恢复的几秒里也一直看着 F10。"""
        for _ in range(round(seconds*5)):
            self.native._check_binding()
            self.task.sleep(.2)

    def frame(self):
        self.guard()
        return read_frame(self.gate, self.task, self.native, self.guard)

    def fresh(self):
        """取一张新画面。窗口短暂失焦就等它恢复，和其他任务一样每 2 秒看一次、最多 3 次。"""
        self.reading.clear()
        return self.reading.read(self.frame)

    def send(self, action):
        """做一次输入。窗口短暂失焦或点击位置被挡住时等 2 秒，返回 False，由调用方照新画面决定还要不要做。"""
        try:
            action()
        except WindowTemporarilyBlocked as error:
            self.acting.pause(error)
            return False
        self.acting.clear()
        return True

    def wait(self, check, seconds, missing=None):
        """连着两张画面结果相同才算数，读得再慢也至少看两张。超时返回 None；给了 missing 就停下。"""
        end, previous, seen = monotonic()+seconds, None, 0
        while seen < 2 or monotonic() < end:
            value, seen = check(self.fresh()), seen+1
            if self.gate.resumed:
                previous, seen = None, 1
            if value and value == previous:
                return value
            previous = value
            self.task.sleep(.05)
        if missing:
            raise RuntimeError(missing)
        return None

    def act(self, action, still, check, missing):
        """做一次动作并等结果 check。刚切页时游戏会吞掉点击：原来的画面 still 还在就再做一次，已经不在就只等。"""
        self.send(action)
        end = monotonic()+OPEN
        while monotonic() < end:
            value = self.wait(check, 1.5)
            if value:
                return value
            if self.wait(still, .5):
                self.send(action)
        raise RuntimeError(missing)

    def click(self, name, point):
        self.native.click_client('gacha_'+name, point, self.guard)

    def back(self):
        self.native.send_reward_esc(self.guard)

    def say(self, text):
        self.task.info_set(PROGRESS, text)


def stopped(pool, gap, count, old):
    """一个没读全的卡池：游戏里叫什么，停在第几页、为什么，这次读到的 count 条留下了没有，还差几条。"""
    if gap['why'] == REFUSED and not (old or count):
        return f'停在「{pool.name}」第 {gap["page"]} 页'
    why = '' if gap['why'] == REFUSED else gap['why']
    said = f'「{pool.name}」（{ui.POOLS[pool.id]}）第 {gap["page"]} 页{why}'
    if old:
        count = sum(len(piece['pulls']) for piece in fragments(old))
        kept = f'{said}，上次读到的 {count} 条还留着'
        return kept if why == '少了上次暂存的记录' else f'{kept}，{missing(old["gap"])}'
    if count:
        return f'{said}，读到的 {count} 条先留着，{missing(gap)}'
    return said


def same(one, other):
    """两张画面里这一块一样。留一点余地，不把画面细微的抖动当成换页。"""
    import cv2
    return cv2.absdiff(one, other).max() < 12
