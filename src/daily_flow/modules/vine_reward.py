"""红藤整局结算。失败也可能有奖励，桌边回合胜利不能作为整局结算。"""
from dataclasses import dataclass, replace
from decimal import Decimal
import re
from time import monotonic

from src.daily_flow import reward_budget
from src.daily_flow.contracts import ActionPlan
from src.daily_flow.idle_balance import read_idle_balance as _energy
from src.daily_flow.reconnect import Reconnected
from src.daily_flow.reward_budget import claim_allowed
from src.daily_flow.reward_result import NOT_SUBMITTED, PENDING, VERIFIED, Claim

NEEDS = ('vine_reward_claim', 'vine_reward_preview', 'vine_reward_coin')
COST = 5            # 每份奖励的空闲行程。「领取次数」按份数授权，一次可领多份（#230）
AMOUNT = 5000       # 每份道具数量
# #230 的 1920×1080 画面，减号中心 (795, 524)。只允许在按钮中心落点。
MINUS_AREA = (792, 521, 799, 528)
STABLE_SECONDS = 5  # 结算淡入时只看新画面，慢机器每张约需 0.4 秒。
REREADS = 3         # 写记录后，点击前复核缺失读数的次数上限。
# 从首次读数到核验回执之间，允许空闲行程自然恢复的点数。
REGEN = 1
# 到账页的道具数量、金币图标和免费退出按钮。
AMOUNT_BOX, COIN_BOX, EXIT_BOX = (894, 578, 1032, 633), (856, 436, 1071, 603), (595, 948, 811, 1020)
MISMATCH = -1       # 到账道具数量读到了数字，但不是整份数
# 一次领取多份而道具数量没读到时，连续这么多帧都如此才以行程为准，给数字留出显示时间。
UNREAD_FRAMES = 8
# 每次点「－」后等待读数更新的新帧数上限。
ADJUST_READS = 10
OUTCOMES = ('竞秘失败', '竞秘胜利', '竞秘成功')

# 红藤的已核验需要连续两帧新画面确认道具到账且行程按单笔扣减。
REASONS = {
    'unauthorised': '未开启红藤领奖或本轮行程上限不足',
    'round_win': '当前是回合胜利，不是整局结算',
    'notice': '出现确认提示，请手动核对',
    'unstable': '整局结算未稳定',
    'energy': '空闲行程不足 5 点',
    'price': '标价与份数不符，每份 5 点',
    'page': '整页复读与局部读数不一致',
    'page_missing': '整页复读没有读清份数和标价，无法印证',
    'claimed': '本局奖励已领取',
    'receipt': '提交后回执不明',
    'unknown': '证据不足，无法确认领奖页',
    'price_missing': '标价或份数读数缺失',
    'energy_missing': '空闲行程读数缺失',
    'no_minus': '需要先减少份数，但未确认减号按钮',
    'adjust': '调整份数后读数不符',
}
# 写记录后只复读缺失的数字。结算未稳定只在写记录前等待。
TRANSIENT = ('price_missing', 'energy_missing', 'page_missing')


class Reason(str):
    """REASONS 的原因代码，另带读数供提示。比较和查表与普通代码相同。"""
    detail = ''

    def __new__(cls, code, detail):
        value = super().__new__(cls, code)
        value.detail = detail
        return value


@dataclass(frozen=True)
class Reward:
    state: str
    outcome: str
    energy: int
    point: tuple[int, int] | None = None
    shares: int = 1             # ready 为选中份数；paid 为到账道具折合的份数，见 _paid_shares
    total: int | None = None    # 有份数控件时的可领总数
    minus: tuple[int, int] | None = None

    @property
    def cost(self):
        return self.shares * COST


class RewardUncertain(RuntimeError):
    """已写待核记录并交给输入驱动，但未核验到账。记录保留，不重发。"""
    stage = PENDING

    def __init__(self, detail, note=''):
        self.reason, self.detail = 'receipt', detail
        super().__init__(f'红藤领奖结果不明（{PENDING}：{detail}），保留待核记录，不重发；本笔行程消耗未确认{note}')


def _unsent(reason, note=''):
    detail = getattr(reason, 'detail', '')
    return Claim(0, NOT_SUBMITTED, str(reason), f"{NOT_SUBMITTED}：{REASONS[reason]}{f'：{detail}' if detail else ''}{note}")


def _round_win(hit):
    """只读诊断：整局结算标志缺失时，是否为桌边回合胜利。区域和阈值同 vine.Player 的回合胜利判断。"""
    try:
        banner = hit('vine_win_banner', 301, 454, 597, 562, threshold=.83)
        clue = hit('vine_win_clue', 1233, 397, 1540, 502, threshold=.70)
    except Exception:
        return 'unknown'
    return 'round_win' if banner and clue else 'unknown'


def _paid_shares(words):
    """到账道具数量折合的份数：0 表示没有读到任何数字，MISMATCH 表示读到了数字却不是整份数。

    只认 40000、40,000、4万、×40000 这几种写法；30、39999、残缺或夹杂其他字符的数字都是矛盾，不能当作没读到。"""
    text = ''.join(words)
    if not re.search(r'[0-9]', text):
        # 整段都是像数字的字母，多半是读错的数量，不能当作没读到。
        return MISMATCH if re.fullmatch(r'[OolISBZ]+', re.sub(r'[×xX,.万]', '', text)) else 0
    found = re.fullmatch(r'[×xX]?(?:([1-9][0-9]{0,2}(?:,[0-9]{3})+|[1-9][0-9]*)|([1-9][0-9]{0,3}(?:[.][0-9]{1,4})?)万)', text)
    if not found:
        return MISMATCH
    amount = Decimal(found[1].replace(',', '')) if found[1] else Decimal(found[2])*10000
    return int(amount // AMOUNT) if amount % AMOUNT == 0 else MISMATCH


def _page_doubt(frame, task, preview):
    """用整页复读印证局部读数，返回原因代码；印证成立时返回 None。

    局部裁切可能让份数和标价同时少一位，仍然互相对得上（15/15、75 读成 1/15、5）。整页读出不同数字即冲突；
    多份须份数、总数、标价都读出；单份至少读出份数或标价之一，另一个只能是完全没有文字。
    读不全或读出残缺文字只算暂缺，由调用方取新帧。"""
    from src.daily_flow.modules.vine_skip import Preview, page_preview
    page = page_preview(frame, task) if callable(getattr(task, 'ocr', None)) else Preview(None, None, None)
    pairs = [(preview.selected, page.selected), (preview.cost, page.cost), (preview.total, page.total)]
    both = f'局部{preview}；整页{page}'
    if any(other is not None and other != mine for mine, other in pairs):
        return Reason('page', both)
    confirmed = [page.selected is not None, page.cost is not None]
    if page.unclear or not (all(confirmed) if preview.selected > 1 else any(confirmed)):
        return Reason('page_missing', both + ('，另有认不出的文字' if page.unclear else ''))
    return None


def _preview_reason(quantity, fee):
    """只读诊断：奖励预览未通过时，区分多份预览、标价不符、读数缺失。"""
    from src.daily_flow.modules.vine_skip import parse_preview
    preview = parse_preview(quantity, fee)
    seen = str(preview)
    if preview.selected and preview.selected > 1:
        if preview.cost is None:
            return Reason('price_missing', seen)
        return Reason('unstable' if preview.agrees else 'price', seen)
    if fee and fee != f'消耗:{COST}':
        return Reason('price', seen)
    if not quantity or not fee:
        return Reason('price_missing', seen)
    return 'unstable'


def _seen_amount(frame, task, hit):
    """到账页证据不全时，单独看道具数量框，返回 _paid_shares 的折合份数；不像到账页或没有数字时为 0。

    只用来发现矛盾，不能证明到账。完整到账页要求的胜负标题、「获得道具」、行程余额、金币、按钮等，缺哪一项都照样看。
    奖励预览页也有胜负标题和「获得道具」，同一位置还显示份数，所以至少要有一项只在到账页出现的证据：
    金币图标、免费退出按钮，或「退出」「重新挑战」字样。份数写法、标价或「跳过」「领取奖励」还在时，
    画面仍是预览或正在切换，数字可能是份数，不算。
    份数和总份数各不超过两位：读到四位以上的数字或「万」时不可能是份数，不论画面上还有什么都算。"""
    from src.daily_flow.modules.vine_skip import FEE, LEFT_LABEL, RIGHT_LABEL
    from src.daily_flow.ocr import read_region_words as _read
    if frame is None or frame.shape[:2] != (1080, 1920):
        return 0
    words = _read(frame, task, *AMOUNT_BOX)
    shares = _paid_shares(words)
    text = ''.join(words)
    if not shares or re.fullmatch(r'[0-9]{1,3}/[0-9]{1,3}', text):
        return 0
    if '万' in text or len(re.findall(r'[0-9OolISBZ]', text)) >= 4:
        return shares
    left, right = (''.join(_read(frame, task, *box)) for box in (LEFT_LABEL, RIGHT_LABEL))
    if '跳过' in left or '领取' in right or '消耗' in ''.join(_read(frame, task, *FEE)):
        return 0
    return shares if ('退出' in left or '重新挑战' in right or hit('vine_reward_coin', *COIN_BOX, threshold=.88)
                      or hit('vine_exit_free', *EXIT_BOX)) else 0


def share_minus(frame):
    """在已核验的多份预览上确认亮色圆环和唯一横线。拒绝灰色、加号和遮挡。"""
    import cv2
    import numpy as np

    if not isinstance(frame, np.ndarray) or frame.shape != (1080, 1920, 3):
        return None
    patch = frame[497:552, 768:823]
    y, x = np.ogrid[-27:28, -27:28]
    radius = np.hypot(x, y)
    brightness = patch.min(axis=2)
    # 圆环半径约 22，每个象限都应有连续可见的边。
    # 4K 缩放会柔化细圆环，只对环边锐化，横线仍用原图核对。
    edge = cv2.addWeighted(brightness, 1.5, cv2.GaussianBlur(brightness, (3, 3), 0), -.5, 0)
    ring = (edge >= 105) & (radius >= 20) & (radius <= 24)
    if any(part.sum() < 22 for part in (ring[:27, :27], ring[:27, 28:], ring[28:, :27], ring[28:, 28:])):
        return None
    bar = (brightness >= 135) & (radius < 19)
    if (bar[25:30, 16:39].sum() >= 60 and bar[26:29, 19:36].all()
            and not (bar & ((abs(y) > 3) | (abs(x) > 12))).any()):
        return 795, 524


def read_reward(frame, task, hit, *, why=None, many=False):
    """返回 Reward 或 None。why 为列表时，返回 None 前追加一个 REASONS 原因代码；
    额外的诊断识别只在 why 给出且原判断未通过时进行，不改变原读取顺序和返回值。
    many 为真（刚提交了多份）时，到账道具数量不是单份 5000 也返回，由调用方核对；
    到账页证据不全但读到了数量时返回 state 为 'amount' 的读数，只能用来发现矛盾。"""
    value = _read_page(frame, task, hit, why, many)
    if many and value is None:
        shares = _seen_amount(frame, task, hit)
        if shares:
            return Reward('amount', '', -1, shares=shares)
    return value


def _read_page(frame, task, hit, why, many):
    from src.daily_flow.ocr import read_region_words as _read

    def miss(code):
        if why is not None:
            why.append(code)
        return None

    if frame is None or frame.shape[:2] != (1080, 1920):
        return miss('unknown')
    if hit('vine_notice', 870, 355, 1050, 469, threshold=.86):
        return miss('notice')
    if not hit('vine_items', 837, 353, 1082, 465, threshold=.84):
        return miss(_round_win(hit) if why is not None else 'unknown')
    title = _read(frame, task, 880, 175, 1048, 225)
    if title not in tuple((t,) for t in OUTCOMES):
        return miss('unstable')
    failed = hit('vine_failed', 806, 140, 1114, 251, threshold=.85)
    if bool(failed) != (title[0] == '竞秘失败'):
        return miss('unstable')
    energy = _energy(frame, task)
    if energy is None:
        return miss('energy_missing')
    claim = hit('vine_reward_claim', 1225, 941, 1387, 1024, threshold=.86)
    cost = hit('vine_cost', 1200, 891, 1410, 967)
    preview = hit('vine_reward_preview', 886, 651, 1034, 757, threshold=.88)
    coin = hit('vine_reward_coin', *COIN_BOX, threshold=.88)
    from src.daily_flow.modules.vine_skip import FEE, QUANTITY, THREE_FEE, parse_preview, result_action, three_buttons
    reason = None
    win = not coin and not failed and energy >= COST
    quantity = ''.join(_read(frame, task, *QUANTITY)) if win else ''
    three = win and three_buttons(frame)
    # 有份数的胜利页即使只选了 1 份，也不能靠旧版 5000 道具模板跳过复核。
    if claim and cost and preview and not coin and not quantity and not three:
        if energy < COST:
            reason = 'energy'
        elif not (hit('vine_exit', 536, 946, 714, 1031)
                  and hit('vine_again', 848, 948, 1090, 1025, threshold=.84)
                  and frame[977:1005, 1194:1242, :3].mean() >= 175):
            reason = 'unstable'
        else:
            fee = ''.join(_read(frame, task, 1235, 906, 1380, 953))
            if fee != '消耗:5':
                reason = 'price' if fee else 'price_missing'
            elif _read(frame, task, 1210, 957, 1402, 1020) != ('领取奖励',):
                reason = 'unstable'
            else:
                amount = _read(frame, task, 908, 716, 1012, 770)
                if amount == (str(AMOUNT),):
                    return Reward('ready', title[0], energy, claim)
                reason = 'price' if amount else 'price_missing'
    if win:
        action = result_action(frame, task)
        fee = ''.join(_read(frame, task, *(THREE_FEE if three else FEE)))
        shown = parse_preview(quantity, fee)
        if shown.agrees and action == ('skip_exit' if three else 'skip'):
            reason = _page_doubt(frame, task, shown)
            if reason is None:
                point = (1298, 1009) if three else (1330, 989)
                minus = share_minus(frame) if shown.selected > 1 else None
                return Reward('ready', title[0], energy, point, shown.selected, shown.total, minus)
        if why is not None and reason is None:
            reason = _preview_reason(quantity, fee)
    # 到账后只剩退出和重新挑战。鼠标可能遮住重试文字，不把它当成必须点击的操作。
    if coin and not (claim or cost or preview) and hit('vine_exit_free', *EXIT_BOX):
        if _read(frame, task, 883, 371, 1040, 456) == ('获得道具',):
            amount = _read(frame, task, *AMOUNT_BOX)
            if amount == (str(AMOUNT),):
                return Reward('paid', title[0], energy)
            if many:
                return Reward('paid', title[0], energy, shares=_paid_shares(amount))
    if reason is None:
        reason = 'unstable' if coin else ('energy' if energy < COST else 'unknown')
    return miss(reason)


def _ready_reason(value, why):
    """读数不能作为提交依据时返回原因代码，可以时返回 None。"""
    if not value:
        return why[-1] if why and why[-1] in REASONS else 'unknown'
    if value.state == 'paid':
        return 'claimed'
    if value.state != 'ready':
        return 'unknown'
    if value.outcome not in OUTCOMES:
        # 防御：真实 read_reward 的标题已限于 OUTCOMES，此分支只防替身或日后改动传入回合胜利。
        return 'round_win' if '回合' in str(value.outcome) else 'unknown'
    if type(value.energy) is not int or not 0 <= value.energy <= 300:
        return 'unknown'
    if type(value.shares) is not int or value.shares < 1:
        return 'unknown'
    if value.energy < COST:
        return 'energy'
    if not value.point:
        return 'unknown'
    x, y = value.point
    if not (1280 <= x <= 1332 and 968 <= y <= 1010):
        return 'unknown'
    return None


def _goal(view, budget):
    """本次应领份数：不超过选中份数、可领总数、本轮剩余授权和空闲行程，只会减少，不会增加。"""
    return min(view.shares, view.total or view.shares, budget // COST, view.energy // COST)


def _allowance(view, budget):
    return (f'已选 {view.shares}/{view.total or "?"} 份、标价 {view.cost} 点，本轮剩余授权 {budget//COST} 份（{budget} 点），'
            f'空闲行程 {view.energy} 点')


def _stable(task, observe, enabled, expected=None):
    """写记录前取连续三张相同的可领画面。减号落位时只复核原读数，暂缺才重新等三张。"""
    deadline = monotonic() + STABLE_SECONDS
    previous, same = None, 0
    needed = 1 if expected is not None else 3
    reason = None
    while monotonic() < deadline:
        if not enabled():
            return _unsent('unauthorised')
        why = []
        current = observe(why)
        if not enabled():
            return _unsent('unauthorised')
        reason = _ready_reason(current, why)
        if reason is None:
            if expected is not None and current != expected:
                raise RuntimeError('调整份数前读数变化，未点击')
            same = same + 1 if current == previous else 1
            if same == needed and monotonic() <= deadline:
                return current
            previous = current
        elif reason == 'unstable' or reason in TRANSIENT:
            previous, same, needed = None, 0, 3
        else:
            return _unsent(reason)
        remaining = deadline - monotonic()
        if remaining > 0:
            task.sleep(min(.12, remaining))
    return _unsent(reason or 'unstable', f'，已等待 {STABLE_SECONDS} 秒')


class _MinusStopped(Exception):
    """减号尚未按下，把复核失败的原因交还给领奖流程。"""


def _reduce(task, native, observe, check, view, goal, enabled):
    """逐次点「－」把份数减到 goal，返回最终稳定读数、调整失败原因或未提交结果。不涉及消费，不写待核记录。

    每次点击前复核读数未变；点击后须在新画面上恰好少一份，标价、总数和行程都对得上，再点下一次。
    最多点 view.shares-goal 次，读到 goal 就停，不会多点。"""
    left, top, right, bottom = MINUS_AREA
    for _ in range(view.shares - goal):
        x, y = view.minus or (-1, -1)
        if not (left <= x < right and top <= y < bottom):
            return 'no_minus'

        def guard(now=view):
            check()
            if not enabled():
                raise _MinusStopped(_unsent('unauthorised'))
            if isinstance(getattr(native, 'point', None), tuple):
                result = _stable(task, observe, enabled, now)
                if isinstance(result, Claim):
                    raise _MinusStopped(result)
        try:
            native.click_client('vine_minus', view.minus, guard)
        except _MinusStopped as stopped:
            return stopped.args[0]
        # 减到单份后减号可能置灰，仍须核对原总数。
        wanted = (replace(view, shares=view.shares-1) if view.shares > 2
                  else replace(view, shares=1, minus=None))
        seen = None
        for _ in range(ADJUST_READS):
            task.sleep(.12)
            now = observe()
            if now == wanted and now == seen:
                break
            if now is not None and now not in (view, wanted):
                return 'adjust'         # 跳了几份、增加了，或总数、行程变化
            seen = now
        else:
            return 'adjust'
        view = now
    return view


def _receipt(after, expected, risen):
    """到账画面能证明什么。

    'exact'   道具数量恰为预期份数，行程恰好少掉费用，或另外自然恢复了 REGEN 点（含点击前已看到的）；
    'unread'  没有读到道具数量，行程恰好少掉费用，不容许自然恢复：只能证明消耗；
    'amount'  读到的道具数量不符；'wait' 行程多出恢复的点数，要等道具数量读清；'energy' 行程不符。"""
    gained = after.energy - expected.energy
    if gained not in ({REGEN} if risen else {0, REGEN}):
        return 'energy'
    if after.shares == expected.shares:
        return 'exact'
    if after.shares:
        return 'amount'
    return 'wait' if gained else 'unread'


def leave_unpaid(task, native, journal, read_frame, matcher, guard):
    """共享额度不够领这一份时放弃它，停在能退出的结算页。返回空，或没有确认的那一步。

    胜利预览只有「跳过」「领取奖励」，点一次「跳过」；其余结算页本来就有「退出」「重新挑战」，不点。"""
    from src.daily_flow.modules.vine_skip import result_action

    def look():
        frame = read_frame()
        action = result_action(frame, task)
        if action:
            return action
        hit = matcher(frame)
        return 'leave' if (hit('vine_exit', 536, 946, 714, 1031)
                           and hit('vine_again', 848, 948, 1090, 1025, threshold=.84)) else None

    def stable(*wanted):
        previous = None
        for _ in range(24):
            now = look()
            if now in wanted and now == previous:
                return now
            previous = now
            task.sleep(.2)

    found = stable('skip', 'exit', 'leave')
    if found != 'skip':
        return '' if found else '未确认「跳过」'

    def verify():
        guard()
        if getattr(native, 'point', None) is not None and look() != 'skip':
            raise RuntimeError('红藤结算页在点「跳过」前变化，停止点击')
        guard()

    journal.assert_clear()
    native.click_client('activity_skip_reward', (799, 989), verify)
    task.info_set('当前操作', '跳过行程奖励')
    return '' if stable('exit') else '未确认跳过后的结算页'


def claim_once(task, native, lease, journal, read, guard, budget) -> int:
    """返回 Claim：0 为未提交（带原因），正数为已核验的消耗点数（份数 × COST）。
    已提交但未核验时抛出 RewardUncertain。budget 是本轮剩余授权点数。
    read 须接受关键字 why、many（见 read_reward），每次调用取一帧新画面。"""
    def enabled(shares=1):
        return (claim_allowed(task.config, budget, COST) and type(shares) is int and shares >= 1
                and shares * COST <= budget)

    def check():
        lease.assert_valid()
        guard()

    def observe(why=None, **kwargs):
        check()
        value = read(**kwargs) if why is None else read(why=why, **kwargs)
        check()
        return value

    if not enabled():
        return _unsent('unauthorised')
    journal.assert_clear()
    before = _stable(task, observe, enabled)
    if isinstance(before, Claim):
        return before
    shared = reward_budget.shared_resource(task, 'idle_trip')
    available = budget if shared is None else shared.available(balance=before.energy, authorized=budget)
    if shared is not None and available < COST:
        reason = shared.blocked(COST, balance=before.energy, authorized=budget)
        if shared.exhausted(COST, before.energy):
            return Claim(0, NOT_SUBMITTED, 'shared_budget', reason)
        return Claim(0, NOT_SUBMITTED, None, f'{NOT_SUBMITTED}：{reason}')
    goal = _goal(before, available)
    if goal < 1:
        return _unsent('energy' if before.energy < COST else 'unauthorised')
    if before.shares != goal:
        note = f'{_allowance(before, budget)}，应减到 {goal} 份'
        if not enabled(goal):
            return _unsent('unauthorised')
        adjusted = _reduce(task, native, observe, check, before, goal, enabled)
        if isinstance(adjusted, Claim):
            return adjusted
        if not isinstance(adjusted, Reward):
            return _unsent(Reason(adjusted, note))
        before = adjusted
    # 最后一道：无论怎样得到的读数，份数须恰为应领份数，费用不超过剩余授权和行程。
    if before.shares != goal or before.cost > before.energy or not enabled(before.shares):
        return _unsent('unauthorised')
    count = before.shares
    expected = Reward('paid', before.outcome, before.energy-before.cost, shares=count)
    plan = ActionPlan('vine', 'vine_reward', 'result', 'vine_claim',
                      f'{before.outcome}，领取 {count} 份，空闲行程 {before.energy} → {expected.energy}，获得道具 {count*AMOUNT}',
                      mutating=True)
    token = journal.begin(plan)
    if not token:
        raise RuntimeError('红藤领奖记录缺失，未提交')
    # 记录已写入：此后任何异常都按已提交待核验处理，保留记录，不重发。
    detail = '提交过程中断'
    # 空闲行程会自然恢复。从首次读数到核验回执，合计只允许多出 REGEN 点；减少或多出更多都不算。
    risen = 0

    def unchanged():
        """点击前复核：份数、标价等读数须与提交依据相同。整页或标价暂时读不出时只取新帧再看。"""
        nonlocal risen
        for _ in range(REREADS):
            why = []
            now = observe(why)
            if now is not None or not (why and why[-1] in TRANSIENT):
                break
            task.sleep(.06)
        if now == before:
            return risen == 0
        if now == replace(before, energy=before.energy+REGEN):
            risen = REGEN
            return True
        return False

    def input_guard():
        nonlocal detail
        check()
        if not enabled(count):
            detail = '点击前领奖授权或上限变化'
            raise RuntimeError('已关闭红藤领奖或预算变化')
        if shared is not None and (reward_budget.shared_resource(task, 'idle_trip') is not shared or shared.pending != token):
            raise RuntimeError('红藤领奖共享预算已变化')
        if isinstance(getattr(native, 'point', None), tuple) and not unchanged():
            detail = '点击前复核画面变化'
            raise RuntimeError('领奖页、价格或行程在点击前变化，未提交')

    try:
        check()
        if not enabled(count):
            detail = '点击前领奖授权或上限变化'
            raise RuntimeError('已关闭红藤领奖或预算变化')
        if shared is not None and not shared.begin(token, before.cost, balance=before.energy, authorized=budget):
            detail = shared.blocked(before.cost, balance=before.energy, authorized=budget) or '红藤领奖记录未能绑定共享预算'
            raise RuntimeError(detail)
        while True:
            try:
                native.click_client('vine_claim', before.point, input_guard)
                break
            except Reconnected:
                # 悬停复核中断，尚未按下。保留本笔记录，重读两帧，再落位核对第三帧。
                fresh = observe()
                if fresh != before or observe() != fresh or _goal(fresh, available) != count:
                    detail = '点击前复核画面变化'
                    raise RuntimeError('领奖页、价格或行程在点击前变化，未提交')
                before = fresh
        detail = REASONS['receipt']
        prior = None
        unread, conflict = 0, False
        for _ in range(20):
            task.sleep(.10)
            # 单份沿用原来的回执规则：只认数量 5000，行程数字没更新也不等；唯一放宽的是自然恢复 1 点。
            after = observe(**({'many': True} if count > 1 else {}))
            if after and after.state != 'amount' and after.outcome != before.outcome:
                detail = '回执与预期不符（胜负）'
                raise RuntimeError('整局结算或行程扣减不一致')
            if count > 1 and after and after.state in ('paid', 'amount') and after.shares not in (0, count):
                # 行程还没更新、或到账页其他证据没读全时也先记下。数字可能还在变化，继续看；但出现过矛盾后，不能再以「没读到数量」核验。
                conflict = True
                detail = '到账道具数量与份数不符'
            if not after or after.state != 'paid' or count > 1 and 0 <= after.energy-before.energy <= REGEN:
                prior, unread = None, 0         # 还没到账，或行程数字还没更新
                continue
            proof = _receipt(after, expected, risen)
            if proof == 'energy':
                detail = '回执与预期不符（行程扣减）'
                raise RuntimeError('整局结算或行程扣减不一致')
            unread = unread+1 if proof == 'unread' else 0
            exact = proof == 'exact' and prior == after
            if exact or (count > 1 and unread >= UNREAD_FRAMES and not conflict):
                # 即使道具数量吻合，也只能用实读余额核对共享预算，不能抹去自然恢复的差额。
                if shared is not None and not shared.confirm(token, balance=after.energy, verified=True):
                    detail = '空闲行程扣减与共享预算不符'
                    raise RuntimeError(detail)
                if exact:
                    text = (f'{VERIFIED}：{before.outcome}，领取 {count} 份，消耗 {before.cost} 点空闲行程，'
                            f'获得道具 {count*AMOUNT}')
                    journal.confirm(token, plan.expected_effect)
                    return Claim(before.cost, VERIFIED, None, text)
                text = f'{VERIFIED}消耗 {before.cost} 点（{count} 份）；道具数量未读清'
                journal.confirm(token, text)
                return Claim(before.cost, VERIFIED, 'amount_unread', text)
            prior = after
        raise RuntimeError('未确认连续两帧的道具与行程回执')
    except Exception as error:
        journal.mark_uncertain(token, f'红藤领奖未核验：{detail}（{type(error).__name__}）')
        raise RewardUncertain(detail) from error
