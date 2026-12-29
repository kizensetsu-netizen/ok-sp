"""普通桌面的一键日常收尾。先结束启动器，避免游戏退出触发 OK 提前退出。"""
import logging
import time

from src.daily_flow.player_input import f10_down, stopped_by_f10
from src.game_start import close_launcher_enabled, kill_official_launchers

SWITCH = '一键日常完成后关闭游戏和助手'
logger = logging.getLogger('ok')


def capture_daily_game(og):
    try:
        config = getattr(og, 'global_config', None)
        if config is not None and config.get_config('高级').get(SWITCH) is True:
            from src.windows import _capture_bound_game_info
            return _capture_bound_game_info(require_launcher_root=False)
    except Exception:
        logger.exception('一键日常无法绑定游戏，跳过自动退出')
    return None


def finish_daily(og, bound, report, *, taken_over=False):
    if taken_over:
        logger.info('收尾时玩家接管或操作中断，保留游戏和助手')
        return
    # 关闭进程前也独立核对，不能只信任编排器先前给出的 overall_status。
    report.reconcile_completion()
    if (not bound or report.overall_status != 'completed' or report.pending
            or report.waiting_review or getattr(report, 'round_stopped', False)):
        logger.info('一键日常未完整完成，保留游戏和助手')
        return
    shutdown_bound_game(og, bound)


def _run_guard(og):
    from src.start_queue import onetime_tasks
    executor = getattr(og, 'executor', None)
    current = getattr(executor, 'current_task', None)
    started = getattr(current, 'start_time', None)

    def active():
        return (executor is not None and getattr(og, 'executor', None) is executor
                and current is not None and executor.current_task is current
                and getattr(current, 'start_time', None) is started and current.enabled
                and not getattr(current, 'paused', False) and not getattr(executor, 'paused', False)
                and not executor.exit_event.is_set()
                and not any(task is not current for task in onetime_tasks(executor))
                and not (stopped_by_f10(current) or f10_down()))

    return active


def _bound_matches(og, bound, *, check_launcher=False):
    current_game = capture_daily_game(og)
    if not current_game or any(key not in bound or bound[key] != current_game.get(key)
                               for key in ('hwnd', 'pid', 'create_time', 'session_id', 'game_path')):
        return False
    if check_launcher and (not bound.get('launcher_root')
                           or current_game.get('launcher_root') != bound['launcher_root']):
        return False
    return True


def shutdown_bound_game(og, bound):
    if not bound:
        return
    try:
        import psutil
        from ok.core.events import communicate
        active = _run_guard(og)
        stopped = False

        def cancelled(*, check_launcher=False):
            nonlocal stopped
            # F10 由主线持续锁存到本轮结束；其他取消一旦发生也不再继续关闭。
            stopped = (stopped or not active()
                       or not _bound_matches(og, bound, check_launcher=check_launcher)
                       or not active())
            return stopped

        if cancelled():
            logger.warning('自动退出已取消、任务已停止或游戏窗口已切换，保留现场')
            return
        game = psutil.Process(bound['pid'])
        if game.create_time() != bound['create_time']:
            return
        if bound.get('launcher_root') and close_launcher_enabled(og):
            # startfile 仅能确认发出启动请求，不能证明助手子进程属于这次绑定的游戏。
            # 归属不明时保留启动器，仍可按原规则清理已核实的非助手进程树。
            for attempt in range(2):
                if cancelled(check_launcher=True):
                    return
                if not close_launcher_enabled(og):
                    break
                killed = kill_official_launchers(
                    bound_game=bound,
                    cancelled=lambda: cancelled(check_launcher=True) or not close_launcher_enabled(og))
                logger.info('一键日常退出前清理启动器，第 %s 次结束 %s', attempt + 1, killed)
                if cancelled():
                    return
                if attempt == 0:
                    time.sleep(0.35)
        if cancelled():
            return
        game.kill()
        logger.info('一键日常完成，已关闭绑定游戏 pid=%s', bound['pid'])
        game.wait(timeout=5)
        # 游戏已经退出，只复核本轮任务，不再读取已消失的窗口。
        if not active():
            logger.info('等待游戏退出时任务或停止状态已改变，保留助手')
            return
        communicate.quit.emit()
    except Exception:
        logger.exception('一键日常自动退出未完成，停止后续关闭操作')
