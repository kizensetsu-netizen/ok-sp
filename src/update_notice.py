"""沿用「关于」的后台检查，启动提示只带玩家去看更新内容。更新连不上时说明原因和怎么办。"""
import logging
import re
from types import SimpleNamespace


log = logging.getLogger('ok')
RELEASES = 'https://github.com/Xicheng-Z/ok-sp/releases/latest'
CERTIFICATE_FAILED = '更新网站的证书没有通过验证'
NOT_CONNECTED = '没有连上更新网站'
DISCONNECTED = '更新连接中断'
PACKAGE_MISMATCH = '更新包校验失败'
LAUNCHER_SILENT = '启动器一直没有回答'
HELP = {
    CERTIFICATE_FAILED: '• 可能是代理、加速器或杀毒软件换掉了证书，也可能是电脑日期不对，处理后再试一次。\n',
    NOT_CONNECTED: '• 开着代理（梯子）或加速器的，先退出再试一次。平时要开代理才打得开 GitHub 的，就先打开再试。\n',
    DISCONNECTED: '• 没有收完更新数据。等网络稳定后再试一次。\n',
    PACKAGE_MISMATCH: '• 下载的文件不完整或内容不符，助手没有安装它。请检查网络后再点「更新」。\n',
    LAUNCHER_SILENT: '• 多半是启动器连不上 GitHub。开着代理（梯子）或加速器的，先退出再试一次。\n'
                     '• 还是这样，就把助手和启动器都退出（右下角的小图标也要退出），重新打开再试。\n',
}
MIRROR_HELP = '• 有 Mirror酱 CDK 的，可以在下面换更新源。\n'
MANUAL_HELP = r"""• 还不行就点「下载」，用浏览器从发布页下载新版，解压到新文件夹，不要覆盖旧的。
• 设置和记录在旧文件夹的 data\apps\ok-sp\working\configs，退出助手后复制到新文件夹的同一位置。"""
SLOW_AFTER = 15000  # 毫秒。启动器最多要等两分钟，先告诉玩家可以做什么
SLOW_HELP = '• 已经等了一会儿。开着代理（梯子）或加速器的，可以先退出，它们有时会让这一步一直等下去。'


def _reason(exc):
    """玩家看得懂的原因，认不出就是 None。PyAppify 和启动器只留下文字，没有原来的错误类型。"""
    text = str(exc)
    if 'CERTIFICATE_VERIFY_FAILED' in text:
        return CERTIFICATE_FAILED
    if 'waiting for a response from PyAppify' in text:
        return LAUNCHER_SILENT
    # 分段下载超时后，框架会改下整包，把两次失败写在一起。
    if 'full.zip does not match its sha256' in text:
        return PACKAGE_MISMATCH
    if 'IncompleteRead(' in text or 'Remote end closed connection without response' in text:
        return DISCONNECTED
    if any(word in text for word in ('urlopen error', 'timed out', 'Failed to fetch')):
        return NOT_CONNECTED


def _bundled_roots():
    """除了 Windows 里的根证书，再认随包的一份（certifi）。证书照常验证。

    Windows 不会一次装全根证书，用到了才补。Python 只读已经装上的，也不会叫 Windows 去补。
    """
    import ssl
    import urllib.request
    import certifi

    context = ssl.create_default_context()
    context.load_verify_locations(certifi.where())
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))


def _online(operation):
    """证书没通过时多认一份根证书再试一次。认得出的错误换成玩家看得懂的原因，原文由框架写进日志。

    urllib 会一直沿用第一次联网时读到的代理和证书，之后开关代理要重启助手才生效。
    所以每次都重新读，做完把原来的换回去。
    """
    import urllib.request

    previous = urllib.request._opener
    try:
        urllib.request.install_opener(None)
        try:
            return operation()
        except Exception as exc:
            if _reason(exc) != CERTIFICATE_FAILED:
                raise
            log.warning('%s，%s', CERTIFICATE_FAILED, exc)
        urllib.request.install_opener(_bundled_roots())
        return operation()
    except Exception as exc:
        reason = _reason(exc)
        if reason is None:
            raise
        raise RuntimeError(reason) from exc
    finally:
        urllib.request.install_opener(previous)


def _check(about):
    from PySide6.QtCore import Qt
    from pyappify.versions import version_tag_key

    card = about.update_card
    api = card.pyappify_module
    current = version_tag_key(card.current_version)
    status = card.status_label.text()

    def stable_versions(*, release_only, exit_event):
        try:
            versions = api.get_version_list(release_only=True, exit_event=exit_event)
            stable = []
            for item in versions:
                version = item['version']
                if item.get('prerelease') or not re.fullmatch(r'v?\d+\.\d+\.\d+', version):
                    continue
                # 当前装的是测试版时，PyAppify 把正式版标成 other。按它的标签顺序判断。
                if item.get('relation') == 'other' and current and version_tag_key(version) > current:
                    item = dict(item, relation='newer')
                stable.append(item)
            return stable
        except Exception as exc:
            # 框架会把检查异常写成错误，日志小窗也会显示。
            log.warning('启动时检查更新失败，%s', str(exc).split('\n')[0])
            return []

    def restore_if_empty(result):
        if not result[1]:
            card._set_status(status)

    # OK 3.0.26 在主线程取出 get_version_list，再交给后台。只替换这一次，不动手动检查和测试版勾选。
    card._versions_loaded.connect(restore_if_empty, Qt.ConnectionType.SingleShotConnection)
    card.pyappify_module = SimpleNamespace(get_version_list=stable_versions)
    try:
        about.check_for_updates(automatic=True)
    finally:
        card.pyappify_module = api


def install(window):
    from PySide6.QtCore import QTimer, Qt
    from ok.ui.qt.kit import show_toast

    about = getattr(window, 'about_tab', None)
    if about is None or about.update_card is None:  # 管家禁用更新时，OK 已记录原因
        return
    card = about.update_card
    checked = False

    def check_once():
        nonlocal checked
        if checked or card._busy:
            return
        checked = True
        # 图形启动器自行管理版本。源码检查会拉取 Git 对象和标签。
        if not card.pyappify_module.is_package_install():
            log.info('当前安装方式不在助手启动时检查更新')
            return
        _check(about)

    def notify(version):
        show_toast(window, '在「关于」里查看更新内容，再决定是否更新。', title=f'发现新版本 {version}',
                   tone='accent', duration=0, actions=[('查看更新', lambda: window.switch_to(about), 'primary')])

    def update():
        from src.overlay_keys import assisting
        from src.windows import _task_running
        if _task_running() or assisting():
            show_toast(window, '任务正在运行，请等任务结束后再更新。', tone='warning')
            return
        card.update_to_selected_version()
        card._set_check_loading(card._busy)

    def explain(result):
        successful, reason = result
        if not successful and reason in HELP:
            card._set_notes(HELP[reason] + (MIRROR_HELP if about.mirrorchyan_card else '') + MANUAL_HELP)

    slow = QTimer(card, singleShot=True)
    slow.timeout.connect(lambda: card._set_notes(SLOW_HELP))
    card.check_started.connect(lambda: slow.start(SLOW_AFTER))
    card._versions_loaded.connect(slow.stop)
    # 检查和更新都经过框架的这一个后台入口。
    background = card._run_in_background
    card._run_in_background = lambda operation, *args: background(lambda: _online(operation), *args)
    card._versions_loaded.connect(explain)
    card._update_finished.connect(explain)
    card.download_url = RELEASES  # 检查或更新失败时，框架会在提示旁边显示「下载」
    window._startup_update_check = check_once
    card.new_version_available.disconnect(window._show_new_version_toast)
    card.new_version_available.connect(notify, Qt.ConnectionType.SingleShotConnection)
    card.update_button.clicked.disconnect(card.update_to_selected_version)
    card.update_button.clicked.connect(update)
