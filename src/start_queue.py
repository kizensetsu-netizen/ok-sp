"""点「开始」时，常驻任务不算「另一个任务正在运行」。

模糊保持和实时辅助一直轮转，OK 的 current_task 常常是它们。OK 见到别的 current_task 就只排队任务，
不刷新窗口、不启动游戏、不调整窗口，也不核对游戏身份。只有普通任务在运行或排队时才应当排队。
"""


def onetime_tasks(executor):
    """正在运行或排队的普通任务。排队中、已取出但还没设为 current_task 的都是 enabled。

    常驻任务（TriggerTask）不算：模糊保持、实时辅助会一直轮转，current_task 几乎总是它们。
    """
    current = getattr(executor, 'current_task', None)
    return [task for task in getattr(executor, 'onetime_tasks', ()) if task.enabled or task is current]


def onetime_active(executor):
    return bool(onetime_tasks(executor))


def busy(executor):
    """有普通任务在运行或排队、执行器正在执行 job，或常驻任务正在操作游戏。只在后台看画面的不算。"""
    from src.daily_flow.window_lease import default_lease_manager
    return (onetime_active(executor) or getattr(executor, 'current_job', None) is not None
            or default_lease_manager().held)


def start_watching(executor, controller):
    """手动打开实时辅助时只唤醒执行器，不走会启动游戏的流程。"""
    if (executor.paused and not controller.starting and executor.exclusive_owner is None
            and executor.current_task is None and not executor.onetime_task_queue
            and not busy(executor) and executor.connected()):
        executor.start()


def paused_holder(executor):
    """窗口租约的持有者是不是一个已暂停的任务。它不会自己让开，点「开始」就是要让它继续。"""
    current = getattr(executor, 'current_task', None)
    return (current is not None and bool(getattr(executor, 'paused', False) or getattr(current, 'paused', False))
            and (current in getattr(executor, 'onetime_tasks', ()) or getattr(current, 'live_assist', False)))


def install_full_start(controller):
    """只替换这个启动控制器实例的 _do_start；OK 内部逻辑变化时 tests/test_start_queue.py 会失败。"""
    native = controller._do_start

    def _do_start(task=None, exit_after=False):
        from ok import og
        if task is None or isinstance(task, int) or onetime_active(getattr(og, 'executor', None)):
            return native(task, exit_after)
        # 任务已在 OK 的待启动列表里。不带任务执行完整启动，OK 在最后启用列表里的任务；取消过的不在其中。
        mark = controller._mark_task_enabled

        def mark_enabled(enabled):
            if enabled is task and exit_after:
                enabled.exit_after_task = True
            mark(enabled)
        controller._mark_task_enabled = mark_enabled
        try:
            return native(None, False)
        finally:
            controller._mark_task_enabled = mark
    controller._do_start = _do_start
