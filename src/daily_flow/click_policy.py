"""按识别画面确定点击范围与节奏。不取帧、不发输入，不代替驱动的窗口和悬停核验。"""
from typing import NamedTuple

from src.daily_flow.menu import TODO_AREAS
from src.resolution import BASE, scale_point


# 仅 send_reward_point 使用日常白名单，区域基于 1920×1080，右、下边界不包含。
_REWARD_AREAS = {
    'rep_entry': (880, 168, 1040, 257),
    'rep_level': (1765, 670, 1836, 906),
    'rep_claim': (1380, 960, 1700, 1020),
    'menu_arrow': (1652, 490, 1706, 544),
    'menu_back': (214, 490, 268, 544),
    'achievement_entry': (1420, 398, 1514, 510),
    'training_tab': (547, 200, 775, 276),
    'settings_menu': (1519, 281, 1600, 359),
    'settings_settings': (544, 51, 1237, 76),  # Q 和 E 之间的页签中心
    'settings_classic': (1544, 510, 1715, 587),
    'settings_fold': (1544, 510, 1715, 587),
    'settings_open_simple': (1544, 510, 1715, 587),
    'settings_pick_classic': (1550, 607, 1715, 662),
    'settings_close_classic': (1793, 15, 1896, 111),
    'settings_pick_simple': (1550, 680, 1715, 737),
    'settings_fixed': (1790, 181, 1860, 255),
    'settings_pick_view': (1544, 270, 1715, 340),
    'settings_simple': (1793, 15, 1896, 111),
    'roam_tab': (279, 201, 484, 277),
    'roam_claim': (1470, 342, 1601, 781),
    'footprint_claim': (291, 308, 365, 722),
    'pass_entry': (1395, 392, 1535, 516),
    'pass_tasks_tab': (850, 27, 931, 103),
    'pass_track_tab': (760, 25, 836, 102),
    'pass_track_claim': (1314, 950, 1498, 1025),
    'pass_tasks_claim': (1314, 950, 1498, 1025),
    'pass_reward_confirm': (1040, 960, 1215, 995),  # 只在「确认」内侧，左边 942 以内是购买按钮
}
# 成就总览只在右半屏和左下区域查找领取按钮。
_MULTI_AREAS = {'roam_entry': TODO_AREAS,
                'achievement_claim': ((960, 0, 1920, 1080), (0, 540, 960, 1080))}
# 这些动作的位置由调用方用当帧目标确认，只在这里限制到整幅识别画面。
_FULL_FRAME = frozenset({'events_entry', 'sign_entry', 'calendar_entry', 'mail_entry',
                         'signin_claim', 'mail_claim', 'reward_close_overlay', 'calendar_claim', 'mail_all'})


def check_point(point):
    x, y = point
    if not (0 <= x < BASE[0] and 0 <= y < BASE[1]):
        raise RuntimeError('目标超出客户区')
    return x, y


def fixed_area(action):
    """动作是否只能落在一块固定的小范围里。"""
    return action in _REWARD_AREAS


def check_reward(action, point, *, full_frame_as_area=False):
    """拒绝未知动作。全画面动作越界时保留两个入口各自的停止提示。"""
    if action in _REWARD_AREAS:
        areas = (_REWARD_AREAS[action],)
    elif action in _MULTI_AREAS:
        areas = _MULTI_AREAS[action]
    elif action in _FULL_FRAME:
        if not full_frame_as_area:
            return check_point(point)
        areas = ((0, 0, *BASE),)
    else:
        raise RuntimeError('不支持的日常输入')
    x, y = point
    if not any(left <= x < right and top <= y < bottom for left, top, right, bottom in areas):
        raise RuntimeError('日常目标超出允许区域')
    return x, y


def to_client(point, size):
    """驱动完成首次 guard 后，再用当前绑定的客户区尺寸换算并复查落点。"""
    x, y = scale_point(point, size)
    if not (0 <= x < size[0] and 0 <= y < size[1]):
        raise RuntimeError('目标超出实际客户区')
    return x, y


class Timing(NamedTuple):
    hover: float = .09
    hold: float = .06
    retry: float = .35  # 仅限悬停偏移后的重新落位，不能用于重发点击。


def timing(action, y, *, fast_ui=False):
    """按识别坐标判断手牌行。只有普通桌面为剧情和地图缩短等待。"""
    if fast_ui and action.startswith(('story_', 'map_')):
        return Timing(.02, .04, .1)
    if action == 'activity_hand' and y in (780, 938, 965):
        return Timing(hover=.045)
    return Timing()
