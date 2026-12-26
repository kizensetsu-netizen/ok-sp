"""Shared, finite hotel camera commands for both Windows input backends."""
from src.resolution import supported_size

# 按住方向键最多跑多少秒
RUN_LIMITS = {('w',): 6., ('w', 'a'): 6., ('w', 'd'): 6., ('a',): 2.5, ('d',): 2.5, ('s',): 1.2}


def check_run(keys, seconds, release_when):
    if not (callable(release_when) and 0 < seconds <= RUN_LIMITS.get(keys, 0)):
        raise RuntimeError('不支持的操作')


def check_view_turn(units, size, down=0):
    if not all(type(part) is int and abs(part) <= 20000 for part in (units, down)) or not (units or down) or not supported_size(size):
        raise RuntimeError('视角转动量或尺寸不明')


def training_units(direction):
    """找宝箱时，普通和小步转 6.2 度，屏边和远处转 18.6 度。"""
    from src.daily_flow.turn_rate import TURN
    small, far = TURN.units(6.2), TURN.units(18.6)
    return {'left': -small, 'right': small, 'left_small': -small, 'right_small': small,
            'left_edge': -far, 'right_edge': far, 'left_far': -far, 'right_far': far}.get(direction)


def turn(native, units, guard):
    """转 units 个鼠标单位，右正左负。转多少度只跟单位数有关，和窗口多大无关，所以不按窗口大小缩放。

    大转角拆成几份，每份不到半个窗口宽，从窗口正中出发，光标不会出窗口。"""
    reach = native.size[0]//2 - 1
    while units:
        part = max(-reach, min(reach, units))
        native.center_cursor(part, guard)
        native.view_turn(part, guard)
        units -= part
