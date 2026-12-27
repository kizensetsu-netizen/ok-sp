"""国服 PC 单场战斗。局部视觉判定与独立短按控制。"""
from sys import exc_info
from threading import Event, Lock, Timer
from types import SimpleNamespace
from typing import NamedTuple

import numpy as np
from src.daily_flow.modules import fight_icon, finisher, qte
from src.daily_flow.window_retry import WindowRetry, WindowTemporarilyBlocked
from src.resolution import supported_size

HUD_NEEDS = tuple('combat_' + k for k in (
    'clock', 'objective', 'boss', 'e_key', 'guard_hint', 'shift', 'lock_hint',
))
NEEDS = HUD_NEEDS + ('combat_e_lit', 'combat_q_key', 'combat_q_lit', 'combat_q_alt')
_Y, _X = np.ogrid[-45:46, -45:46]
_RADIUS = _X**2 + _Y**2
_RING = (_RADIUS > 35**2) & (_RADIUS < 44**2)
RECEIPT_WINDOW = .8
RECAST_AFTER = 3.  # 实时辅助：按过 Q/E 后图标一直亮着，至少隔这么久才再按
SECOND_LOOK = .25  # 看到中央提示后，隔这么久以内的下一眼只核对提示本身
HUD_SECONDS = 25  # 外层会复核的战斗：这么久看不到战斗画面，或看得到却出不了招，就交回
SLOW_FRAMES = 3  # 连续这么多次两帧间隔超过 PROMPT_PAIR 才提示取帧过慢，单次卡顿不提示
# 这次间隔不超过上次的 1.5 倍才算持续偏慢（平均帧距上下浮动两成，最大恰为 1.2/0.8）；明显更长的是断帧，须重新确认。
STEADY_RATIO = 1.5
DONE_MARKS = ('objective_done', 'objective_done_1', 'objective_done_2',
              'objective_done_3', 'objective_done_4', 'objective_done_5')


def _ultimate_lit(frame, dx, dy):
    x, y = 1694+dx, 975+dy
    icon = frame[y-45:y+46, x-45:x+46, :3].astype(np.int16)
    # 本角色 Q 在演出后会更换图案。须同时命中模板、白色主体及分布在多侧的外环。
    if np.count_nonzero(icon[18:72, 18:72].min(axis=2) > 180) < 260:
        return False
    b, g, r = (icon[:, :, i] for i in range(3))
    orange = _RING & (r > 207) & (r-g > 44) & (g-b > 16)
    if np.count_nonzero(orange) < 120:
        return False
    return sum(np.count_nonzero(orange[a:a+45, b:b+45]) >= 12
               for a in (0, 46) for b in (0, 46)) >= 3


_FAR_Y, _FAR_X = np.ogrid[-68:69, -68:69]
_FAR = np.hypot(_FAR_X, _FAR_Y)
_SECTOR = ((np.arctan2(_FAR_Y, _FAR_X)+np.pi)*8/np.pi).astype(int) % 16


def _patch(frame, x, y, r):
    """以 (x, y) 为中心、边长 2r+1 的小块；超出画面的部分用边缘像素补齐。"""
    rows, cols = np.clip(np.arange(y-r, y+r+1), 0, 1079), np.clip(np.arange(x-r, x+r+1), 0, 1919)
    return frame[np.ix_(rows, cols)][:, :, :3].astype(np.float32)


def any_ultimate(frame, dx, dy):
    """任何角色的 Q 是否可放：圆盘填满颜色、图案亮白，外面有一整圈比周围更亮的光环。返回 (可放, 确认不可放)。

    不看是什么图案。冷却数字、没充满的细圈和大招后的第二种图案都没有光环。
    实测六个以上角色 529 张：可放时光环比外侧亮 22 以上，不可放最多 7；4K、2K、1K 相同。
    汀思黎的光环颜色很淡，草地上几乎看不出颜色，亮到 22 就不再看颜色。
    库拉蒂的图案线条细，纯白只有 130～210 个点，所以也看比圆盘底色亮 60 以上的点，她有 350 个以上。"""
    icon = _patch(frame, 1694+dx, 975+dy, 68)
    high, low = icon.max(2), icon.min(2)
    color = high-low

    def ring(image, a, b):
        part = (_FAR >= a) & (_FAR < b)
        return np.bincount(_SECTOR[part], image[part], 16)/np.bincount(_SECTOR[part], minlength=16)
    glow = float(np.percentile(ring(high, 43, 50)-ring(high, 61, 67), 20))
    vivid = float(np.percentile(ring(color, 43, 50), 20))
    disc = low[_FAR < 30]
    drawn = np.count_nonzero(disc > 180) >= 260 or np.count_nonzero(disc > np.median(disc)+60) >= 300
    return bool(drawn and (glow >= 22 or glow >= 15 and vivid >= 40)), glow < 10 and vivid < 60


_EIGHTHS = [(_FAR[28:109, 28:109] < 27) & (_SECTOR[28:109, 28:109]//2 == k) for k in range(8)]


def any_skill(frame, dx, dy):
    """任何角色的 E 是否可放：图标亮白，圆盘边缘仍是暗的。返回 (可放, 确认不可放)。

    取最亮的 150 个点（约为图标笔画）的平均：可放 180 以上，冷却的灰图标一般不到 140，背景很亮时到过 174。
    灰姑娘大招期间整个画面偏红，亮着的图标只剩 141～179，改和旁边一直亮着的「E」键帽字比。
    背景里的一道光也会这么亮，但盖不住整个图标：把圆盘分成八块，取第三暗的一块。亮着时它是键帽字的
    1.29 倍以上、比圆盘边缘亮 58 以上；灰图标最接近的一张是 1.24 倍、亮 38。"""
    import cv2
    low = _patch(frame, 1805+dx, 882+dy, 40).min(2)
    far, soft = _FAR[28:109, 28:109], cv2.blur(low, (3, 3))
    edge = float(np.percentile(low[(far > 30) & (far < 36)], 75))
    light = float(np.sort(soft[far < 27])[-150:].mean())
    key = np.sort(_patch(frame, 1768+dx, 898+dy, 8).min(2), axis=None)
    letter, cap = float(key[-40:].mean()), float(key[len(key)//2])
    stroke = sorted(float(np.sort(soft[part])[-19:].mean()) for part in _EIGHTHS)[2]
    lit = light >= 180 or letter-cap >= 30 and stroke >= 1.15*letter and stroke-edge >= 50
    return lit and edge < 170, not lit and light <= 175


SINGLE = '允许无计时单目标（0/1）'
SINGLE_MARKS = ('single_active', 'single_active_alt', 'single_done', 'single_done_alt')
PARRY_MARKS = ('combat_parry_bright', 'combat_parry_dark')
PARRY_PARTS = ('combat_parry_icon', 'combat_parry_text')
DODGE_PARTS = ('combat_dodge_key', 'combat_dodge_text')
# 中央提示淡入时先以约 0.8 倍出现，数帧内放大到原尺寸（#76 录像逐帧测得）。按键与字样须在同一比例下命中。
PROMPT_SCALES = (1.0, .95, .9, .85, .8)


def _scaled(hit):
    return getattr(hit, 'scaled', False) is True


# 图标和键帽不透明，放到原尺寸后不受背景影响：真提示 0.90～0.97，没有提示的约 2800 张战斗和其他画面都低于 0.60。
# 字样半透明，火光和闪光里会掉到 0.1，只靠它会晚认几秒，所以图标到这个分就不再等字样。
PROMPT_SOLID = .90


def _center_prompt(hit, parts, key_box, text_box, key_threshold, text_threshold, alone):
    """中央按键在上、动作字样在下，水平居中对齐。图标没到 PROMPT_SOLID 时，任一部件单独出现都不算提示。

    只有声明 scaled 的 hit（frame_hit）才做多比例匹配、才单凭图标认；其他调用方仍要图标和字样都在。
    alone 为 False 时一律要图标和字样都在。
    """
    for scale in PROMPT_SCALES if _scaled(hit) else (1.0,):
        extra = {} if scale == 1.0 else {'scale': scale}
        key = hit(parts[0], *key_box, threshold=key_threshold, **extra)
        if not key:
            continue
        if alone and _scaled(hit) and scale == 1.0 and hit(parts[0], *key_box, threshold=PROMPT_SOLID):
            return True
        text = hit(parts[1], *text_box, threshold=text_threshold, **extra)
        if text and abs(key[0]-text[0]) <= 5 and 22 <= text[1]-key[1] <= 37:
            return True
    return False


def center_parry(hit, alone=True):
    # 仅匹配固定的鼠标右键图标和下方文字，避开两者之间的角色衣服或火光。
    # 战斗循环（frame_hit）：字样在火光和淡入中常只有 0.55～0.75，非提示画面录像最高约 0.34，
    # 故字样门槛取 0.60，图标仍须 0.90。原尺寸调用方保持修改前的区域和 0.75 门槛。
    text = ((940, 720, 981, 751), .60) if _scaled(hit) else ((940, 723, 981, 751), .75)
    if _center_prompt(hit, PARRY_PARTS, (947, 689, 973, 721), text[0], .90, text[1], alone):
        return True
    # 保留旧包中已确认的、同时包含图标和文字的亮底和暗底模板。
    return any(hit(name, 920, 668, 1001, 770, threshold=threshold)
               for name, threshold in zip(PARRY_MARKS, (.94, .88)))


def center_dodge(hit, alone=True):
    # 中央「Shift」键帽与下方「闪避」。常驻说明「闪避 [Shift]」在右侧 HUD、字样在键帽左侧，
    # 靠中央搜索区和「字样在下方」排除。居中出现「键帽在上、闪避在下」的其他界面（如教程）会被误认，未验证。
    # 非提示画面录像中键帽最高约 0.47、字样约 0.49。只在战斗循环（frame_hit）中启用。
    return _scaled(hit) and _center_prompt(hit, DODGE_PARTS, (922, 686, 998, 724), (936, 721, 985, 750), .80, .60, alone)


def frame_hit(frame, features):
    """run_combat 与回放共用的局部匹配。scale 仅供中央提示的淡入缩放，仍交给 OK 的 find_feature。"""
    from src.daily_flow.template_match import Feature, unique_hit

    def hit(name, x, y, r, b, threshold=.90, scale=1.0):
        feature = Feature('sp_auto_'+name, (x/1920, y/1080, r/1920, b/1080))
        if scale not in PROMPT_SCALES:
            return None
        return unique_hit(frame, features, feature, threshold, scale=scale)

    def score(name, x, y, r, b):
        """搜索区内最高匹配分。只供两种样式互相比较，不能单独当作命中。"""
        name = 'sp_auto_'+name
        if not features.check_size(frame) or not features.feature_exists(name):
            return None
        found = features.find_feature(frame, name, threshold=.01, x=x/1920, y=y/1080,
                                      to_x=r/1920, to_y=b/1080, limit=1)
        return float(found[0].confidence) if found else 0.
    hit.scaled = True
    hit.score = score
    return hit


def _timed_objective(frame, hit):
    # 字的背后正好是浅色柱子或灯时，整行文字对不上；前面的红底交叉剑不透明，不受背景影响。
    # 同一行的字在浅色天空前会加深描边。几种认法均须同时看到计时器。
    return (fight_icon.visible(frame)
            or hit('combat_objective', 54, 235, 275, 308, threshold=.67)
            or hit('combat_objective_light', 54, 235, 275, 308, threshold=.78))


def training_visible(frame, hit):
    """历练入口和战斗循环共享同一套限时目标条件。"""
    return bool(hit('combat_clock', 870, 140, 999, 214, threshold=.74)
                and _timed_objective(frame, hit)
                and hit('combat_e_key', 1740, 870, 1855, 928, threshold=.71))


# 目标行在泛红或过亮的背景上会低于正常门槛，字仍在原位（#168）。只在下列条件全部成立时，
# 才允许这一帧响应中央提示：刚完整确认过战斗、倒计时一直可见、同一 HUD 布局的 E 键和右侧常驻说明仍在、
# 目标行仍有较弱匹配、计数仍像 0/1 而不是 1/1。只读提示，不恢复普攻、锁敌和 Q/E。
# 数值取自 #76 录像逐帧测量，1/1 的泛红画面由录像帧改字合成，见 tasks/168-combat-page/HANDOFF.md。
BRIDGE_SECONDS = 1.5   # 距最近一次完整确认的上限。录像中最长需要约 1.37 秒，余量很小
DIM_OBJECTIVE = .60    # 目标行匹配分由正常的 0.78 放宽到 0.60；演出和结束后没有目标行的画面最高约 0.36
# 泛红时单看哪一种计数都分不开，须比较两者：0/1 至少 0.45，且比 1/1 高出 0.12。
# 10/10 中间也含有「0/1」字样，所以只在本场曾清楚读到 0/1 后，按目标行的实际位置比较；其他总数不衔接。
DIM_ACTIVE = .45
DIM_MARGIN = .12
# unique_hit 读不清时的两种报错。只为衔接而做的读取遇到它们时放弃衔接，不能让本来会继续的战斗停止。
UNREADABLE = ('视觉目标存在多个匹配', '无效视觉模板')


def _readable(read):
    """读不清时返回 None；其他错误照常抛出。"""
    try:
        return read()
    except RuntimeError as error:
        if str(error) not in UNREADABLE:
            raise
        return None


class Player:
    """逐帧判断是不是在战斗、有没有提示。玩法自己的规矩写在子类里，把实例交给 run_combat 的 player，公共循环不用改。"""
    place = ''  # 玩法名，只用在提示文字里
    quick = False  # 先认目标行的交叉剑，还在就不逐张比长条图；也不读 Q/E 图标
    frame_limit = None  # 两张画面隔得比这久就重新确认，不填按 PROMPT_STALE
    handoff = None  # 外层会复核的玩法改成 handoff(frame, task)：认出战后页面就返回说明，否则返回 None
    gave_up = ''  # 有 handoff 时，战斗画面一直没有恢复的说明

    def __init__(self, prompts=None, *, untimed=False):
        self.untimed = untimed  # 实时辅助：也接无倒计时的街头、剧情战斗
        # 只接受另行确认过的短时预警模板及其局部搜索区，不把常驻操作说明当成时机。
        self.prompts = {}
        for name, box in (prompts or {}).items():
            x, y, right, bottom = box
            if (name not in ('parry', 'dodge') or not all(type(n) is int for n in box)
                    or not (0 <= x < right <= 1920 and 0 <= y < bottom <= 1080)
                    or (right-x)*(bottom-y) > 256000):
                raise ValueError('战斗预警需指定已核实的局部区域')
            self.prompts[name] = tuple(box)
        self.reject = ''  # 最近一帧未确认战斗的原因，供回放和排查
        self.clock = False
        # 最近一次完整确认：(时间, 布局, 是否已有两次)。只供目标行短暂读不清时衔接。
        self.confirmed = None
        self.last_step = None
        self.bridging = False
        self.single = False  # 本场曾在目标行清楚时读到 0/1
        self.begun = False  # 本场曾同时看到倒计时和目标行的交叉剑
        self.prompted = None  # 上一眼完整确认且只有一种中央提示时的 (时间, 结果)

    def options(self, task):
        """这个玩法实际生效的开关。"""
        return getattr(task, 'config', {})

    def extra(self, name, frame, task, find):
        """玩法的补充识别：倒计时 clock、目标行 objective、E 键 e_key、闪避提示 dodge 没认出时再问一次，认得出就返回位置或 True。"""

    def _switches(self, task):
        """化解、闪避两项是否开启。"""
        return tuple(self.options(task).get(OPTIONAL[name]) is True for name in ('parry', 'dodge'))

    def _second_look(self, task, hit, now):
        """上一眼刚完整确认过战斗和一种中央提示：这一眼只核对两种提示，不重读整屏，好尽快响应。

        每次完整确认后只用一次；提示变了或没了就照常读整屏。和衔接的帧一样不读技能。"""
        last, self.prompted = self.prompted, None
        if not last or not 0 < now - last[0] <= SECOND_LOOK:
            return None
        state, (parry, dodge) = last[1], self._switches(task)
        seen = _readable(lambda: (bool(parry and center_parry(hit)), bool(dodge and center_dodge(hit))))
        if seen != (state['parry'], state['dodge']):
            return None
        return dict(state, ultimate_ready=False, skill_ready=False, ultimate_dim=False, skill_dim=False)

    def step(self, frame, task, hit, now=None):
        """now 为本帧时间，只有战斗循环和战斗回放提供；不提供时不衔接，每帧都须完整证据。"""
        self.reject, self.clock = '', False
        if now is None:
            return self._read(frame, task, hit, None)
        again = self._second_look(task, hit, now)
        if again:
            self.last_step, self.clock = now, again['timed']
            return again
        if self.last_step is not None and not 0 <= now - self.last_step <= PROMPT_STALE:
            self.confirmed = None  # 断帧期间战斗可能已结束
        self.last_step = now
        recent = self.confirmed if self.confirmed and now - self.confirmed[0] <= BRIDGE_SECONDS else None
        bridge = recent[1] if recent and recent[2] and self.single else None
        self.bridging = False
        try:
            state = self._read(frame, task, hit, bridge)
        except RuntimeError as error:
            if not self.bridging or str(error) not in UNREADABLE:
                raise
            state = self._read(frame, task, hit, None)  # 不衔接时目标行读不清即为未确认，不再读后面的项目
        if not self.clock:
            self.confirmed = None  # 倒计时消失：演出、结算、暂停菜单或战斗结束，须重新确认两次
        elif state['page'] == 'combat' and not state.get('bridged'):
            layout = state['layout']
            self.confirmed = now, layout, bool(recent and recent[1] == layout)
            self.single = self.single or bool(_readable(lambda: any(
                hit('combat_'+key, 200, 243, 291, 298, threshold=.89) for key in SINGLE_MARKS[:2])))
        if state['page'] == 'unknown':
            state['sighted'] = self._sighted(task, hit)
        elif state['page'] == 'combat' and state['parry'] != state['dodge'] and not state.get('bridged'):
            self.prompted = now, state
        return state

    @staticmethod
    def _dim_objective(hit):
        score = getattr(hit, 'score', None)
        line = score and _readable(
            lambda: hit('combat_objective_light', 54, 235, 275, 308, threshold=DIM_OBJECTIVE))
        if not line:
            return False
        # 计数紧跟在目标行后面，随 HUD 一起晃动。模板原位：目标行中心 (144, 270)，计数左上角 (218, 259)、44×24，
        # 两张 0/1 模板分别偏右 3 像素和 0 像素。10/10 里的「0/1」至少偏右一个数字，落在区域外。
        x, y = 218+line[0]-144, 259+line[1]-270
        marks = [score('combat_'+key, x-2, y-2, x+49, y+26) for key in SINGLE_MARKS]
        if None in marks:
            return False
        active, done = max(marks[:2]), max(marks[2:])
        return active >= DIM_ACTIVE and active - done >= DIM_MARGIN

    def _sighted(self, task, hit):
        """页面未确认时仍看得到的中央提示。只用来认出已响应的同一提示还在，不能作为响应依据。"""
        parry, dodge = self._switches(task)
        return _readable(lambda: tuple(flag for flag, on, read in (
            ('parry', parry, center_parry), ('dodge', dodge, center_dodge)) if on and read(hit))) or ()

    def _read(self, frame, task, hit, bridge):
        """bridge：允许衔接时为已确认的布局，否则为 None。"""
        base = dict(page='unknown', label='未确认限时战斗', ultimate_ready=False,
                    skill_ready=False, parry=False, dodge=False)

        def unknown(reason):
            self.reject = reason
            return dict(base)

        if (frame is None or len(frame.shape) != 3 or frame.shape[:2] != (1080, 1920)
                or frame.shape[2] < 3):
            return unknown('画面尺寸')

        def find(name, x, y, r, b, threshold):
            return hit('combat_'+name, x, y, r, b, threshold=threshold)

        # Optional local proof; this bundle does not invent these assets.
        for key, label in (('settlement', '已识别结算'), ('error', '已识别异常页'),
                           ('cinematic', '已识别技能演出')):
            if find(key, 700, 120, 1220, 600, .95):
                return dict(base, page=key, label=label)

        # 先认目标行的交叉剑：图标还在就是没打完，不必再逐张比对完成标记和目标文字。
        # 那几张长条图在非 1080p 客户区要按多种比例各比一遍，4K 实测占每帧识别时间的一半以上。
        fighting = (self.untimed or self.quick) and fight_icon.visible(frame)
        # Matched locally against a verified completion mark, not generic HUD text.
        # 打完时倒计时先消失，还在就不必比：4K 下这几张长条图占历练每帧识别时间的三分之一以上。
        if (not fighting and not find('clock', 870, 140, 999, 214, .74)
                and any(find(key, 54, 235, 395, 308, .97) for key in DONE_MARKS)):
            return dict(base, page='settlement', label='已识别目标完成')

        if fighting and self.untimed and fight_icon.cleared(frame):
            return dict(base, page='cleared', label='敌人已全部击败')

        # 单目标仅接受已观察到的完整标题和数字；不能从常驻按键提示推断正在战斗。
        timed = self.clock = bool(find('clock', 870, 140, 999, 214, .74) or self.extra('clock', frame, task, find))
        self.begun = self.begun or timed and fighting
        bridged = False
        if timed:
            if not (fighting or _timed_objective(frame, hit)  # 对决强敌：有倒计时，目标行仍是「击败所有敌人」
                    or find('boss', 54, 235, 275, 308, .80)
                    or self.extra('objective', frame, task, find)):
                bridged = self.bridging = bridge is not None and self._dim_objective(hit)
                if not bridged:
                    return unknown('目标行')
        elif fighting and self.untimed:
            pass  # 目标行是「击败敌人」。下面仍须核对 E 键布局和右侧战斗按键，大世界里两样都没有
        else:
            if self.options(task).get(SINGLE) is not True:
                return unknown('倒计时')
            def count_mark(keys):
                return any(find(k, 200, 243, 291, 298, .89) for k in keys)
            if count_mark(SINGLE_MARKS[2:]):
                return dict(base, page='settlement', label='单目标已完成，停止战斗')
            # 计数模板带着背景，4K、2K 下只有约四分之一的画面对得上；先直接读左右两个数字。
            if not fight_icon.single(frame) and not (
                    find('objective', 54, 235, 275, 308, .67) and count_mark(SINGLE_MARKS[:2])):
                return unknown('单目标')
        key = find('e_key', 1740, 870, 1855, 928, .71) or self.extra('e_key', frame, task, find)
        if not key:
            return unknown('E 键')
        dx, dy = key[0]-1768, key[1]-897
        if min(abs(dx), abs(dx-60)) > 8 or abs(dy) > 5:
            return unknown('E 键位置')
        layout = 0 if abs(dx) <= 8 else 60
        if bridged and layout != bridge:
            return unknown('目标行，布局已变')

        def right(name, box, threshold):
            x, y, r, b = box
            return find(name, x+dx, y+dy, min(1920, r+dx), b+dy, threshold)

        # 同步平移的两种 HUD 布局。右侧说明只能证明所处场景。
        lock_hint = right('lock_hint', (1780, 528, 1859, 571), .76)
        # 各入口先用同一套随包识别，两种提示都核对，同时命中按矛盾处理。
        parry_on, dodge_on = self._switches(task)
        center = parry_on and center_parry(hit, not bridged)
        center_shift = dodge_on and center_dodge(hit, not bridged)
        if dodge_on and not (bridged or center or center_shift or 'dodge' in self.prompts):
            # 随包模板未命中且没有本地预警模板时，再用玩法自己的补充，往往较慢。
            center_shift = bool(self.extra('dodge', frame, task, find))
        # 衔接时中央提示本身不能证明仍在战斗，须另有右侧常驻说明。
        prompted = center or center_shift
        if not (prompted and not bridged or right('shift', (1767, 614, 1856, 655), .67)
                or right('shift_key', (1789, 608, 1860, 660), .80)
                or right('guard_hint', (1780, 568, 1859, 616), .73)
                or lock_hint):
            return unknown('右侧说明')
        if bridged and not prompted:
            return unknown('目标行')
        parry, dodge = (bool(name in self.prompts and find(name+'_prompt', *self.prompts[name], .94))
                         for name in ('parry', 'dodge'))
        # 简化模式时缓：必须是居中鼠标右键图案和「化解」，或居中 Shift 键帽和「闪避」。背景闪光不参与判断。
        parry |= center
        dodge |= center_shift
        if parry and dodge:
            return unknown('两种提示同时出现')
        state = dict(page='combat', label='限时战斗' if timed else '无倒计时战斗' if self.untimed else '单目标战斗', timed=timed,
                     layout=layout, lock_hint=bool(lock_hint),
                     parry=parry, dodge=dodge)
        if self.options(task).get(FINISH) is True and not bridged:
            state['finish'] = finisher.find(frame) is not None
        if bridged:
            state['bridged'] = True
        # 用不着技能时保留 E 键布局核验，跳过每帧手动技能亮暗检测。衔接的帧同样不读技能。
        if self.quick or bridged:
            return dict(state, ultimate_ready=False, skill_ready=False,
                        ultimate_dim=False, skill_dim=False)
        if self.untimed:  # 实时辅助：玩家可能用任何角色
            ultimate, ultimate_dim = any_ultimate(frame, dx, dy)
            skill, skill_dim = any_skill(frame, dx, dy)
            return dict(state, ultimate_ready=ultimate, skill_ready=skill,
                        ultimate_dim=ultimate_dim, skill_dim=skill_dim, recast=True)
        e = right('e_lit', (1775, 834, 1844, 909), .77)
        lit = frame[845+dy:899+dy, 1781+dx:1835+dx, :3].min(axis=2) > 180
        white = np.count_nonzero(lit)
        skill = bool(e and white > 220)
        # 图标漏检不等于冷却。较低阈值只用于交叉确认暗态，不能触发输入。
        skill_dim = bool(white <= 160 and (e or right('e_lit', (1775, 834, 1844, 909), .62)))
        alternate = right('q_alt', (1656, 922, 1738, 1019), .76)
        ultimate = bool(not alternate and _ultimate_lit(frame, dx, dy)
                        and right('q_key', (1639, 951, 1683, 1003), .76)
                        and right('q_lit', (1656, 922, 1738, 1019), .84))
        return dict(state, ultimate_ready=ultimate, skill_ready=skill,
                    skill_dim=skill_dim, ultimate_dim=bool(alternate))


ATTACK = '左键长按普攻'
MODE_WAIT = 3.  # 实时辅助开打这么久还没看到「简化模式」就提醒一次，不停手
CLEARED_LOST = 1.5  # 数字已显示全部击败，图标又消失这么久就算打完，不必等满大招演出的时间
LOCK_ONCE = '开场按一次中键锁敌（请从未锁定开始）'
OPTIONAL = {'parry': '右键格挡（时缓中央化解提示）', 'dodge': 'Shift 闪避（时缓中央闪避提示）'}
# 选项名是已保存配置的键。闪避旧名带过时的「需本地预警模板」，按 #142 改名，任务入口加载时迁移旧值。
RENAMED = {'Shift 闪避（需本地预警模板）': OPTIONAL['dodge']}
PARRY_DESCRIPTION = '看到时缓中央的化解提示后按一次右键。'
DODGE_DESCRIPTION = '看到时缓中央的 Shift 和闪避提示后按一次 Shift。'
PROMPT_TIP = '识别模板随包提供。同一提示只响应一次，格挡与闪避提示同时出现时都不响应。结果未核验。'
FINISH = '红圈 F 追击'
FINISH_GAP = 1.  # 按过一次后至少隔这么久才再按
# 各任务设置页共用的一行说明和悬停提示。
DESCRIPTIONS = {
    ATTACK: '无提示时长按左键。',
    OPTIONAL['parry']: PARRY_DESCRIPTION,
    OPTIONAL['dodge']: DODGE_DESCRIPTION,
    FINISH: '敌人身上出现红圈 F 时按一次 F。',
    '大招 Q': '默认交给游戏处理。',
    '技能 E': '默认交给游戏处理。',
}
TIPS = {
    OPTIONAL['parry']: PROMPT_TIP,
    OPTIONAL['dodge']: PROMPT_TIP + '另有本地预警模板时任一命中即响应。',
    FINISH: '敌人被打崩后出现的追击提示，连续两帧看到才按，让位于格挡和闪避。不核验追击结果。',
    LOCK_ONCE: '开场按一次中键锁敌。',
    SINGLE: '开启后也接管 0/1 单目标战斗，需要单目标模板齐全。',
    '大招 Q': '识别到大招亮起时按一次 Q，不核验释放结果。',
    '技能 E': '识别到技能亮起时按一次 E，不核验释放结果。',
}
KEYS = {'lock': ('middle', .05), 'finish': ('f', .05), 'parry': ('right', .045), 'dodge': ('shift', .045), 'ultimate_ready': ('q', .05),
        'skill_ready': ('e', .05), 'attack': ('left', .10)}


def prompt_regions(features, config):
    regions = {}
    for name, option in OPTIONAL.items():
        key = 'sp_auto_combat_'+name+'_prompt'
        if config.get(option) is not True:
            continue
        if name == 'parry' and any(all(features.feature_exists('sp_auto_'+k) for k in group)
                                   for group in (PARRY_PARTS, PARRY_MARKS)):
            continue
        # 随包闪避模板齐全时不再要求本地模板；用户自备的本地模板仍会加入，两者任一命中即可。
        if (name == 'dodge' and not features.feature_exists(key)
                and all(features.feature_exists('sp_auto_'+k) for k in DODGE_PARTS)):
            continue
        if not features.feature_exists(key):
            raise RuntimeError('缺少已核验的预警模板：'+key)
        mark = features.feature_dict[key]
        x, y = round(mark.x), round(mark.y)
        if mark.width < 12 or mark.height < 12:
            raise RuntimeError('战斗预警模板过小')
        regions[name] = (max(0, x-18), max(0, y-18),
                         min(1920, x+round(mark.width)+18), min(1080, y+round(mark.height)+18))
    return regions


# 化解/闪避提示时序。均为 AI 默认值，真实可格挡时间窗待录像或实机核对。
PROMPT_PAIR = .15   # 中间漏检过时，两次看到同一提示的最大间隔；单帧闪光不触发。相邻两眼都看到则不受此限
PROMPT_CLEAR = .10  # 已响应的提示至少连续消失两帧且达到该时长，才恢复普攻
# 恢复普攻后，同类提示在该时长内重现仍算同一段，只松键不重复响应；另一类提示不受限制。
# #76 录像中段内漏检最长两帧（约 67 毫秒），实机取帧其间至多漏两次，前后两次识别相隔不到 0.2 秒；
# 相邻同类提示最短间隔约 0.57 秒。#39 约定相隔 0.2 秒再现算新提示，故取略低于 0.2 秒。
PROMPT_REARM = .195
# 恢复普攻后重现的同类提示持续满该时长，不再当作闪烁，按新提示补响应一次。录像中漏检两帧后原提示最多再留 0.30 秒。
PROMPT_RENEW = .40
PROMPT_STALE = .50  # 超过该时长未见提示（如断帧、演出），旧段落作废


class Decision:
    """每个确认过的亮起状态仅触发一次。过场丢失 HUD 不视作技能重新就绪。"""
    def __init__(self):
        self.previous = None
        self.consumed = {}
        self.locked_until = {}
        self.until = 0
        self.finish_after = 0
        self.opening = True
        # 提示 -> [最近看到的时间, 本段是否已派发, 已响应后连续消失的帧数, 是否已确认消失, 恢复普攻后重现的起点]
        self.prompts = {}
        self.segments = dict.fromkeys(OPTIONAL, 0)  # 各类提示看到的段数，仅供统计
        self.sighted = {}  # 提示 -> 最近看到的时间，仅供统计；未确认的证据作废后仍保留，避免逐帧交替时重复计段

    def attempted(self, flag, now):
        if flag in SkillEvidence.FLAGS:
            self.locked_until[flag] = now + RECEIPT_WINDOW

    def not_sent(self, action):
        """遮挡使这次按键没有发出：开场锁敌和 Q/E 恢复为未派发。提示由 PROMPT_STALE 作废，无需处理。"""
        if action == 'lock':
            self.opening = True
        self.consumed.pop(action, None)

    def interrupt(self, now=None, sighted=()):
        """sighted：页面未确认、但画面中仍看得到的提示。"""
        self.previous = None
        # 中断不能作为连续暗态的证据，也不能解除已派发技能的锁定。
        self.consumed = dict.fromkeys(self.consumed, 0)
        # 未确认的单次提示不跨越中断配对；已响应的段落保留，交由超时作废；
        # 中断前已在战斗画面中确认消失的，仍按原来的时限作废。只漏检几帧、尚未确认的从头计，
        # 看不到画面的时间不能补足 PROMPT_CLEAR。
        self.prompts = {k: [seen, True, 0, ended, back]
                        for k, (seen, answered, _, ended, back) in self.prompts.items() if answered}
        # 已响应的提示一直看得到就仍是同一段：续记时间，但不在这类画面上响应，也不为没响应过的提示留证据。
        for flag in sighted:
            if self._current(flag, now):
                self._prompt(flag, {flag: True}, now, True)

    def _current(self, flag, now):
        """未作废的记录。"""
        record = self.prompts.get(flag)
        if record and (now - record[0] > PROMPT_STALE
                       or record[3] and now - record[0] >= PROMPT_REARM):
            del self.prompts[flag]
            record = None
        return record

    def _prompt(self, flag, state, now, first, paired=False):
        """返回 'fire'、'hold'（暂停其他动作等待确认或消失）或 None。first：中断或布局切换后的首帧，不派发。

        paired：紧挨着的上一眼也看到了这个提示，中间没有断帧。"""
        record = self._current(flag, now)
        sighted = self.sighted.get(flag, float('-inf'))
        if state[flag]:
            self.sighted[flag] = now
        if state[flag]:
            if record and record[1]:
                gap, back = now - record[0], record[4]
                if record[3] or back is not None and gap > PROMPT_PAIR:
                    back = now  # 重现，或重现后又断开：重新计时
                renew = not first and back is not None and now - back >= PROMPT_RENEW
                self.segments[flag] += renew
                self.prompts[flag] = [now, True, 0, False, None if renew else back]
                return 'fire' if renew else 'hold'
            if record and (paired or now - record[0] <= PROMPT_PAIR):
                self.prompts[flag] = [now, True, 0, False, None]
                return 'fire'
            self.segments[flag] += record is None and now - sighted >= PROMPT_REARM
            self.prompts[flag] = [now, False, 0, False, None]
            return 'hold'
        if not record:
            return None
        if not record[1]:
            if now - record[0] <= PROMPT_PAIR:
                return 'hold'
            del self.prompts[flag]
            return None
        if state.get('bridged'):
            return 'hold'  # 目标行没读清，不是完整确认的战斗画面，不能用来确认另一类提示已消失
        record[2] += 1
        # 只有此处（确认的战斗画面中看不到提示）能确认消失。恢复普攻后仍保留记录，
        # 到 PROMPT_REARM 才作废，其间重现按同一段处理。
        record[3] = record[3] or record[2] >= 2 and now - record[0] >= PROMPT_CLEAR
        return None if record[3] else 'hold'

    def next_action(self, state, config, now):
        if state['page'] != 'combat' or all(state.get(k) for k in OPTIONAL):
            # 化解与闪避同时出现属于矛盾画面，不能作为任一提示的证据。
            self.interrupt(now, state.get('sighted', ()))
            return None
        previous, self.previous = self.previous, state
        changed = previous and any(state.get(k) != previous.get(k) for k in ('layout', 'timed'))
        if changed:
            # 旧布局的未确认提示不拼到新布局；本帧作为新布局的首个样本，下一帧一致才响应。
            # 已派发的同段提示保留，避免切换后重复响应。
            self.consumed = dict.fromkeys(self.consumed, 0)
            self.prompts = {k: v for k, v in self.prompts.items() if v[1]}
        for flag in () if changed else tuple(self.consumed):
            dim = state.get(flag.replace('_ready', '_dim')) is True
            if (state.get('recast') and state[flag]
                    and now >= self.locked_until.get(flag, now)+RECAST_AFTER-RECEIPT_WINDOW):
                del self.consumed[flag]  # 放完仍亮着：能连放，或上次没放出来
                continue
            if state[flag] or not dim or now < self.locked_until.get(flag, 0):
                self.consumed[flag] = 0
                continue
            self.consumed[flag] += 1
            if self.consumed[flag] >= 3:
                del self.consumed[flag]
        # 提示每帧都要记录，按 OPTIONAL 顺序优先化解；关闭的选项不留证据。
        # 两种提示同帧出现已在上面按矛盾处理，故一帧至多派发一种。
        # 相邻帧交替出现两种提示也属矛盾：看到一种时，另一种尚未确认的证据作废。已派发的段落不受影响。
        for flag, other in (('parry', 'dodge'), ('dodge', 'parry')):
            record = self.prompts.get(flag)
            if state.get(other) and record and not record[1]:
                del self.prompts[flag]
        fire, hold = None, False
        for flag, option in OPTIONAL.items():
            if config.get(option) is not True:
                self.prompts.pop(flag, None)
                continue
            result = self._prompt(flag, state, now, changed or not previous,
                                  bool(previous and not changed and previous.get(flag)))
            if result == 'fire':
                fire = flag
            hold |= result is not None
        if fire:
            # 另一类提示连续两帧确认并响应，说明这一类已至少漏检两帧，算结束；再出现就是新提示。
            for flag in OPTIONAL:
                if flag != fire and flag in self.prompts:
                    del self.prompts[flag]
                    self.sighted.pop(flag, None)
        if changed or not previous:
            return None
        # 常驻提示不能证明玩家尚未锁定。只响应用户显式要求的单次开场动作。
        if self.opening:
            self.opening = False
            if (config.get(LOCK_ONCE) is True and state.get('lock_hint') and previous.get('lock_hint')
                    and not hold and not any(state[k] for k in OPTIONAL)):
                self.until = now + .16
                return 'lock'
        if fire:
            self.until = now + .16
            return fire
        if hold:
            # 提示待确认或尚未确认消失：普攻和技能都让位，run_combat 会先松开左键。
            return None
        if config.get(FINISH) is True and state.get('finish') and now >= self.finish_after:
            if not previous.get('finish') or now < self.until:
                return None
            self.finish_after, self.until = now+FINISH_GAP, now+.16
            return 'finish'
        for flag, option in (('ultimate_ready', '大招 Q'), ('skill_ready', '技能 E')):
            if config.get(option) is not True or not state[flag]:
                continue
            if flag in self.consumed:
                continue
            if not previous[flag] or now < self.until:
                return None
            self.consumed[flag] = 0
            self.attempted(flag, now)
            self.until = now + (.40 if flag == 'ultimate_ready' else .16)
            return flag
        if config.get(ATTACK) is True and now >= self.until:
            return 'attack'
        return None


class SkillEvidence:
    """Dispatch and receipt are different. No release proof exists in this bundle."""
    FLAGS = {'ultimate_ready': '大招 Q', 'skill_ready': '技能 E'}

    def __init__(self):
        self.pending = {}
        self.attempts = dict.fromkeys(self.FLAGS, 0)
        self.unknown = dict.fromkeys(self.FLAGS, 0)

    def attempted(self, flag, now):
        if flag not in self.FLAGS:
            return
        if flag in self.pending:
            raise RuntimeError('同一技能仍在等待回执，未重复提交')
        self.attempts[flag] += 1
        self.pending[flag] = now

    def close(self, flag):
        if flag in self.pending:
            del self.pending[flag]
            self.unknown[flag] += 1

    def observe(self, state, now):
        for flag, started in tuple(self.pending.items()):
            if state['page'] != 'combat' or now-started >= RECEIPT_WINDOW:
                self.close(flag)

    def finish(self):
        for flag in tuple(self.pending):
            self.close(flag)

    def report(self):
        return '；'.join(f'{label}：尝试{self.attempts[flag]}，回执不明{self.unknown[flag]}，'
                         f'待核{int(flag in self.pending)}'
                         for flag, label in self.FLAGS.items())


class CursorCovered(WindowTemporarilyBlocked):
    """光标处被其他窗口遮挡，尚未按下或已松开。只有它进入战斗内的有限复核，失焦仍直接停止。"""


def _cursor_covered(native):
    # 子会话由自身检查光标处窗口，不在宿主侧读取。
    if getattr(native, 'is_child_session', False):
        return False
    import win32gui
    pos = win32gui.GetCursorPos()
    x, y = win32gui.ScreenToClient(native.target, pos)
    return (0 <= x < native.size[0] and 0 <= y < native.size[1]
            and win32gui.WindowFromPoint(pos) != native.target)


def _check_manual_skills(guard=None):
    import win32api
    from time import monotonic, sleep
    # 实时辅助：玩家碰一下 Q/E 不停手，等松开再继续；按住不放时由 guard 判定为接管。
    end = monotonic() + getattr(guard, '__dict__', {}).get('tap_grace', 0)
    while any(win32api.GetAsyncKeyState(k) & 0x8000 for k in (69, 81)):
        if monotonic() < end:
            guard()
            sleep(.02)
            continue
        raise RuntimeError('检测到手动技能按键，停止战斗任务')


def _controller(native, guard, on_attempt=None):
    # OK 的 _key_controller('left') 表示键盘左方向，左右鼠标复用其鼠标映射。
    # The child-session adapter performs foreground, cursor and manual-key checks
    # inside the child session; host Win32 helpers must not be called for it.
    guard()
    native.point = None
    if hasattr(native, '_wait_keys_clear'):
        native._wait_keys_clear(guard)
    else:
        native.clickable()
    if getattr(native, 'is_child_session', False):
        def child_controller(button):
            pair = native._key_controller(button)
            guard()
            if on_attempt:
                on_attempt()
            return pair
        native.manual_keys_pressed()
        return child_controller
    import win32gui
    _check_manual_skills(guard)
    def controller(button):
        if button not in ('left', 'right', 'middle'):
            if _cursor_covered(native):
                raise CursorCovered('鼠标所在位置被其他窗口遮挡')
            pair = native._key_controller(button)
        else:
            from pynput import mouse
            import time
            pair = mouse.Controller(), native.get_mouse_button(button)
            for attempt in range(4):
                pos = win32gui.GetCursorPos()
                x, y = win32gui.ScreenToClient(native.target, pos)
                in_client = 0 <= x < native.size[0] and 0 <= y < native.size[1]
                if in_client:
                    if win32gui.WindowFromPoint(pos) != native.target:
                        raise CursorCovered('鼠标所在位置被其他窗口遮挡')
                    break
                if attempt < 3 and hasattr(native, 'move'):
                    cx, cy = native.size[0] // 2, native.size[1] // 2
                    center = win32gui.ClientToScreen(native.target, (cx, cy))
                    get_abs = getattr(getattr(native, 'capture', None), 'get_abs_cords', None)
                    if ((get_abs is None or tuple(get_abs(cx, cy)) == center)
                            and win32gui.WindowFromPoint(center) == native.target):
                        native.point = None
                        native.move(cx, cy)
                        time.sleep(.2)
                        guard()
                        continue
                raise RuntimeError('鼠标不在游戏客户区，停止战斗任务')
        guard()
        if on_attempt:
            on_attempt()
        return pair

    # 普攻按住期间不再经过上面的按下检查，由 AttackHold 逐帧复查。
    controller.cursor_covered = lambda: _cursor_covered(native)
    return controller


class Attack(NamedTuple):
    """轮到普攻时，调用方指定的按键。长按和左键普攻共用同一个松键计时器。"""
    key: str
    label: str
    hold: float = 0  # 按住：没有新画面时最多再按这么多秒；0 表示按一下


def send_action(native, flag, guard, *, on_attempt=None):
    from src.daily_flow.key_runtime import hold_keys
    key, seconds = (flag.key, .05) if isinstance(flag, Attack) else KEYS[flag]
    hold_keys(_controller(native, guard, on_attempt), (key,), seconds, guard)


class AttackHold:
    """仅在新帧持续确认普攻时延长按住时间。失去新帧时由独立计时器松键。"""
    def __init__(self, timer_factory=Timer):
        self.timer_factory = timer_factory
        self.lock = Lock()
        self.release_call = None
        self.timer = None
        self.error = None
        self.starting = False
        self.restart_at = 0
        self.renew_until = 0
        self.cursor_covered = None
        self.button = 'left'
        self.seconds = KEYS['attack'][1]

    def start(self, native, guard):
        from time import monotonic
        guard()
        with self.lock:
            if self.error:
                raise RuntimeError('普攻释放失败，停止战斗任务') from self.error
            if self.starting or monotonic() < self.restart_at:
                return False
            if self.release_call is not None:
                if self.cursor_covered is not None and self.cursor_covered():
                    self._release_locked()
                    raise CursorCovered('普攻时鼠标所在位置被其他窗口遮挡')
                self.renew_until = monotonic() + self.seconds
                return False
            self.renew_until = 0
            controller = _controller(native, guard)
            device, code = controller(self.button)
            self.cursor_covered = getattr(controller, 'cursor_covered', None)
            release = lambda: device.release(code)
            expired = Event()
            def expire():
                expired.set()
                with self.lock:
                    if self.release_call is not release:
                        return
                    remaining = self.renew_until - monotonic()
                    if remaining > 0 and not self.starting:
                        try:
                            follow = self.timer_factory(remaining, expire, args=())
                            follow.daemon = True
                            self.timer = follow
                            follow.start()
                            return
                        except Exception as error:
                            self.error = error
                    self._release_locked(release)
            timer = self.timer_factory(self.seconds, expire, args=())
            timer.daemon = True
            self.timer = timer
            self.starting = True
        dispatched = completed = False
        try:
            timer.start()
            guard()
            with self.lock:
                if expired.is_set() or self.timer is not timer:
                    return False
                self.release_call = release
                dispatched = True
            # 后端可能阻塞。不要持锁调用，否则计时线程也无法尝试松键。
            device.press(code)
            completed = True
            return True
        finally:
            with self.lock:
                self.starting = False
                if not dispatched:
                    if self.timer is timer:
                        self.timer = None
                        timer.cancel()
                elif not completed or self.release_call is None:
                    # 若按下调用晚于计时器的松键返回，需在调用结束后再次确保松键。
                    self.release_call = release
                    self._release_locked(release)

    def _release_locked(self, expected=None):
        from time import monotonic
        if self.release_call is None or (expected is not None and expected is not self.release_call):
            return
        release = self.release_call
        timer, self.timer = self.timer, None
        try:
            release()
        except Exception as error:
            self.error = error
        else:
            self.release_call = None
            self.restart_at = monotonic() + .035
        finally:
            if timer is not None:
                timer.cancel()

    def stop(self):
        with self.lock:
            if self.starting and self.release_call is None:
                self.timer = None
            self._release_locked()
            if self.release_call is not None:
                # Retry only the same owned release, never another press.
                self._release_locked()
        self.check()

    def check(self):
        with self.lock:
            if self.error:
                raise RuntimeError('普攻释放失败，停止战斗任务') from self.error


def run_combat(task, native, lease, journal, *, player=None, allow_manual_skills=True,
               lost_after=None, untimed=False, person=None, choose_attack=None, watch=None,
               wait_reason=None, resume_wait=6, on_mode=None):
    """只打眼前这一场，不操作战后页面。player：玩法自己的 Player 子类实例，不传就是普通的单场战斗。

    untimed 也接无倒计时战斗。开战前等 45 秒，开战后等 resume_wait 秒；lost_after 同时指定两段时长。
    开战后画面不明时，wait_reason(hit) 返回等候理由就从当前帧重新计时，仍不出招。
    只有轮到普攻时才调用 choose_attack(frame, state, now)，返回 Attack 或 None（停手）。
    watch(state, now) 每张画面认完后调用，state['frame'] 为本帧，只供读取，不影响出招。
    on_mode(simple, timed) 只在简化模式判断有变化时通知。"""
    from time import monotonic
    from src.daily_flow.key_runtime import check_key_runtime
    from src.daily_flow.frame_gate import FrameGate
    gate, decision, evidence = FrameGate(), Decision(), SkillEvidence()
    features = task.executor.feature_set
    rules = player or Player  # 普通战斗的 Player 等第一张画面到了、识别图备好再建
    handoff, frame_limit = rules.handoff, rules.frame_limit or PROMPT_STALE
    deadline = monotonic() + min(900, max(10, int(task.config['总超时（秒）'])))
    last_pair = last_seen = last_clock = monotonic()
    stale_frames = capture_gaps = slow_frames = 0
    last_frame, last_spacing = None, 0
    next_handoff_check = 0
    entered = False
    first_mode = None
    total = 0
    parries = dodges = finishes = 0
    shown_prompts = dict(decision.segments)
    attacks = held_frames = 0
    lost = False
    cleared = 0
    full = None  # 倒计时消失后，上一帧读到的「10/10」
    fight_began = mode_note = None
    slow_shown = qte_turn = False

    def guard():
        exit_policy = getattr(task, 'check_exit_policy', None)
        if exit_policy is not None:
            exit_policy()
        lease.assert_valid()
        check_key_runtime(task)
        if person is not None and person.acting():
            raise RuntimeError('检测到手动操作键盘或鼠标')
        if monotonic() >= deadline:
            raise RuntimeError('限时战斗任务达到总超时')
        native.check()

    guard.tap_grace = .6 if person is not None else 0

    def cover_sleep(seconds):
        # 等待期间本程序没有按住任何键。逐段检查，急停、手动接管和窗口变化不必等满 2 秒。
        end = monotonic() + seconds
        native.point = None
        if hasattr(native, '_wait_keys_clear'):
            # 刚松开的普攻可能稍后才在系统中显示为松开，只宽限约 0.25 秒；仍有键按下即为手动接管。
            native._wait_keys_clear(guard, retries=3)
        while True:
            guard()
            native.clickable()
            if not getattr(native, 'is_child_session', False):
                _check_manual_skills(guard)
            left = end - monotonic()
            if left <= 0:
                return
            task.sleep(min(.05, left))

    # 与咖啡、红藤共用的有限复核：每 2 秒看一次新画面，最多 3 次。
    cover_retry = WindowRetry(SimpleNamespace(info_set=task.info_set, sleep=cover_sleep))

    def wait_cover(error):
        # 战斗进度和提示记录都保留，旧画面不再作证据：恢复后两帧确认才再按键，按键前仍会检查遮挡，
        # 仍被遮挡就再等一次。总超时照常计时，画面丢失不计等待时间。
        nonlocal last_pair, last_seen, last_clock, last_frame
        attack_hold.stop()
        decision.interrupt()
        began = monotonic()
        cover_retry.pause(error)
        waited = monotonic() - began
        last_pair, last_seen, last_clock = last_pair+waited, last_seen+waited, last_clock+waited
        last_frame = None  # 主动等待不是取帧变慢：恢复后首帧间隔记 0，从头测量

    attack_hold = AttackHold()
    previous_frame = None
    last_report = None
    # OK 每比对一次模板就通知界面画框，一帧几十次，会和识别抢时间；打完恢复
    features._draw_boxes_enabled = lambda: False
    try:
        while True:
            guard()
            attack_hold.check()
            raw = task.next_frame()
            recognition_start = monotonic()
            if raw is not None and raw is previous_frame:
                raise RuntimeError('重复的画面对象，停止输入')
            previous_frame = raw
            frame = gate.accept(raw, task.executor, client_size=native.size)
            guard()
            if (frame.shape[:2] != (1080, 1920) or not supported_size(native.size)
                    or task.executor.method.hwnd_window is not native.hwnd_window
                    or native.hwnd_window.hwnd != native.target):
                raise RuntimeError('战斗窗口或客户区发生变化')
            if player is None:
                if not features.check_size(frame) or not all(features.feature_exists('sp_auto_'+k) for k in NEEDS):
                    raise RuntimeError('缺少本地限时战斗模板')
                if task.config.get(SINGLE) is True and not all(
                        features.feature_exists('sp_auto_combat_'+k) for k in SINGLE_MARKS):
                    raise RuntimeError('单目标战斗模板不完整')
                player = Player(prompt_regions(features, task.config), untimed=untimed)

            qte_turn = untimed and not qte_turn  # 隔一帧找一次，把时间留给格挡和闪避
            spot = qte.find(frame) if qte_turn else None
            if spot:
                attack_hold.stop()
                decision.interrupt()
                note = qte.play(task, native, lambda: gate.accept(task.next_frame(), task.executor,
                                                                  client_size=native.size), guard, spot)
                if note:
                    task.info_set('状态', note)
                if note == qte.GIVE_UP:  # 交给玩家，由外层等圆盘消失
                    return note
                last_seen, last_frame = monotonic(), None
                continue

            hit = frame_hit(frame, features)

            state = player.step(frame, task, hit, recognition_start)
            guard()
            now = monotonic()
            spacing = now - last_frame if last_frame is not None else 0
            last_frame = now
            slow_frames = slow_frames + 1 if state['page'] == 'combat' and spacing > PROMPT_PAIR else 0
            if slow_frames == SLOW_FRAMES and not slow_shown:
                slow_shown = True
                task.info_set('取帧过慢', f'两帧相隔约 {spacing:.2f} 秒，格挡和闪避会偏慢；' + (
                    f'超过 {frame_limit} 秒时{rules.place}不出招' if handoff else '普攻会断续'))
            if handoff and state['page'] == 'combat' and now - recognition_start > frame_limit:
                # OCR 冷启动或阻塞期间画面已过期。松键，重新等待相邻新帧。
                attack_hold.stop()
                decision.interrupt()
                stale_frames += 1
                if stale_frames == 1:
                    task.info_set(rules.place+'战斗识别耗时', f'{now-recognition_start:.3f} 秒，已松键等待新帧')
                if now - last_pair > HUD_SECONDS:
                    return rules.gave_up
                task.sleep(.02)
                continue
            evidence.observe(state, now)
            # 倒计时消失后，目标行还会留约 2 秒。连续两帧读到同样的「10/10」才算打完；
            # 演出、「9/10」和读不出时照旧等待。外层会复核的玩法和实时辅助各有自己的收尾判断。
            counted, full = full, None
            if entered and state['page'] == 'unknown' and not (player.clock or handoff or untimed):
                full = fight_icon.full(frame, task)
                if full and full == counted:
                    state = dict(state, page='settlement', label='已识别目标完成')
            if watch is not None:
                watch(dict(state, frame=frame), now)
            if state['page'] in ('settlement', 'error'):
                return state['label'] + '，已停止单场任务'
            options = player.options(task)
            if not allow_manual_skills:
                options = dict(options, **{'大招 Q': False, '技能 E': False})
            if choose_attack is not None:
                options = dict(options, **{ATTACK: True})
            # OK 的 sleep/next_frame 可能等到恢复后才返回。长时间断帧前的识别不能作第二帧依据。
            # 外层会复核的玩法每次超限都重新确认。
            # 其他入口与上次间隔相近时属于持续偏慢，不是断帧：两帧都是新画面，可以互相确认，否则永远不会普攻。
            gap = spacing > frame_limit
            steady = not handoff and spacing <= last_spacing*STEADY_RATIO
            last_spacing = spacing
            if entered and gap:
                if state['page'] == 'combat' and decision.previous is not None:
                    capture_gaps += 1
                if not steady:
                    decision.interrupt()
            if handoff and state['page'] == 'combat':
                # 单帧持续可见也可能始终无法派发。仅同布局的相邻新帧续期。
                previous = decision.previous
                if previous and all(previous.get(k) == state.get(k) for k in ('layout', 'timed')):
                    last_pair = now
                elif now - last_pair > HUD_SECONDS:
                    return rules.gave_up
            action = decision.next_action(state, options, now)
            for flag, label in (('parry', '化解提示段数'), ('dodge', '闪避提示段数')):
                if decision.segments[flag] != shown_prompts[flag]:
                    shown_prompts[flag] = decision.segments[flag]
                    task.info_set(label, shown_prompts[flag])
            if action == 'attack' and choose_attack is not None:
                action = choose_attack(frame, state, now)
            custom = isinstance(action, Attack)
            button = action.key if custom and action.hold else 'left' if action == 'attack' else None
            if not button or button != attack_hold.button:
                attack_hold.stop()
            if state['page'] == 'combat':
                if not entered:
                    first_mode = state.get('timed')
                    task.info_set('状态', state.get('label', '限时战斗'))
                elif untimed and state.get('timed') != first_mode:
                    first_mode = state.get('timed')  # 倒计时偶尔漏认或晚出现，仍是同一场
                elif first_mode != state.get('timed'):
                    return '战斗目标类型发生变化，停止当前场次'
                entered = True
                cleared = 0
                if untimed and mode_note != 'on':
                    # 边打边看，不等待：看到就记下；战斗中改不了这项设置，没看到也只提醒。
                    fight_began = fight_began or now
                    previous_mode = mode_note
                    if fight_icon.simple_mode(frame):
                        mode_note = 'on'
                        task.info_set('操作模式', '简化模式已开启')
                    elif mode_note is None and now-fight_began > MODE_WAIT:
                        mode_note = 'off'
                        task.info_set('操作模式', '格挡、闪避、切人要自己来：这场没有简化模式（对决强敌都这样）' if state.get('timed')
                                      else '没看到简化模式，不会自动格挡和切人，请打完后到战斗设置里打开')
                    if on_mode is not None and mode_note != previous_mode:
                        on_mode(mode_note == 'on', state.get('timed'))
                last_seen = last_clock = now
                if lost:
                    task.info_set('战斗识别', '已恢复')
                    lost = False
            elif state['page'] == 'cleared':
                # 已松开普攻，什么都不按。又来一波时数字会变，照常接着打。
                cleared += 1
                last_seen = now
                if cleared == 2:
                    task.info_set('战斗识别', '敌人已全部击败，停手')
            elif handoff:
                # 外层已确认过战斗；进入子循环时也可能恰好在演出或已切到战后页。
                clock_visible = hit('combat_clock', 870, 140, 999, 214, .74)
                if clock_visible:
                    last_clock = now
                # 短暂丢帧优先恢复战斗。单独残留的时钟不能长期阻止战后交接。
                if now >= next_handoff_check and (not clock_visible or now - last_seen >= .5):
                    next_handoff_check = now + .4
                    reason = handoff(frame, task)
                    guard()
                    if reason:
                        return reason
                if now - last_seen > HUD_SECONDS or now - last_clock > 12:
                    return rules.gave_up
                if not lost:
                    task.info_set('战斗识别', f'已松键，等待{rules.place}战斗恢复或战后画面')
                    lost = True
            elif entered and wait_reason is not None and (reason := wait_reason(hit)):
                last_seen = now
                if not lost:
                    task.info_set('战斗识别', reason)
                    lost = True
            elif now-last_seen > (CLEARED_LOST if entered and cleared >= 2 else
                                  lost_after or (resume_wait if entered else 45)):
                return f'战斗画面消失，已停止。共操作 {total} 次' if entered else '未确认战斗，未发送输入'
            if action:
                journal.assert_clear()

                def attempted():
                    stamp = monotonic()
                    evidence.attempted(action, stamp)
                    decision.attempted(action, stamp)

                started = False
                try:
                    if button:
                        if person is not None and person.take_click():
                            attack_hold.stop()
                        attack_hold.button = button
                        attack_hold.seconds = action.hold if custom else KEYS['attack'][1]
                        started = attack_hold.start(native, guard)
                    else:
                        send_action(native, action, guard, on_attempt=attempted)
                except CursorCovered as error:
                    decision.not_sent(action)
                    wait_cover(error)
                    continue
                if cover_retry.count:
                    cover_retry.clear()
                    task.info_set('窗口遮挡复核', '已恢复，继续当前战斗')
                if button:
                    if button == 'left':
                        attacks += int(started)
                        held_frames += 1
                    total += int(started)
                else:
                    total += 1
                    if action == 'parry':
                        parries += 1
                        task.info_set('右键派发次数', parries)
                    elif action == 'dodge':
                        dodges += 1
                        task.info_set('Shift 派发次数', dodges)
                    elif action == 'finish':
                        finishes += 1
                        task.info_set('F 追击次数', finishes)
                if not button or (total == 1 and started):  # 按住的键一场要按几百次，只记第一次
                    task.info_set('上次操作意图', action.label if custom else {
                        'lock': '中键锁敌', 'finish': 'F 追击', 'attack': '左键普攻', 'parry': '右键格挡', 'dodge': 'Shift 闪避',
                        'ultimate_ready': '大招 Q', 'skill_ready': '技能 E'}[action])
            report = evidence.report()
            if report != last_report:
                last_report = report
                task.info_set('技能回执', report)
            # 战斗中下一轮本来就要等新画面，这里只留出检查暂停的机会（Windows 上 .02 实际约 .03 秒）。
            task.sleep(.002 if state['page'] == 'combat' else .065)
    finally:
        had_error = exc_info()[0] is not None
        vars(features).pop('_draw_boxes_enabled', None)
        try:
            attack_hold.stop()
        except RuntimeError:
            task.info_set('普攻释放', '曾发生释放异常，已停止后续输入；请核对按键状态')
            if not had_error:
                raise
        finally:
            evidence.finish()
            task.info_set('普攻统计', f'左键按下 {attacks} 次，长按请求 {held_frames} 帧，未核验伤害')
            task.info_set('技能回执', evidence.report())
            task.info_set(rules.place+'战斗帧统计', (f'识别过期 {stale_frames} 帧，' if handoff else '')
                          + f'连续战斗帧间隔超限 {capture_gaps} 次')
            task.info_set('格挡统计', f'提示 {shown_prompts["parry"]} 段，右键派发 {parries} 次，格挡结果未核验')
            if handoff or task.config.get(OPTIONAL['dodge']) is True:
                task.info_set('闪避统计', f'提示 {shown_prompts["dodge"]} 段，Shift 派发 {dodges} 次，闪避结果未核验')
