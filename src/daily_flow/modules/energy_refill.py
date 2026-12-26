"""用稳定剂（体力药）补精力。只认整句「消耗1稳定剂补充60精力」，选中其他补充方式（如黄色货币）时一律不确认。"""
from dataclasses import dataclass
import re
from time import monotonic

from src.daily_flow.contracts import ActionPlan
from src.daily_flow.ocr import blank_hint, read_region_words

LIMIT = '体力药上限（每次运行，0不用）'
LIMIT_MAX = 10
GAIN = 60           # 一瓶稳定剂补充的精力
FULL = 240          # 补后不超过自然上限
TITLE = '精力补充'
SENTENCE = '消耗1稳定剂补充60精力'


@dataclass(frozen=True)
class Refill:
    page: str = 'unknown'   # choose 选补充方式 / amount 选数量 / obtained 已获得
    owned: int | None = None
    energy: int | None = None


def _text(frame, task, box):
    return ''.join(read_region_words(frame, task, *box))


def _energy(text):
    m = re.fullmatch(r'(\d{1,3})/240', text)
    return int(m[1]) if m else None


def read(frame, task):
    """每个页面都要标题、正文、按钮同时对上。标题栏先看，普通画面只多做一次小块文字识别。"""
    if _text(frame, task, (470, 268, 640, 318)) == TITLE:
        owned = _text(frame, task, (838, 506, 940, 536))
        if (_text(frame, task, (740, 568, 1180, 612)) == SENTENCE and owned.isdigit()
                and _text(frame, task, (1060, 738, 1204, 790)) == '确认'):
            return Refill('choose', int(owned), _energy(_text(frame, task, (1644, 36, 1738, 86))))
        return Refill()
    if _text(frame, task, (565, 312, 732, 362)) == TITLE:
        ratio = re.fullmatch(r'1/(\d+)', _text(frame, task, (830, 486, 892, 518)))
        if (ratio and _text(frame, task, (790, 524, 890, 556)) == '稳定剂'
                and re.fullmatch(r'兑换次数:?1', _text(frame, task, (870, 574, 1050, 612)))
                and _text(frame, task, (1060, 694, 1204, 746)) == '确认'):
            return Refill('amount', int(ratio[1]), _energy(_text(frame, task, (1788, 36, 1880, 86))))
        return Refill()
    if (_text(frame, task, (890, 208, 1030, 262)) == '已获得'
            and blank_hint(_text(frame, task, (850, 970, 1070, 1012)), '点击空白区域关闭')):
        return Refill('obtained')
    return Refill()


def allowed(config):
    value = config.get(LIMIT, 0)
    return value if type(value) is int and 0 <= value <= LIMIT_MAX else 0


PLUS = {'prep': (1682, 61), 'scroll': (1682, 61), 'list': (1682, 61), 'difficulty': (1739, 61), 'enter': (1739, 61)}


def bottles(balance, cost, runs, reserve, limit):
    return bottles_for_costs(balance, (cost,) * runs, reserve, limit)


def bottles_for_costs(balance, costs, reserve, limit):
    """按顺序尽量多打，返回打完这些场次所需的最少瓶数。"""
    needed = reserve
    best = 0
    for cost in costs:
        needed += cost
        if needed <= balance:
            continue
        count = (needed - balance + GAIN - 1) // GAIN
        if count > limit or balance + count * GAIN > FULL:
            break
        best = count
    return best


def before_training(task, native, journal, sample, guard, policy, used=None, costs=None, *, all_energy=False, shared_reserve=0):
    """历练开始前在列表页或入场页按计划场数补精力。上限 0、余额够用或读不到余额时什么都不做。

    used：本次运行已提交的用药，换副本时沿用同一份，合计不超过上限。
    costs：次数消耗计划逐场扣费序列；给出时按它计算能多打一场的最少瓶数。"""
    used = [] if used is None else used
    limit = allowed(task.config) - len(used)
    if limit <= 0 or policy.cost is None or policy.budget is None:
        return
    until, view = monotonic()+4, None
    while monotonic() < until:
        fresh = sample()
        if fresh == view and view.page in PLUS and view.energy is not None:
            break
        view = fresh
        task.sleep(.1)
    else:
        return
    if costs is None:
        runs = min(policy.runs, policy.budget // policy.cost)
        count = bottles(view.energy, policy.cost, runs, policy.reserve, limit)
        if count and shared_reserve > policy.reserve:
            count = bottles(view.energy, policy.cost, runs, shared_reserve, count)
    else:
        budget = policy.budget
        runs = 0
        for cost in costs[:policy.runs]:
            if cost > budget:
                break
            budget -= cost
            runs += 1
        costs = costs[:runs]
        count = bottles_for_costs(view.energy, costs, policy.reserve, limit)
        if count and shared_reserve > policy.reserve:
            count = bottles_for_costs(view.energy, costs, shared_reserve, count)
    if not count:
        return
    from src.daily_flow.frame_gate import FrameGate
    from src.resolution import supported_size
    gate = FrameGate()

    def frame():
        value = gate.accept(task.next_frame(), task.executor, client_size=native.size)
        if (value.shape[:2] != (1080, 1920) or not supported_size(native.size)
                or task.executor.method.hwnd_window is not native.hwnd_window
                or native.hwnd_window.hwnd != native.target):
            raise RuntimeError('补充精力时窗口或客户区变化')
        return value
    plan_text = '按全部可支付精力' if all_energy else f'计划 {runs} 场'
    task.info_set('体力药', f'精力 {view.energy}，{plan_text}，准备用 {count} 瓶')
    refill(task, native, journal, frame, guard, PLUS[view.page], view.energy, count, used)


def refill(task, native, journal, frame, guard, plus, balance, count, used=None):
    """从带「+」的页面补 count 瓶，返回补充后的精力。frame() 返回一张新画面。

    每瓶都写待核记录，并核对药数减 1、精力加 60（容许自然恢复 1 点）；对不上就停，不重试。"""
    def wait(*pages, timeout=6):
        until, last = monotonic()+timeout, None
        while monotonic() < until:
            guard()
            view = read(frame(), task)
            if view.page in pages and view == last:
                return view
            last = view
            task.sleep(.1)
        raise RuntimeError('未确认体力药页面，停止补充')

    def click(name, point):
        guard()
        native.click_client(name, point, guard)
        task.sleep(.3)

    journal.assert_clear()
    click('energy_plus', plus)
    view = wait('choose')
    for index in range(count):
        if view.energy is None or not 0 <= view.energy-balance <= 1 or not view.owned:
            raise RuntimeError(f'体力药页精力或药数对不上（应为 {balance}，读到 {view.energy}），未使用')
        before = view
        click('energy_choose', (1131, 763))
        amount = wait('amount')
        if amount.owned != before.owned:
            raise RuntimeError('体力药数量前后不一致，未使用')
        token = journal.begin(ActionPlan('training', 'energy_potion', 'amount', 'energy_confirm',
                                         f'使用 1 瓶稳定剂，使用前 {before.owned} 瓶、精力 {before.energy}', mutating=True))
        if not token:
            raise RuntimeError('未取得体力药使用记录')
        if used is not None:
            used.append(token)  # 按下前就记，结果不明也算用过
        try:
            click('energy_confirm', (1131, 719))
            until = monotonic()+10
            while True:
                view = wait('choose', 'obtained', timeout=max(.1, until-monotonic()))
                if view.page == 'obtained':
                    click('energy_obtained', (960, 900))
                elif view.owned == before.owned-1 and view.energy is not None and 0 <= view.energy-before.energy-GAIN <= 1:
                    break
            journal.confirm(token, f'药数 {before.owned}→{view.owned}，精力 {before.energy}→{view.energy}')
        except Exception:
            journal.mark_uncertain(token, '体力药使用结果未明，不重试')
            raise
        balance = view.energy
        task.info_set('体力药', f'已用 {index+1} 瓶，剩 {view.owned} 瓶，精力 {balance}')
    click('energy_close', (1449, 294))
    # 「已获得」会在关掉补充页后才弹出。等到带「+」的页面重新露出且精力读数一致才算完。
    x = plus[0]-111
    began, seen = monotonic(), 0
    while monotonic()-began < 10:
        guard()
        now = frame()
        if read(now, task).page == 'obtained':
            click('energy_obtained', (960, 900))
            seen = 0
            continue
        energy = _energy(_text(now, task, (x, 34, x+92, 83)))
        seen = seen+1 if energy is not None and 0 <= energy-balance <= 1 else 0
        if seen >= 2 and monotonic()-began > 1.5:
            return energy
        task.sleep(.1)
    raise RuntimeError('用药后未确认回到原页面，停止')
