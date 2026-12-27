"""红藤领取次数为零时，只识别左侧无消耗的跳过或退出，不发送输入。"""
from dataclasses import dataclass, field, replace
import re
from unicodedata import normalize

from src.daily_flow.ocr import read_region_words as _read

QUANTITY, DESCRIPTION = (899, 574, 1026, 628), (748, 623, 1176, 669)
FEE = (1140, 907, 1295, 957)
THREE_FEE = (1224, 907, 1379, 957)
THREE_LABELS = ((515, 958, 722, 1020), (850, 960, 1090, 1017), (1210, 957, 1402, 1020))
SHARE_COST = 5      # 每份奖励消耗的空闲行程
# 退出前整块复读的范围：标题下方到底部按钮。避开右上角行程余额、回合数和左下角 UID。
PAGE = (300, 225, 1620, 1030)
HEADING, HEADING_BOX = '获得道具', (883, 371, 1040, 456)
HEADING_BOTTOM = HEADING_BOX[3]
LEFT_BUTTON, RIGHT_BUTTON = (547, 959, 866, 1019), (1055, 959, 1374, 1019)
# 右侧按钮正上方只会出现领奖费用（两按钮和三按钮布局），此处有任何文字都不退出。
COST_STRIP = (1055, 891, 1410, 957)
# 按钮文字的位置，与原读数框相同。指针停在左按钮的 (799,989)，不在其中。
LEFT_LABEL, RIGHT_LABEL = (620, 958, 785, 1020), (1123, 958, 1310, 1020)
# 付费提示和确认弹窗。只收两字以上的词，单字会误伤「空白契约」「行动点」一类道具名。
PAID_TEXT = re.compile('消耗|耗费|领取|取奖|领奖|空闲|行程|需要|购买|[0-9]份|确定|确认|取消|提示|是否|退出|重新挑战|跳过')
# OCR 可能把付费原文断成几段：整段恰好是原文的一截时也算。「奖励」除外，它可能是首通标签。
PAID_PHRASES = ('有竞秘奖励需要耗费空闲行程领取,可能获得', '消耗', '领取奖励')
# 首通数量的写法。每份 5 点、行程上限 300，份数和总份数不超过两位，千分位不会是读错的份数。
AMOUNT_TEXT = re.compile(r'[×xX+]?[1-9][0-9]{0,5}|[1-9][0-9]{0,2}(,[0-9]{3})+|[1-9][0-9]{0,3}(\.[0-9])?万')
# 份数的分隔符，或数字与其他字符混在一起（2/15、2|15、3O、消耗缺字后的 :5）。
SHARE_TEXT = re.compile(r'[/\\|:丨×+]|[0-9][^0-9]|[^0-9][0-9]')
ROUND_TEXT = re.compile(r'回合[0-9]{1,2}/[0-9]{1,2}')


@dataclass(frozen=True)
class Preview:
    """奖励预览读数：选中份数、可领总份数、标价。读不出的为 None。只供核对和说明，不授权点击。"""
    selected: int | None
    total: int | None
    cost: int | None
    unclear: bool = field(default=False, compare=False)     # 读数位置有文字，但不成为份数或标价

    @property
    def agrees(self):
        """三项都读到，选中不超过总数，且标价等于选中份数的价格。"""
        return (None not in (self.selected, self.total, self.cost)
                and self.selected <= self.total and self.cost == self.selected*SHARE_COST)

    def __str__(self):
        shares = '份数未读出' if self.selected is None else f'已选 {self.selected}/{self.total} 份'
        price = '标价未读出' if self.cost is None else f'标价 {self.cost} 点空闲行程'
        text = f'{shares}、{price}'
        if self.selected is not None and self.selected > self.total:
            return text + '，选中份数超过总份数，读数有误'
        if None not in (self.selected, self.cost) and not self.agrees:
            return text + f'，与份数不一致，应为 {self.selected*SHARE_COST} 点'
        return text


def parse_preview(quantity, fee):
    """quantity 为「选中/总数」，fee 为「消耗:点数」的 OCR 原文。整串不符即视为未读出。"""
    shares = re.fullmatch(r'([1-9][0-9]{0,2})/([1-9][0-9]{0,2})', quantity)
    price = re.fullmatch(r'消耗[:：]([1-9][0-9]{0,3})', fee)
    return Preview(*(map(int, shares.groups()) if shares else (None, None)), int(price[1]) if price else None)


def _button_style(frame, x):
    """核对底部按钮金色轮廓及内底，避开文字和鼠标遮挡。"""
    crop = frame[959:1019, x:x+319, :3].astype('int16')
    b, g, r = (crop[:, :, i] for i in range(3))
    gold = (r > 135) & (g > 126) & (b > 90) & (r >= b)
    if (gold[:5].sum() < 150 or gold[-5:].sum() < 150
            or gold[:, :30].sum() < 70 or gold[:, -30:].sum() < 70):
        return None
    fill = frame[972:1005, x+35:x+90, :3].mean()
    if fill < 95:
        return 'dark'
    if fill > 165:
        return 'light'
    return None


def _page_words(frame, task):
    """整块只读一次，返回 (文字, (左, 上, 右, 下))，坐标为整页坐标。不分块，避免把数字切成两半。"""
    x, y, r, b = PAGE
    words = task.ocr(frame=frame[:, :, :3], x=x/1920, y=y/1080, to_x=r/1920, to_y=b/1080, threshold=.75)
    return tuple((''.join(normalize('NFKC', w.name).split()),
                  (int(w.x), int(w.y), int(w.x+w.width)+1, int(w.y+w.height)+1)) for w in words or ())


# 整页复读时，份数和标价旁边的按钮、图标可能被读成单个字符（－、＋、金币图标）。
# 像数字或分隔符的字符（O、l、|、S 等）不在此列：它们可能是读错的数字，仍算读数的一部分。
STRAY = re.compile(r'[^0-9/\\|:丨!OoQDIlSsBZzgqb消耗]')
STRAY_GAP = 12      # 与最近的读数文字至少相隔这么多像素。同一个数字里的字距只有几像素


def _reading(words, box):
    """box 内的文字按从左到右拼接，去掉与读数明显分开的单个图标字符。"""
    inside = [(text, rect) for text, rect in words if _inside(rect, box)]
    kept = [rect for text, rect in inside if not STRAY.fullmatch(text)]
    def apart(rect):
        return all(max(rect[0]-k[2], k[0]-rect[2]) >= STRAY_GAP for k in kept)
    return ''.join(text for text, rect in inside if not (STRAY.fullmatch(text) and apart(rect)))


def page_preview(frame, task):
    """整页不裁切地再读一次份数和标价，与局部放大的读数互相印证（#230）。局部裁切漏掉一位数字时这里读得出。"""
    words = sorted(_page_words(frame, task), key=lambda w: w[1][0])
    around = (QUANTITY[0]-30, QUANTITY[1]-10, QUANTITY[2]+30, QUANTITY[3]+10)
    quantity, fee = (_reading(words, box) for box in (around, COST_STRIP))
    page = parse_preview(quantity, fee)
    # 「/15」「515」这样的残缺读数不能当作没读到：它可能正是与局部读数不同的证据。
    return replace(page, unclear=bool(quantity and page.selected is None or fee and page.cost is None))


def _inside(rect, box):
    x, y = (rect[0]+rect[2])/2, (rect[1]+rect[3])/2
    return box[0] <= x < box[2] and box[1] <= y < box[3]


def _whole(box, words):
    """扩大读数框，直到不再切断任何文字。道具位置未知，切断的数字会被读成别的字符。"""
    while True:
        grown = box
        for _, (x, y, r, b) in words:
            if x < grown[2] and r > grown[0] and y < grown[3] and b > grown[1]:
                if x < grown[0] or y < grown[1] or r > grown[2] or b > grown[3]:
                    grown = (min(grown[0], x-8), min(grown[1], y-8), max(grown[2], r+8), max(grown[3], b+8))
        if grown == box:
            return box
        box = grown


def _plain(words):
    """只有首通数量：空、每段都是数量，或一个数量被分成几段。"""
    return all(AMOUNT_TEXT.fullmatch(w) for w in words) or bool(re.fullmatch('[1-9][0-9]{0,5}', ''.join(words)))


def _paid(text):
    return bool(PAID_TEXT.search(text)) or text != '奖励' and any(text in phrase for phrase in PAID_PHRASES)


def exit_block(frame, task, *, claimed):
    """按钮已确认为「退出」「重新挑战」后，返回仍不能退出的原因；没有付费迹象时返回 None。

    不看道具在哪、有几件、叫什么。首通数量只作为「不是付费份数」的判断，不代表已扣费或已到账。"""
    words = _page_words(frame, task)
    labels = [''.join(t for t, rect in sorted(words, key=lambda w: w[1][0]) if _inside(rect, box))
              for box in (LEFT_LABEL, RIGHT_LABEL)]
    # 指针停在「退出」右侧，可能和它连成一段；多出的一个字不是付费用字时忽略。
    if len(labels[0]) == 3 and labels[0].startswith('退出') and not _paid(labels[0][2]):
        labels[0] = '退出'
    if labels != ['退出', '重新挑战']:
        return '整页复读未确认两个按钮'
    # 本轮领奖已核验时，「已领取」只是回执；未领奖却出现它，说明状态不符，仍不点。
    for text, rect in words:
        if _inside(rect, LEFT_LABEL) or _inside(rect, RIGHT_LABEL) or claimed and text == '已领取':
            continue
        if _inside(rect, HEADING_BOX) and set(text) <= set(HEADING):
            continue                    # 细读已确认的标题；断开后的「获得」不是付费说明里的「可能获得」
        if _paid(text):
            return '付费、确认提示或重复按钮'
        if _inside(rect, LEFT_BUTTON) or _inside(rect, RIGHT_BUTTON):
            if len(text) > 1:
                return '按钮上有其他文字'
            continue                    # 指针会被读成单个字符
        if _inside(rect, COST_STRIP):
            return '领取按钮上方仍有文字'
        if (rect[1]+rect[3] >= 2*HEADING_BOTTOM and SHARE_TEXT.search(text)
                and not (AMOUNT_TEXT.fullmatch(text) or ROUND_TEXT.fullmatch(text))):
            return '份数或无法确认的数字'
    # 份数和领取说明的固定位置再放大细读一遍。先扩框，避免切断旁边的首通数量。
    for box, reason in ((QUANTITY, '中央数量可能是付费份数'), (DESCRIPTION, '领取说明处仍有文字')):
        if not _plain(_read(frame, task, *_whole(box, words))):
            return reason
    return None


def three_buttons(frame):
    """重打胜利页左、中为深色，右为亮色。还须核对三个按钮的文字。"""
    return (_button_style(frame, 462) == 'dark' and _button_style(frame, 801) == 'dark'
            and _button_style(frame, 1139) == 'light')


def result_action(frame, task, why=None, seen=None):
    """左按钮为跳过、跳过并退出或退出。调用方须核对设置并用新帧复核后点击。

    why 记录不能退出的原因，seen 记录奖励预览读数。"""
    if frame is None or frame.shape[:2] != (1080, 1920):
        return None
    # 避开标题上沿的金色装饰，防止 OCR 在「竞秘成功」前额外读出 D。
    if (_read(frame, task, 880, 175, 1048, 225) not in (('竞秘成功',), ('竞秘胜利',))
            or _read(frame, task, *HEADING_BOX) != (HEADING,)):
        return None
    three = three_buttons(frame)
    if three:
        labels = tuple(''.join(_read(frame, task, *box)) for box in THREE_LABELS)
        if labels != ('跳过并退出', '重新挑战', '领取奖励'):
            return None
    elif _button_style(frame, 547) == 'dark':
        labels = tuple(''.join(_read(frame, task, *box)) for box in (LEFT_LABEL, RIGHT_LABEL))
    else:
        return None
    quantity = ''.join(_read(frame, task, *QUANTITY))
    description = ''.join(_read(frame, task, *DESCRIPTION))
    cost = ''.join(_read(frame, task, *(THREE_FEE if three else FEE)))
    if three or labels == ('跳过', '领取奖励'):
        # 跳过本身不消耗，但份数、标价和说明须互相印证，才能确认这就是奖励预览页。选中几份都一样。
        preview = parse_preview(quantity, cost)
        if seen is not None:
            seen.append(preview)
        if (three or _button_style(frame, 1055) == 'light') and preview.agrees and '需要耗费空闲行程领取' in description:
            return 'skip_exit' if three else 'skip'
    if labels == ('退出', '重新挑战') and _button_style(frame, 1055) == 'dark':
        claimed = getattr(task, 'vine_paid_receipt', False) is True
        block = '仍显示付费消耗' if cost else exit_block(frame, task, claimed=claimed)
        if block is None:
            return 'exit'
        if why is not None:
            why.append(block)
    return None
