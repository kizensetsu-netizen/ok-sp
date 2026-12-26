"""只处理漫游页可见的满进度任务和亮起的足迹礼盒。"""
from src.daily import DONE, READY, TIERS, TODO, Word, _list_tasks, words_from_boxes
from src.daily_flow.modules.reward_types import OVERLAY, ROAM, UNKNOWN, Snapshot, Target
from src.daily_flow.modules.pc_page import _red, page
from src.daily_flow.modules import roam_paging


def _claims(frame, rows, hit):
    # 以实际进度行为基准寻找按钮。模板给出点击位置，OCR 负责名称、进度和足迹。
    progress = [w for w in rows if w.x < .56 and w.text.startswith('进度')]
    if not progress:
        return None
    claims = []
    for row in sorted(progress, key=lambda w: w.y):
        anchor = round(row.y*1080)
        p = hit('roam_claim', 1470, anchor-76, 1601, anchor-8, threshold=.82)
        if not p:
            continue
        x, y = p
        if not 342 <= y <= 780 or frame[y-13:y+14, 1488:1503, :3].mean() < 163:
            return None
        band = [w for w in rows if abs(w.y-y/1080) < .072]
        marks = (Word('sp_claim', x/1920, y/1080),)
        items = list(_list_tasks(band, marks))
        if len(items) != 1 or items[0].state != READY or '足迹 +' not in items[0].value:
            return None
        points = int(items[0].value.split('+')[-1])
        if points <= 0:
            return None
        claims.append((items[0].name, points, p))
    if len({c[0] for c in claims}) != len(claims):
        return None
    # OCR 单独读到的按钮不能提交，也不能把漏匹配的行当成无任务。
    for w in rows:
        if w.x > .75 and w.text == '领取' and not any(abs(w.y*1080-p[1]) <= 24 for _, _, p in claims):
            return None
    if not claims and (not any(w.x > .75 and w.text in ('前往', '进行中', '已领取') for w in rows)
                       or hit('roam_claim', 1470, 300, 1601, 823, threshold=.82)):
        return None
    return claims


def _rows_all_read(rows, marks):
    """每条进度行都读出名称和奖励；只有名称落在列表区上沿之外的顶部半行可以不计。翻页前核对，避免漏行后误判末尾。"""
    lines = [w for w in rows if .26 < w.x < .56 and .26 < w.y < .81 and w.text.startswith('进度')]
    return bool(lines) and all(
        line.y - .104 < .26 or any(_list_tasks([w for w in rows if -.023 < line.y-w.y < .104], marks))
        for line in lines)


def _first_open(rows):
    # 先用奖励、按钮和进度定位首行，避免漏读其中一项时错用下一行。
    # 沿用 _claims 的按钮范围和行高，进度上方 42 像素是按钮搜索区中心。
    centers = [w.y*1080 for w in rows if .635 < w.x < .89]
    centers.extend(w.y*1080-42 for w in rows if .26 < w.x < .56 and w.text.startswith('进度'))
    first = min((y for y in centers if 342 <= y <= 780), default=None)
    if first is None:
        return False
    band = [w for w in rows if abs(w.y-first/1080) < .072]
    return any(item.state == TODO for item in _list_tasks(band, ()))


def _footprint_total(frame, task):
    # 与地产数字一样直接识别单行。NPU 固定尺寸的文本检测会漏掉细体 0、20、100。
    crop = frame[776:855, 315:443, :3]
    rows = task.executor.ocr_lib('default').ocr(crop, det=False)[0]
    if not rows or len(rows) != 1:
        return None
    text, score = rows[0]
    if score >= .90 and text.isascii() and text.isdecimal() and len(text) <= 3:
        return int(text)
    return None


def read_roam(frame, task, hit):
    import cv2

    def uncertain(reason):
        task.info_set('漫游复核', reason)
        return Snapshot()

    def words(x, y, r, b, scale):
        crop = cv2.resize(frame[y:b, x:r], None, fx=scale, fy=scale)
        boxes = task.ocr(frame=crop, threshold=.80, log=False, screenshot=False)
        return [Word(w.text, (x+w.x*(r-x))/1920, (y+w.y*(b-y))/1080)
                for w in words_from_boxes(boxes, crop.shape[1], crop.shape[0])]

    total = _footprint_total(frame, task)
    if total is None:
        return uncertain('足迹总数未读清')
    rows = words(516, 285, 1645, 866, 1.1)
    claims = _claims(frame, rows, hit)
    if claims is None:
        return uncertain(f'足迹 {total}，任务进度、奖励或按钮未确认')

    ready, done = [], []
    for level, y in zip(reversed(TIERS), (342, 429, 515, 601, 688)):
        region = (291, y-34, 365, y+34)
        dot = _red(frame, 352, y-21)
        tick = hit('gift_done', *region, threshold=.83)
        if dot and not tick and level <= total:
            if (frame[y-19:y+19, 309:347, :3].mean() < 132
                    or not any(hit(name, *region, threshold=.70)
                               for name in ('gift', 'gift_bright', 'lit1', 'lit2'))):
                return uncertain(f'足迹 {total}，{level} 档礼盒亮度或图标未确认')
            ready.append((level, y))
        elif tick and not dot and level <= total:
            done.append(level)
        elif dot or tick or level <= total or not hit('gift_locked', *region, threshold=.75):
            return uncertain(f'足迹 {total}，{level} 档状态未确认')
    targets = ()
    if claims:
        targets = (Target('roam_claim', claims[0][2]),)
    elif ready:
        targets = (Target('footprint_claim', (328, ready[0][1])),)
    payload = (total, tuple((n, v) for n, v, _ in claims), tuple(v for v, _ in ready), tuple(done))
    marks = [Word('sp_claim', x/1920, y/1080) for _, _, (x, y) in claims]
    listing = tuple(_list_tasks(rows, marks))
    if len(done) == len(TIERS):
        # 五档均已勾选时仍可能有任务可领。保留同帧可见行，核对领取后列表的变化。
        payload += (listing,)
    if roam_paging.SCROLL_ENABLED:
        targets += roam_paging.scroll_targets()
    view = page(ROAM, targets, payload)
    # 可见行另外带上，不算进读数：供翻页核对（#169），也用来判断列表下方是否可能还有可领的行。
    return roam_paging.RoamView(view.page, view.targets, payload, listing, _rows_all_read(rows, marks),
                                not claims and _first_open(rows))


def _full_receipt(before, after):
    if len(before) != 5 or len(after) != 5:
        return False
    total, rows, gifts, done, old = before
    new_total, remaining, new_gifts, new_done, new = after
    count = len(rows) - len(remaining)
    if (total != new_total or total < max(TIERS) or gifts or new_gifts
            or set(done) != set(TIERS) or done != new_done or count <= 0
            or remaining != rows[count:] or not new):
        return False
    removed = {name for name, _ in rows[:count]}
    if removed <= {item.name for item in new if item.state == DONE}:
        return True
    # 无分数增量时，单凭按钮消失不能确认。原列表中紧随已领行的任务必须移到首行。
    return (len(old) > count and tuple(item.name for item in old[:count]) == tuple(n for n, _ in rows[:count])
            and all(item.state == READY for item in old[:count])
            and not any(item.name in removed for item in new)
            and old[count] == new[0] and new[0].state in (TODO, READY))


# 领取后核验的证据分类（#89）。只记数量、差额和原因，不记任务名、画面或识别文字。
ARRIVED = 'arrived'
SWEPT = 'swept'
REASONS = {
    'unknown': '未识别页面',
    'overlay': '奖励弹层',
    'other': '其他页面',
    'format': '漫游读数格式不符',
    'unchanged': '漫游页与领取前相同',
    'tier': '礼盒档位状态不合法',
    'row_value': '剩余行奖励读数变化',
    'target': '目标行仍在',
    'not_increased': '目标行已消失但足迹未增加',
    'counting': '足迹增加未达已消失行合计，可能仍在计数动画',
    'excess': '足迹增加超过已消失行合计',
    SWEPT: '足迹多于已消失行合计，等数字停稳',
    'full': '足迹已满，列表变化未确认',
    'list': '领取礼盒后足迹或任务列表变化',
    'gift': '目标礼盒仍可领或未勾选',
    ARRIVED: '符合到账条件',
}


def _tiers_legal(total, gifts, done):
    # 与 read_roam 一致：不超过足迹的档位必须恰好可领或已领，其余锁定。
    gifts, done = set(gifts), set(done)
    return not gifts & done and gifts | done == {t for t in TIERS if t <= total}


def _more_below(view):
    """最下面一行完整的任务也可领：可领的行排在最前，列表下方可能还有看不到的可领行。"""
    listing = getattr(view, 'listing', ())
    return bool(listing) and view.all_read and listing[-1].state == READY


def receipt_evidence(before, after):
    """领取后单帧证据：返回 (原因代码, 差额说明)。只有 ARRIVED 可直接作为到账依据；SWEPT 还要等足迹停稳，见 Arrival。"""
    if after.page != ROAM:
        return ('unknown' if after.page == UNKNOWN else 'overlay' if after.page == OVERLAY
                else 'other'), ''
    if before.page != ROAM or any(len(v.payload) not in (4, 5) for v in (before, after)):
        return 'format', ''
    total, rows, gifts, done = before.payload[:4]
    new_total, new_rows, new_gifts, new_done = after.payload[:4]
    detail = f'足迹差额 {new_total-total:+d}'
    if after.payload == before.payload:
        return 'unchanged', detail
    if not _tiers_legal(new_total, new_gifts, new_done):
        return 'tier', detail
    if rows:
        remaining = dict(new_rows)
        removed = [row for row in rows if row[0] not in remaining]
        expected = sum(v for _, v in removed)
        detail += f'，消失 {len(removed)} 行合计 +{expected}'
        if new_total == total:
            if _full_receipt(before.payload, after.payload):
                return ARRIVED, detail
            return ('full' if total >= max(TIERS) else 'target' if rows[0] not in removed
                    else 'not_increased'), detail
        if any(name in remaining and remaining[name] != value for name, value in rows):
            return 'row_value', detail
        if rows[0] not in removed:
            return 'target', detail
        if new_total <= total:
            # 与原判定一致：足迹必须增加，不能靠合计为零或负数的行抵消。
            return 'not_increased', detail
        if new_total < total + expected:
            return ('counting' if new_total > total else 'not_increased'), detail
        legal = set(done) == set(new_done) and set(gifts) <= set(new_gifts)
        if new_total > total + expected:
            # 点一次会领走全部已完成的任务，看不到的行也在内；每行奖励都是 10 的倍数。
            swept = legal and not new_rows and _more_below(before) and (new_total-total-expected) % 10 == 0
            return (SWEPT if swept else 'excess'), detail
        return (ARRIVED if legal else 'tier'), detail
    if not gifts:
        return 'unchanged', detail
    if new_rows or total != new_total:
        return 'list', detail
    if gifts[0] not in new_done:
        return ('gift' if gifts[0] in new_gifts else 'tier'), detail
    if (set(done) <= set(new_done) and set(new_gifts) < set(gifts)
            and set(new_gifts) | set(new_done) == set(gifts) | set(done)):
        return ARRIVED, detail
    return 'tier', detail


# 足迹数字每秒加 50，中途不停顿（录像里 4K 三次、1080p 一次，+50 到 +190）。同一读数保持这么久才算数完。
SETTLED_SECONDS = 1.5


class Arrival:
    """一笔领取是否到账。连同看不到的行一起领取时，合计无从核对，
    足迹还须保持 SETTLED_SECONDS 不变，数到一半的读数不能当作结果。"""

    def __init__(self, before, clock):
        self.before, self.clock = before, clock
        self.total = self.since = None

    def __call__(self, view):
        code, _ = receipt_evidence(self.before, view)
        if code != SWEPT:
            self.total = None
            return code == ARRIVED
        if view.payload[0] != self.total:
            self.total, self.since = view.payload[0], self.clock()
        return self.clock() - self.since >= SETTLED_SECONDS


# 回执两帧比较时，下一目标允许的最大位移（像素，1920x1080 归一化坐标，横纵分别计）。
# 模板匹配取整与非 1080p 客户区缩放各可带来约 1 像素误差，两帧合计不超过 2 像素；
# 领取按钮约 27 像素高、131 像素宽，行距约 87 像素，2 像素内不会落到别的按钮或别的行。
JITTER_PX = 2


def receipt_same(a, b):
    """漫游回执专用的两帧一致：读数完全相同，下一目标类型与数量相同、位置只差 JITTER_PX 内。
    只用于判断上一笔是否到账，下一次点击仍须从新画面按完全相等重新确认。"""
    if a == b:
        return True
    if a.page != ROAM or b.page != ROAM or a.payload != b.payload or len(a.targets) != len(b.targets):
        return False
    for x, y in zip(a.targets, b.targets):
        if x.key != y.key:
            return False
        if x.point is None or y.point is None:  # Esc 等无坐标目标必须两帧都无坐标
            if x.point != y.point:
                return False
            continue
        if max(abs(x.point[0]-y.point[0]), abs(x.point[1]-y.point[1])) > JITTER_PX:
            return False
    return True


def recheck_reason(before, views):
    """上一笔已按微动确认后，重新取点失败时说明看到了什么。只记原因分类，不记读数。"""
    codes = [receipt_evidence(before, v)[0] for v in views]
    if 'unchanged' in codes:
        return '画面回到领取前读数'
    received = ARRIVED, SWEPT
    pairs = [(a, b) for a, b, x, y in zip(views, views[1:], codes, codes[1:]) if x == y and x in received and a != b]
    if any(a.payload != b.payload for a, b in pairs):
        return '读数变化，未连续两帧一致'
    if pairs:
        return '下一目标位置未连续两帧一致'
    other = [c for v, c in zip(views, codes) if v.page == ROAM and c not in received]
    if other:
        return f'读数不再符合到账条件（{REASONS[other[-1]]}）'
    return '未取得两帧完全一致且符合到账条件的新画面'


class ReceiptWatch:
    """逐帧记录领取后的证据分类，用于说明为何未能确认；不参与到账判断。

    礼盒领取分两段：先等奖励弹层或到账，关闭弹层后再等到账。两段分别计数。"""

    def __init__(self, before, *, overlay=False):
        self.before = before
        self.overlay = overlay  # 本次领取是否接受奖励弹层（礼盒）
        self.opened = None      # 弹层已关闭时，关闭前一段的计数
        self._reset()

    def _reset(self):
        self.counts = {}
        self.previous = None    # 上一帧符合到账条件的画面
        self.unstable = 0       # 相邻两帧都符合条件但画面不一致的次数
        self.parts = set()
        self.last = None        # 最后一帧不符合条件的漫游页 (代码, 差额)

    def closed(self):
        """已按一次关闭弹层：此后的帧另起一段计数。"""
        self.opened = self.counts
        self._reset()

    def see(self, view):
        code, detail = receipt_evidence(self.before, view)
        self.counts[code] = self.counts.get(code, 0) + 1
        if code == ARRIVED:
            if self.previous is not None and not receipt_same(self.previous, view):
                self.unstable += 1
                self.parts.add('读数' if self.previous.payload != view.payload else '目标位置')
            self.previous = view
            return
        self.previous = None
        if view.page == ROAM:
            self.last = code, detail

    @staticmethod
    def _seen(counts):
        frames = sum(counts.values())
        return frames, '，'.join(f'{REASONS[code]} {count} 帧' for code, count in counts.items())

    def reason(self):
        frames, seen = self._seen(self.counts)
        if self.opened is None:
            text = f'漫游领取后复核 {frames} 帧未确认到账（{seen}）'
        else:
            before, opened = self._seen(self.opened)
            text = (f'漫游领取后弹层已关闭（关闭前复核 {before} 帧：{opened}）；'
                    f'关闭后复核 {frames} 帧未确认到账（{seen}）')
        arrived = self.counts.get(ARRIVED, 0)
        if arrived and self.unstable:
            parts = '、'.join(sorted(self.parts))
            text += f'：已符合到账条件但画面不稳定，相邻新帧{parts}不一致 {self.unstable} 次'
        elif arrived:
            text += '：已符合到账条件但未连续两帧出现，画面不稳定'
        elif self.overlay and self.opened is None and self.counts.get('overlay'):
            text += '：领取弹层未稳定，未连续两帧一致或缺少关闭按钮，未关闭'
        elif self.last:
            code, detail = self.last
            text += f'：核验条件不符，最后一帧漫游页为{REASONS[code]}' + (f'（{detail}）' if detail else '')
        else:
            text += '：核验条件不符，未见可识别的漫游页'
        return text
