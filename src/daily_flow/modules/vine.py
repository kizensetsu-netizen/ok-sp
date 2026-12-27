"""红藤秘弈 · 红蔷薇。每次仅根据当前客户区给出一个动作，不发送输入。"""
import json
import re
from time import perf_counter_ns
from uuid import uuid4

from src.daily_flow.frame_gate import _same_capture
from src.daily_flow.ocr import blank_hint, read_region_words
from src.daily_flow.modules.vine_rules import HAND_COUNTS, HAND_TEXTS, MASKED, RANKS, VALUES, choose, score, thrown_gone
from src.daily_flow.modules.vine_plan import LOCAL_POLICY, POLICIES, POLICY_OPTION, Strategy, read_round, read_scores
from src.daily_flow.vine_engine.target_guard import confirmed_target
from src.daily_flow.modules.vine_recog import (
    button_digit, card_center_x, discard_confirmed, discard_count, read_hand, selection_matches, unread_reason,
)
from src.daily_flow.modules.vine_prompt import BLANK, CLUE, GOAL, PROMPT_POINT, START, lettering_confirmed
from src.daily_flow.modules.vine_roles import (
    ROLES, assess_carousel, chapter_from_carousel, chapter_from_stage, carousel_progress, role_from_rules,
)
from src.daily_flow.modules.vine_shop_goods import shop_page
from src.daily_flow.modules.vine_speed import TableSpeed

KEYS = ('title', 'rose', 'challenge', 'start', 'goal', 'blank', 'shop', 'next',
        'refresh', 'failed', 'items', 'again', 'again2', 'exit', 'exit_free', 'cost',
        'size', 'order', 'play', 'play_off', 'discard', 'rule', 'notice',
        'stage_title', 'stage_rose', 'stage_rules', 'stage_progress', 'stage_finish',
        'stage_resume', 'stage_begin', 'win_banner', 'win_clue')
# 8/8 模板在部分归一化画面边缘漏读（维护者离线测得约 .819，正常阈值 .83）。新设的下限只用于
# size，数值与按钮数字重读下限相同但不是同一判断；仅在 OCR 不给出其他数字、牌桌标志齐全、
# 八张布局读全且其他张数的布局都读不出时才按 8 张处理，不改全局阈值。
SIZE_EDGE = .79
# 已提交后等待新手牌时，外层只对按钮数字逐档复核（counter_pass），下限同原重读，且不高于原阈值；
# 每帧先按原阈值读，读不出唯一数字才用复核档位。
COUNTER_FLOOR = .79
# Player.step 的按钮数字未读全原因；外层据此在已提交后的等待中归为「剩余次数未确认」。
COUNTER_REASON = '出牌或弃牌剩余次数未读全'
# 回合胜利判断的区域与阈值：(模板名, 区域, 阈值)。外层等待诊断复用同一组，不另抄数字。
WIN_BANNER = ('win_banner', (301, 454, 597, 562), .83)
WIN_CLUE = ('win_clue', (1233, 397, 1540, 502), .70)
WIN_PROMPT = ('blank', (800, 911, 1143, 1012), .76)
ROUND_GOAL = ('goal', (1190, 467, 1460, 605), .80)       # 回合开始页的对手得分栏
ROUND_BOX = (1627, 63, 1741, 107)
CAROUSEL_RULE_BOX = (240, 427, 611, 514)
# 边沁的第三行到 y=990，按行距再留一行，避开底部延迟显示。
STAGE_RULE_BOX = (455, 900, 817, 1024)
NEEDS = tuple('vine_' + k for k in (
    *KEYS, *(p+r for p in 'rs' for r in RANKS),
    *('d'+str(i) for i in range(5)), *(p+str(i) for p in 'pa' for i in range(1, 5))))


def _one(hit, keys, prefix, region, threshold):
    def read(**relax):
        found = [v for v in keys if hit(prefix+str(v), *region, threshold=threshold, **relax)]
        # 未选牌的最后一次出牌。旧模板有光标重叠，另用同格无遮挡的“1”复核。
        # 新旧模板命中同一数字只计一次；与 2～4 同时命中仍拒绝该帧。
        clear_threshold = .80 if (relax.get('relax') or getattr(hit, 'read_relax', False)) else .94
        if prefix == 'p' and 1 not in found and hit('p1_clear', 1235, 673, 1265, 710, threshold=clear_threshold):
            found.append(1)
        return found[0] if len(found) == 1 else None
    value = read()
    # 已提交后的等待复核档位只在原阈值读不出唯一数字时再试，不能把原阈值下唯一的读数变成冲突。
    if value is None and getattr(hit, 'counter_relax', False):
        value = read(relax=True)
    return value


def _any_counter_hit(match, keys, prefix, region, threshold):
    """判断该组数字模板是否已有命中（区分全未命中与多数字冲突）；多数字冲突时不走 OCR 兜底。"""
    for relax in (False, True) if getattr(match, 'counter_relax', False) else (False,):
        kw = {'relax': True} if relax else {}
        if any(match(prefix+str(v), *region, threshold=threshold, **kw) for v in keys):
            return True
        clear_threshold = .80 if (relax or getattr(match, 'read_relax', False)) else .94
        if prefix == 'p' and match('p1_clear', 1235, 673, 1265, 710, threshold=clear_threshold):
            return True
    return False


def _play_ready(match, active):
    return match('play' if active else 'play_off', 1164, 657, 1255, 726, threshold=.81)


def _discards_left(match):
    return _one(match, range(5), 'd', (693, 657, 734, 726), .78)


def _plays_left(match, active):
    return _one(match, range(1, 5), 'a' if active else 'p', (1228, 657, 1275, 726), .78)


def _text(frame, task, box):
    if task is None or not hasattr(task, 'ocr'):
        return ''
    import cv2
    x, y, r, b = box
    crop = cv2.resize(frame[y:b, x:r, :3], None, fx=2, fy=2)
    return ''.join(v.name for v in task.ocr(frame=crop, threshold=.82, log=False, screenshot=False)).replace(' ', '')


def _bright_prompt(frame, task):
    """手套和牌背让整块提示只有 .11。先看字是否亮起且笔画齐全，再读整句。"""
    from src.daily_flow.reconnect import is_reconnecting

    x, y, r, b = BLANK.ocr
    # 整屏亮度减半的合成图最高 128，反馈图的提示区在四种尺寸下都超过 170。
    if frame[y:b, x:r, 1].max() < 145 or not lettering_confirmed(frame, BLANK):
        return False
    if is_reconnecting(frame, task):
        return False
    # 720p 下「白」会读成「自」。
    return read_region_words(frame, task, *BLANK.ocr) in ((BLANK.text,), ('点击空自处继续',))


def _button_count(frame, task, box, label, keys):
    """半透明弃牌/出牌按钮叠在 3D 荷官动态背景前时，模板会因背景变动掉分；仅在模板未命中时用完整文案 OCR 兜底。"""
    if task is None or not hasattr(task, 'ocr') or not hasattr(frame, '__array_interface__'):
        return None
    if getattr(frame, 'shape', None) is None or frame.shape[:2] != (1080, 1920):
        return None
    m = re.fullmatch(rf'{label}[(（]([0-9])[)）]', _text(frame, task, box))
    if not m:
        import cv2
        x, y, r, b = box
        crop = cv2.resize(frame[y:b, x:r, :3], None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        text = ''.join(v.name for v in task.ocr(frame=crop, threshold=.82, log=False, screenshot=False)).replace(' ', '')
        m = re.fullmatch(rf'{label}[(（]([0-9])[)）]', text)
    return int(m[1]) if m and int(m[1]) in keys else None


def _checked_buttons(frame, task, match, active):
    """按钮整块读不清时，用完整文字核对数字和出牌亮度。多数字冲突不能改用局部读数。"""
    if _play_ready(match, not active) or (frame[675:705, 1101:1141, :3].mean() >= 151) != active:
        return None

    def checked(prefix, keys, region, box, label):
        value = _one(match, keys, prefix, region, .78)
        if value is None:
            if _any_counter_hit(match, keys, prefix, region, .78):
                return None
            value = button_digit(frame, prefix)
        if value is not None and value == _button_count(frame, task, box, label, keys):
            return value

    discards = checked('d', range(5), (693, 657, 734, 726), (570, 653, 760, 725), '弃牌')
    plays = checked('a' if active else 'p', range(1, 5), (1228, 657, 1275, 726), (1120, 653, 1310, 725), '出牌')
    if discards is not None and plays is not None:
        return discards, plays


def tutorial_title(frame, task):
    """只识别红藤教学页的外框、标题和单个确认键，忽略框内演示内容。"""
    if task is None or not hasattr(task, 'ocr') or not hasattr(frame, '__array_interface__'):
        return ''
    def gold(x, y, r, b):
        patch = frame[y:b, x:r, :3].astype('int16')
        blue, green, red = (patch[:, :, i] for i in range(3))
        return (red > 165) & (green > 125) & (red-blue > 22)

    if (gold(825, 990, 1095, 1030).mean() < .55
            or gold(534, 199, 1386, 211).any(axis=0).mean() < .78
            or gold(535, 698, 1385, 710).any(axis=0).mean() < .78
            or gold(515, 226, 530, 684).any(axis=1).mean() < .78
            or gold(1390, 222, 1406, 682).any(axis=1).mean() < .78):
        return ''
    title = _text(frame, task, (537, 148, 1010, 203))
    if title.startswith('红藤秘弈') and _text(frame, task, (896, 976, 1025, 1048)) == '确定':
        return title
    return ''


def skip_to_next(task):
    config = getattr(task, 'config', {})
    count = config.get('领取次数')
    return (type(count) is int and count == 0 and config.get('通关后进入下一关') is True
            and config.get('当前关为末关') is False)


PAID_ADVANCE_OPTION = '胜利领奖后继续下一关'


def continue_paid(task):
    config = getattr(task, 'config', {})
    count = config.get('领取次数')
    return (type(count) is int and count > 0 and config.get(PAID_ADVANCE_OPTION) is True
            and config.get('通关后进入下一关') is True and config.get('当前关为末关') is False)


RETRY_OPTION = '失败重挑战次数'


def free_retry(state, retries, limit):
    """失败页只认三按钮布局中间的重新挑战，右侧为行程领奖。"""
    point = state.get('again')
    if (state.get('page') == 'result' and state.get('won') is False
            and type(limit) is int and 0 <= retries < limit <= 4 and point
            and 900 <= point[0] <= 1020 and 955 <= point[1] <= 1020):
        return '重新挑战', point


def _multi_reason(task):
    """领取次数为 0 时，多份预览不跳过的原因。"""
    config = getattr(task, 'config', {})
    if config.get('当前关为末关') is True:
        return '领取次数为 0 且已标记末关，未领取也未跳过'
    return '领取次数为 0 且未开启「通关后进入下一关」，未领取也未跳过'


def _win_title_ok(frame, task):
    # 避开标题上沿金色饰纹，防止 OCR 在「竞秘成功」前额外读出 D；保留原大框作兜底。
    return (_text(frame, task, (880, 175, 1048, 225)) in ('竞秘成功', '竞秘胜利')
            or _text(frame, task, (798, 146, 1122, 259)) in ('竞秘胜利', '竞秘成功'))


def _paid_retry(frame, task, hit, won, moved):
    """只在本局已核验到账、还要重打时看右按钮。预览也有「获得道具」。"""
    from src.daily_flow.modules.vine_skip import COST_STRIP, HEADING_BOX, LEFT_LABEL, RIGHT_LABEL, exit_block

    lost = hit('failed', 806, 140, 1114, 251, threshold=.85)
    if (not hit('items', 837, 353, 1082, 465, threshold=.84)
            or won != (not lost) or won and not _win_title_ok(frame, task)):
        return {'page': 'unknown', 'retry_buttons': '两个按钮都没认出'}
    left = hit('exit_free', 595, 948, 811, 1020)
    right = hit('again2', 1090, 948, 1374, 1025, threshold=.84)
    blocked = (hit('cost', 1200, 891, 1410, 967)
               or hit('reward_claim', 1225, 941, 1387, 1024, threshold=.86)
               or hit('reward_preview', 886, 651, 1034, 757, threshold=.88))
    again = right if left and not blocked else None
    if moved and not again:
        exit_text = _text(frame, task, LEFT_LABEL) == '退出'
        retry_text = _text(frame, task, RIGHT_LABEL) == '重新挑战'
        if (left and not right and not blocked and exit_text and retry_text
                and hit('reward_coin', 856, 436, 1071, 603, threshold=.88)
                and _text(frame, task, HEADING_BOX) == '获得道具' and not _text(frame, task, COST_STRIP)
                and not exit_block(frame, task, claimed=True)):
            again = (1216, 989)  # 右按钮文字框中心，仍须两帧和落位复核
        left, right = left or exit_text, right or retry_text
    seen = ('两个按钮都已认出' if left and right else '只认出「退出」' if left
            else '只认出「重新挑战」' if right else '两个按钮都没认出')
    return {'page': 'result', 'won': won, 'again': again, 'retry_buttons': seen}


def _result(frame, task, hit, *, repeat=False, skipped=False, old_loss=False):
    # 领奖前后按钮位置不同。不会生成「领取奖励」坐标，也不据胜负推断末关。
    lost = hit('failed', 806, 140, 1114, 251, threshold=.85)
    if not lost and (old_loss or not _win_title_ok(frame, task)):
        return {'page': 'unknown'}
    if not lost:
        paid_exit = continue_paid(task) and getattr(task, 'vine_paid_receipt', False) is True
        if repeat or skip_to_next(task) or paid_exit:
            from src.daily_flow.modules.vine_skip import result_action
            why, seen = [], []
            action = result_action(frame, task, why=why, seen=seen)
            # 点左按钮内部偏右的空白，避免光标在落位复核时盖住按钮文字。
            if action == 'skip_exit' and skip_to_next(task) and not skipped:
                return {'page': 'exit_win', 'label': '跳过并退出，前往下一关', 'click': (735, 989)}
            if action == 'skip' and not paid_exit and not skipped:
                return {'page':'skip_reward', 'label':'跳过行程奖励', 'click':(799,989),
                        **({'repeat': True} if repeat else {}),
                        **({'preview': f'奖励预览{seen[0]}'} if seen else {})}
            if action == 'exit' and repeat:
                # 即使没见过跳过页，也必须先确认没有费用和付费提示，再核对免费重开按钮。
                if not hit('exit_free', 595, 948, 811, 1020) or hit('cost', 1200, 891, 1410, 967):
                    return {'page': 'transition'}
                again = hit('again2', 1090, 948, 1374, 1025, threshold=.84)
                if not again or not 1150 <= again[0] <= 1260:
                    return {'page': 'transition'}
                return {'page': 'result', 'won': True, 'again': again, 'next': None, 'last': True, 'repeat': True}
            if action == 'exit':
                return {'page':'exit_win', 'label':'退出结算，前往下一关', 'click':(799,989)}
            if not action and seen and not seen[0].agrees:
                why.append(f'奖励预览{seen[0]}')
            return {'page':'transition', 'exit_block':why[0]} if why else {'page':'transition'}
        # 「选中/总数」的第一个数是当前选中份数，游戏可能预先选满（15/15）。领取次数大于 0 时由
        # vine_reward.claim_once 按剩余授权核对份数和费用；这里只处理不领奖又不跳过的情况。
        amount = not getattr(task, 'config', {}).get('领取次数') and re.fullmatch(r'([1-9]\d*)/([1-9]\d*)', _text(frame, task, (889, 573, 1035, 628)))
        if (amount and int(amount[1]) > 1
                and _text(frame, task, (1155, 962, 1286, 1017)) == '领取奖励'):
            from src.daily_flow.modules.vine_skip import FEE, parse_preview
            preview = parse_preview(amount[0], _text(frame, task, FEE))
            return {'page': 'stuck', 'label': f'竞秘成功，奖励预览{preview}。{_multi_reason(task)}，请手动选择领取或跳过'}
    again = None
    cost = hit('cost', 1200, 891, 1410, 967)
    exit_button = hit('exit', 536, 946, 714, 1031)
    if exit_button and cost:
        again = hit('again', 848, 948, 1090, 1025, threshold=.84)
    elif not cost and hit('exit_free', 595, 948, 811, 1020):
        again = hit('again2', 1090, 948, 1374, 1025, threshold=.84)
    # 旧败局的多份奖励会让费用模板失配。只补认三按钮中间的免费重开。
    if (old_loss and not again and exit_button
            and _text(frame, task, (850, 960, 1090, 1017)) == '重新挑战'
            and _text(frame, task, (1210, 957, 1402, 1020)) == '领取奖励'):
        again = (974, 988)
    if old_loss and not again:
        return {'page': 'transition'}
    return {'page': 'result', 'won': not bool(lost), 'again': again, 'next': None, 'last': None}


# 角色页挑战按钮的已核位置（模板命中中心）。NEAR 为停稳后才接受的小幅偏移范围（#61）。
CHALLENGE_X = (1668, 1695)
CHALLENGE_Y = (938, 941)
CHALLENGE_NEAR = (936, 944)


ROSE_STAGE_GAP = '关卡页红蔷薇立绘未确认'


def entry_gap(where, item, detail, **extra):
    """入口页（角色页 challenge、关卡页 stage）证据暂缺：不点击，由外层有限次读取新帧。

    item 只取「角色」「进度」「按钮」，说明未确认的是哪一项。"""
    return {'page': 'unknown', 'unconfirmed': item, 'where': where, 'detail': detail, **extra}


def _stage(frame, match, chapter=None, *, rules_text=False, task=None):
    """只用下方的开始、继续或等待结算时的单按钮。续局左侧的提前结算不能点。

    证据暂缺时返回 entry_gap，说明缺的是角色（立绘或规则锚点）、进度（续局进度条）还是按钮。"""
    foreign = chapter is not None and chapter[0] != 1
    if not foreign and not match('stage_rose', 445, 793, 737, 944, threshold=.83):
        return entry_gap('stage', '角色', ROSE_STAGE_GAP)
    rule_box = (1428, 237, 1608, 303) if foreign else (1428, 154, 1608, 227)
    rules = match('stage_rules', *rule_box, threshold=.82)
    progress = match('stage_progress', 1570, 886, 1748, 949)
    finish = match('stage_finish', 1491, 946, 1627, 1030, threshold=.86)
    resume = match('stage_resume', 1692, 950, 1861, 1031, threshold=.86)
    begin = match('stage_begin', 1587, 950, 1750, 1031, threshold=.81)
    anchored = rules or (foreign and rules_text)
    waiting = _text(frame, task, (1590, 897, 1746, 944)) == '等待结算'
    if waiting:
        if (not anchored or begin or resume or progress or finish
                or _text(frame, task, (1587, 966, 1750, 1012)) != '结算'):
            return entry_gap('stage', '按钮', '关卡页结算按钮未确认')
        # 单独的结算按钮是黑底亮字，核对文字和上下亮边，不能用开始按钮的亮底判断。
        if (frame[972:1004, 1593:1616, :3].mean() >= 95
                or (frame[974:1003, 1645:1689, :3].min(axis=2) > 165).sum() < 100
                or any(frame[y:y+7, 1520:1815, :3].max(axis=0).mean() < 120 for y in (957, 1013))):
            return entry_gap('stage', '按钮', '关卡页「结算」未亮起')
        label, point = '结算', (1667, 988)
    elif anchored and resume and progress and finish and not begin:
        label, point = '继续游戏', resume
    elif (begin and not (resume or progress or finish)
          and (anchored or match('stage_rules', *rule_box, threshold=.85))):
        # 只放宽免费新开局；原有新帧确认、按钮位置和亮度检查仍生效。
        label, point = '开始竞秘', begin
    elif not anchored and (begin or resume):
        return entry_gap('stage', '角色', '关卡页房间效果规则未读到')
    elif resume and finish and not progress and not begin:
        return entry_gap('stage', '进度', '关卡页续局进度未确认')
    else:
        return entry_gap('stage', '按钮', '关卡页开始、继续或结算按钮未确认')
    x, y = point
    if not (975 <= y <= 1003 and abs(x-(1777 if resume else 1668)) <= 22):
        return entry_gap('stage', '按钮', f'关卡页「{label}」位置不符')
    if not waiting and frame[y-16:y+16, x-74:x-51, :3].mean() < 165:
        return entry_gap('stage', '按钮', f'关卡页「{label}」未亮起')
    state = {'page': 'stage', 'click': point, 'label': label}
    if foreign:
        state['chapter'] = chapter
    return state


class Player:
    def __init__(self, record=None):
        self._key = self._choice = None
        self.read_pass = 0
        self.record = record
        self._shop_seen = False
        self.strategy = Strategy()
        self.before_card = TableSpeed()
        self._submitted = self._receipt = self._selecting = self._confirmed = None
        self._numbers = {}
        self._target_probe = None
        self._verified_target = None
        self._audit_run = uuid4().hex[:12]
        self._audit_count = 0
        self._audit = None
        self._audit_log = None
        self.chapter = None
        self.settling = None
        self._expect_resume = False
        self.ongoing_owner = None
        self._challenge_seen = None
        # 已点过挑战：之后同页的偏移命中可能是按下状，不再接受，也就不会触发挑战重试。
        self._challenge_sent = False
        # 已提交出牌或弃牌、尚未确认新手牌时的等待阶段，只供外层诊断和有限复核：
        # count 数量未确认，table 牌桌已出现，second_frame 等待第二帧，transition 过场。
        self.wait_phase = None
        self._receipt_frame = None
        # 外层写入 (原始截图, 归一化帧)：非 1080p 时归一化每次生成新数组，须按原始截图判断同帧。
        self.raw_capture = None
        self.counter_pass = 0
        # 每出现一份与上一份不同的新手牌候选加一，外层据此重新计算有界的第二帧确认窗口。
        self.candidates = 0
        # 已确认的出牌或弃牌回执数（新手牌两张新帧确认，或出牌后点了回合结束页）。每手只加一次；
        # 外层在提交时记下当时的值，增加后才把等待上一手的保护交还给正常选牌（#146）。
        self.receipts = 0
        # 本帧给出手牌页时「弃牌」按钮的依据：template 整块模板，lettering 局部字样复核（#187）；其他情况为 None。只供诊断。
        self.discard_basis = None
        self.free_repeat = self.repeat_skipped = False
        self.retry_won = None  # 本局到账后要重打时才记下胜负。开新局会换 Player。
        self.retry_moved = False
        self._multi_seen = None     # 上一帧读到的多份奖励预览，两帧相同才停手（#230）
        # 本帧由第二份证据确认的提示：{文字: lettering 逐字笔画 / text 区域文字}（#241）。只供诊断。
        self.prompt_basis = {}
        # 没有采用第二份证据的原因：{文字: floor 整块得分低于下限 / rule 规则弹窗在场 / words 字样和文字都不成立}。
        self.prompt_refused = {}
        self._page_gap = None
        # 见过「回合开始」页而本程序没有点：玩家可能自己点掉了提示，见 _round_changed。换回合后清除，否则保留到下一次
        # 点选单张以外的点击。开头几帧可能仍显示旧目标分数，不能据一帧判断没有换回合。
        self._round_seen = self._round_clicked = False
        # 没有点到「回合开始」而换了回合的次数。外层据此清空自己记的上一手状态，与点到时相同。
        self.skipped_rounds = 0

    def _emit_audit(self, event, state, *, after=None, reason=None):
        audit = state.get('audit')
        if not audit or not callable(self._audit_log):
            return
        before = state.get('scores')
        observed = (after[0] - before[0] if before and after and after[1] == before[1]
                    and state['action'] == 'play' and after[0] > before[0] else None)
        payload = dict(audit, event=event, action=state['action'], slots=state['choice'],
                       estimate=state['estimate'], score_before=before, score_after=after,
                       observed_score_delta=observed, reason=reason)
        # Diagnostic output must not affect receipts, navigation or action eligibility.
        try:
            self._audit_log('vine_score_audit ' + json.dumps(payload, ensure_ascii=False, sort_keys=True))
        except Exception:
            pass

    def _number_text(self, frame, task, box):
        """同手牌连续点选时，数字区域逐像素未变才复用 OCR。"""
        x,y,r,b = box
        if not hasattr(frame, '__array_interface__'):
            return _text(frame, task, box)
        pixels = frame[y:b,x:r,:3].tobytes()
        cached = self._numbers.get(box)
        if self._selecting and cached and cached[0] == pixels:
            return cached[1]
        text = _text(frame, task, box)
        if (text in HAND_TEXTS and text != '8/8') or read_scores(text):
            self._numbers[box] = pixels, text
        else:
            self._numbers.pop(box, None)
        return text

    def selection_confirmed(self, state):
        return self._confirmed is state

    @staticmethod
    def incomplete_hand(state):
        return state.get('page') == 'unknown' and state.get('reason') in (
            '手牌数量未读出', '手牌未读全', '出牌按钮未确认', COUNTER_REASON, '我方或对方分数未确认')

    @staticmethod
    def evidence_gap(state, before):
        """牌桌只缺 missing 所列证据，且已读出的手牌、抬起位置和次数与 before 一致（#187）。

        只用来决定是否再读新帧；这一帧本身不能授权点击。"""
        seen = state.get('seen')
        return (state.get('page') == 'unknown' and bool(state.get('missing')) and isinstance(seen, dict)
                and all(value is None or value == before.get(key) for key, value in seen.items()))

    def _known_discards(self):
        """此刻应有的弃牌次数，只供核对局部读数（#187）；没有依据时为 None。

        提交后按回执规则推算：弃牌恰好少一次，出牌不变。其余时候取本手牌上一次确认的次数，
        点选单张不会改变它。回合结束、商店和新回合会清空 _key，之后须重新用整块模板读出。"""
        if self._submitted:
            return self._submitted['discards'] - int(self._submitted['action'] == 'discard')
        return self._key[1] if self._key else None

    def _review_table(self, frame, match, count, task):
        """「弃牌」整块模板未命中时，核对其余牌桌证据和按钮字样（#187）。

        规则弹窗在场，或手牌、出牌按钮与弃牌字样都不成立时返回 None，按原来的未知画面处理。
        其他证据沿用正常牌桌的模板、阈值和区域。missing 为空才能当作牌桌。"""
        try:
            if match('rule', 831, 187, 1095, 326):
                return None
            lettering = discard_confirmed(frame)
            data = read_hand(frame, match) if count == 8 else read_hand(frame, match, count)
            active = bool(data and data[1])
            ready = bool(data and _play_ready(match, active))
            discards = _discards_left(match) if ready else None
            plays = _plays_left(match, active) if ready else None
            if (discards is None and lettering and plays is not None
                    and not any(match(f'd{n}', 693, 657, 734, 726, threshold=.78) for n in range(5))):
                # 数字和字样在同一块半透明底上。笔画读数须自己够清楚，且等于应有次数；
                # 应有次数只用来否决，不能代替读数。整块模板同时命中几个数字属于冲突，不走这里。
                edge = discard_count(frame)
                discards = edge if edge is not None and edge == self._known_discards() else None
            if count == 8 and data and (not lettering or discards is None or plays is None):
                checked = _checked_buttons(frame, task, match, active)
                if checked:
                    discards, plays = checked
                    lettering = ready = True
            if not (lettering or ready):
                return None
        except RuntimeError:
            return None     # 同一目标有多个匹配：证据冲突，不算暂缺
        missing = [] if lettering else ['弃牌按钮字样']
        if not data:
            missing.append('手牌')
        elif not ready:
            missing.append('出牌按钮')
        else:
            missing += [name for name, value in (('弃牌剩余次数', discards), ('出牌剩余次数', plays)) if value is None]
        return {'data': data, 'discards': discards, 'plays': plays, 'missing': '、'.join(missing),
                'unread': '' if data else unread_reason(frame, count, match),
                'seen': {'cards': data[0] if data else None, 'selected': data[1] if data else None,
                         'discards': discards, 'plays': plays}}

    @property
    def levels(self):
        return self.strategy.latest_levels

    def shop_verified(self):
        if self.record:
            self.record.save(self.strategy)

    def confirm_hand(self, state):
        self.strategy.receipt(state, self.levels)
        self._key = None
        self.receipts += 1

    def _finish_round(self):
        hand = self._submitted
        if hand and hand['action'] == 'play':
            self._emit_audit('receipt', hand, reason='terminal_no_comparable_score')
            self.confirm_hand(hand)
            self.strategy.won_round(hand['discards'])
            if self.record:
                self.record.receipt(self.strategy, hand['plays']-1, hand['discards'], None)
        self._submitted = self._receipt = None

    def new_round(self):
        """换到新回合：清空上一手的点选、决策和回合读数。本程序点了「回合开始」或商店的下一回合，
        以及玩家自己点掉提示后读到新回合，都走这里。已提交的出牌或弃牌不在此清除，由回执处理。"""
        self._selecting = self._confirmed = self._choice = None
        self._numbers.clear()
        self.strategy.seen.clear()
        self.strategy.refreshes = 0
        self.strategy.sold = self.strategy.hold = False
        self.strategy.round = self.strategy.money = self.strategy.target = None
        self._target_probe = self._verified_target = None
        self._key = None
        self._round_seen = False

    def _round_changed(self, frame, task, target):
        """「回合开始」页被玩家自己点掉后读到手牌：是否真的换了回合（#241）。

        只认与上一回合已知值不同的目标分数或回合数；都相同或没有可比的值时不算，不清空本回合的记录。"""
        known = self._verified_target or self.strategy.target
        if known and target != known:
            return True
        number = read_round(_text(frame, task, ROUND_BOX)) if self.strategy.round else None
        return bool(number and number != self.strategy.round)

    def after_click(self, state):
        """只登记输入意图。新牌和次数变化、回合胜利才能确认出牌。"""
        page = state['page']
        if page == 'stage' and state.get('label') == '开始竞秘':
            self.before_card = TableSpeed()
        if self.record and (page == 'result' or page == 'stage' and state.get('label') == '开始竞秘'):
            self.record.clear()
        self._selecting = self._confirmed = None
        self._challenge_sent = page == 'challenge'
        self._round_clicked = page == 'round'
        if page != 'hand' or state['click'][1] == 692:
            self._round_seen = False
        if page in ('challenge', 'stage'):
            self.chapter = state.get('chapter', (1, 8))
        if page == 'stage' and state.get('label') == '结算':
            self.settling = 'stage'
        elif self.settling:
            self.settling = page if page in ('loss_summary', 'win_summary') else None
        if page == 'challenge':
            self._expect_resume = state.get('resuming') is True
        if page == 'stage' and state.get('label') == '继续游戏' and self.chapter:
            self._expect_resume = False
            self.ongoing_owner = self.chapter[0]
        elif page in ('exit_win', 'loss_summary', 'win_summary'):
            self.ongoing_owner = None
        if page == 'hand' and state['click'][1] == 692:
            self._numbers.clear()
            self._submitted = state
            self._receipt = None
            if self.record and state['action'] == 'play':
                self.record.submitted(self.strategy, state)
            self._emit_audit('submitted', state)
        elif page == 'hand':
            self._selecting = state
        elif page in ('round_win', 'win_settle', 'shop', 'round'):
            self._finish_round()
            if page in ('shop', 'round'):
                self.new_round()

    def _dealt(self, cards, raised, discards, plays, scores, frame=None):
        old = self._submitted
        if not old:
            return True
        playing = old['action'] == 'play'
        if (raised or plays != old['plays'] - int(playing)
                or discards != old['discards'] - int(not playing)
                or not thrown_gone(old['cards'], old['choice'], cards)
                or (old['scores'] and (not scores or scores[1] != old['scores'][1]
                    or (scores[0] <= old['scores'][0] if playing else scores[0] != old['scores'][0])))):
            self._receipt = self._receipt_frame = None
            return False
        current = cards, discards, plays, scores
        raw = self.raw_capture
        capture = raw[0] if raw and frame is not None and raw[1] is frame else frame
        if current != self._receipt:
            self._receipt, self._receipt_frame = current, capture
            self.candidates += 1
            return False
        if capture is not None and _same_capture(capture, self._receipt_frame):
            # 第二份读数须来自另一次捕获；同一缓存帧不能当作独立确认。
            return False
        self._emit_audit('receipt', old, after=scores,
                         reason='stable_same_target' if old['scores'] and scores else 'score_unavailable')
        self.confirm_hand(old)
        if self.record:
            self.record.receipt(self.strategy, plays, discards, scores[0])
        self._submitted = self._receipt = self._receipt_frame = None
        return True

    def _reads(self, frame, task, match, key, line):
        """整块模板接近但没到门槛时，用同一处的另一种证据确认 line 这行字（#241）。不降低原门槛。

        整块达到 line.near 时，逐字笔画或整句文字相符即可。只有继续提示可在低于下限时用两者一起确认。
        文字位置只由第二份证据决定：低门槛下木托盘的格子会让整块模板出现多个匹配，不影响判断。"""
        try:
            floor = match(key, *line.region, threshold=line.near)
        except RuntimeError:
            floor = True
        if not floor and (line is not BLANK or not callable(getattr(task, 'ocr', None))):
            self.prompt_refused[line.text] = 'floor'
            return False
        if match('rule', 831, 187, 1095, 326):
            self.prompt_refused[line.text] = 'rule'
            return False
        if floor:
            basis = ('lettering' if lettering_confirmed(frame, line)
                     else 'text' if _text(frame, task, line.ocr) == line.text else None)
        else:
            basis = 'text' if _bright_prompt(frame, task) else None
        if basis:
            self.prompt_basis[line.text] = basis
        else:
            self.prompt_refused[line.text] = 'words'
        return bool(basis)

    def step(self, frame, task, hit):
        """单帧识别。只有回合开始页或回合胜利页的部分证据时，仍为 unknown，另带 gap：(页面, 缺少的证据)。"""
        self._page_gap = None
        self.prompt_basis, self.prompt_refused = {}, {}
        state = self._step(frame, task, hit)
        if self.settling and 'click' in state:
            # 结算和统计页各点一次，只接收对应的下一页。
            allowed = {'stage': ('loss_summary', 'win_summary', 'skip_reward', 'exit_win'),
                       'loss_summary': ('challenge',), 'win_summary': ('skip_reward', 'exit_win')}
            if state['page'] not in allowed[self.settling]:
                return {'page': 'unknown'}
        # 两帧确认进店。没看到胜利提示时，也要先记入最后一手，再选商品。
        if state['page'] == 'shop' and self._shop_seen and self.record and self.record.page != 'shop':
            self._finish_round()
            number = self.strategy.round or read_round(_text(frame, task, ROUND_BOX))
            self.record.shop(self.strategy, frame, task, number)
        self._shop_seen = state['page'] == 'shop'
        return {**state, 'gap': self._page_gap} if state == {'page': 'unknown'} and self._page_gap else state

    def _step(self, frame, task, hit):
        self._audit_log = getattr(getattr(task, 'logger', None), 'info', None)
        if self._key is None:
            policy = getattr(task, 'config', {}).get(POLICY_OPTION, LOCAL_POLICY)
            self.strategy.policy = policy if policy in POLICIES else LOCAL_POLICY
            if self.chapter:
                self.strategy.role = self.chapter[0]
        self._confirmed = self.discard_basis = None
        self.wait_phase = 'transition' if self._submitted else None
        # 上一张新帧的挑战按钮命中点，只在连续读到角色页时保留。
        seen_button, self._challenge_seen = self._challenge_seen, None
        unknown = {'page': 'unknown'}
        if frame is None or frame.shape[:2] != (1080, 1920):
            return unknown

        def match(name, *box, threshold=.90, relax=False, strict=False):
            # 已通过牌桌多处标志后才会读到牌角和计数。仅在重新识别时逐档放宽；strict 照原阈值读。
            base = threshold
            if match.read_relax and len(name) == 2 and not strict:
                if name[0] in 'pad' and name[1].isdigit():
                    threshold = max(.72, threshold - .02 * self.read_pass)
                elif name[0] in 'rs' and name[1] in RANKS:
                    threshold = max(.785, threshold - .015 * self.read_pass)
            if relax and self.counter_pass and len(name) == 2 and name[0] in 'pad' and name[1].isdigit():
                threshold = min(threshold, base, max(COUNTER_FLOOR, base - .02 * self.counter_pass))
            return hit('vine_'+name, *box, threshold=threshold)
        match.counter_relax = bool(self.counter_pass)
        match.read_relax = bool(self.read_pass)

        if match('notice', 870, 355, 1050, 469, threshold=.86):
            return {'page': 'stuck', 'label': '出现确认提示，未继续红藤操作，请手动核对'}
        title = tutorial_title(frame, task)
        if self.retry_won is not None:
            if title:
                return {'page': 'stuck', 'label': '出现确认提示，未继续红藤操作，请手动核对'}
            return _paid_retry(frame, task, match, self.retry_won, self.retry_moved)
        if title:
            return {'page': 'tutorial', 'click': (960, 1010), 'label': title+' · 确定'}
        old_loss = self.settling == 'loss_summary'
        if (match('items', 837, 353, 1082, 465, threshold=.84)
                or old_loss and _text(frame, task, (883, 371, 1040, 456)) == '获得道具'):
            state = _result(frame, task, match, repeat=self.free_repeat, skipped=self.repeat_skipped,
                            old_loss=old_loss)
            if state['page'] == 'stuck':
                # 份数或标价可能有一帧读错。须两张新帧读数相同才停手；这里只是停手，不影响领取的核对。
                seen, self._multi_seen = self._multi_seen, state
                return state if seen == state else {'page': 'transition'}
            self._multi_seen = None
            return state
        failed = match('failed', 806, 140, 1114, 251, threshold=.85)
        if failed or match('summary_score', 610, 467, 860, 586, threshold=.84):
            # 先显示统计页，待底部提示完全出现后再继续。下一屏有独立的领奖和重试。
            prompt = match('summary_blank', 779, 939, 1139, 1057, threshold=.81)
            stats = (match('summary_score', 610, 467, 860, 586, threshold=.84)
                     and match('summary_type', 1082, 469, 1306, 572, threshold=.84))
            if not stats and self.settling and failed:
                stats = (_text(frame, task, (650, 493, 830, 546)) == '最高传闻价值'
                         and _text(frame, task, (1090, 493, 1300, 546)) == '常用牌型')
            if (stats and not match('cost', 1200, 891, 1410, 967)
                    and (failed or _text(frame, task, (880, 175, 1048, 225)) in ('竞秘成功', '竞秘胜利'))):
                if not prompt and blank_hint(_text(frame, task, (779, 975, 1139, 1045)), '点击空白处继续'):
                    prompt = (960, 1002) if self.settling and failed else (960, 1004)
                if prompt and 936 <= prompt[0] <= 984 and 986 <= prompt[1] <= 1021:
                    self._key = None
                    return {'page': 'loss_summary' if failed else 'win_summary', 'click': prompt,
                            'label': ('竞秘失败' if failed else '竞秘成功')+' · 点击空白继续'}
            return unknown
        if match('stage_title', 62, 13, 284, 131, threshold=.82):
            def stage_action(*args, **kwargs):
                state = _stage(frame, match, *args, task=task, **kwargs)
                if self._expect_resume and state.get('label') == '开始竞秘':
                    return unknown
                return state

            stage_rules = _text(frame, task, STAGE_RULE_BOX)
            seen = role_from_rules(stage_rules)
            if seen is not None and self.chapter is not None and seen != self.chapter[0]:
                # 规则明确是其他角色：先报冲突，不再凭红蔷薇立绘兜底点击。
                return entry_gap('stage', '角色', '关卡页角色规则与已确认角色不一致')
            chapter = chapter_from_stage(stage_rules, self.chapter)
            gap = None
            if chapter is not None:
                if chapter[0] == 1:
                    state = stage_action()
                    if state['page'] != 'unknown':
                        return state
                    gap = state
                else:
                    rules_text = _text(frame, task, (1464, 255, 1565, 285)) == '房间效果'
                    return stage_action(chapter, rules_text=rules_text)
            if self.chapter in (None, (1, 8)):
                state = stage_action()
                if state['page'] != 'unknown':
                    return state
                if chapter is not None or state.get('detail') != ROSE_STAGE_GAP:
                    # 未读出角色时缺红蔷薇立绘不能说明当前是红蔷薇，改报规则未读出。
                    gap = gap or state
            if gap and gap.get('unconfirmed'):
                return gap
            if gap:
                return unknown
            return entry_gap('stage', '角色', '关卡页角色规则未读出')
        if match(WIN_BANNER[0], *WIN_BANNER[1], threshold=WIN_BANNER[2]):
            # 回合总数随关卡变化，不匹配分母数字或含数字的回合截图。
            # 成功横幅、秘密线索栏、底部继续提示同时出现，才确认回合结算。
            prompt = match(WIN_PROMPT[0], *WIN_PROMPT[1], threshold=WIN_PROMPT[2])
            if not (match(WIN_CLUE[0], *WIN_CLUE[1], threshold=WIN_CLUE[2])
                    or self._reads(frame, task, match, WIN_CLUE[0], CLUE)):
                return unknown
            settle = (not prompt and _text(frame, task, (602, 930, 804, 1005)) == '结算'
                      and _text(frame, task, (1100, 935, 1340, 1007)) == '红藤尽头')
            if not prompt and not settle and self._reads(frame, task, match, WIN_PROMPT[0], BLANK):
                prompt = PROMPT_POINT
            if prompt and 940 <= prompt[0] < 981 and 953 <= prompt[1] < 986:
                self._key = None
                return {'page': 'round_win', 'click': PROMPT_POINT, 'label': '回合胜利继续'}
            # 末回合显示两个去向。只选桌边左侧结算，避开关卡选择页的提前结算。
            if settle:
                self._key = None
                return {'page': 'win_settle', 'click': (700, 970), 'label': '竞秘成功 · 结算'}
            self._page_gap = '回合胜利页', '继续提示'
            return unknown
        carousel_gap = None
        if match('title', 56, 24, 318, 111, threshold=.82):
            point = match('challenge', 1535, 871, 1810, 1012, threshold=.84)
            x_ok = bool(point and CHALLENGE_X[0] <= point[0] <= CHALLENGE_X[1])
            near = x_ok and CHALLENGE_NEAR[0] <= point[1] <= CHALLENGE_NEAR[1]
            # 原核验位置直接接受。偏出几像素（#61 1680,940 → 1680,942）可能是入场或按下动画：
            # 只有上一张新帧在同一点命中同一唯一模板（已停稳）才接受，移动中仍按按钮未确认。
            # 不降低模板阈值；亮度区随命中点平移，点击前仍由外层新帧复核。
            strict = x_ok and CHALLENGE_Y[0] <= point[1] <= CHALLENGE_Y[1]
            # 点过挑战后停在偏移位置的按钮可能是按下状：只认原核验位置，与改动前一致。
            offset = bool(not strict and near and point == seen_button and not self._challenge_sent)
            btn_ok = bool(strict or offset)
            mark = {'offset': True} if offset else {}
            self._challenge_seen = point if near else None
            top = point[1] - 24 if btn_ok and not strict else 916
            bright = (frame[top:top+49, 1521:1828, :3].min(axis=2) > 167).sum() >= 11000
            rules_text = _text(frame, task, CAROUSEL_RULE_BOX)
            rose_hit = match('rose', 211, 312, 517, 470)
            role = role_from_rules(rules_text)
            if role is not None and role != 1 and rose_hit:
                return entry_gap('challenge', '角色', '角色规则与红蔷薇立绘冲突')
            if role is None and rose_hit:
                role = 1
            if role is None and (point or rules_text):
                # 角色规则未读出唯一角色：先按其他页面继续识别，都不符时报角色未确认。
                carousel_gap = entry_gap('challenge', '角色', '左侧角色规则未读出唯一角色')
            if role is not None:
                status_primary = _text(frame, task, (1500, 972, 1840, 1016))
                status_text = status_primary or _text(frame, task, (1627, 976, 1760, 1010))
                # 仅在无 OCR 离线模板单测中保留红蔷薇既有兼容入口；实机与全部 6 角色统一评估。
                if role == 1 and rose_hit and not status_text and (task is None or not hasattr(task, 'ocr')):
                    if btn_ok and bright:
                        return {'page': 'challenge', 'click': point, 'chapter': (1, 8),
                                'chapter_progress': None, 'role_unlocked': True,
                                'ongoing_run': None, 'label': '挑战红蔷薇', **mark}
                    return unknown
                # 只有画面上的解锁条件文字才判锁定；按钮模板漏检、偏移或变暗只算按钮未确认（#61）。
                info = assess_carousel(role, status_text, unlocked=True,
                                       ongoing_owner=self.ongoing_owner,
                                       selected_status=bool(status_primary))
                if info['action'] in ('enter', 'resume') and not (btn_ok and bright):
                    detail = ('挑战按钮未达模板阈值' if not point
                              else '挑战按钮位置不符' if not btn_ok else '挑战按钮未亮起')
                    return entry_gap('challenge', '按钮', detail, chapter=info['chapter'])
                if info['action'] == 'enter':
                    return {'page': 'challenge', 'click': point, 'chapter': info['chapter'],
                            'chapter_progress': info['chapter_progress'], 'role_unlocked': True,
                            'ongoing_run': None, 'label': '挑战' + info['name'], **mark}
                if info['action'] == 'resume':
                    return {'page': 'challenge', 'click': point, 'chapter': info['chapter'],
                            'chapter_progress': None, 'role_unlocked': True,
                            'ongoing_run': info['ongoing_run'], 'resuming': True,
                            'label': '继续' + info['name'] + '旧局', **mark}
                if info['action'] in ('locked', 'owner_mismatch', 'owner_unknown'):
                    # 角色已稳定停靠但锁定或归属不明时明确停机不盲点。
                    return {'page': 'stuck', 'chapter': info['chapter'],
                            'chapter_progress': None, 'role_unlocked': info['unlocked'],
                            'ongoing_run': info['ongoing_run'], 'label': info['reason']}
                return entry_gap('challenge', '进度', info['reason'], chapter=info['chapter'])
        # 对手得分栏是回合开始页的专属标志。三处都按原门槛，差一点时要逐字认出这一行，或整句文字相符。
        titled = match('start', *START.region)
        goal = (match(ROUND_GOAL[0], *ROUND_GOAL[1], threshold=ROUND_GOAL[2])
                or self._reads(frame, task, match, ROUND_GOAL[0], GOAL))
        if goal and not titled:
            titled = self._reads(frame, task, match, 'start', START)
        if titled or goal:
            point = match(WIN_PROMPT[0], *WIN_PROMPT[1], threshold=WIN_PROMPT[2])
            if not point and goal and self._reads(frame, task if titled else None, match, WIN_PROMPT[0], BLANK):
                point = PROMPT_POINT
            if titled and goal and point:
                self._key = None
                self._round_seen = not self._round_clicked      # 点过后页面可能还停留几帧
                return {'page': 'round', 'click': PROMPT_POINT, 'label': '回合开始'}
            seen = {'标题': titled, '对手得分': goal, '继续提示': point}
            if sum(map(bool, seen.values())) == 2:
                self._page_gap = '回合开始页', next(name for name, ok in seen.items() if not ok)
        point = shop_page(frame, hit, task)
        if point:
            self._key = None
            return {'page': 'shop', 'click': point, 'label': '下一回合'}
        size_box = (897, 979, 1031, 1048)
        count = 8 if match('size', *size_box, threshold=.83) else None
        edge = by_layout = False
        if count is None:
            size = self._number_text(frame, task, size_box)
            count = HAND_TEXTS.get(size)
            if size == '8/8':
                # 低于边缘分时，第二份证据必须是按正常门槛读全的唯一八张布局。
                by_layout = not match('size', *size_box, threshold=SIZE_EDGE)
                if by_layout:
                    match.read_relax = False
            elif not re.search(r'[0-9]', size) and match('size', *size_box, threshold=SIZE_EDGE):
                count, edge = 8, True
        order = match('order', 282, 853, 431, 946, threshold=.82)
        discard = order and match('discard', 623, 653, 719, 725, threshold=.81)
        table = discard and not match('rule', 831, 187, 1095, 326)
        # 只差「弃牌」整块模板时才局部复核；牌数须按原阈值读出，边缘读数不叠加放宽。
        review = (self._review_table(frame, match, count, task)
                  if order and not discard and count is not None and not edge else None)
        def gap(missing):
            why = review['unread']
            return {'page': 'unknown', 'missing': missing, 'seen': review['seen'], **({'unread': why} if why else {})}
        if review and not review['missing']:
            table = True
        if not table:
            if carousel_gap:
                return carousel_gap
            return gap(review['missing']) if review else unknown
        if count is None or (edge or by_layout) and any(read_hand(frame, match, n) for n in HAND_COUNTS if n != 8):
            if self._submitted:
                self.wait_phase = 'count'
            return {'page': 'unknown', 'reason': '手牌数量未读出'}
        data = (review['data'] if review else read_hand(frame, match) if count == 8
                else read_hand(frame, match, count))
        if edge and not data:
            if self._submitted:
                self.wait_phase = 'count'
            return unknown
        if not data:
            why = unread_reason(frame, count, match)
            return {'page': 'unknown', 'reason': '手牌未读全', **({'unread': why} if why else {})}
        if self._submitted:
            self.wait_phase = 'table'  # 旧牌还在也说明牌桌已出现，不能一直等计分演出。
        cards, raised = data
        active = bool(raised)
        discards = review['discards'] if review else _discards_left(match)
        plays = review['plays'] if review else _plays_left(match, active)
        ready = bool(review or _play_ready(match, active))
        play_ocr = None
        if by_layout and (not ready or discards is None or plays is None):
            checked = _checked_buttons(frame, task, match, active)
            if not checked:
                return {'page': 'unknown', 'reason': COUNTER_REASON if ready else '出牌按钮未确认'}
            discards, plays = checked
        elif not ready:
            if edge or _play_ready(match, not active):
                return {'page': 'unknown', 'reason': '出牌按钮未确认'}
            play_ocr = _button_count(frame, task, (1120, 653, 1310, 725), '出牌', range(1, 5))
            bright_play = hasattr(frame, '__array_interface__') and frame[675:705, 1101:1141, :3].mean() >= 151
            if play_ocr is None or bright_play != active:
                return {'page': 'unknown', 'reason': '出牌按钮未确认'}
        if (not review and not edge and discards is None
                and not _any_counter_hit(match, range(5), 'd', (693, 657, 734, 726), .78)):
            discards = _button_count(frame, task, (570, 653, 760, 725), '弃牌', range(5))
        if not review and not edge:
            if plays is None:
                if not _any_counter_hit(match, range(1, 5), 'a' if active else 'p', (1228, 657, 1275, 726), .78):
                    if play_ocr is None:
                        play_ocr = _button_count(frame, task, (1120, 653, 1310, 725), '出牌', range(1, 5))
                    plays = play_ocr
            elif play_ocr is not None and plays != play_ocr:
                plays = None
        if discards is None or plays is None:
            return {'page': 'unknown', 'reason': COUNTER_REASON}
        scores = read_scores(self._number_text(frame, task, (1496, 137, 1896, 181)))
        if not scores and callable(getattr(task, 'ocr', None)):
            scores = read_scores(self._number_text(frame, task, (1496, 132, 1896, 181)))
            if not scores:
                return gap('我方或对方分数') if review else {'page': 'unknown', 'reason': '我方或对方分数未确认'}
        if scores and self._round_seen:
            # 没有点到「回合开始」就不会走 after_click；沿用旧目标分数时，新回合的手牌会一直不被接受。
            if self._round_changed(frame, task, scores[1]):
                self.new_round()
                self.skipped_rounds += 1
        if scores and self.strategy.policy != LOCAL_POLICY:
            seen_target = scores[1]
            if self._verified_target is None:
                first = self._target_probe
                self._target_probe = seen_target
                # FrameGate supplies an independent frame per call. Only the current
                # and preceding reads are available here; don't invent extra reads.
                if first is None or confirmed_target(first, iter((seen_target,None,None,None)).__next__) is None:
                    return {'page':'transition'}
                self._verified_target = seen_target
            elif seen_target != self._verified_target:
                return {'page':'transition'}
        if scores and scores[0] >= scores[1]:
            return {'page': 'transition'}
        if not self._dealt(cards, raised, discards, plays, scores, frame):
            if self._receipt is not None:
                self.wait_phase = 'second_frame'
            return {'page': 'transition'}
        self.wait_phase = None
        key = cards, discards, plays, scores, tuple(sorted(self.levels.items()))
        if key != self._key:
            needed = scores[1] - scores[0] if scores else None
            first = self.record and self.strategy.target is None
            self.strategy.target = scores[1] if scores else None
            if self.strategy.round is None:
                self.strategy.round = read_round(_text(frame, task, ROUND_BOX))
            if self.strategy.money is None:
                money = _text(frame, task, (330, 38, 430, 92))
                if re.fullmatch(r'[0-9]{1,3}', money) and int(money) <= 150:
                    self.strategy.money = int(money)
                elif first and money:
                    self.record.old = None
            if first:
                self.record.hand(self.strategy, frame, task, plays, discards, scores[0])
                key = cards, discards, plays, scores, tuple(sorted(self.levels.items()))
            started = perf_counter_ns()
            self._choice = self.strategy.decide(cards, discards, plays, needed, self.levels)
            self._audit_count += 1
            self._audit = dict(id=f'{self._audit_run}:{self._audit_count}',
                               round=self.strategy.round, cards=cards, plays=plays, discards=discards,
                               levels=dict(self.levels), knowers=[dict(k) for k in self.strategy.knowers],
                               decision_ms=round((perf_counter_ns() - started) / 1e6, 3),
                               decision=self.strategy.decision_trace)
            if first:
                self.record.save(self.strategy)
            if callable(getattr(task, 'info_set', None)):
                hidden = '、'.join(str(i+1) for i, card in enumerate(cards) if card == MASKED)
                skipped = f'跳过灰纹牌第{hidden}张，' if hidden else ''
                task.info_set('牌局决策', skipped + f'还差 {needed if needed is not None else "未知"}，'
                              f'出牌余 {plays}，弃牌余 {discards}，{self._choice[2]} 估分 {self._choice[3]}')
                task.info_set('已核实知情者', '、'.join(k['name'] for k in self.strategy.knowers) or '无')
            self._key = key
        action, chosen, kind, points = self._choice
        wanted = set(chosen)
        extra = set(raised)-wanted
        missing = wanted-set(raised)
        if extra or missing:
            slot = min(extra or missing)
            # 点选后原位置落在牌外，避免指针一直遮住翻起牌的中心图案。
            x = card_center_x(len(cards), slot)
            point = (x, 780 if extra else 965)
            label = ('取消' if extra else '选择')+f'第{slot+1}张'
        elif action == 'discard':
            if review:
                # 弃牌按钮此时就是点击目标：只认整块模板，局部复核不能授权提交。
                return gap('弃牌按钮整块模板')
            if not discards or frame[675:705, 578:617, :3].mean() > 110:
                return unknown
            point, label = (601, 692), '弃牌'
        else:
            if frame[675:705, 1101:1141, :3].mean() < 151:
                return unknown
            point, label = (1117, 692), '出牌·'+kind
        state = {'page': 'hand', 'click': point, 'label': label, 'cards': cards, 'selected': raised,
                 'hand_size': len(cards), 'scores': scores, 'choice': chosen, 'action': action,
                 'kind': kind, 'estimate': points, 'plays': plays, 'discards': discards,
                 'audit': self._audit}
        # 原画面未变化时只允许循环有限重试原牌。其余情况必须逐张确认，
        # 包括最后一张；不能因实际选牌恰好与期望相同就认定画面可靠。
        if self._selecting and self._selecting != state:
            if not selection_matches(frame, self._selecting, state):
                return {'page': 'unknown', 'reason': '选牌后牌面、位置或次数不一致，未提交'}
            self._confirmed = state
        self.discard_basis = 'lettering' if review else 'template'
        return state
