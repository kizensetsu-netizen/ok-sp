"""去聚集区的路：自己走一遍录下来，以后照着走到跟前开打。

位置是在大地图上认的，以传送落点为原点，往东、往北为正，单位米。认是哪一处靠它离周围地名多远。"""
from datetime import datetime
import json
from math import ceil, dist, isfinite
import re

from src.daily_flow.modules.gather_routes import DATE, position, valid_track
from src.daily_flow.ocr import read

FILE = 'herd-routes.json'
NAMES = 60, 110, 1300, 1000     # 说明栏左边的图面
LOG = 620, 490, 770             # 左侧日志小窗，里面的字不是地名
SAME = 12                       # 同一个地名离聚集区的位置差这么多像素以内。字被挡住一点，中心会偏几个像素
# 地图打开时的缩放下，各个地名的中心离「数探事务所」旁边的传送点多少像素，往东、往南为正。
# 自己开地图一屏屏拖着量的，不同画面里只差几个像素。认出其中一个，就知道看的是城里哪一块
PLACES = {
    '滨河公园': (-931, -110), '数探事务所': (-40, -96), '临河区': (208, -33), '桥前街': (-2186, 21),
    '及时报亭': (-206, 80), '教堂北区': (771, 74), '美食广场': (-47, 216), '桥前区': (-2082, 256),
    '丰草区': (-1272, 340), '许普诺斯花房': (-392, 388), '福荣区': (-172, 412), '西基亚私人医院': (-1019, 614),
    '联合矿物大厦': (-1782, 858), '公司分部': (-1378, 942), '时尚步行街': (-286, 998), '雀鸟邮政处': (-1235, 1078),
    '布客区': (-290, 1205), '仲夏夜宴会厅': (-409, 1317), '斜角诊所': (99, 1318), '教堂南区': (434, 1360),
    '首冠区': (-2273, 1561), '环河警局': (-180, 1718), '中心环塔': (-1310, 1893), '皇家银行': (-2317, 2232),
    '金融区': (-1704, 2447)}


def words(frame, task):
    """图上的地名和位置。"""
    right, top, bottom = LOG
    return [(text, at) for text, at in read(frame, task, NAMES)
            if re.fullmatch('[\u3400-\u9fff·]{3,12}', text) and not (at[0] < right and top < at[1] < bottom)]


def landmarks(words, point):
    """这一处离各个地名多远。地名跟着地图走，打开时缩放都一样，不管地图停在哪都不变。"""
    return [[text, round(x-point[0]), round(y-point[1])] for text, (x, y) in words]


def where(names):
    """照周围的地名算出在城里哪个位置。一个都不认识时为 None。"""
    at = [(PLACES[name][0]-x, PLACES[name][1]-y) for name, x, y in names if name in PLACES]
    return max(at, key=lambda one: sum(dist(one, other) <= SAME for other in at), default=None)


def same(one, other):
    """在城里的位置一样，或同一个地名在同一个方向、同样远，就是同一处。连锁店会同名，但不会连位置也一样。"""
    here, there = where(one), where(other)
    return (bool(here and there) and dist(here, there) <= SAME
            or any(name == n and dist((x, y), (a, b)) <= SAME for name, x, y in one for n, a, b in other))


def filled(points):
    """画面卡一下，两点会隔开好几米。中间按直线补上。"""
    result = points[:1]
    for point in points[1:]:
        (x, y), (u, v) = result[-1]['位置'], point['位置']
        steps = ceil(dist((x, y), (u, v))/4)
        result += [dict(位置=[round(x+(u-x)*i/steps, 2), round(y+(v-y)*i/steps, 2)]) for i in range(1, steps)]
        result.append(point)
    return result


def road(kind, place, landing, corners):
    """随包的路线只写在城里的位置、落点和拐弯处。拐弯处第三个数写 1 的，在那里跳一下。"""
    points = [dict(位置=[x, y], **({'空格': {'位置': [x, y], '朝向': 0., '翻越': True}} if jump else {}))
              for x, y, *jump in corners]
    names = [[name, x-place[0], y-place[1]] for name, (x, y) in PLACES.items()]
    return {'怪物': kind, '地名': names, '落点': list(landing), '日期': '2026-12-29 00:00:00',
            '录制秒数': 0, '轨迹': filled(points), '原始轨迹': filled(points)}


# 只收自己在游戏里走过、录下并核对的路线：怪物；聚集区在城里的位置；落点；拐弯处
BUILTIN = tuple(road(*row) for row in (
))


def valid_names(names):
    return (isinstance(names, list) and bool(names)
            and all(isinstance(n, str) and type(x) is int and type(y) is int for n, x, y in names))


def valid(road):
    datetime.strptime(road['日期'], DATE)
    seconds = road['录制秒数']
    return (isinstance(road['怪物'], str) and position(road['落点'])
            and valid_names(road['地名'])
            and type(seconds) in (int, float) and isfinite(seconds) and seconds >= 0
            and valid_track(road['轨迹']) and valid_track(road['原始轨迹']))


class Routes:
    """自己录的放在本地，先找它；没有再找随包的。"""

    def __init__(self, path):
        self.path, self.saved, self.skipped = path, [], []
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            roads = data['路线']
            skipped = data.get('暂不录', [])
            if (data['版本'] != 1 or not isinstance(roads, list) or not all(valid(road) for road in roads)
                    or not isinstance(skipped, list)
                    or not all(isinstance(s['怪物'], str) and valid_names(s['地名']) for s in skipped)):
                raise ValueError
            self.saved, self.skipped = roads, skipped
        except FileNotFoundError:
            pass
        except (OSError, KeyError, ValueError, TypeError, RecursionError) as error:
            raise RuntimeError('聚集区路线文件损坏，已保留原文件') from error

    def every(self, kind=None):
        """自己录过的那一处不再用随包的。"""
        mine = [road for road in self.saved if kind in (None, road['怪物'])]
        return mine+[road for road in BUILTIN if kind in (None, road['怪物'])
                     and not any(old['怪物'] == road['怪物'] and same(old['地名'], road['地名']) for old in mine)]

    def known(self, kind=None):
        return bool(self.every(kind))

    def find(self, kind, names):
        return next((road for road in self.every(kind) if same(road['地名'], names)), None)

    def add(self, road):
        """同一处重录就换掉旧的。"""
        kept = [old for old in self.saved if not (old['怪物'] == road['怪物'] and same(old['地名'], road['地名']))]
        self.save([*kept, road], self.skipped)

    def skip(self, kind, names):
        self.save(self.saved, [*self.skipped, {'怪物': kind, '地名': names}])

    def reset_skips(self, kinds):
        kept = [s for s in self.skipped if s['怪物'] not in kinds]
        if len(kept) != len(self.skipped):
            self.save(self.saved, kept)
            return True

    def save(self, roads, skipped):
        data = dict(版本=1, 位置说明='以传送落点为原点，依次为向东、向北的米数；落点是它离聚集区中心的米数', 路线=roads, 暂不录=skipped)
        tmp = self.path.with_suffix('.tmp')
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding='utf-8')
            tmp.replace(self.path)
        except OSError as error:
            raise RuntimeError('无法保存聚集区路线，已保留原文件') from error
        self.saved, self.skipped = roads, skipped
