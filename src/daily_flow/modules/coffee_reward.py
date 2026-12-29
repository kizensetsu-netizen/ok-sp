"""咖啡工坊结算。仅在本轮预算和授权范围内允许一次提交。"""
# Two/three-button layouts and red cost check adapted from
# silverpalace-auto/coffee/coffee.py (cb9afc49).
# Copyright (c) 2026 Gloaming02 MIT — licenses/silverpalace-auto-MIT.txt
from dataclasses import dataclass
import re
from unicodedata import normalize

from src.daily_flow import reward_budget
from src.daily_flow.contracts import ActionPlan
from src.daily_flow.idle_balance import Balance, parse_balance
from src.daily_flow.ocr import read_region_words as _read
from src.daily_flow.reward_budget import claim_allowed, idle_limit
from src.daily_flow.reward_result import NOT_SUBMITTED, Claim
from src.daily_flow.window_retry import WindowRetry, read_guarded

COSTS = 4, 6, 15, 20    # 各关领奖要的空闲行程，每点换 1000 古董币
COST = COSTS[-1]        # 最贵的一关，本轮行程上限按它算
_AMOUNTS = frozenset(n * 1000 for n in COSTS)
_OCR_READ = _read
_PRICE_RE = re.compile(r'^(?:消耗:?(\d+)|(\d+)消耗:?)$')
_AMOUNT_RE = re.compile(r'[1-9][0-9]*|[1-9][0-9]{0,2}(?:,[0-9]{3})+')
_WORD_CHAR = re.compile(r'[0-9A-Za-z\u4e00-\u9fff]')
# 点击前有一项一时没读到时，最多取这么多次新画面重读，间隔 .15 秒，连读图约两秒。
REREADS = 6


@dataclass(frozen=True)
class Reward:
    state: str
    energy: int
    cap: int
    cost: int
    point: tuple[int, int] | None
    amount: int
    two_buttons: bool = False


def error_dialog(frame):
    # 录像出现过白色系统错误框，底下的标题和按钮仍然可见。
    return (frame is not None and frame.shape[:2] == (1080, 1920)
            and (frame[390:724:6, 540:1290:6, :3].min(axis=2) > 208).mean() > .79)


def _words(frame, task, x, y, r, b):
    if _read is _OCR_READ and not callable(getattr(task, 'ocr', None)):
        return ()
    return _read(frame, task, x, y, r, b)


def _norm(text):
    return ''.join(normalize('NFKC', text).split())


def _joined(frame, task, x, y, r, b):
    return ''.join(_norm(w) for w in _words(frame, task, x, y, r, b))


def _complete_header(frame, task):
    if not task:
        return False
    joined = _joined(frame, task, 820, 150, 1130, 316)
    if '营业完成' not in joined or '经营评分' not in joined:
        return False
    rest = joined.replace('营业完成', '', 1).replace('经营评分', '', 1)
    return not _WORD_CHAR.search(rest)


def _parse_amount(words):
    parts = [w for raw in words if (w := _norm(raw))]
    if not parts:
        return None
    if len(parts) == 1:
        text = parts[0]
    elif len(parts) == 2 and parts[1].lstrip(',') == '000':
        text = parts[0] + parts[1]
    elif len(parts) == 3 and parts[1] == ',' and parts[2] == '000':
        text = ''.join(parts)
    else:
        return None
    if not _AMOUNT_RE.fullmatch(text):
        return None
    value = int(text.replace(',', ''))
    return value if value in _AMOUNTS else None


def _layout(frame, task, hit):
    if frame is None or frame.shape[:2] != (1080, 1920):
        return None
    if error_dialog(frame):
        return None
    if not hit('coffee_complete', 839, 151, 1080, 244, .90):
        return None
    if not hit('coffee_stars', 960, 216, 1138, 300, .83):
        # 速刷可能仅一星，仍必须看清标题和经营评分。按钮和费用另行独立确认。
        if not _complete_header(frame, task):
            return None
    # 两种布局一起搜索，出现两个领取目标时由 unique_hit 拒绝。
    claim = hit('coffee_claim', 1110, 945, 1496, 1040, .84)
    paid = hit('coffee_paid', 853, 520, 1067, 652, .85)
    if bool(claim) == bool(paid):
        return None
    skip = hit('coffee_skip', 520, 945, 752, 1040, .85)
    if claim and 1270 <= claim[0] <= 1320:
        again = hit('coffee_again', 853, 946, 1067, 1039, .84)
        if again and skip:
            return 'three', claim, again, None
        return None
    if claim:
        if (1180 <= claim[0] <= 1240 and not hit('coffee_again', 853, 946, 1067, 1039, .84)
                and (_joined(frame, task, 560, 956, 820, 1022) in ('跳过', '跳过并退出', '退出')
                     or _joined(frame, task, 490, 956, 745, 1022) in ('跳过', '跳过并退出', '退出'))):
            return 'two', claim, None, None
        return None
    # “跳过并退出”也会匹配“退出”，必须排除跳过并核对两个按钮。
    exit_point = hit('coffee_exit', 616, 945, 795, 1040, .85)
    again = hit('coffee_again', 1110, 946, 1310, 1039, .84)
    if exit_point and again and not skip:
        return 'paid', None, again, exit_point


def result_view(frame, task, hit):
    layout = _layout(frame, task, hit)
    if layout:
        kind, _, again, exit_point = layout
        return {'page': 'result', 'won': True, 'again': again, 'next': None, 'last': None,
                'exit': exit_point, 'layout': kind}


def paid_exit(frame, task):
    """只认已到账布局，不用未读清的金额判断能否退出。"""
    from src.daily_flow.template_match import Feature, unique_hit

    def hit(name, x, y, r, b, threshold):
        spec = Feature('sp_auto_' + name, (x/1920, y/1080, r/1920, b/1080))
        return unique_hit(frame, task.executor.feature_set, spec, threshold)

    view = result_view(frame, task, hit)
    if view and view['layout'] == 'paid':
        return view['exit']


def _price(frame, task, layout):
    kind, claim, _, _ = layout
    dx = 0 if kind == 'three' else claim[0]-1298
    # 分行取字，避开右侧指针与 1/1 上方的宝箱花纹。
    text = _joined(frame, task, 1190+dx, 900, 1384+dx, 953)  # 小窗口里两段字常连成一个词
    matched = _PRICE_RE.fullmatch(text)
    if not matched:
        return None
    raw = matched[1] or matched[2]
    return next((n for n in COSTS if raw == str(n)), None)


def price(frame, task, hit):
    """结算页上是哪一档价格，只用来认关，不用来领奖。单独一个数字偶尔读不出来，那就看奖励数量，每点 1000。"""
    layout = _layout(frame, task, hit)
    if layout and layout[1]:
        amount = _parse_amount(_words(frame, task, 895, 705, 1034, 768))
        return _price(frame, task, layout) or (amount // 1000 if amount else None)


def balance(frame, task):
    parts = [w for raw in _words(frame, task, 1735, 29, 1843, 91) if (w := _norm(raw))]
    if len(parts) == 1:
        return parse_balance(parts[0])
    if len(parts) == 2 and (parts[0].endswith('/') or parts[1].startswith('/')):
        return parse_balance(parts[0] + parts[1])
    if len(parts) == 3 and parts[1] == '/':
        return parse_balance(''.join(parts))


def read_reward(frame, task, hit, *, why=None):
    """价格和奖励数量各读各的，对得上、份数是 1/1 才算数。不得按关卡或营业模式推定单价。

    why 为列表时，返回 None 前追加没有确认的那一项，只供提示。"""
    def miss(item):
        if why is not None:
            why.append(item)

    layout = _layout(frame, task, hit)
    if not layout:
        return miss('结算页标题或按钮')
    kind, claim, _, _ = layout
    reading = balance(frame, task)
    if reading is None:
        return miss('空闲行程余额')
    energy, cap = reading
    if claim:
        if not 968 <= claim[1] <= 1010:
            return miss('领取按钮位置')
        dx = 0 if kind == 'three' else claim[0]-1298
        cost = _price(frame, task, layout)
        if cost is None:
            return miss('领取价格')
        if energy < cost:
            return miss(f'空闲行程不足 {cost}')
        digits = frame[925:952, 1332+dx:1362+dx, :3]
        if ((digits[:, :, 2] > 150) & (digits[:, :, 1] < 100)).sum() > 30:
            return miss('价格显示为红色')
        if _joined(frame, task, 1228+dx, 958, 1346+dx, 1012) != '领取奖励':
            return miss('领取按钮文字')
        if _joined(frame, task, 895, 574, 1026, 657) not in ('1/1耗费空闲行程', '耗费空闲行程1/1'):
            return miss('领取份数')
        if _parse_amount(_words(frame, task, 895, 705, 1034, 768)) != cost*1000:
            return miss('奖励数量')
        return Reward('ready', energy, cap, cost, claim, 0, kind == 'two')
    title = _joined(frame, task, 864, 372, 1054, 450)
    amount = _parse_amount(_words(frame, task, 899, 534, 1026, 648))
    if title != '获得道具' or amount is None:
        return miss('到账画面')
    return Reward('paid', energy, cap, 0, None, amount)


def verified(before, after):
    """核对领取前后界面和行程差额。仅说明显示获得道具，不等于已核对库存。"""
    return bool(before and after and before.state == 'ready' and before.point
                and before.cost in COSTS and before.amount == 0 and after.state == 'paid'
                and after.point is None and after.cost == 0 and after.amount == before.cost*1000
                and after.cap == before.cap and 0 <= after.energy < before.energy <= 999
                and before.energy - after.energy == before.cost)


def _claimable(value):
    if (not value or value.state != 'ready' or value.cost not in COSTS
            or not value.cost <= value.energy <= 999 or value.amount != 0 or not value.point):
        return False
    x, y = value.point
    return (1180 <= x <= 1240 if value.two_buttons else 1270 <= x <= 1320) and 968 <= y <= 1010


def claim_once(task, native, lease, journal, read, guard, budget) -> int:
    """read 每次使用新的游戏帧，须接受关键字 why（见 read_reward）。
    只返回已核验的消耗，结果不明时停机并保留记录。未提交时返回 0，text 为没有确认的那一项。"""
    max_count = getattr(task, 'max_claims', 10)

    def allowed():
        config = task.config
        if getattr(task, 'idle_clear', False) is True:
            config = {'领取次数': idle_limit(config)}
        return claim_allowed(config, budget, COST, max_count=max_count)

    task._coffee_last_energy = None
    if not allowed():
        return 0
    scope = journal.coffee_reward() if hasattr(journal, 'coffee_reward') else journal
    retry = WindowRetry(task)

    def check():
        lease.assert_valid()
        guard()

    def observe(why=None):
        return read_guarded(retry, check, read if why is None else lambda: read(why=why))

    scope.assert_clear()
    # 此时什么都没有提交，可以重读。仍须连续三帧读到同样的内容才点击，点击后不走这里。
    for attempt in range(1, REREADS+1):
        why = []
        before = observe(why)
        if getattr(task, 'idle_clear', False) is True and before and 0 < before.cost < COST:
            before, why = None, ['领取价格']    # 速清只刷 20 点的「理论与实践」，停在别的关时不领
        if _claimable(before):
            task.sleep(.12)
            if observe(why) == before and observe(why) == before:
                break
            why = why or ['前后读数不一致']
        missing = why[-1] if why else ''
        task.info_set('领奖前复核', f'未确认{missing or "可领取的画面"}，重新读取 {attempt}/{REREADS}')
        task.sleep(.15)
    else:
        return Claim(0, NOT_SUBMITTED, None, missing)
    if not allowed():
        return 0
    shared = reward_budget.shared_resource(task, 'idle_trip')
    if shared is not None and shared.available(balance=before.energy, authorized=budget) < before.cost:
        reason = shared.blocked(before.cost, balance=before.energy, authorized=budget)
        if not shared.exhausted(before.cost, before.energy):
            return Claim(0, NOT_SUBMITTED, None, reason)
        task._coffee_last_energy = Balance(before.energy, before.cap)
        return Claim(0, NOT_SUBMITTED, 'shared_budget', reason)
    plan = ActionPlan('coffee', 'coffee_reward', 'result', 'coffee_claim',
                      f'空闲行程 {before.energy} → {before.energy-before.cost}，获得道具 {before.cost*1000}',
                      mutating=True)
    token = scope.begin(plan)
    if not token:
        raise RuntimeError('咖啡工坊领奖记录缺失，未提交')
    try:
        def input_guard():
            check()
            if not allowed():
                raise RuntimeError('咖啡领取次数或剩余行程无效')
            if shared is not None and (reward_budget.shared_resource(task, 'idle_trip') is not shared or shared.pending != token):
                raise RuntimeError('咖啡领奖共享预算已变化')

        if shared is not None and not shared.begin(token, before.cost, balance=before.energy, authorized=budget):
            reason = shared.blocked(before.cost, balance=before.energy, authorized=budget)
            raise RuntimeError(reason or '咖啡领奖记录未能绑定共享预算')
        input_guard()
        native.click_client('coffee_claim', before.point, input_guard)
        previous = None
        for _ in range(26):
            task.sleep(.15)
            after = observe()
            if after and after.cap != before.cap:
                break
            if verified(before, after):
                if after == previous:
                    if shared is not None and not shared.confirm(token, balance=after.energy, verified=True):
                        raise RuntimeError('空闲行程扣减与共享预算不符')
                    scope.confirm(token, plan.expected_effect)
                    task._coffee_last_energy = Balance(after.energy, after.cap)
                    return before.cost
                previous = after
            else:
                previous = None
        raise RuntimeError('未确认连续两帧一致的到账画面')
    except Exception as error:
        scope.mark_uncertain(token, '咖啡工坊领奖未核验：' + type(error).__name__)
        raise RuntimeError('咖啡工坊领奖结果不明，保留待核验记录，不重试') from error
