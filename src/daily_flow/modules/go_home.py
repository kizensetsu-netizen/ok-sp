"""从认得的页面一页页退回大世界。一键日常接着跑别的任务时用：上一个任务做完，停在哪一页都有可能。

只认五种画面：大世界（到了）、主菜单（按一次 Esc）、有标题而且右上角是金色叉号或返回箭头的页面（点它）、
咖啡和红藤的结算页（点左边的「退出」，不碰「重新挑战」和要花行程的「领取奖励」）、「是否退出咖啡工坊？」（点「退出」）。
每一步都要连着两张新画面认出来才动，画面换了才算这一步做成。认不出就停下，不连着盲按 Esc，也不点别的按钮。"""
from src.daily_flow.daily_catalog import UNCLAIMED
from src.daily_flow.loading import loading_percent
from src.daily_flow.modules import coffee_business
from src.daily_flow.page_run import PageRun
from src.daily_flow.modules.esc_retry import settled_after_retry
from src.daily_flow.modules.hotel_entry import _ocr_boxes, _text
from src.daily_flow.modules.hotel_free import CORNER, HEADER, _button
from src.daily_flow.modules.reward_types import HOME, MENU, Target
from src.daily_flow.window_retry import INTERRUPTIONS, hard_stop

PAGES = 6       # 旅馆的层级页 → 大厅 → 大世界，两三页就到；再多就是在原地打转
LOADING = 25    # 不含已认出的加载画面
BUTTONS = 430, 955, 1500, 1024      # 结算页最下面那一排按钮
RESULT = '结算页'
CAFE = '是否退出咖啡工坊'


def leave_button(frame, task):
    """结算页左边「退出」的位置。同一排还有「重新挑战」才算，别的页面上单独的「退出」不点。"""
    words = {text: center for text, center, _ in _ocr_boxes(frame, task, *BUTTONS)}
    found = [words[text] for text in ('退出', '跳过并退出') if text in words]
    if len(found) == 1 and '重新挑战' in words and found[0][0] < words['重新挑战'][0]:
        return found[0]


class HomeRun(PageRun):
    """等画面、点击和窗口恢复使用公共能力，不加载悬赏和地图导航。"""
    NAME, KEY = '退回大世界', 'home'

    def __init__(self, task, native, lease, journal, leave=True):
        """leave 为布尔值时允许或禁止退出结算页，传入识别函数时仅点击一次它确认的退出目标。"""
        super().__init__(task, native, lease, journal)
        self.leave, self.exit = leave, None     # exit：结算页上「退出」在哪

    def place(self, frame):
        """大世界、主菜单、（叉号还是返回箭头，标题）或结算页。都不是时为 None。"""
        page = self.task.main_page(frame, 'detective')
        if page:
            return page
        # 大世界里右上角的图标偶尔也像叉号，那里左上角是小地图，读不出标题。
        kind = _button(frame)
        if callable(self.leave):
            # 已提交但金额不明。文字和玩法识别必须同时确认，不走普通结算页的跳过或重试。
            words = [(text, point) for text, point, _ in _ocr_boxes(frame, self.task, *BUTTONS)]
            if any('领取' in text or '跳过' in text for text, _ in words):
                raise RuntimeError(UNCLAIMED)
            self.exit = self.leave(frame, self.task)
            exits = [point for text, point in words if text == '退出']
            again = [point for text, point in words if text == '重新挑战']
            if self.exit or exits or again:
                if not self.exit or len(exits) != 1 or len(again) != 1 or exits[0][0] >= again[0][0]:
                    raise RuntimeError(UNCLAIMED)
                return RESULT
        else:
            self.exit = leave_button(frame, self.task) if not kind or not self.leave else None
        if self.exit:
            return RESULT
        title = _text(frame, self.task, HEADER) if kind else ''
        if len(title) >= 2:
            return kind, title
        if not kind:    # 点了关卡列表的叉号会问一句。标题、正文和两个按钮的字都对才点「退出」
            self.exit = coffee_business.end_step(frame, self.task, 'workshop').get('click')
            return CAFE if self.exit else None

    def run(self):
        here = self.wait(self.place, LOADING, '没有认出能退回大世界的画面')
        for _ in range(PAGES):
            if here == HOME:
                return
            if here == RESULT and not self.leave:
                raise RuntimeError(UNCLAIMED)
            if here == RESULT and callable(self.leave):
                self.send(lambda: self.click('back', self.exit))
                self.leave = False
                here = self.wait(lambda frame: at if (at := self.place(frame)) != RESULT else None,
                                 LOADING, '没有离开结算页')
                continue
            step = ((lambda: self.native.send_reward_esc(self.guard)) if here == MENU
                    else lambda: self.click('back', self.exit if here in (RESULT, CAFE) else CORNER))
            here = self.act(step, lambda frame: self.place(frame) == here,
                            lambda frame: at if (at := self.place(frame)) != here else None, '没有退回大世界', seconds=LOADING)
        raise RuntimeError('退了几页还没有回到大世界')


def page_icons(frame):
    """归一到 1080p 后，右上角同时有亮金色房子和叉号。主菜单只有叉号。"""
    if _button(frame) != 'close':
        return False
    b, g, r = frame[31:91, 1740:1800, :3].astype('int16').transpose(2, 0, 1)
    gold = (r > 195) & (g > 160) & (b > 85) & (r-b > 45)
    cells = gold.reshape(6, 10, 6, 10).sum(axis=(1, 3))
    # 屋顶在中间，左右两面墙在下半部，周围留空。
    return (cells[2, 2:4].min() >= 38 and cells[2, (1, 4)].max() <= 5
            and cells[3, 1:5].min() >= 10 and cells[4, 1:5].min() >= 23
            and 285 <= gold.sum() <= 440)


def obstructed(frame, task):
    from src.daily_flow.mode_prompt import dialog_buttons
    from src.daily_flow.modules import fight_icon
    from src.daily_flow.ocr import read

    if dialog_buttons(frame) or fight_icon.visible(frame) or fight_icon.simple_mode(frame):
        return True
    blocked = ('获得道具', '点击空白')
    return any(key in text for text, _ in read(frame, task, (350, 155, 1570, 915)) for key in blocked)


PASS = '侦探行令'
PASS_TABS = PASS + '行录', PASS + '纪事', PASS + '动机预览'  # 左上角两行字连着读出来


def full_page(frame, task):
    from src.daily_flow.template_match import Feature, unique_hit

    if not page_icons(frame):
        return None
    titles = (('rep_title', '履迹'), ('achievement_title', '成就'), ('mail_anchor', '邮件'))
    region = (48/1920, 22/1080, 222/1920, 115/1080)
    matched = [label for key, label in titles
               if unique_hit(frame, task.executor.feature_set, Feature('sp_auto_'+key, region), .84)]
    if len(matched) > 1:
        return None
    title = matched[0] if matched else _text(frame, task, HEADER)
    if title in PASS_TABS:
        title = PASS
    if title not in ('履迹', '成就', '邮件', '同谋', PASS):
        if '商' in title or '交换' in title or _text(frame, task, (770, 215, 900, 275)) != '赠礼':
            return None
        title = '同谋'
    if not obstructed(frame, task):
        return title


class DailyHome(HomeRun):
    """一键日常只退已确认的整页或点击已核对的返回目标。沿用当前租约，不点结算按钮。"""

    def __init__(self, task, native, lease, journal, check):
        super().__init__(task, native, lease, journal, leave=False)
        self.check = check

    def guard(self):
        if INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked:
            raise RuntimeError(INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked)
        self.journal.assert_clear()
        self.check()
        super().guard()

    def frame(self):
        from src.daily_flow.frame_gate import read_frame
        self.guard()
        return read_frame(self.gate, self.task, self.native, self.guard, capture=self.task.executor.next_frame)

    def place(self, frame):
        page = self.task.daily_start_page(frame)
        if isinstance(page, Target) and obstructed(frame, self.task):
            return None
        return page or full_page(frame, self.task)

    def _leave_pages(self):
        here = self.wait(self.place, 2, '没有认出能退回大世界的画面')
        previous = None
        for presses in range(5):
            if here in (HOME, MENU):
                break
            frame = self.frame()
            fresh = None if loading_percent(frame, self.task) else self.place(frame)
            if fresh != here or self.gate.resumed:
                raise RuntimeError('返回前页面变化，本次未发送。')
            if isinstance(fresh, Target) and fresh.point != CORNER:
                self.native.send_reward_point(fresh.key, fresh.point, self.guard)
                self.sent = True
                here = self.wait(lambda frame: self.task.main_page(frame, 'detective'), LOADING, '没有退回大世界')
                break
            if presses == 4:
                raise RuntimeError('退了几页还没有回到大世界')
            if isinstance(fresh, Target):
                self.click('back', CORNER)
                self.sent = True
                here = self.wait(lambda frame: at if (at := self.place(frame)) != fresh else None, LOADING)
                if not here:  # 没看清点击结果，不能交给首项再点一次。
                    raise hard_stop('没有退回大世界')
                continue
            if here == previous:
                self.retried = True
            previous = here
            self.native.send_reward_esc(self.guard)
            self.sent = True
            # 等过场，只有原页仍能连续确认才允许再按。
            self.task.sleep(1.5)
            loader = self._loading()
            here = self.wait(self.place, LOADING, '没有退回大世界', loader=loader)
            if loader.spent and here == previous:
                raise RuntimeError('没有退回大世界')
        return here

    def _settled_page(self):
        loader = self._loading()

        def read():
            self.task.sleep(.15)
            frame = self.frame()
            while loader.wait(loading_percent(frame, self.task)):
                frame = self.frame()
            return None if self.gate.resumed or loader.delay else self.place(frame)

        here = settled_after_retry(read)
        if here not in (HOME, MENU):
            raise hard_stop('补按 Esc 后页面未稳定')
        return here

    def run(self, *, world_only=False):
        self.sent = self.retried = False
        try:
            here = self._leave_pages()
            if self.retried:
                here = self._settled_page()
            if not world_only or here == HOME:
                return here
            frame = self.frame()
            if (self.gate.resumed or loading_percent(frame, self.task)
                    or self.place(frame) != MENU or obstructed(frame, self.task)):
                raise RuntimeError('返回前页面变化，本次未发送。')
            self.native.send_reward_esc(self.guard)
            self.sent = True
            self.wait(self.world, LOADING, '没有退回大世界')
            if self.retried and self._settled_page() != HOME:
                raise RuntimeError('没有退回大世界')
            return HOME
        except Exception as error:
            # 还没发出操作才交给首项自己识别，不能让它重复操作。
            if not self.sent or INTERRUPTIONS.hard_stop or isinstance(error, self.task.stop_exceptions):
                raise
            stop = hard_stop('没有退回大世界')
            self.task.log_warning(f'退页后核验失败：{error}', screenshot=False)
            raise stop from error
