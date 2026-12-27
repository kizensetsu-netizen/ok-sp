import json
import os
import socket
import socketserver
import ssl
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler
from ipaddress import ip_address
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src import update_notice

try:
    from PySide6.QtWidgets import QApplication, QWidget
    from ok.ui.qt.about.UpdateCard import UpdateCard
    from ok.ui.qt.kit import Toast
    from pyappify import calculate_update_notes, is_greater_version, package_update, updates
except ImportError:
    UpdateCard = None


def https_site(test, address='127.0.0.1'):
    """本机的更新网站。和 GitHub 一样只发网站证书和中间证书，不发根证书；证书当场生成，用完即删。

    返回网址、根证书文件和收到的请求。address 是证书上写的地址。
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    now = datetime.now(timezone.utc)

    def issue(name, issuer=None, site=False):
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
        signer, signer_key = issuer or (None, key)
        builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(signer.subject if signer else subject)
                   .public_key(key.public_key()).serial_number(x509.random_serial_number())
                   .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
                   .add_extension(x509.BasicConstraints(ca=not site, path_length=None), critical=True))
        if site:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address(address))]), critical=False)
        return builder.sign(signer_key, hashes.SHA256()), key

    pem = serialization.Encoding.PEM
    root = issue('ok-sp test root')
    middle = issue('ok-sp test intermediate', root)
    site, key = issue('ok-sp test site', middle, site=True)
    folder = Path(test.enterContext(tempfile.TemporaryDirectory()))
    (folder / 'root.pem').write_bytes(root[0].public_bytes(pem))
    (folder / 'site.pem').write_bytes(site.public_bytes(pem) + middle[0].public_bytes(pem) + key.private_bytes(
        pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = json.dumps({'version': 'v0.0.10', 'full': {'file': 'full.zip', 'sha256': '0' * 64, 'size': 1}}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / 'site.pem')
    server = socketserver.TCPServer(('127.0.0.1', 0), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
    thread.start()
    test.addCleanup(server.server_close)
    test.addCleanup(thread.join)
    test.addCleanup(server.shutdown)
    return f'https://127.0.0.1:{server.server_address[1]}', folder / 'root.pem', requests


@unittest.skipIf(UpdateCard is None, '需要 OK 和 Qt')
class UpdateNoticeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.api = SimpleNamespace(is_package_install=Mock(return_value=True),
                                   get_version_list=Mock(return_value=[dict(version='v0.0.10', update_note=['修复卡顿'])]),
                                   is_greater_version=is_greater_version, calculate_update_notes=calculate_update_notes,
                                   update_to_version=Mock(return_value={'mocked': True}))
        window = self.window = QWidget()
        self.addCleanup(window.deleteLater)
        self.card = card = UpdateCard('v0.0.9', self.api, parent=window, exit_event=threading.Event())
        window.about_tab = SimpleNamespace(update_card=card, mirrorchyan_card=None,
                                           check_for_updates=card.check_for_updates)
        window.switch_to = Mock()
        window._game_starting_or_started = lambda: True
        window._startup_update_check = lambda: None
        window._show_new_version_toast = lambda version: card.update_to_version(version)
        card.new_version_available.connect(window._show_new_version_toast)
        self.badges = []
        card.update_available_changed.connect(self.badges.append)
        self.executor = SimpleNamespace(paused=False, onetime_tasks=[], trigger_tasks=[], current_task=None,
                                        start=Mock(), stop_current_task=Mock(), pause=Mock())
        self.enterContext(patch('ok.og', SimpleNamespace(executor=self.executor)))
        self.addCleanup(urllib.request.install_opener, None)
        update_notice.install(window)

    def wait_for(self, action):
        action()
        for thread in threading.enumerate():
            if thread.name == 'pyappify-update':
                thread.join(30)  # 后台线程结束时，该通知的都已排进队列，再一次处理完
        self.app.processEvents()
        self.assertFalse(self.card._busy)

    def check(self):
        self.wait_for(self.window._startup_update_check)

    def test_running_game_and_task_check_once_and_only_open_about(self):
        task = self.executor.current_task = SimpleNamespace(enabled=True)
        self.executor.onetime_tasks.append(task)
        threads = []
        entries = self.api.get_version_list.return_value
        self.api.get_version_list.side_effect = lambda **kw: threads.append(threading.current_thread()) or entries
        self.check()
        self.window._startup_update_check()
        self.api.get_version_list.assert_called_once_with(release_only=True, exit_event=self.card.exit_event)
        self.assertNotEqual(threads, [threading.current_thread()])
        self.assertEqual(self.badges, [True])
        toast, = self.window.findChildren(Toast)
        self.assertIn('v0.0.10', toast.title_label.text())
        self.assertFalse(toast.isWindow())
        self.window.switch_to.assert_not_called()
        toast.action_buttons[0].click()
        self.window.switch_to.assert_called_once_with(self.window.about_tab)
        self.assertIn('修复卡顿', self.card.notes_edit.text())
        self.assertTrue(toast.isHidden())
        self.card.new_version_available.emit('v0.0.10')
        self.assertEqual(self.window.findChildren(Toast), [toast])
        self.card.update_button.click()
        self.assertIn('任务正在运行', self.window.findChildren(Toast)[-1].message_label.text())
        self.api.update_to_version.assert_not_called()
        self.executor.start.assert_not_called()
        self.executor.stop_current_task.assert_not_called()
        self.executor.pause.assert_not_called()
        self.assertTrue(task.enabled)

    def test_same_older_and_test_versions_have_no_notice_or_badge(self):
        self.api.get_version_list.return_value = [
            dict(version='v0.0.11-beta.1', relation='newer'), dict(version='v0.0.10', prerelease=True),
            dict(version='v0.0.9'), dict(version='v0.0.8')]
        self.check()
        self.assertEqual(self.badges, [False])
        self.assertFalse(self.window.findChildren(Toast))
        self.api.update_to_version.assert_not_called()

    def test_new_release_after_installed_beta(self):
        self.card.current_version = 'v0.0.10-beta.1'
        self.api.get_version_list.return_value = [
            dict(version='v0.0.11-beta.1', relation='other'), dict(version='v0.0.10', relation='other')]
        self.check()
        toast, = self.window.findChildren(Toast)
        self.assertIn('v0.0.10', toast.title_label.text())
        self.assertNotIn('beta', toast.title_label.text())
        self.assertEqual(self.card.versions[0]['relation'], 'newer')

    def test_timeout_is_quiet_and_manual_check_still_uses_own_choice(self):
        status = self.card.status_label.text()
        self.card.test_version_checkbox.setChecked(True)
        self.api.get_version_list.side_effect = TimeoutError('连接超时')
        with self.assertLogs('ok', 'WARNING') as logged:
            self.check()
        self.assertEqual(len(logged.records), 1)
        self.assertIn('连接超时', logged.output[0])
        self.api.get_version_list.assert_called_once_with(release_only=True, exit_event=self.card.exit_event)
        self.assertEqual(self.card.status_label.text(), status)
        self.assertFalse(self.card.status_label.toolTip())
        self.api.get_version_list.side_effect = None
        self.wait_for(self.card.check_button.click)
        self.api.get_version_list.assert_called_with(release_only=False, exit_event=self.card.exit_event)
        self.assertTrue(self.card.update_button.isEnabled())
        self.assertFalse(self.window.findChildren(Toast))
        self.api.update_to_version.assert_not_called()

    def test_active_assist_waits_but_idle_update_uses_original_button(self):
        self.check()
        toast, = self.window.findChildren(Toast)
        toast.close_button.click()
        self.window.switch_to.assert_not_called()
        assist = SimpleNamespace(enabled=True, live_assist=True)
        self.executor.trigger_tasks.append(assist)
        self.card.update_button.click()
        self.api.update_to_version.assert_not_called()
        self.assertTrue(assist.enabled)
        assist.enabled = False
        self.wait_for(self.card.update_button.click)
        self.api.update_to_version.assert_called_once_with('v0.0.10', exit_event=self.card.exit_event)

    def update_from(self, url, *, windows, bundled, proxy=None, timeout=5):
        """点「更新」，让 PyAppify 真的去这个网址读更新索引。返回框架收到的结果。

        windows 和 bundled 是两处根证书，proxy 是这时 Windows 设置里开着的代理。只换掉读到的值，不改系统设置。
        """
        package = {'version': 'v0.0.9', 'index_name': 'update.json',
                   'update': {'sources': [{'type': 'github', 'repo': 'Xicheng-Z/ok-sp'}]}}
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.api.update_to_version = lambda version, exit_event: package_update._package_plan(
            folder, package, version, timeout)
        results = []
        self.card._update_finished.connect(results.append)
        self.check()
        installed = [(ssl.PEM_cert_to_DER_cert(root.read_text()), 'x509_asn', True) for root in windows]
        setting = {'ProxyEnable': bool(proxy), 'ProxyServer': proxy, 'ProxyOverride': '<local>'}
        with patch.object(package_update, 'GITHUB_DOWNLOAD', url + '/{name}'), \
                patch('urllib.request.getproxies_environment', return_value={}), \
                patch('winreg.QueryValueEx', new=lambda key, name: (setting[name], 1)), \
                patch('ssl.enum_certificates', new=lambda store: installed if store == 'ROOT' else []), \
                patch('certifi.where', return_value=bundled) as self.bundle:
            self.wait_for(self.card.update_button.click)
        return results[-1]

    def assert_explained(self, reason, raw, logged, mirror=''):
        """红字是中文原因，下面写着怎么办，旁边能点「下载」，原文只留在日志里。"""
        self.assertIn(reason, self.card.status_label.text())
        self.assertNotIn(raw, self.card.status_label.text())
        self.assertIn(raw, logged.output[-1])
        self.assertEqual(self.card.notes_edit.text(), update_notice.HELP[reason] + mirror + update_notice.MANUAL_HELP)
        self.assertFalse(self.card.download_button.isHidden())

    def test_bundled_roots_fill_in_for_one_windows_lacks(self):
        url, root, requests = https_site(self)
        original = urllib.request.build_opener()
        urllib.request.install_opener(original)
        with self.assertLogs('ok', 'WARNING') as logged:
            successful, value = self.update_from(url, windows=[], bundled=root)
        self.assertTrue(successful, value)
        self.assertEqual(requests, ['/update.json'])
        self.assertEqual(len(logged.records), 1)
        self.assertIn('unable to get local issuer certificate', logged.output[0])
        self.assertTrue(self.card.download_button.isHidden())
        self.assertIs(urllib.request._opener, original)

    def test_roots_already_in_windows_need_no_second_try(self):
        url, root, requests = https_site(self)
        successful, value = self.update_from(url, windows=[root], bundled=root)
        self.assertTrue(successful, value)
        self.assertEqual(requests, ['/update.json'])
        self.bundle.assert_not_called()

    def test_switching_the_proxy_off_needs_no_restart(self):
        url, root, _ = https_site(self)
        for proxy in ('127.0.0.1:9', None):  # 先走一个没有程序在听的代理，再关掉它
            successful, value = self.update_from(url, windows=[root], bundled=root, proxy=proxy)
            self.assertEqual(successful, proxy is None, value)

    def test_proxy_without_an_answer_is_explained(self):
        url, root, requests = https_site(self)
        silent = socket.create_server(('127.0.0.1', 0))  # 接了连接，一直不回话
        self.addCleanup(silent.close)
        with self.assertLogs('ok', 'ERROR') as logged:
            successful, _ = self.update_from(url, windows=[root], bundled=root, timeout=0.5,
                                             proxy=f'127.0.0.1:{silent.getsockname()[1]}')
        self.assertFalse(successful)
        self.assertEqual(requests, [])
        self.assert_explained(update_notice.NOT_CONNECTED, 'timed out', logged)

    def test_launcher_failures_are_explained(self):
        self.api.get_version_list = lambda **options: updates.get_version_list(timeout=0.5, **options)
        for reason, answer in ((update_notice.LAUNCHER_SILENT, None),
                               (update_notice.NOT_CONNECTED, 'Failed to load app: Failed to fetch updates for ok-sp')):
            def launcher(command, **options):
                self.assertIn('--get-version-list', command)
                if answer:
                    Path(command[command.index('--response-file') + 1]).write_text(json.dumps({'error': answer}))

            with self.subTest(reason), patch('pyappify.launcher.subprocess.Popen', new=launcher), \
                    patch('pyappify.pyappify_version', '2.0.1'), patch('pyappify.pyappify_executable', __file__), \
                    self.assertLogs('ok', 'ERROR') as logged:
                self.wait_for(self.card.check_button.click)
            self.assert_explained(reason, answer or 'Timed out waiting for a response from PyAppify', logged)

    def test_slow_check_says_what_to_do_meanwhile(self):
        answer = threading.Event()
        entries = self.api.get_version_list.return_value
        self.api.get_version_list.side_effect = lambda **options: answer.wait(30) and entries
        with patch.object(update_notice, 'SLOW_AFTER', 1):
            self.card.check_button.click()
        end = time.monotonic() + 10
        while not self.card.notes_edit.text() and time.monotonic() < end:
            self.app.processEvents()
        self.assertEqual(self.card.notes_edit.text(), update_notice.SLOW_HELP)
        self.wait_for(answer.set)
        self.assertIn('修复卡顿', self.card.notes_edit.text())

    def test_wrong_certificate_is_refused_and_explained(self):
        _, other, _ = https_site(self)
        self.window.about_tab.mirrorchyan_card = object()  # 能换更新源的安装方式
        for case, address, trusted in (('没人认识的根证书', '127.0.0.1', False), ('别的网站的证书', '127.0.0.2', True)):
            with self.subTest(case):
                url, root, requests = https_site(self, address)
                roots = [root if trusted else other]
                with self.assertLogs('ok', 'ERROR') as logged:
                    successful, _ = self.update_from(url, windows=roots, bundled=roots[0])
                self.assertFalse(successful)
                self.assertEqual(requests, [])
                self.assert_explained(update_notice.CERTIFICATE_FAILED, 'CERTIFICATE_VERIFY_FAILED', logged,
                                      update_notice.MIRROR_HELP)
        with patch('ok.ui.qt.about.UpdateCard.QDesktopServices') as desktop:
            self.card.download_button.click()
        self.assertEqual(desktop.openUrl.call_args.args[0].toString(), update_notice.RELEASES)

    def test_other_errors_keep_their_text(self):
        self.check()
        self.api.update_to_version.side_effect = RuntimeError('HTTP Error 404')
        with self.assertLogs('ok', 'ERROR'):
            self.wait_for(self.card.update_button.click)
        self.api.update_to_version.assert_called_once()
        self.assertIn('HTTP Error 404', self.card.status_label.text())
        self.assertFalse(self.card.notes_edit.text())

    def test_update_shows_activity_until_it_finishes(self):
        self.check()
        answer = threading.Event()
        self.api.update_to_version.side_effect = lambda *args, **options: answer.wait(30)
        self.card.update_button.click()
        try:
            self.assertFalse(self.card.check_progress.isHidden())
        finally:
            self.wait_for(answer.set)
        self.assertTrue(self.card.check_progress.isHidden())
        self.api.update_to_version.assert_called_once()

    def test_interrupted_update_is_explained(self):
        self.check()
        for raw in ('IncompleteRead(73 bytes read, 74 more expected)',
                    'No update package for v0.0.10 (github: Remote end closed connection without response)'):
            with self.subTest(raw), self.assertLogs('ok', 'ERROR') as logged:
                self.api.update_to_version.side_effect = RuntimeError(raw)
                self.wait_for(self.card.update_button.click)
                self.assert_explained('更新连接中断', raw, logged)

    def test_full_package_check_failure_is_not_hidden_by_range_timeout(self):
        self.check()
        raw = 'Cannot download v0.0.10 (github ranged: timed out; github full: full.zip does not match its sha256)'
        self.api.update_to_version.side_effect = package_update.PackageUpdateError(raw)
        with self.assertLogs('ok', 'ERROR') as logged:
            self.wait_for(self.card.update_button.click)
        self.assert_explained('更新包校验失败', raw, logged)
        self.assertTrue(self.card.check_progress.isHidden())
        self.api.update_to_version.assert_called_once()

    def test_manual_check_is_tried_again_and_explained_too(self):
        self.api.get_version_list.side_effect = RuntimeError('[SSL: CERTIFICATE_VERIFY_FAILED]')
        with self.assertLogs('ok', 'ERROR') as logged:
            self.wait_for(self.card.check_button.click)
        self.assertEqual(self.api.get_version_list.call_count, 2)
        self.assert_explained(update_notice.CERTIFICATE_FAILED, 'CERTIFICATE_VERIFY_FAILED', logged)

    def test_launcher_or_checkout_does_not_fetch(self):
        self.api.is_package_install.return_value = False
        with self.assertLogs('ok', 'INFO') as logged:
            self.window._startup_update_check()
        self.assertEqual(len(logged.records), 1)
        self.api.get_version_list.assert_not_called()
        self.assertFalse(self.window.findChildren(Toast))

    def test_manager_disables_the_update_card(self):
        from ok.ui.qt.about.AboutTab import AboutTab
        window = QWidget()
        self.addCleanup(window.deleteLater)
        with patch.dict(os.environ, OK_DISABLE_PYAPPIFY='1'), self.assertLogs('ok', 'INFO') as logged:
            window.about_tab = AboutTab({'gui_icon': 'assets/ok-sp.ico'}, self.api, parent=window)
            update_notice.install(window)
        self.assertIsNone(window.about_tab.update_card)
        self.assertTrue(any('OK_DISABLE_PYAPPIFY' in line for line in logged.output))
        self.api.get_version_list.assert_not_called()
        self.assertFalse(window.findChildren(Toast))
