import os
import sys
from pathlib import Path

from src import task_registry as registry
from src.config import ASSIST_TASKS, MANUAL_TASKS, PAGE_TASKS, config_from_env


def create_app(config, close=None):
    from pyappify import is_package_install
    if (not is_package_install() and not Path('.git').exists()
            and not os.getenv('PYAPPIFY_VERSION') and not os.getenv('PYAPPIFY_APP_VERSION')):
        os.environ.setdefault('OK_DISABLE_PYAPPIFY', '1')
    from src.windows import configure
    from ok import OK, ConfigOption
    from ok.util.GlobalConfig import basic_options, CREATE_DESKTOP_SHORTCUT, CREATE_START_MENU_SHORTCUT
    from ok.ui.qt.common.config import cfg, Language

    configure(config)
    from src.task_settings import install as install_task_settings
    install_task_settings()
    from src import look
    if not (look.wanted(config['config_folder']) and look.install()):
        from src.task_settings import install_advanced
        install_advanced()
    from src.template_scale import install as install_template_scale
    install_template_scale()
    from src.ocr_button import install as install_ocr_button
    install_ocr_button()
    from src.log_export import install as install_log_export
    install_log_export()
    config['global_configs'] = [look.option(), ConfigOption(
        '高级', default={'红藤重新识别次数': 3, '红藤重试次数': 3, '红藤重试间隔（秒）': 2, '日志小窗': False,
                       '分辨率不对时自动改': True, 'F10 快捷开关常驻战斗': False, '失焦自动抢回焦点': False,
                       '游戏关闭后关闭启动器': False,
                       '启动助手后自动运行一键日常': False, '一键日常完成后关闭游戏和助手': False},
        config_description={
            '分辨率不对时自动改': '点开始时不是 16:9 就改成标准尺寸。关掉后只说明，不动窗口。',
            'F10 快捷开关常驻战斗': '默认关闭。开启后无前台任务时按 F10 一键开关常驻自动战斗。',
            '失焦自动抢回焦点': '默认关闭。实验功能：弹窗短暂抢焦或遮挡时尝试拉回前台，并仍按现有恢复流程松键及重新识别画面；手动键鼠、光标偏移和 F10 仍立即停止。',
            '游戏关闭后关闭启动器': '默认关闭。开启后，检测到游戏关闭时直接强制结束白银之城官方启动器进程（含同目录辅助进程）。',
            '启动助手后自动运行一键日常': '下次普通启动助手时自动启动游戏，按一键日常当前勾选执行一轮。指定其他任务时不生效。',
            '一键日常完成后关闭游戏和助手': '包括手动开始的一键日常。完整完成后退出，停止、超时、其他任务排队或结果待核验时保留现场。开启“游戏关闭后关闭启动器”可一并关闭启动器。',
        },
        description='日志小窗：任务进度实时显示在游戏左侧，鼠标可穿透，也可按 F8 开关；开着时长按 F10 开始，按 F10 停止。重新识别只读取新画面。补点限于红藤挑战入口和选牌。出牌、弃牌和领奖不重复提交。',
        config_type={'红藤重试次数': {'min': 1, 'max': 5},
                     '红藤重新识别次数': {'min': 1, 'max': 5},
                     '红藤重试间隔（秒）': {'min': 1, 'max': 5}},
    )]
    if not Path(cfg.path).exists():
        cfg.set_language(Language.CHINESE_SIMPLIFIED)
    first = not Path(config['config_folder'], basic_options.name + '.json').exists()
    if close is None:
        app = OK(config)
    else:
        from src.startup import create
        app = create(OK, config, close)
    apply_daily_startup(app, config)
    if config.get('oksp_start_from_ui') and app.should_init_task_manager_headless():
        # 无界面模式不会触发 Preview.on_show_main_window。
        from src.windows import install_game_start
        install_game_start(app.headless_app)
    elif config.get('oksp_start_from_ui') and not config.get('child_session'):
        from src.daily_timer_start import listen
        listen(app)
    # 尺寸不对时改不改由「分辨率不对时自动改」决定，受支持的尺寸从不改动，框架的这个开关不再起作用，不显示。
    app.global_config.config_options[basic_options.name].config_type['Auto Resize Game Window'] = {'hidden': True}
    if first:
        options = app.global_config.get_config(basic_options)
        options['Start/Stop'] = 'None'
        options['Auto Resize Game Window'] = False
        options[CREATE_DESKTOP_SHORTCUT] = False
        options[CREATE_START_MENU_SHORTCUT] = False
    if config.get('child_session') and app.task_executor is not None:  # 安装路径不支持时 OK 不建执行器
        from src.child_session_runtime import activate_initial_capture, prepare_child_app, prepare_device_manager
        prepare_child_app(app)
        prepare_device_manager(app.device_manager)
        activate_initial_capture(app.device_manager)
    return app


def apply_daily_startup(app, config):
    if (config.get('oksp_start_from_ui') and not config.get('child_session')
            and not app.args.get('task') and not app.args.get('headless')
            and any(name == 'DailyUnifiedTask' for _, name in config.get('onetime_tasks', ()))
            and app.global_config.get_config('高级').get('启动助手后自动运行一键日常') is True):
        app.args['task'] = 'DailyUnifiedTask'


def register_tasks(config, *, combat=False, activities=False):
    """专项入口保留专页，不带实时辅助。诊断入口不改。"""
    if not (combat or activities) or not any(tuple(item) in MANUAL_TASKS for item in config['onetime_tasks']):
        return
    manual = registry.entries(registry.MANUAL, 'combat' if combat else 'activities')
    config['onetime_tasks'] = [list(item) for item in manual + PAGE_TASKS]
    config['trigger_tasks'] = [item for item in config.get('trigger_tasks', []) if tuple(item) not in ASSIST_TASKS]


LEGACY_NUMBERS = {t.number: t.name for t in registry.TASKS.values() if t.number}
ACTIVITY_NUMBERS = {t.activity_number: t.name for t in registry.TASKS.values() if t.activity_number}
LEGACY_NAMES = {t.old_name: t.name for t in registry.TASKS.values() if t.old_name}
RIDING = ('RidingTask', '皇家骑术竞技赛', '皇家骑术竞技赛（测试）')
ESTATE = ('GameEstateTask', 'AutoEstateTask', '自动地产收益领取', '自动地产收益领取（独立窗口）')


def resolve_task_args(argv, *, combat=False, activities=False):
    """保留专项和旧任务映射，普通桌面编号 1 留给启动任务，防止旧计划任务因列表变化而启动另一项。"""
    import argparse
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('-t', '--task')
    args, rest = parser.parse_known_args(argv)
    if args.task is None:
        return False
    value = args.task.strip()
    number = int(value) if value.isdecimal() else None
    name = value.rsplit('.', 1)[-1] if value.startswith('src.tasks.') else value
    if name in RIDING or (not combat and number == (3 if activities else 5)):
        raise RuntimeError('骑术任务已移除，请删除或调整旧计划任务。未启动游戏。')
    if name in ESTATE or (not combat and not activities and number == 2):
        raise RuntimeError('独立地产入口已移除，地产收益请用一键日常领取。请删除或调整旧计划任务。未启动游戏。')
    target = LEGACY_NAMES.get(name)
    if not combat and number is not None:
        # 活动 2 仍指向红藤，不能按新增速清后的列表位置启动。
        numbers = ACTIVITY_NUMBERS if activities else LEGACY_NUMBERS
        target = numbers.get(number)
    if target:
        argv[:] = [*rest, '--task', target]
    return True


def ensure_task_admin(task_args):
    """保留命令行任务的等待语义和退出码。"""
    import ctypes
    import subprocess

    if ctypes.windll.shell32.IsUserAnAdmin():
        return
    import win32event
    import win32process
    from win32com.shell import shell, shellcon

    script = Path(__file__).resolve()
    result = shell.ShellExecuteEx(
        fMask=shellcon.SEE_MASK_NOCLOSEPROCESS,
        lpVerb='runas',
        lpFile=sys.executable,
        lpParameters=subprocess.list2cmdline([str(script), *task_args]),
        lpDirectory=str(script.parent),
        nShow=1,
    )
    assert 'hProcess' in result
    process = result['hProcess']
    try:
        win32event.WaitForSingleObject(process, win32event.INFINITE)
        raise SystemExit(win32process.GetExitCodeProcess(process))
    finally:
        process.Close()


def _consume_flag(argv, flag):
    """移除本项目参数的全部出现，避免泄漏给 OK/Qt 运行时；返回是否出现。"""
    found = False
    while flag in argv:
        argv.remove(flag)
        found = True
    return found


def main(close=None):
    os.chdir(Path(__file__).resolve().parent)
    from src.daily_timer import FLAG
    timed = FLAG in sys.argv
    if timed:
        from src import daily_timer_start
        trigger = daily_timer_start.prepare(sys.argv[1:])
        if not trigger:
            return
        sys.argv.remove(FLAG)
    import pyappify
    if pyappify.is_package_install():
        pyappify.install_portable_launcher()
    from src.windows import choose, game_config
    argv = sys.argv
    task_args = argv[1:]  # 提权后的进程重新解析原始参数
    # 仅消费本项目的开关；-h/--headless 属于框架参数，保留给后续运行时。
    child_session = _consume_flag(argv, '--child-session')
    no_child_session = _consume_flag(argv, '--no-child-session')
    tools = _consume_flag(argv, '--tools')
    combat = _consume_flag(argv, '--combat')
    activities = _consume_flag(argv, '--activities')
    if child_session and no_child_session:
        raise RuntimeError('--child-session 与 --no-child-session 不能同时使用')
    if child_session:
        if tools or os.getenv('OK_SP_GAME_EXE', '').strip():
            raise RuntimeError('--child-session 不能与只读诊断入口同时使用')
        if '-h' in argv or '--headless' in argv:
            raise RuntimeError('--child-session 需要图形界面来显示 Child Session 页并启动子会话 agent')
    if tools:
        config = choose(tools=True)
    elif os.getenv('OK_SP_GAME_EXE', '').strip():
        config = config_from_env()
    else:
        task = resolve_task_args(argv, combat=combat, activities=activities)
        if task and not timed and not child_session and sys.platform == 'win32':
            ensure_task_admin(task_args)
        if child_session:
            from src.windows import connect_child_session
            config = connect_child_session()
        else:
            config = game_config()
        if config:
            register_tasks(config, combat=combat, activities=activities)
            if not child_session:
                # 专项入口保留原有编号，普通桌面的第一项只启动并登录。
                tasks = config['onetime_tasks']
                launcher, = registry.entries(registry.LAUNCH)
                tasks.insert(len(tasks) if combat or activities else 0, list(launcher))
    if config:
        if timed:
            config['oksp_timer_trigger'] = trigger
        app = create_app(config, close)
        if timed:
            problem = daily_timer_start.closed_reason(app)
            daily_timer_start.record(problem)
            if problem:
                app.quit()
                return
        app.start()


def launch():
    # 在消费参数前分流。路径不支持时，框架会直接显示错误窗口。
    folder = Path(__file__).resolve().parent
    if (sys.platform == 'win32' and len(sys.argv) == 1 and not os.getenv('OK_SP_GAME_EXE', '').strip()
            and str(folder).isascii()):
        from src.startup import desktop
        desktop(main, folder)
    else:
        main()


if __name__ == '__main__':
    timed_start = '--daily-timer' in sys.argv
    try:
        launch()
    except Exception as exc:
        import ctypes
        import traceback
        Path('logs').mkdir(exist_ok=True)
        Path('logs/startup.log').write_text(traceback.format_exc(), encoding='utf-8')
        if timed_start:
            from src.daily_timer_start import record
            record('助手启动失败，请查看 logs/startup.log。')
        elif '-h' not in sys.argv and '--headless' not in sys.argv:
            ctypes.windll.user32.MessageBoxW(0, f'{exc}\n详情见 logs/startup.log', 'ok-sp 启动失败', 16)
        raise
