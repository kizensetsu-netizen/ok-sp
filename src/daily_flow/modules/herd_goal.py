"""从待办事项找培养目标里的大世界材料。只点目标行，不进入副本。"""
from dataclasses import dataclass
from math import dist, inf
import re
from unicodedata import normalize

from src.daily_flow.key_vision import hud_key
from src.daily_flow.modules import combat, herd_map, herd_routes, herd_vision, street_ui, training_goal, training_nav
from src.daily_flow.ocr import read

AUTO = '按培养目标'
LABEL = re.compile(r'大世界击败[【\[]?([\u4e00-\u9fff]+?)[】\]]?类敌人后获取')
UNREAD = '没看清培养目标里的怪物、数量或前往按钮'
MAP_ERROR = '没看清聚集区的位置或前往按钮'
NEAR = 8
FOLD = 32       # 折成两行时上下隔多少像素
LAST = 752      # 一行的字比这还低时，下面的数量被列表底边切掉了，要再往下翻


@dataclass(frozen=True)
class Row:
    kind: str
    counts: tuple
    point: tuple


class Lines(tuple):
    """列表里的几行字和各自的高度。背后的花纹一直在动，读到的位置差几个像素仍算同一页。"""
    def __eq__(self, other):
        return len(self) == len(other) and all(a == c and abs(b-d) <= NEAR for (a, b), (c, d) in zip(self, other))


def rows(frame, task):
    """按行对齐名字、右边图标下的缺口和前往。数量读不清不当作已经够了。"""
    labels = []
    for text, (x, y) in sorted(read(frame, task, training_goal.LIST, scale=3), key=lambda w: w[1][1]):
        if not labels or y-labels[-1][0] > 12:
            labels.append((y, []))
        labels[-1][1].append((x, text))
    buttons = read(frame, task, (1440, 385, 1620, 800), scale=2)
    found = []
    lines = [(y, normalize('NFKC', ''.join(t for _, t in sorted(parts)))) for y, parts in labels]
    for (y, text), (below, rest) in zip(lines, [*lines[1:], (inf, '')]):
        match = LABEL.fullmatch(text)
        if not match and below-y <= FOLD and (match := LABEL.fullmatch(text+rest)):
            y = (y+below)//2        # 2560×1440 的字略大，这句放不下，最后一个字折到了下一行
        if not 402 <= y <= LAST:  # 卷动后上下可能各露出半行
            continue
        if not match:
            if '大世界击败' in text or '类敌人后获取' in text:
                return None
            continue
        points = [p for word, p in buttons if word == '前往' and abs(p[1]-y) <= 14]
        if len(points) != 1:
            return None
        amounts = read(frame, task, (1030, y+5, 1415, y+44), scale=3)
        counts = tuple(int(t) for t, _ in sorted(amounts, key=lambda w: w[1]) if re.fullmatch(r'\d{1,5}', t))
        if not counts or (not any(counts) and len(counts) != len(amounts)):
            return None
        found.append(Row(match[1], counts, points[0]))
    return tuple(found) if labels else None


def page(frame, task):
    features = task.executor.feature_set
    hit = combat.frame_hit(frame, features)
    goal = training_goal.read_goal(frame, task, hit)
    if goal.page == 'goal':
        # 没有怪物的页不用再细读，翻一页能快一半。
        found = rows(frame, task) if any('击败' in text or '敌人' in text for text, _ in goal.texts) else ()
        if found is not None:
            return 'goal', found, Lines(goal.texts)
        return 'unread', None
    elif goal.page == 'other':
        return 'other', goal.point
    else:
        view = training_nav.navigation_scene(frame, task, features, hit, lambda: hud_key(frame, features))
        if view.page == 'world' or view.page in ('menu', 'roam') and view.point:
            return view.page, view.point


def same(one, other):
    """鼠标停上去以后，字的位置会差一两个像素。页面、名字和数量都没变就算同一处。"""
    if not one or not other or one[0] != other[0]:
        return False
    if one[0] != 'goal':
        return dist(one[1], other[1]) <= NEAR
    return len(one[1]) == len(other[1]) and all(
        (a.kind, a.counts) == (b.kind, b.counts) and dist(a.point, b.point) <= NEAR for a, b in zip(one[1], other[1]))


def bottom(before, after):
    """又翻了一次，列表里还是那几行字，才算到底。只比怪物那几行的话，开头几行都不是怪物时会马上当成到底。"""
    return same(before, after) and Lines(before[2]) == after[2]


def tab(frame, task):
    """鼠标停在「历练」上，底色会变亮。点之前只核对页面和这几个字，不看底色。"""
    hit = combat.frame_hit(frame, task.executor.feature_set)
    return hit('roam', 290, 191, 497, 281, .90) and hit('training_nav_tab', 547, 200, 775, 276, .90)


def listed(frame, task):
    """滚动每一格之前看一眼还在不在「历练」页，不用细读。"""
    return bool(combat.frame_hit(frame, task.executor.feature_set)('training_heading', 560, 182, 784, 290, .90))


def only(frame, task):
    """游戏里「仅显示当前危情等级所需材料」有没有打开。不在这一页或看不清时为 None。"""
    goal = training_goal.read_goal(frame, task, combat.frame_hit(frame, task.executor.feature_set))
    return goal.only if goal.page == 'goal' else None


def show_all(run):
    """点名要的怪，掉的材料可能要到更高的危情等级才用得上，开着筛选就看不到它。"""
    def switch(frame):
        on = only(frame, run.task)
        return None if on is None else (on,)

    for _ in range(3):      # 点了没变再点一次
        if run.wait(switch, 8, UNREAD) == (False,):
            return
        # 鼠标停在开关上时两头都发亮，看不出开没开。点之前只核对还在这一页，点完挪开再看。
        run.checked_click('only', training_goal.ONLY_POINT, lambda f: listed(f, run.task))
        run.native.center_cursor(0, run.guard)
        run.task.sleep(.5)
    if run.wait(switch, 8, UNREAD) != (False,):
        raise RuntimeError(UNREAD)


def choose(run, wanted, skipped):
    def see(frame):
        view = page(frame, run.task)
        return view if view and view[0] != 'unread' else None
    current = run.wait(see, 10, UNREAD)
    for step in ('world', 'menu', 'roam', 'other'):
        if current[0] != step:
            continue
        if step == 'world':
            run.native.send_reward_esc(run.guard)
        else:
            still = (lambda f: (at := tab(f, run.task)) and dist(at, current[1]) <= NEAR) if step == 'roam' else (
                lambda f: same(see(f), current))
            run.checked_click(step, current[1], still)
        current = run.wait(lambda f: p if (p := see(f)) and p[0] != step else None, 10, UNREAD)
    if current[0] != 'goal':
        raise RuntimeError(UNREAD)
    if wanted != AUTO:
        show_all(run)
        current = run.wait(lambda f: p if (p := see(f)) and p[0] == 'goal' else None, 8, UNREAD)
    step = 2        # 先滚两格，看挪了多少
    for index in range(training_goal.SCROLL_CAP+1):
        for row in current[1]:
            if row.kind in skipped or wanted not in (AUTO, row.kind):
                continue
            if wanted == AUTO and not any(row.counts) or not run.goes(row.kind):
                continue
            run.say(f'找{row.kind}聚集区')
            run.checked_click('row', row.point, lambda f: same(see(f), current))
            return row.kind
        if index == training_goal.SCROLL_CAP:
            raise RuntimeError(UNREAD)

        if run.native.goal_scroll(run.guard, step, lambda: listed(run.frame(), run.task)) != step:
            raise RuntimeError(UNREAD)
        run.task.sleep(.6)
        after = run.wait(lambda f: p if (p := see(f)) and p[0] == 'goal' else None, 8, UNREAD)
        if bottom(current, after):
            return None
        step = training_goal.ticks(step, current[2], after[2])
        current = after


# 一个认识的地名都看不到，或在找还没录过路的，就绕着起点看一圈再回来。每次拖一屏，前后两眼总有一半是重的
AROUND = ((-1, 0), (0, -1), (1, 0), (1, 0), (0, 1), (0, 1), (-1, 0), (-1, 0), (1, -1))
MIDDLE = 60     # 要去的那处离地图正中不到这么多像素，还看不到标记，就是这会儿没有怪
DRAGS = 8       # 从城的一头到另一头拖五次就够


def pick(run, kind):
    """在地图上找一处要去的，点中它再传送过去。找了一圈都没有就返回 False。"""
    dragged = False
    before = image = panel = None

    def view(frame):
        nonlocal panel, image
        panel = bool(herd_vision.panel(frame, run.task, kind))
        if panel or dragged and street_ui.ready(frame, run.task, None):
            image = frame
            return herd_vision.areas(frame)

    def still(frame):
        # 说明栏先出来，地图还会滑一小段，停住了再选
        nonlocal before
        seen = view(frame)
        last, before = before, [(a.point, a.count) for a in seen or ()]
        return seen if before == last else None

    def scan(frame):
        if (seen := still(frame)) is not None:
            return panel, seen

    # 眼前没有，或者被人挡住点不到，就把有路的那处拖到正中来看。一拖说明栏就可能收起。
    moves, here, sought = iter(AROUND), None, []
    while True:
        panel, shown = run.wait(scan, 12, MAP_ERROR)
        if sum(a.selected for a in shown) > 1:
            raise RuntimeError(MAP_ERROR)
        words = herd_routes.words(image, run.task)
        # 点中后右侧会出说明栏，图又不一定跟着滑，会被它盖住的先拖到中间
        found = [(area, road) for area in shown if street_ui.clear(*area.point, True)
                 and (road := run.wanted(kind, herd_routes.landmarks(words, area.point)))]
        if found:
            break
        here = herd_routes.where(herd_routes.landmarks(words, street_ui.CENTRE)) or here
        # 箭头跟着人一起留在地图上，拖到正中也看不清。这一眼先跳过，不能记成没怪。
        hidden = set()

        def visible(x, y):
            u, v = x-here[0]+street_ui.CENTRE[0], y-here[1]+street_ui.CENTRE[1]
            if not street_ui.clear(u, v, panel, MIDDLE):
                return False
            if herd_vision.covered(image, round(u), round(v)):
                hidden.add((x, y))
                return False
            return True

        if here:
            run.nobody_near(kind, visible)
        road = here and run.next_road(kind, here, hidden)
        if road:
            ways = [a-b for a, b in zip(herd_routes.where(road['地名']), here)]
            sought.append(road)
            if max(map(abs, ways)) <= MIDDLE or sought.count(road) > DRAGS:
                run.nobody(road)
                continue
        elif here and not run.recording or not (move := next(moves, None)):
            return False
        else:
            ways = [a*b for a, b in zip(move, street_ui.DRAG)]
        ways = [round(max(-most, min(most, way))) for way, most in zip(ways, street_ui.DRAG)]
        run.drag(*ways)
        here = here and (here[0]+ways[0], here[1]+ways[1])      # 图跟着手走，看不到地名时照这个算
        dragged, before = True, None
    choice, run.road = min(found, key=lambda one: (one[1] in run.missed_roads, not one[0].selected,
                                                   dist(one[0].point, street_ui.CENTRE)))
    if not panel or not choice.selected:
        # 圈会闪，只核对位置和数量
        here = [(a.point, a.count) for a in shown]
        run.checked_click('area', choice.point, lambda f: [(a.point, a.count) for a in view(f) or ()] == here)
        clicked, before, dragged = choice.point, None, False

        def chosen(frame):
            # 点完地图常会滑到以它为中心，也可能原地不动
            marked = [a for a in still(frame) or () if a.selected]
            if len(marked) == 1 and min(dist(marked[0].point, clicked), dist(marked[0].point, street_ui.CENTRE)) <= 8:
                return marked[0]
        choice = run.wait(chosen, 6, MAP_ERROR)

    run.destination, run.marked_at = (kind, choice), float('-inf')

    def offered(frame):
        button = run.offered(frame)
        if button:
            run.map_image = herd_map.capture(frame)
        return button

    run.depart(*run.wait(offered, 6, MAP_ERROR))
    return True
