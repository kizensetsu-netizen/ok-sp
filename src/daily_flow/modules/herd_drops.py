"""打倒最后一只，右侧的材料名就从右往左滚动，三秒左右消失。只拼同一行实际读到的字。"""
from collections import Counter, defaultdict

from src.daily_flow.modules import fight_icon, gather
from src.daily_flow.ocr import read

CENTERS = (30, 72, 114, 156)
LEFT, TOP, RIGHT, BOTTOM = 1672, 378, 1890, 574     # 材料名和数量，下面的坐标都按这一小块算


def glimpse(frame):
    """第一行有材料名时留下这一小块。白字的笔画细，只占一点；整片发白的是景物。"""
    shot = frame[TOP:BOTTOM, LEFT:RIGHT, :3]
    if .015 < (shot[18:44, 4:102].min(axis=2) > 200).mean() < .3:
        return shot.copy()


def edges(shot, y):
    """名字在第 4～101 列。一框常把名字和数量一起读出来，直接看白字笔画有没有被两边截断。"""
    row = shot[y-8:y+9, 4:102]
    return row[:, 0].min(axis=1).max() > 100, row[:, -1].min(axis=1).max() > 90


def fragments(shot, task):
    words = read(shot, task, (0, 0, RIGHT-LEFT, BOTTOM-TOP), scale=2)
    clean = []
    for text, (x, y) in sorted(words, key=lambda w: w[1]):
        if x >= 163:
            continue
        text = text.split('简化模式')[0]
        # 左边的半个字有时会被读成数字或外文。先去掉，再按采集的规则认数量。
        if x < 78 and not any(abs(p[1]-y) <= 12 for _, p in clean) and edges(shot, y)[0]:
            text = text[1:]
        clean.append((text, (x, y)))
    for y, (part, amount) in gather.pickup_rows(clean):
        left, right = edges(shot, y)
        # 一行不到六个字。左边没动时，第六个字必定不全。
        if not left and len(part) >= 6:
            right = True
        if right:
            part = part[:-1]
        if part:
            yield y, (('…' if left else '')+part+('…' if right else ''), amount)


def ticker(parts):
    """用至少两个相连的整字对齐。相同位置按多数取字，没看清的位置留省略号。"""
    votes = defaultdict(Counter)
    pairs = defaultdict(set)
    starts, ends = set(), set()
    # 只露出一个字时没法对齐，不能让它挡住后面读全的名字。
    parts = [p for p in parts if len(p.strip('…')) >= 2] or parts
    for text in parts:
        part = text.strip('…')
        at = 0
        if votes:
            lo, hi = min(votes), max(votes)+1
            name = ''.join(votes[i].most_common(1)[0][0] for i in range(lo, hi))
            if part not in name and part in name+name:
                continue
            # 两个读法票数相同时，后续画面仍能和其中任何一个对齐。
            shifts = Counter(i-j for j in range(len(part)-1) for i in pairs[part[j:j+2]])
            best = shifts.most_common(2)
            if not best or len(best) == 2 and best[0][1] == best[1][1]:
                continue
            at = best[0][0]
            # 末尾滑到左边，隔一段空白又露出开头。已经见过的开头不再接一次。
            if at+len(part) > hi and hi in ends and len(part) < len(name) and at >= lo+2:
                head = part[hi-at:]
                if lo not in starts or name.startswith(head):
                    continue
                part, at = head, lo-len(head)
                starts.add(at)
        if not text.startswith('…'):
            starts.add(at)
        if not text.endswith('…'):
            ends.add(at+len(part))
        for i, char in enumerate(part, at):
            votes[i][char] += 1
        for i in range(len(part)-1):
            pairs[part[i:i+2]].add(at+i)
    if not votes:
        return ''
    name = '' if min(votes) in starts else '…'
    for i in sorted(votes):
        char, count = votes[i].most_common(1)[0]
        name += char if count*2 > votes[i].total() else '…'
    return name+('' if max(votes)+1 in ends else '…')


def has_text(row):
    return .015 < (row > 200).mean() < .3


def scroll(shots, y):
    """按相邻画面的共同笔画测位移。只在战后做，允许漏帧、重复帧和开头闪白。"""
    import cv2
    import numpy as np

    pieces = []
    offset = 0
    for shot in shots:
        row = shot[y-12:y+12, 4:102].min(axis=2)
        if not has_text(row):
            continue
        # 出现时的闪光比字高。若拿它当第一张，后面的笔画都对不上。
        if (row > 170).sum(axis=0).max() > 18:
            continue
        if pieces:
            prev = pieces[-1][1]
            ink = cv2.subtract(row[:, :68], 120)
            scores = cv2.matchTemplate(cv2.subtract(prev, 120), ink, cv2.TM_CCOEFF_NORMED)
            _, score, _, (dx, _) = cv2.minMaxLoc(scores)
            if score < .65:
                continue
            offset += dx
        pieces.append((offset, row))
    if offset < 15:
        return

    layers = np.full((len(pieces), 24, offset+98), np.nan, np.float32)
    for layer, (x, row) in zip(layers, pieces):
        layer[:, x:x+98] = row
    band = np.nanmedian(layers, axis=0).astype(np.uint8)
    # 末字后有约 37 像素空白。以末字为锚点，向左数整字，避免把下一轮开头接在尾部。
    columns = np.flatnonzero(band[3:21].max(axis=0) > 180)
    if not len(columns):
        return
    gaps = np.diff(np.r_[columns, band.shape[1]])
    ends = columns[(columns >= 70) & (gaps >= 11)]
    if not len(ends):
        return
    end = int(ends[0])+2
    pitch = 17.7
    length = round(end/pitch)
    if end-length*pitch > 3:
        length += 1
    missing = round(length*pitch)-end
    # 再次看见最初的笔画时，按实际重叠处拼接。第一张可能已滚走一整个字。
    start = end+37
    overlap = min(28, band.shape[1]-start)
    if overlap >= 14:
        match = cv2.matchTemplate(band[:, start-5:], band[:, :overlap], cv2.TM_CCOEFF_NORMED)
        _, score, _, (dx, _) = cv2.minMaxLoc(match)
        if score >= .75:
            period = start-5+dx
            return np.hstack((band[:, start:period], band[:, :end])), False
    if missing > 3:
        if band.shape[1] >= start+missing:
            return np.hstack((band[:, start:start+missing], band[:, :end])), False
        return band[:, round(pitch)-missing:end], True
    return band[:, :end], False


def stitched(shots, task):
    """把滚动的名字展平，静止的短名和数量取原位置的中值，四行一起读。"""
    import numpy as np

    names = {}
    for y in CENTERS:
        if item := scroll(shots, y):
            names[y] = item
    if not names:
        return
    still = np.median(shots, axis=0).astype(np.uint8)
    width = max(98, *(band.shape[1] for band, _ in names.values()))
    page = np.zeros((BOTTOM-TOP, width+80, 3), np.uint8)
    for y in CENTERS:
        row = slice(y-12, y+12)
        band = names[y][0][:, :, None] if y in names else still[row, 4:102]
        x = 6+band.shape[1]
        page[row, 6:x] = band
        page[row, x:x+66] = still[row, 102:168]
    rows = {}
    # 整页漏掉滚动行时放大再读一次，避免重新引入滚动残片。
    for scale in (2, 3):
        words = read(page, task, (0, 0, page.shape[1], page.shape[0]), scale=scale)
        for y, (name, amount) in gather.pickup_rows(words):
            center = min(CENTERS, key=lambda c: abs(y-c))
            if center in names and names[center][1]:
                name = '…'+name
            rows.setdefault(center, [(name, amount)])
        if names.keys() <= rows.keys():
            break
    return rows


class Drops:
    def __init__(self, task):
        self.task = task
        self.shots = [[]]       # 每次出现存一串，中间没了就另起一串
        self.full = Counter()
        self.goal = Counter()   # 开打时读到的总数
        self.asked, self.next, self.shot = 0, 0., 0.

    def watch(self, state, now):
        frame = state['frame']
        # 交叉剑还在时就可能显示掉落。先存小图，打完再读，不拖慢格挡。
        if now >= self.shot:
            self.shot = now+.1
            self.see(frame)
        if now < self.next:
            return
        if state['page'] == 'combat':
            # 开打后读两次总数。实机一招打倒全部时，计数停在 0/2 就消失，等不到 2/2。
            if self.asked < 6 and max(self.goal.values(), default=0) < 2:
                self.asked, self.next = self.asked+1, now+.4
                if seen := fight_icon.progress(frame, self.task):
                    self.goal[int(seen[1])] += 1
            return
        self.next = now+.18
        if count := fight_icon.full(frame, self.task):
            self.full[int(count)] += 1

    def see(self, frame):
        if (shot := glimpse(frame)) is not None:
            if len(self.shots[-1]) < 60:
                self.shots[-1].append(shot)
        elif self.shots[-1]:
            self.shots.append([])

    def rows(self):
        """景物偶尔也像字，只认最长的那一串。开头几张名字还没滚走，都读；后面隔两张读一张。"""
        rows, shots = defaultdict(list), max(self.shots, key=len)
        complete = stitched(shots, self.task) if len(shots) >= 5 else None
        if complete:
            rows.update(complete)
            missing = [y for y in CENTERS if y not in complete]
            if not any(has_text(shot[y-12:y+12, 4:102].min(axis=2)) for y in missing for shot in shots):
                return rows
        for shot in shots[:5]+shots[5::3]:
            for y, item in fragments(shot, self.task):
                if complete and any(abs(old-y) <= 10 for old in complete):
                    continue
                rows[next((old for old in rows if abs(old-y) <= 10), y)].append(item)
        return rows

    def result(self, *, interrupted=False):
        """打了几只和掉落。没看到打满也没有掉落时，说不清打没打完，返回 None；只有掉落、读不清总数时只数记 0。"""
        batch = []
        for y, readings in sorted(self.rows().items()):
            amount = Counter(n for _, n in readings).most_common(1)[0][0]
            name = ticker([part for part, n in readings if n == amount])
            batch.append((y, (name, amount)))
        pickups = gather.Pickups()
        pickups.update(batch)
        # 没读到掉落或战斗中断时，只认打满的计数，不能拿开场总数代替。
        counts = (self.full, self.goal) if pickups.total and not interrupted else (self.full,)
        sure = [next(iter(c)) for c in counts if len(c) == 1 and max(c.values()) >= 2]
        if not pickups.total and not sure:
            return None
        return (sure[0] if sure else 0), pickups.total


def summary(areas, enemies, total):
    items = [f'{name} {number} 个' for name, number in total.items() if name != '盎司']
    if '盎司' in total:
        items.append(f'盎司 {total["盎司"]}')
    if items:
        return f'打了 {areas} 处 {enemies} 只，掉落 ' + '、'.join(items)
    return f'打了 {areas} 处 {enemies} 只，没读到掉落'
