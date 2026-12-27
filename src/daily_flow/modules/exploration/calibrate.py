"""从录像测出小地图的中心、可用半径、比例和是否转动（离线、只读）。

不假设这些参数，只需要小地图的大致位置。做法：
1. 每帧在大致位置附近取特征点，与大地图配对，得出「画面 → 地图」的平移、转动和比例。
   这一步不需要知道中心和半径，画面里混有场景或图标时也能用。
2. 用这些换算把大地图画回屏幕，逐像素看哪里一直与录像吻合。吻合的区域就是小地图，由此得出圆心和半径。
3. 地图转动时，原地转动的不动点应与圆心相同，两者互相核对。

每项都给出依据；依据不足写「无法判断」，不给猜测值。合成录像的结果只说明算法，不代表游戏内。
"""
from dataclasses import dataclass, field
from math import atan2, degrees, hypot

import cv2
import numpy as np

from src.daily_flow.modules.exploration.geo import angle_diff
from src.daily_flow.modules.exploration.locate import Matcher, MinimapSpec

MAX_FRAMES = 30         # 参与计算的画面数
MIN_FRAMES = 8          # 至少要有几帧与地图对上
MIN_INLIERS = 7         # 单帧至少几对特征点相互一致；单帧不作数，还须多帧给出同一比例
SCALES = (0.2, 6.0)     # 可接受的比例范围（每个画面像素对应的地图像素数）
SCALE_SPREAD = 0.02     # 各帧比例的相对离散上限
SPLIT_CENTER = 2.5      # 两半画面分别测得的圆心、半径最多相差几个像素
SPLIT_RADIUS = 3.0
EDGE_CLEAR = 8          # 沿圆周 12 段中，至少几段能看清「圆内吻合、圆外不吻合」
TEXTURE = 5.0           # 大地图灰度起伏低于它时视为没有纹理
PIVOT_GAP = 3.0         # 转动中心与圆心最多相差几个像素
AGREE_MIN = 0.25        # 小地图内的吻合程度下限
TURN_SEEN = 20.0        # 上方方向变化超过它才算地图在转
STILL = 2.0             # 上方始终在正北的允许偏差
WINDOW = 9
ONE_ZOOM = '录像中小地图的缩放变了：请保持同一个缩放重录，或用 --start、--end 只选一段'
TURN_MORE = ('请站着不动，用约 8 秒把镜头慢慢转一整圈；再按住 W 跑约 6 秒，松开；'
             '然后依次轻点 D、S、A、W 让角色转向，每次点完等 1.5 秒')
NO_TURN = f'没有看到地图转动：{TURN_MORE}。若确知不转，也没有改过缩放，请用未确认的圆，在 run 里不加 --rotates 自行指定'
SPARSE_SECONDS = 1.5    # 抽满后平均相隔超过它时，转动中的画面凑不够
CUT_SHORT = f'录像较长，抽取的 {MAX_FRAMES} 帧相隔太久，可能漏掉转动：请先用 --start、--end 只取转镜头前后共约 {MAX_FRAMES} 秒再试'
SEE_WHOLE = '小地图看不完整：请去掉挡住它的通知或悬浮窗，或调整大致位置和范围；小地图很透明时也会这样'
ZOOM_FRAMES = 3         # 至少几帧给出同一个别的比例，才算缩放变过
ARROW = 0.08            # 中心总有玩家箭头：内半径至少取可用半径的这个比例
TRIED = 10              # 测出参数后试定位的画面数
BLEND = 8               # 半透明时每组平均的画面数


@dataclass(frozen=True)
class View:
    """一帧的结果。matrix 为裁图像素下标 → 地图连续坐标的 2×3 相似变换。"""
    stamp: float
    crop: np.ndarray
    matrix: np.ndarray
    inliers: int
    points: np.ndarray

    @property
    def scale(self):
        return hypot(self.matrix[0, 0], self.matrix[1, 0])

    @property
    def rotation(self):
        return degrees(atan2(self.matrix[1, 0], self.matrix[0, 0])) % 360

    def at(self, point):
        return self.matrix[:, :2] @ np.asarray(point, float) + self.matrix[:, 2]


@dataclass
class Result:
    """value 为 None 表示无法判断；坐标为裁图像素下标，由调用方换回画面坐标。"""
    frames: int = 0
    matched: int = 0
    center: tuple | None = None
    outer: float | None = None
    inner: float | None = None
    scale: float | None = None
    rotates: bool | None = None  # 只会是 True 或 None：没有看到转动不能证明不转
    notes: dict = field(default_factory=dict)
    guess: tuple | None = None  # 形状看得清、但没有得到核对的 (x, y, 可用半径, 内半径)，不能当作结果使用
    missing: list = field(default_factory=list)  # 缺什么、下一段该怎么录，写给录像的玩家看

    @property
    def complete(self):
        return None not in (self.center, self.outer, self.inner, self.scale, self.rotates)


def _root(descriptors):
    return np.sqrt(descriptors / np.maximum(descriptors.sum(1, keepdims=True), 1e-6))


class FeatureMap:
    """大地图的特征点。分块提取，避免整张地图放大时占用过多内存。"""

    def __init__(self, ground, block=1024, margin=64):
        if not callable(getattr(cv2, 'SIFT_create', None)):
            raise ValueError('当前 OpenCV 缺少特征点功能，无法校准')
        finder = cv2.SIFT_create(contrastThreshold=0.03)
        points, descriptors = [], []
        for y in range(0, ground.shape[0], block):
            for x in range(0, ground.shape[1], block):
                y0, x0 = max(0, y - margin), max(0, x - margin)
                keys, found = finder.detectAndCompute(ground[y0:y + block + margin, x0:x + block + margin], None)
                if not keys:
                    continue
                at = np.array([k.pt for k in keys]) + (x0, y0)
                mine = (at[:, 0] >= x) & (at[:, 0] < x + block) & (at[:, 1] >= y) & (at[:, 1] < y + block)
                points.append(at[mine])
                descriptors.append(_root(found[mine]))
        if not points:
            raise ValueError('地图没有可用的特征点')
        self.points = np.concatenate(points).astype(np.float32) + 0.5
        self.descriptors = np.concatenate(descriptors).astype(np.float32)
        self._finder = cv2.SIFT_create(nfeatures=2000, contrastThreshold=0.01)

    def view(self, stamp, crop):
        """画面与地图对不上，或另有差不多好的对法时返回 None。"""
        keys, found = self._finder.detectAndCompute(crop, None)
        if not keys or len(keys) < MIN_INLIERS:
            return None
        nearest, clear = self._pairs(_root(found))
        screen = np.float32([k.pt for k in keys])[clear]
        ground = self.points[nearest[clear]]
        first = self._fit(screen, ground)
        if first is None:
            return None
        matrix, used = first
        rest = self._fit(screen[~used], ground[~used])
        if rest is not None and rest[1].sum() > used.sum() / 2:
            return None
        return View(stamp, crop, matrix, int(used.sum()), screen[used])

    def _pairs(self, wanted, batch=256):
        """每个特征点在大地图上最接近的一个，以及它是否明显比第二个接近（相似街区会因此被排除）。"""
        nearest, clear = [], []
        for i in range(0, len(wanted), batch):
            # 描述子都是单位长度，内积越大距离越小；分批计算，避免一次占用过多内存。
            likeness = wanted[i:i + batch] @ self.descriptors.T
            first = likeness.argmax(1)
            rows = np.arange(len(first))
            best = likeness[rows, first].copy()
            likeness[rows, first] = -1
            nearest.append(first)
            clear.append(1 - best < 0.85 ** 2 * (1 - likeness.max(1)))
        return np.concatenate(nearest), np.concatenate(clear)

    @staticmethod
    def _fit(screen, ground):
        if len(screen) < MIN_INLIERS:
            return None
        cv2.setRNGSeed(188)
        # 误差按地图像素计，上限取 3 个地图像素；比例大时一个画面像素对应更多地图像素，再放宽一次。
        for limit in (3.0, 8.0):
            matrix, mask = cv2.estimateAffinePartial2D(screen, ground, method=cv2.RANSAC, maxIters=5000,
                                                       ransacReprojThreshold=limit)
            if matrix is None:
                continue
            used = mask.ravel().astype(bool)
            scale = hypot(matrix[0, 0], matrix[1, 0])
            # 特征点须分散，不能挤在一个图标上。
            if (used.sum() >= MIN_INLIERS and SCALES[0] <= scale <= SCALES[1]
                    and min(np.ptp(screen[used], axis=0)) >= 20):
                return matrix, used
        return None


def _agreement(views, ground, stretch=1.0, about=None):
    """逐像素的吻合程度（-1～1）：在小窗口内、跨全部画面，比较录像与画回屏幕的大地图。

    同时返回哪些像素处大地图有纹理：没有纹理（如水面）处比不出是否吻合，不能当成「不在小地图内」。

    stretch 不为 1 时以 about 为中心改变比例，用来对照其他比例。"""
    shape = views[0].crop.shape
    total = np.zeros((3, *shape), np.float32)

    def mean(image):
        return cv2.blur(image, (WINDOW, WINDOW))
    for view in views:
        matrix = view.matrix.copy()
        if stretch != 1.0:
            fixed = view.at(about)
            matrix[:, :2] *= stretch
            matrix[:, 2] = fixed - matrix[:, :2] @ np.asarray(about, float)
        matrix[:, 2] -= 0.5  # 连续坐标 → 像素下标
        reach = view.scale * hypot(*shape)
        corner = np.floor(view.at((shape[1] / 2, shape[0] / 2)) - reach).astype(int)
        x0, y0 = np.clip(corner, 0, None)
        x1, y1 = np.clip(corner + int(2 * reach) + 2, 0, ground.shape[::-1])
        part = ground[y0:y1, x0:x1]
        if min(part.shape, default=0) < 2:
            continue
        if view.scale > 1.2:
            part = cv2.GaussianBlur(part, (0, 0), 0.3 * view.scale)
        matrix[:, 2] -= (x0, y0)
        drawn = cv2.warpAffine(part, matrix, shape[::-1], flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP).astype(np.float32)
        seen = view.crop.astype(np.float32)
        a, b = mean(seen), mean(drawn)
        total += np.stack([mean(seen * drawn) - a * b, mean(seen * seen) - a * a, mean(drawn * drawn) - b * b])
    return (total[0] / np.sqrt(np.maximum(total[1], 1) * np.maximum(total[2], 1)),
            total[2] >= len(views) * TEXTURE ** 2)


def _circle(agree, known, level):
    """让圆内尽量吻合、圆外尽量不吻合的圆，返回 (x, y, 半径)。"""
    gain = np.where(known, agree - level / 2, 0).astype(np.float32)
    pad = min(agree.shape) // 2
    wide = cv2.copyMakeBorder(gain, pad, pad, pad, pad, cv2.BORDER_CONSTANT, value=float(-level / 2))
    best = None
    for radius in range(16, pad + 1, 2):
        yy, xx = np.mgrid[-radius:radius + 1, -radius:radius + 1]
        disc = (np.hypot(xx, yy) <= radius).astype(np.float32)
        total = cv2.matchTemplate(wide, disc, cv2.TM_CCORR)
        _, value, _, (x, y) = cv2.minMaxLoc(total)
        if best is None or value > best[0]:
            best = value, x + radius - pad, y + radius - pad, radius
    return best[1:]


def _shape(views, ground):
    """由吻合区域得出 (圆心 x, y, 外半径, 内半径, 圆内吻合占比, 圆外仍吻合的段数, 边界清楚的段数)；没有明显区域时返回 None。"""
    agree, known = _agreement(views, ground)
    points = np.concatenate([v.points for v in views]).round().astype(int)
    level = float(np.median(agree[points[:, 1], points[:, 0]]))
    if level < AGREE_MIN:
        return None
    x, y, radius = _circle(agree, known, level)
    yy, xx = np.mgrid[:agree.shape[0], :agree.shape[1]]
    distance = np.hypot(xx - x, yy - y)
    fits = agree > level / 2
    inner = 0
    for r in range(0, int(radius / 2)):
        ring = (distance >= r) & (distance < r + 2)
        if (fits & known)[ring].mean() < 0.5:
            inner = r + 2
    inside = (distance <= radius) & (distance >= inner) & known
    # 沿圆周分 12 段看边界：小地图一侧被长期盖住时，套出来的圆会偏，某些方向的圆外仍然吻合。
    side = ((np.arctan2(yy - y, xx - x) + np.pi) / (np.pi / 6)).astype(int) % 12
    spill = clear = 0
    for i in range(12):
        beyond = (side == i) & (distance > radius + 3) & (distance <= radius + 15)
        within = (side == i) & (distance <= radius - 2) & (distance > radius - 12)
        if min(known[beyond].mean() if beyond.any() else 0, known[within].mean()) < 0.5:
            continue  # 这一段的边界两侧没有纹理，看不出来
        outside = fits[beyond & known].mean()
        spill += outside > 0.4
        clear += outside <= 0.4 and fits[within & known].mean() >= 0.5
    return x, y, radius, inner, float(fits[inside].mean()) if inside.any() else 0.0, int(spill), int(clear)


def _pivots(views):
    """相邻画面之间转动的不动点。原地转动时它就是玩家所在的位置。"""
    found = []
    for a, b in zip(views, views[1:]):
        if angle_diff(a.rotation, b.rotation) < 10 or b.stamp - a.stamp > 2:
            continue
        found.append(np.linalg.solve(a.matrix[:, :2] - b.matrix[:, :2], b.matrix[:, 2] - a.matrix[:, 2]))
    return np.array(found).reshape(-1, 2)


def _views(features, samples):
    if len(samples) > MAX_FRAMES:
        samples = [samples[round(i)] for i in np.linspace(0, len(samples) - 1, MAX_FRAMES)]
    views = [v for v in (features.view(*s) for s in samples) if v is not None]
    return samples, _same_scale(views), views


def _same_scale(views):
    """误配的比例是随机的，只留给出同一比例的那些帧。另有一个比例也占到一半时不选任何一个。"""
    def like(scale):
        return [v for v in views if abs(v.scale / scale - 1) <= 0.03]
    best = max((like(v.scale) for v in views), key=len, default=[])
    if not best:
        return []
    middle = float(np.median([v.scale for v in best]))
    others = [len(like(v.scale)) for v in views if abs(v.scale / middle - 1) > 0.06]
    return best if max(others, default=0) <= len(best) / 2 else []


def _other_zoom(views, scale, center, radius):
    """几帧在同一个圆内给出另一个共同的比例，说明小地图缩放变过。打开大地图的画面，特征点会超出这个圆，不算。"""
    inside = [v for v in views if abs(v.scale / scale - 1) > 0.03
              and np.mean(np.hypot(*(v.points - center).T) <= radius + 5) >= 0.9]
    groups = [[v for v in inside if abs(v.scale / one.scale - 1) <= 0.03] for one in inside]
    best = max(groups, key=len, default=[])
    return best if len(best) >= ZOOM_FRAMES else []


def _blend(samples):
    return [(samples[i][0], np.mean([crop for _, crop in samples[i:i + BLEND]], axis=0).astype(np.uint8))
            for i in range(0, len(samples) - BLEND + 1, 2)]


def calibrate(samples, ground, features=None):
    """samples 为 [(时间, 灰度裁图)]，裁图大小相同、在画面中的位置相同。

    是否转动只有「会转」和「无法判断」两种结果。"""
    everything = list(samples)
    result = Result(frames=len(everything))
    notes = result.notes
    features = features or FeatureMap(ground)
    samples, views, found = _views(features, everything)
    if len(views) < max(MIN_FRAMES, len(samples) / 4):
        # 小地图透出场景时，转镜头让场景变化而地图不动，平均后场景变淡。地图会转或在走动时平均只会变糊，对不上。
        averaged = _views(features, _blend(everything))
        if len(averaged[1]) >= max(MIN_FRAMES, len(averaged[0]) / 4):
            samples, views, found = averaged
            notes['平均'] = f'单帧对不上，改用每 {BLEND} 帧平均；小地图可能半透明'
    result.matched = len(views)
    notes['画面'] = f'抽取 {len(samples)} 帧，{len(views)} 帧与地图对上，每帧一致的特征点中位数 ' \
                  f'{int(np.median([v.inliers for v in views])) if views else 0}'
    if len(views) < max(MIN_FRAMES, len(samples) / 4):
        notes['结论'] = '与地图对上的画面太少：可能遮挡、过于透明、没有纹理，或大致位置不对'
        if len(found) >= max(MIN_FRAMES, len(samples) / 4):
            notes['结论'] = '各帧测出的比例不一致，没有哪一个占多数'
            result.missing.append(ONE_ZOOM)
        else:
            result.missing.append('能与地图对上的画面太少：请到四周有房子的室外街道，关闭所有菜单再录；并核对小地图的大致位置')
        return result

    scales = np.array([v.scale for v in views])
    scale, spread = float(np.median(scales)), float(np.percentile(scales, 90) - np.percentile(scales, 10))
    halves = views[::2], views[1::2]
    whole = _shape(views, ground)
    parts = [_shape(half, ground) for half in halves]
    if whole is None or None in parts:
        notes['形状'] = '找不到与地图持续吻合的区域'
        result.missing.append(SEE_WHOLE)
        return result
    x, y, radius, inner, inside, spill, clear = whole
    split = max(hypot(a[0] - b[0], a[1] - b[1]) for a in (whole, *parts) for b in parts)
    split_radius = max(abs(a[2] - b[2]) for a in (whole, *parts) for b in parts)
    size = min(views[0].crop.shape)
    round_ = inside >= 0.75 and spill == 0 and clear >= EDGE_CLEAR and split <= SPLIT_CENTER and split_radius <= SPLIT_RADIUS
    whole_in_view = min(x, y) - radius >= 2 and max(x, y) + radius <= size - 3
    notes['形状'] = (f'圆内吻合 {inside:.0%}；沿圆周 12 段中，边界清楚 {clear} 段、圆外仍吻合 {spill} 段；两半画面分别测量，圆心相差 {split:.1f}、'
                    f'半径相差 {split_radius:.0f} 像素')
    if not whole_in_view:
        notes['形状'] += '；圆超出搜索范围，请调整大致位置或加大范围'
    if not (round_ and whole_in_view):
        # 对上的可能不是小地图（例如打开着大地图），比例和是否转动也不能采信。
        notes['结论'] = '与地图吻合的区域不是一个完整的圆，各项都不采信'
        result.missing.append(SEE_WHOLE)
        return result
    result.guess = float(x), float(y), float(radius - 2), max(float(inner), float(round(ARROW * radius)))

    others = {k: float(_mean_inside(_agreement(views, ground, k, (x, y))[0], x, y, radius, inner)) for k in (.94, .97, 1., 1.03, 1.06)}
    best_other = max(v for k, v in others.items() if k != 1.)
    notes['比例'] = (f'各帧比例相差 {spread / scale:.1%}；吻合程度 {others[1.]:.2f}，'
                    f'比例改变 3%～6% 时最高 {best_other:.2f}')
    zoomed = _other_zoom(found, scale, (x, y), radius)
    if zoomed:
        notes['比例'] += f'；另有 {len(zoomed)} 帧在同一个圆内是另一个比例（约 {np.median([v.scale for v in zoomed]):.3f}）'
        result.missing.append(ONE_ZOOM)
    elif spread / scale <= SCALE_SPREAD and others[1.] - best_other >= 0.02:
        result.scale = round(scale, 4)
    else:
        result.missing.append('比例测不准：请录原始画质，录像中不要改变地图缩放')

    turned = max(angle_diff(a.rotation, b.rotation) for a in views for b in views)
    pivots = _pivots(views)
    near = [p for p in pivots if hypot(p[0] - x, p[1] - y) <= PIVOT_GAP]
    notes['转动'] = (f'上方方向最多相差 {turned:.0f} 度；{len(pivots)} 组转动中有 {len(near)} 组的中心'
                    f'与圆心相差不超过 {PIVOT_GAP:.0f} 像素')
    # 原地转动的中心与圆心相符，才算地图会转，圆心也才算得到核对。
    if turned >= TURN_SEEN and len(near) >= 3 and len(near) >= len(pivots) / 2:
        result.rotates = True
        result.center, (result.outer, result.inner) = result.guess[:2], result.guess[2:]
    else:
        # 没看到转动不等于不转：转过的画面可能没对上，也可能落在抽取的画面之间，所以从不断定「不转」。
        notes['转动'] += '，不足以判断是否会转，圆心也未得到核对'
        if len(samples) == MAX_FRAMES and samples[-1][0] - samples[0][0] > SPARSE_SECONDS * MAX_FRAMES:
            result.missing.append(CUT_SHORT)
        if all(angle_diff(v.rotation, 0) <= STILL for v in views):
            result.missing.append(NO_TURN)
        else:
            result.missing.append(f'转动太少：{TURN_MORE}' if turned < TURN_SEEN or len(pivots) < 3 else
                                  f'转动时角色须留在原地，镜头转得慢一些：{TURN_MORE}')
    if result.complete:
        _try_locating(result, views, ground)
    return result


def _try_locating(result, views, ground):
    """用测得的参数跑一遍定位：两种方法给出的位置须一致，否则参数作废；接受的比例说明现有定位能不能用。"""
    (x, y), half = result.center, int(result.outer) + 1
    picked = [views[round(i)] for i in np.linspace(0, len(views) - 1, TRIED)]
    matcher = Matcher(ground, MinimapSpec(result.scale, result.outer, result.inner, True))
    accepted = differ = 0
    for view in picked:
        top, left = round(y) - half, round(x) - half
        match = matcher.locate(view.crop[top:top + 2 * half + 1, left:left + 2 * half + 1])
        if match.ok:
            accepted += 1
            differ += hypot(*(view.at((round(x), round(y))) - match.position)) > PIVOT_GAP * result.scale + 2
    result.notes['定位'] = f'用这些参数试定位 {TRIED} 帧，接受 {accepted} 帧'
    if differ:
        result.notes['定位'] += f'，其中 {differ} 帧位置与特征点结果不一致，中心和半径不可信'
        result.center = result.outer = result.inner = result.guess = None
        result.missing.append('两种方法得出的位置不一致：请换一条街道重录')


def _mean_inside(agree, x, y, radius, inner):
    yy, xx = np.mgrid[:agree.shape[0], :agree.shape[1]]
    distance = np.hypot(xx - x, yy - y)
    return agree[(distance <= radius) & (distance >= inner)].mean()
