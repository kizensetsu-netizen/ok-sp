"""城中漫游列表的覆盖判断与翻页决策（#169）。只看已读出的行，不取画面、不发送输入。

可领任务排在最前，点一次可同时领取多行。日常只看首屏，翻页仅供离线测试。"""
from dataclasses import dataclass

from src.daily import DONE, READY, TODO
from src.daily_flow.daily_plan import TIERS
from src.daily_flow.modules.reward_types import ROAM, Snapshot, Target

# 原生输入未接入翻页。
SCROLL_ENABLED = False

FINISHED, ENDED, UNCONFIRMED = '已领完五档', '已查到末尾', '未确认剩余列表'
DOWN, UP = 'roam_scroll_down', 'roam_scroll_up'
# 列表中部，避开右侧按钮列。未经实机校准，启用前须核对。
SCROLL_POINT = (1080, 575)
MAX_CLAIMS = 12              # 与漫游每轮提交上限一致，翻页不增加次数
MAX_SCROLLS = 12             # 含核对末尾用的上翻和下翻
MAX_SECONDS = 90             # 从第一次翻页算起，超过后不再翻页
SETTLE_SECONDS = .4          # 滚动后先等画面响应，与历练列表相同
SETTLE_FRAMES, SETTLE_BUDGET = 4, 24   # 连续 4 张完全相同的新帧才算停稳

SAME, MOVED_DOWN, MOVED_UP, UNCLEAR = 'same', 'down', 'up', 'unclear'


def coverage(total, done, *, ended=False):
    """五档已领只看足迹合计与五个勾选；没有到底证据时一律为未确认。"""
    if total >= max(TIERS) and set(done) == TIERS:
        return FINISHED
    return ENDED if ended else UNCONFIRMED


def row_ids(items):
    """完整行的身份：名称、目标数与足迹奖励，不含当前进度和领取状态。有重复即无法核对，返回空。"""
    ids = tuple((item.name, item.value.partition('/')[2]) for item in items)
    return ids if len(set(ids)) == len(ids) else ()


@dataclass(frozen=True, eq=False)
class RoamView(Snapshot):
    """漫游画面。可见行供翻页核对，也用来判断列表下方是否可能还有可领的行；
    不参与画面相等比较（eq=False 沿用 Snapshot 的比较），因此别的行文字闪动不影响 #89、#106 的到账核验，也不影响点击前复读。"""
    listing: tuple = ()        # 同一帧的完整行
    all_read: bool = False     # 除顶部半行外，每条进度行都读成了完整的一行
    first_open: bool = False   # 第一条完整进度行已读清为未完成


def out_of_order(view):
    """已见不可领的行，下面却还有领取按钮。领取后行会重排，本轮不能再靠排序推断末尾。"""
    seen = False
    for item in getattr(view, 'listing', ()):
        if item.state in (TODO, DONE):
            seen = True
        elif seen and item.state == READY:
            return True
    return False


def end_visible(view):
    """未读清的首行不能用后面的「前往」代替，已领取的完整行可单独证明可领区结束。"""
    return isinstance(view, RoamView) and not view.payload[1] and (
        view.first_open or any(item.state == DONE for item in view.listing))


def scroll_targets():
    """位置固定，每帧都有；能否翻页由 can_scroll 判断。"""
    return tuple(Target(key, SCROLL_POINT) for key in (DOWN, UP))


def same_list(a, b):
    """翻页用的两帧一致：除画面相等外，可见行也须完全相同。"""
    return a == b and getattr(a, 'listing', None) == getattr(b, 'listing', None) and (
        getattr(a, 'all_read', None) == getattr(b, 'all_read', None))


def can_scroll(view):
    """已确认的漫游页，有足迹缺口，没有可领的行和礼盒，且每一行都读清为未完成或已领取。"""
    if view.page != ROAM or not isinstance(view, RoamView) or len(view.payload) < 4 or not view.all_read:
        return False
    total, rows, gifts = view.payload[:3]
    return (total < max(TIERS) and not rows and not gifts and bool(row_ids(view.listing))
            and all(item.state in (TODO, DONE) for item in view.listing))


def _overlap(old, new):
    # 旧页的后段恰为新页的前段，顶部少了行、底部多了没见过的行。返回重叠行数，不成立为 0。
    for size in range(len(old)-1, 0, -1):
        if new[:size] == old[-size:] and len(new) > size and not set(new[size:]) & set(old):
            return size
    return 0


def movement(before, after):
    """按行身份比较翻页前后，返回 (方向, 重叠行数)。没有重叠、只少了行或次序不符都算无法核对。"""
    old, new = row_ids(before), row_ids(after)
    if not old or not new:
        return UNCLEAR, 0
    if old == new:
        return SAME, len(old)
    down, up = _overlap(old, new), _overlap(new, old)
    return (MOVED_DOWN, down) if down else (MOVED_UP, up) if up else (UNCLEAR, 0)


class Paging:
    """一轮漫游的翻页状态。step 给出下一次翻页方向，landed 按停稳后的新页决定新页上的行能否使用。

    末尾的证据：连续两次下翻不动，上翻一次确有移动，再下翻回到同一页，紧接着又连续两次下翻不动。
    只有「不动」时分不清到底还是滚动无效。重叠不足两行或见过的行再次出现时，重名行可能掩盖漏行，也不认末尾。"""

    def __init__(self, *, from_top, clock):
        self.from_top, self.clock = from_top, clock
        self.scrolls, self.started = 0, None
        self.probe, self.bottom = 0, ()   # 0 正常下翻；1 待上翻；2 待翻回；3 翻回后待再次下翻
        self.still = 0                    # 连续下翻不动的次数
        self.seen = set()
        self.void = False                 # 翻页后领取过、足迹变化或行身份有歧义，不再能证明末尾
        self.settled = False              # 当前页的行是否已停稳；开始时和每次领取后须重新等待
        self.ended, self.reason, self.stopped = False, '', False

    def stop(self, reason=''):
        self.stopped, self.reason = True, reason
        return False

    def ready(self, view, claims):
        """能否从这一页再翻一次。"""
        if self.stopped or claims >= MAX_CLAIMS:
            return False
        if not can_scroll(view):
            return self.stop('有任务行未读清')
        if self.scrolls >= MAX_SCROLLS:
            return self.stop('达到翻页次数上限')
        if self.started is not None and self.clock()-self.started >= MAX_SECONDS:
            return self.stop('达到翻页时限')
        return True

    def step(self, view, claims):
        """下一次翻页的动作名；None 表示不再翻页。"""
        if not self.ready(view, claims):
            return None
        self.started = self.clock() if self.started is None else self.started
        self.scrolls += 1
        self.seen.update(row_ids(view.listing))
        return UP if self.probe == 1 else DOWN

    def claim_verified(self):
        """已核验一笔领取。翻页后领取过，列表可能重排，从当前页重新下翻，且不再认末尾。"""
        self.void |= self.scrolls > 0
        self.probe = self.still = 0
        self.settled = False

    def landed(self, before, after):
        """翻页后停稳的新页。返回 True 才可使用新页上的行或继续翻页。"""
        if not isinstance(after, RoamView):
            return self.stop('翻页后列表变化无法核对')
        moved, overlap = movement(before.listing, after.listing)
        probe = self.probe
        changed = after.payload[0] != before.payload[0] or after.payload[2:4] != before.payload[2:4]
        if changed:                # 不是翻页带来的，不计作领取；按新读数重新规划
            self.void, self.probe, self.still = True, 0, 0
        if moved == MOVED_DOWN and probe != 1:
            ids = row_ids(after.listing)
            back = probe == 2 and ids == self.bottom
            if not back:
                self.void |= overlap < 2 or bool(set(ids[overlap:]) & self.seen)
            self.probe, self.still = 3 if back and not changed else 0, 0
            return True
        if moved == MOVED_UP and probe == 1:
            self.probe = 0 if changed else 2
            return True
        if moved == SAME and not changed and can_scroll(after):
            self.still += 1
            if probe == 3:
                if self.still < 2:
                    return True
                self.ended = True
                return self.stop()
            if probe == 0 and self.from_top and not self.void:
                if self.still >= 2:
                    self.probe, self.still, self.bottom = 1, 0, row_ids(after.listing)
                return True
        return self.stop('翻页后足迹或礼盒变化' if changed else
                         '翻页后列表未移动' if moved == SAME else '翻页后列表变化无法核对')
