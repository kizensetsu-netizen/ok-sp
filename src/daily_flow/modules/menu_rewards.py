"""主菜单里的声望和成就奖励。只看履迹当前页和成就总览。"""
from datetime import datetime
import hashlib
import json
import re

from src.daily import Word, words_from_boxes
from src.daily_flow.journal import archive_checked_record
from src.daily_flow.modules.key_watch import KeyWatch, window_back
from src.daily_flow.modules.pc_ui import page
from src.daily_flow.modules.free_rewards import FreeReward
from src.daily_flow.modules.reward_cycle import FlowError
from src.daily_flow.modules.reward_types import UNKNOWN, UNREAD
from src.daily_flow.modules.reward_ui import ESC, HOME, MENU, Snapshot, Target
from src.daily_flow.window_retry import INTERRUPTIONS

SECOND = 'menu_second'
REPUTATION = 'reward_reputation'
ACHIEVEMENT = 'reward_achievement'
# 只翻页或选级的动作：点的时候在哪一页、点哪里。都不在领取按钮上。
TURNS = {'reputation': {(MENU, 'rep_entry'), (REPUTATION, 'rep_level'), (SECOND, 'menu_back')},
         'achievement': {(MENU, 'menu_arrow'), (SECOND, 'achievement_entry'), (SECOND, 'menu_back')}}
# 记录写盘时的字段和次序，见 ActionJournal.begin。
FIELDS = ('token', 'module_id', 'action_id', 'target_key', 'expected_page', 'expected_effect', 'created_at', 'uncertain')
CLAIM_ALL = '全部领取', '一键领取'  # 成就总览右下角，12 月 26 日的客户端写「全部领取」


class MenuReader:
    def __init__(self, mode, review=None):
        self.mode, self.review = mode, review
        self.achievement_point = None

    @staticmethod
    def overlay_title(frame, task):
        # 一键日常一打开就会载入本模块，识图库等真要读字时再取。
        from src.daily_flow.ocr import region_is
        return region_is(frame, task, (874, 182, 1046, 284), '获得道具')

    def __call__(self, frame, task, hit, home, menu, label):
        title = hit('rep_title' if self.mode == 'reputation' else 'achievement_title', 94, 37, 183, 96)
        if title:
            if home or menu or label or frame[51:81, 108:162, :3].max() < 200:
                return Snapshot()
            if self.mode == 'reputation':
                wanted = int(self.review['selected']) if self.review else None
                result = read_reputation(frame, task, hit, wanted)
                return Snapshot(UNREAD, payload=('履迹',)) if result.page == UNKNOWN else result
            result = read_achievement(frame, task, hit)
            if result.page == UNKNOWN:
                return Snapshot(UNREAD, payload=('成就',))
            if self.review and result.payload in (('grey',), ('gone',)):
                # 旧按钮位置的底色也要看清，不能只凭这次没读到字。
                state = button_state(frame, int(self.review['x']), int(self.review['y']))
                if state != 'grey':
                    return Snapshot() if state == 'ready' else Snapshot(UNREAD, payload=('成就',))
            if target := result.target('achievement_claim'):
                self.achievement_point = target.point
            elif result.page == ACHIEVEMENT and self.achievement_point:
                # 字没读到但原位仍亮着，不能当作按钮消失。
                if button_state(frame, *self.achievement_point) == 'ready':
                    return Snapshot()
            return result
        if menu and not home:
            return read_menu(frame, task, hit, self.mode, bool(label))


def _words(frame, task):
    boxes = task.ocr(frame=frame[:, :, :3], threshold=.75, log=False, screenshot=False)
    return tuple(words_from_boxes(boxes, frame.shape[1], frame.shape[0]))


def _level(frame, task):
    words = _words(frame, task)
    if len(words) == 1 and re.fullmatch('[1-9][0-9]{0,2}', words[0].text):
        return int(words[0].text)


def _selected(frame, task):
    """选中的等级，大号细字。「40」在原图上常常一个字都找不到，再把彩色横条压暗、缩小一半读一次。"""
    import cv2
    if level := _level(frame[552:655, 1734:1864], task):
        return level
    grey = cv2.convertScaleAbs(cv2.subtract(frame[540:670, 1715:1885, :3].min(-1), 40), alpha=2.2)
    grey = cv2.resize(grey, None, fx=.5, fy=.5, interpolation=cv2.INTER_AREA)
    return _level(cv2.cvtColor(grey, cv2.COLOR_GRAY2BGR), task)


def _menu_level(crop, task):
    # 声望数字是亮白色，背后转动的金色纹样会让 OCR 偶尔把 43 读成 843。
    # 只压暗主菜单的底纹，保留数字的灰度边缘。履迹页使用原图。
    import cv2
    gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    digits = cv2.convertScaleAbs(cv2.subtract(gray, 110), alpha=2)
    return _level(cv2.cvtColor(digits, cv2.COLOR_GRAY2BGR), task)


def _arrow(hit, **side):
    """主菜单左右两侧的翻页箭头。那一页有新内容时，右上角的「新」字盖住箭头上面三分之一，就只比露出来的部分，门槛不变。"""
    place = 'menu_arrow', 214, 490, 268, 544
    return hit(*place, threshold=.85, **side) or hit(*place, threshold=.85, below=10, **side)


def read_menu(frame, task, hit, mode, first):
    back = _arrow(hit)
    entry = hit('achievement_entry', 1420, 398, 1514, 510, threshold=.85)
    if back or entry:
        if first or not (back and entry):
            return Snapshot()
        return page(SECOND, (Target('menu_back', back), Target('achievement_entry', entry)))
    if not first:
        return Snapshot()
    if mode == 'reputation':
        if hit('rep_entry', 914, 251, 1006, 300, threshold=.85):
            level = _menu_level(frame[168:257, 880:1040], task)
            if level:
                return page(MENU, (Target('rep_entry', (960, 210)),), (level,))
    else:
        # 第二页的左箭头与首页右箭头方向相反。只比较箭头，不带右上角红点。
        arrow = _arrow(hit, mirror=True)
        if arrow:
            return page(MENU, (Target('menu_arrow', (1919-arrow[0], arrow[1])),))
    return page(MENU)


def button_state(frame, x, y):
    """只认字两侧都亮的底色。两侧都暗且接近灰色才算灰按钮。"""
    if not (80 <= x < 1840 and 14 <= y < 1066):
        return 'unknown'
    sides = [frame[y-10:y+10, a:a+16, :3].mean(axis=(0, 1)) for a in (x-76, x+60)]
    if all(color.mean() > 160 for color in sides):
        return 'ready'
    if all(color.mean() < 92 and color.max()-color.min() < 25 for color in sides):
        return 'grey'
    return 'unknown'


def read_reputation(frame, task, hit, wanted=None):
    if not hit('rep_current', 89, 133, 260, 183):
        return Snapshot()
    level = _level(frame[177:249, 103:206], task)
    selected = _selected(frame, task)
    if level and not selected and _level(frame[670:726, 1765:1836], task) == level:
        # 列表里夹着危情等级升级的徽章，刚升过级时打开就停在它上面，没有大号数字和「已领取」。当前等级在它下面一行。
        return page(REPUTATION, (Target('rep_level', (1798, 698)),), ('badge', level, None, level))
    words = _words(frame[960:1020, 1380:1700], task)
    if not level or not selected or len(words) != 1:
        return Snapshot()
    word = words[0]
    if not (.38 <= word.x <= .62 and .2 <= word.y <= .8):
        return Snapshot()
    label = word.text
    targets = []
    if label == '未达到该等级' and selected > level:
        return page(REPUTATION, payload=('locked', level, selected))
    if selected > level:
        # 声望过了 40 级，打开履迹时右侧列表停在最上面，大号数字的位置读到的是 80。右下角仍是当前等级的奖励。
        # 要看到列表从这一级往下连着三级，才按当前等级算。
        if tuple(_level(frame[y-28:y+28, 1765:1836], task) for y in (636, 696, 756)) != (selected, selected-1, selected-2):
            return Snapshot()
        selected = level
    if label == '已领取' and button_state(frame, 1540, 990) == 'grey':
        state = 'done'
    elif label in ('领取', '一键领取') and button_state(frame, 1540, 990) == 'ready':
        state = 'ready'
        targets.append(Target('rep_claim', (1540, 990)))
    else:
        return Snapshot()

    # 普通流程会跳过已打勾的行。核对低等级时只认同一行的数字和勾。
    rows = (698, 758, 818, 878)
    if wanted and wanted < selected:
        hits = [y for y in rows if _level(frame[y-28:y+28, 1765:1836], task) == wanted]
        if len(hits) != 1:
            return Snapshot()
        y = hits[0]
        if hit('rep_tick', 1734, y-17, 1770, y+17):
            return page(REPUTATION, payload=('tick', level, selected, wanted))
        return page(REPUTATION, (Target('rep_level', (1798, y)),), (state, level, selected, wanted))

    # 较低的等级从选中行下方开始。只选最近的一行，切换后按新画面重新读。
    next_level = None
    for y in rows:
        if hit('rep_tick', 1734, y-17, 1770, y+17):
            continue
        number = _level(frame[y-28:y+28, 1765:1836], task)
        if number and number < selected:
            targets.append(Target('rep_level', (1798, y)))
            next_level = number
            break
    return page(REPUTATION, tuple(targets), (state, level, selected, next_level))


def _achievement_words(frame, task):
    # 整页缩小认字容易漏掉「一」。分区留出按钮宽度，交界处按文字中心只收一次。
    for x, y in ((0, 440), (760, 440), (760, 0)):
        for word in _words(frame[y:y+640, x:x+1160], task):
            cx, cy = x+word.x*1160, y+word.y*640
            if (cx >= 960) == bool(x) and (cy >= 540) == bool(y):
                yield Word(word.text, cx/1920, cy/1080)


def read_achievement(frame, task, hit):
    if not hit('achievement_total', 102, 920, 249, 986):
        return Snapshot()
    words = tuple(_achievement_words(frame, task))
    if not any(w.text == '达成总数' and w.x < .15 and w.y > .8 for w in words):
        return Snapshot()
    if any(any(key in w.text for key in ('商城', '破幕', '购买', '消耗', '确认', '取消')) for w in words):
        return Snapshot()
    buttons = [w for w in words if '领取' in w.text]
    if not buttons:
        return page(ACHIEVEMENT, payload=('gone',))
    if len(buttons) != 1 or buttons[0].text not in CLAIM_ALL:
        return Snapshot()
    button = buttons[0]
    x, y = round(button.x*1920), round(button.y*1080)
    if any(w is not button and abs(w.x*1920-x) < 170 and abs(w.y*1080-y) < 40 for w in words):
        return Snapshot()
    state = button_state(frame, x, y)
    if state == 'grey':
        return page(ACHIEVEMENT, payload=('grey',))
    if state == 'ready':
        # 再单独看按钮，防止总览缩小识别时漏读旁边的小字或价格。
        local = _words(frame[max(0, y-30):y+30, max(0, x-160):x+160], task)
        if len(local) != 1 or local[0].text != button.text:
            return Snapshot()
        return page(ACHIEVEMENT, (Target('achievement_claim', (x, y)),), ('ready',))
    return Snapshot()


class MenuReward(FreeReward):
    menu_pages = resume_pages = {SECOND}
    page_reader = MenuReader

    @property
    def turns(self):
        return TURNS[self.mode]

    def review_reader(self, match):
        return lambda mode: MenuReader(mode, match)

    def check_pending(self, task, lease, gateway, record, add_note):
        """上次停在翻页或选级时留下的记录：确认回到主菜单后归档。领取记录另看奖励页。"""
        def keep(reason):
            add_note(f'{self.title}的旧记录没有自动归档：{reason}。记录保留。')
            # 未确认退页，不能据此放行下一次翻页。只有普通领取核对失败才交给未核对归档。
            return None

        scope = gateway.journal.for_module(self.module_id)
        target = page_turn(scope, record, self.mode)
        if not target:
            if scope.pending_claim(record)[0] == self.review_key:
                return super().check_pending(task, lease, gateway, record, add_note)
            if not page_turn(scope, record, self.mode, uncertain=True):
                return keep('与翻页记录格式不符')
        menu = MenuReturn(self)
        note = menu.run(task, lease, gateway, keep_menu=True).note
        if not menu.confirmed:
            if not interrupted() and not menu.touched:
                return keep(f'没有确认回到主菜单（{note}）')  # 什么都没按过，页面还是开跑时那一页
            touched, back = menu.touched, window_back(task, lease, gateway)
            if back:
                # 只再试一次。还有没生效的按键时，先等它生效。
                menu = MenuReturn(self, menu.waiting)
                note = menu.run(task, lease, gateway, keep_menu=True).note
            if not menu.confirmed:
                keep(f'没有确认回到主菜单（{note}）')
                if touched or menu.touched or interrupted():
                    raise RuntimeError('核对翻页旧记录时停止')  # 总调度据此不再继续后面的项目
                return None
        if not target:
            return False  # 曾报发送异常，已确认安全退页，但不能判定当时的结果。
        archive_checked_record(
            record, journal=gateway.journal, lease=lease,
            basis=f'记录与程序翻页时写下的完全一致（{target}），连续两张新画面确认在主菜单，没有还没生效的按键',
            note='只是翻页/选级，未领取。不计到账，不补发动作。')
        add_note(f'{self.title}的旧记录已归档：只是翻页/选级，未领取。')
        return True

    def collect(self, current, counts, goto, move, claim):
        if current.page == HOME:
            current = goto(current, ESC, {MENU, SECOND})
        partial = False
        if self.mode == 'achievement':
            if current.page == MENU:
                current = move(current, 'menu_arrow', lambda v: v.page == SECOND)
            current = move(current, 'achievement_entry', lambda v: v.page == ACHIEVEMENT)

            def done(view):
                return (view.page == ACHIEVEMENT and view.payload in (('gone',), ('grey',))
                        and not view.target('achievement_claim'))

            if current.payload == ('ready',):
                current = claim(current, 'achievement_claim', done, require_overlay=True)
            elif not done(current):
                raise FlowError('未确认成就领取状态')
            note = '成就奖励已领取' if counts.verified else '没有可领的成就奖励'
        else:
            if current.page == SECOND:
                current = move(current, 'menu_back', lambda v: v.page == MENU)
            if not current.target('rep_entry'):
                raise FlowError('菜单入口未匹配，未点击')
            level, = current.payload
            wanted = level

            def selected(view):
                return (view.page == REPUTATION and view.payload[1:3] == (level, wanted)
                        and view.payload[0] in ('ready', 'done'))

            def opened(view):
                # 打开履迹时可能停在「未达到该等级」或升级徽章。只确认翻页，不能作为选级或领取回执。
                return selected(view) or (view.page == REPUTATION
                                          and view.payload[:2] in (('locked', level), ('badge', level)))

            current = move(current, 'rep_entry', opened)
            if current.payload[0] == 'badge':
                current = move(current, 'rep_level', selected)
            while True:
                if current.payload[0] == 'ready':
                    current = claim(current, 'rep_claim', lambda v: selected(v) and v.payload[0] == 'done'
                                    and not v.target('rep_claim'), require_overlay=True)
                if not current.target('rep_level'):
                    break
                if counts.verified >= 10:
                    partial = True
                    break
                lower = current.payload[3]
                if not lower or lower >= wanted:
                    raise FlowError('未确认声望等级或领取状态')
                wanted = lower
                current = move(current, 'rep_level', selected)
            note = f'声望奖励已领取 {counts.verified} 次' if counts.verified else '没有可领的声望奖励'
            if partial:
                note = '已领满本轮 10 次，还有声望等级未检查'
        current = goto(current, ESC, {HOME, MENU, SECOND})
        if current.page == SECOND:
            current = move(current, 'menu_back', lambda v: v.page == MENU)
        return current, note, partial


def interrupted():
    return bool(INTERRUPTIONS.hard_stop or INTERRUPTIONS.blocked)


def page_turn(journal, record, mode, *, uncertain=False):
    """整份记录都和翻页时写下的一样才返回动作名。发送时报过错的记成结果不明，不算。"""
    try:
        data = journal.path.read_bytes()
        entry = json.loads(data)
        # 逐字节比对，手改过、重复写同一字段的都不算。Windows 写盘时换行是 CRLF。
        written = json.dumps(entry, ensure_ascii=False, indent=2).encode('utf8')
    except (OSError, ValueError, RecursionError):
        return None
    fields = FIELDS + ('updated_at',) if uncertain else FIELDS
    if (not record.archivable or hashlib.sha256(data).hexdigest() != record.digest
            or data.replace(b'\r\n', b'\n') != written or tuple(entry) != fields
            or entry['module_id'] != mode or bool(entry['uncertain']) != uncertain or entry['expected_effect'] != '等待界面回执'
            or (entry['expected_page'], entry['target_key']) not in TURNS[mode]
            or datetime.fromisoformat(entry['created_at']) > datetime.now().astimezone()):
        return None
    return entry['target_key']


class MenuReturn(KeyWatch, MenuReward):
    """只回到主菜单首页：从大世界按 Esc，从第二页点返回箭头。不进声望和成就，不领取。"""
    resume_pages = {MENU, SECOND}
    goal = MENU

    def __init__(self, module, waiting=None):
        self.module_id, self.mode, self.title = module.module_id, module.mode, module.title
        super().__init__(module.profile, waiting)

    @staticmethod
    def effect(source, key):
        return {MENU, SECOND} if key == ESC else {MENU}

    def simplify(self, view):
        # 等级读数和入口认不认得出，都不影响已经在主菜单。
        return page(MENU) if view.page == MENU else view

    def collect(self, current, counts, goto, move, claim):
        if current.page == HOME:
            current = goto(current, ESC, {MENU, SECOND})
        if current.page == SECOND:
            current = goto(current, 'menu_back', {MENU})
        return current, '', False


class ReputationModule(MenuReward):
    module_id = mode = 'reputation'
    title = config_key = '声望奖励'
    order = 31
    review_key = 'rep_claim'
    review_moves = {'rep_level', 'menu_back'}

    def before_claim(self, before):
        state, level, selected, _ = before.payload
        if state == 'ready' and selected <= level:
            return f'履迹 {level} 级，领取 {selected} 级'

    def valid_before(self, match):
        return int(match['selected']) <= int(match['level'])

    def open_review(self, current, goto, match):
        if current.page == SECOND:
            current = goto(current, 'menu_back', {MENU})
        if not current.target('rep_entry') or current.payload != (int(match['level']),):
            return current
        current = goto(current, 'rep_entry', {REPUTATION})
        wanted = int(match['selected'])
        if current.payload[:2] == ('badge', int(match['level'])):
            current = goto(current, 'rep_level', lambda v: v.page == REPUTATION
                           and v.payload[1:3] == (int(match['level']),) * 2)
        if (current.payload[1:3] == (int(match['level']),) * 2
                and current.payload[3:] == (wanted,) and current.target('rep_level')):
            current = goto(current, 'rep_level', lambda v: v.page == REPUTATION
                           and v.payload[1:3] == (int(match['level']), wanted))
        return current

    def review_reason(self, view, match):
        level, selected = int(match['level']), int(match['selected'])
        if view.payload == ('tick', level, level, selected):
            return f'履迹 {selected} 级已打勾，按已领取处理'
        if view.payload[1:3] == (level, selected):
            if view.payload[0] == 'done' and not view.target('rep_claim'):
                return f'履迹 {selected} 级已领取'
            if view.payload[0] == 'ready' and view.target('rep_claim'):
                return f'履迹 {selected} 级仍可领取，按上次没有领到处理'


class AchievementModule(MenuReward):
    module_id = mode = 'achievement'
    title = config_key = '成就奖励'
    order = 32
    review_key = 'achievement_claim'
    review_moves = {'achievement_entry', 'menu_back'}

    def before_claim(self, before):
        if before.payload == ('ready',):
            x, y = before.target(self.review_key).point
            return f'成就总览全部领取，按钮 {x}/{y}'

    def valid_before(self, match):
        return 80 <= int(match['x']) < 1840 and 14 <= int(match['y']) < 1066

    def open_review(self, current, goto, match):
        if current.page == MENU and current.target('menu_arrow'):
            current = goto(current, 'menu_arrow', {SECOND})
        if current.page == SECOND:
            return goto(current, 'achievement_entry', {ACHIEVEMENT})
        return current

    def review_reason(self, view, match):
        if view.payload in (('grey',), ('gone',)) and not view.target('achievement_claim'):
            return '上次已看到奖励弹窗，成就总览没有待领奖励，按已领取处理'
