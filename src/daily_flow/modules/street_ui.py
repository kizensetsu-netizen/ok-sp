"""自动刷狼人要读的页面：主菜单 → 城中动向 → 万能事务 → 侦破高危人员的地图，以及领奖窗口。只读画面，不发输入。

坐标为 1920×1080，取自 12-25 的 4K 实录（未入库），缩成 2K、1K 后读到的相同。
领奖窗口照 12-25 实领的两次（花 20 点、花 10 点），读到的有一点不同就不领。"""
from dataclasses import dataclass
import re

import numpy as np

from src.daily_flow.idle_balance import parse_balance
from src.daily_flow.modules.map_travel import panel_open
from src.daily_flow.modules.reward_types import MENU
from src.daily_flow.key_vision import f_prompt
from src.daily_flow.ocr import find, read, region_is

CITY, AFFAIRS, MAP = '城中动向', '万能事务', '高危人员地图'
TITLE_AREA = (20, 10, 520, 110)         # 页名；地图上是区名和「探索度」
# 地图上「探索度」三个字、右侧说明的标题：白字平时亮 200 以上，弹窗把后面的页面压到 20
MAP_WORD, PANEL_WORD, LIT = (114, 78, 194, 106), (1424, 46, 1540, 78), 160
SPOT_AREA = (1350, 30, 1770, 160)       # 地图右侧说明的标题和所在街区，不含下面的介绍
BALANCE_AREA = (1590, 38, 1720, 84)     # 城中动向页右上角的空闲行程
# 从哪一页点哪几个字去下一页；高危人员那张卡片点字上方的图
WAY = {MENU: (CITY, (300, 560, 620, 640), 0), CITY: (AFFAIRS, (820, 360, 1100, 450), 0),
       AFFAIRS: ('侦破高危人员', (900, 745, 1280, 825), -183)}

METRES = .3824                          # 这张地图打开时每像素多少米：五次打开都一样；拖多少像素，图就动多少像素
CENTRE = (960, 540)                     # 打开时，说明里的那个巡逻点就在这里
CLEAR, ABOVE_PANEL = (60, 130, 1780, 1000), 1280    # 地图上能点图标的范围；右侧说明开着时到这一列为止
GRIP, DRAG = (670, 565), (1100, 700)    # 拖的时候以哪里为中点，一次最多拖多远：说明开着也能拖，只要不从它上面开始

TRACK, TRACK_AREA = (1752, 988), (1640, 955, 1880, 1022)    # 说明右下角的「追踪」，盯住以后是「取消追踪」
OFFER_AREA, RECEIPT_AREA = (460, 330, 1460, 830), (1680, 330, 1900, 620)
PURSE_AREA = (1720, 38, 1850, 84)       # 领奖窗口右上角的空闲行程
LOOT_AREA = (1050, 500, 1330, 630)      # 画面中间 F 提示的文字，一行或几行
KINDS, KIND_AREA = ('狼人', '女妖', '蜡尸'), (1150, 350, 1420, 430)     # 能揭发时右侧说明的头两行写着是哪一种


@dataclass(frozen=True)
class Spot:
    """一个巡逻点。"""
    kind: str       # 狼人、蜡尸、女妖
    area: str       # 所在街区，和地图说明里写的一样；同一个街区里每种最多一个
    x: float        # 位置（米），往东、往南为正
    y: float
    reach: int      # 在它周围多少米以内活动

    def __str__(self):
        return f'{self.area}的{self.kind}'


# 按一圈走下来的顺序，从哪个开始都行：相邻两个之间最多拖一次地图。数字来自公开的客户端数据整理，位置和地图上的图标对过
SPOTS = (Spot('狼人', '福荣区', 1229.5, 450.3, 12), Spot('蜡尸', '丰草区', 1050.5, 455.2, 33),
         Spot('女妖', '公司分部', 1001.8, 733.1, 78), Spot('狼人', '金融区', 532.6, 1152.6, 56),
         Spot('蜡尸', '首冠区', 520., 822.6, 99), Spot('女妖', '桥前区', 513.1, 453.4, 52),
         Spot('狼人', '桥前区', 614.2, 258.7, 25), Spot('狼人', '临河区', 1182.1, 135.7, 19),
         Spot('蜡尸', '临河区', 1334., 145.4, 24), Spot('女妖', '临河区', 1592.1, 190.3, 36),
         Spot('狼人', '教堂北区', 1774.9, 309.7, 28), Spot('蜡尸', '教堂北区', 1979.7, 536.6, 81),
         Spot('蜡尸', '教堂南区', 1580.7, 782.3, 89), Spot('女妖', '教堂南区', 1618.6, 965.2, 47),
         Spot('蜡尸', '福荣区', 1338.8, 660.6, 22), Spot('女妖', '福荣区', 1331.6, 526.7, 15))


def can_climb(frame, task):
    """右下角空格键左边的两个字，平时写「跳跃」。"""
    return region_is(frame, task, (1768, 895, 1819, 925), '翻越')


def mounted(frame, task):
    """骑着马：右下角 V 键左边写「下马」。飞着的时候这一行低一格。"""
    return any(region_is(frame, task, (1768, y, 1843, y+31), '下马') for y in (853, 895))


def page(frame, task):
    """城中动向、万能事务或高危人员地图；其他画面为 None。"""
    words = ''.join(text for text, _ in read(frame, task, TITLE_AREA))
    found = next((name for name in (AFFAIRS, CITY) if name in words), None)      # 万能事务页上两个名字都有
    return found or (MAP if '探索度' in words or panel_open(frame) else None)


def lit(frame, area):
    """这里的白字亮着。压暗的字照样读得出来，所以另看它有多亮。"""
    x0, y0, x1, y1 = area
    return np.percentile(frame[y0:y1, x0:x1, :3].min(axis=2), 90) >= LIT


def ready(frame, task, shown):
    """可以在高危人员地图上拖动、点图标。shown 是右侧说明里应该写着的巡逻点；说明应该收着时为 None，这时左上角有「探索度」。
    只看说明左边的金线不够，悬赏缉录页也有。被弹窗盖住、压暗，正在淡入淡出，或开着别的说明，都不行。"""
    if shown:
        return panel_open(frame) and lit(frame, PANEL_WORD) and spot(frame, task) == shown
    return lit(frame, MAP_WORD) and '探索度' in ''.join(text for text, _ in read(frame, task, TITLE_AREA))


def onward(frame, task, here):
    """这一页上去下一页要点的位置。"""
    name, area, up = WAY[here]
    point = find(frame, task, area, name)
    return point and (point[0], point[1]+up)


def balance(frame, task, area=BALANCE_AREA):
    """城中动向页（或领奖窗口）上的空闲行程；读不到为 None。"""
    # 旁边的「+」有时连着读进来，有时读成别的字。多出一个带数字的词就不算读准。
    words = [text for text, _ in read(frame, task, area) if re.search(r'\d', text)]
    return parse_balance(re.sub(r'\D$', '', words[0])) if len(words) == 1 else None


def spot(frame, task):
    """地图右侧说明里的是哪个巡逻点；没有打开说明，或打开的是别的地点时为 None。"""
    words = ''.join(text for text, _ in read(frame, task, SPOT_AREA))
    return next((place for place in SPOTS if place.kind in words and place.area in words), None)


def tracked(frame, task):
    """说明右下角是「取消追踪」（True）还是「追踪」（False）；都不是时为 None。"""
    words = ''.join(text for text, _ in read(frame, task, TRACK_AREA))
    return '取消' in words if '追踪' in words else None


def kind(frame, task):
    """能揭发时，右侧说明里写的是哪一种；没读出来为 None。"""
    text = ''.join(text for text, _ in read(frame, task, KIND_AREA))
    return next((kind for kind in KINDS if kind in text), None)


def offset(here, there):
    """地图上从一个巡逻点到另一个，往右、往下各多少像素。"""
    return round((there.x-here.x)/METRES), round((there.y-here.y)/METRES)


def clear(x, y, panel, inside=0):
    """地图上这个位置点得到图标。panel：右侧的说明开着。inside：离边上至少还有多少像素。"""
    left, top, right, bottom = CLEAR
    return left+inside <= x <= (ABOVE_PANEL if panel else right)-inside and top+inside <= y <= bottom-inside


def loot(frame, task):
    """按 F 能捡奖励。提示有几行时 F 对着第一行；旁边的贩卖机、长椅也会有 F，那些不按。"""
    words = read(frame, task, LOOT_AREA) if f_prompt(frame) else ()
    return bool(words) and '拾取' in min(words, key=lambda word: word[1][1])[0]


def offer(frame, task):
    """领奖窗口：(要花多少空闲行程, 「领取」的位置)。只认花 10 或 20 点、只有一个「领取」的窗口，其他一律为 None。"""
    words = read(frame, task, OFFER_AREA)
    everything = ''.join(text for text, _ in words)
    claims = [point for text, point in words if re.fullmatch('领取(奖励)?', text) and point[1] > 640]
    prices = [int(m[1]) for text, _ in words if (m := re.fullmatch(r'[xX×](\d+)', text))]
    if '空闲行程' not in everything or '放弃' not in everything or len(claims) != 1 or prices not in ([10], [20]):
        return None
    return prices[0], claims[0]


def give_up(frame, task):
    """认得的领奖窗口里唯一的「放弃」在哪；窗口不对或不止一个时为 None。"""
    points = [point for text, point in read(frame, task, OFFER_AREA) if text in ('放弃', '放弃领取') and point[1] > 640]
    return points[0] if len(points) == 1 and offer(frame, task) else None


def receipt(frame, task, coins):
    """领到后直接回到大世界，画面右侧冒出一行「古董币 x20000」，约两秒就没了。"""
    words = ''.join(re.sub('[,，.]', '', text) for text, _ in read(frame, task, RECEIPT_AREA))
    return re.search(f'古董币[xX×]?{coins}(?!\\d)', words) is not None
