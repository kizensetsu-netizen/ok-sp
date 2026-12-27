"""一键日常的账号与周期依据。只比较新画面，不接收游戏输入驱动。"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import blake2b
from pathlib import Path
import re
from secrets import token_bytes
from time import monotonic
from types import SimpleNamespace

from src.daily_flow.frame_gate import FrameGate

_BEIJING = timezone(timedelta(hours=8))
_KEY_BYTES = 32


@dataclass(frozen=True)
class CheckpointIdentity:
    cycle_key: str = ''
    account_digest: str = ''


def local_cycle(when):
    """只适用于已核实的国服。足迹按 4 点、旧送礼按 5 点，分歧时不沿用旧进度。"""
    if when.tzinfo is None or when.utcoffset() is None:
        return ''
    local = when.astimezone(_BEIJING)
    if local.hour == 4:
        return ''
    return 'cn:' + (local - timedelta(hours=5)).date().isoformat()


def account_mark(journal, number, *, create=False):
    """盐随本机配置保留。核对旧记录时只读，缺失或损坏都不能认作同一账号。"""
    if not number:
        return None
    path = journal.path.with_name('gift.salt')
    try:
        if create and not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('xb') as file:
                file.write(token_bytes(16))
        salt = path.read_bytes()
    except OSError:
        return None
    if len(salt) != 16:
        return None
    return blake2b(number.encode(), salt=salt, digest_size=12).hexdigest()


def _account_digest(checkpoint, number, create):
    # 只记录本机可比对的摘要。旧文件缺少密钥时不能靠预览重新生成。
    key_path = Path(checkpoint).with_suffix('.key')
    if key_path.is_symlink():
        return ''
    if create and not key_path.exists():
        key_path.parent.mkdir(parents=True, exist_ok=True)
        with key_path.open('xb') as stream:
            stream.write(token_bytes(_KEY_BYTES))
    if not key_path.is_file():
        return ''
    with key_path.open('rb') as stream:
        key = stream.read(_KEY_BYTES + 1)
    if len(key) != _KEY_BYTES:
        return ''
    return blake2b(number.encode('ascii'), key=key, digest_size=16, person=b'oksp-daily-v1').hexdigest()


def observe_identity(path, *, binding, capture, read_uid, create=False,
                     now=lambda: datetime.now(_BEIJING), clock=monotonic):
    """调用方持有窗口租约。绑定、周期和两帧非空 UID 都一致才出具依据。"""
    unknown = CheckpointIdentity()
    start = clock()
    initial = now()
    cycle = local_cycle(initial)
    if not cycle:
        return unknown
    window = binding()
    if not window:
        return unknown
    gate = FrameGate()
    first = None
    for _ in range(2):
        if binding() != window or local_cycle(now()) != cycle:
            return unknown
        raw, stamp = capture()
        if stamp is None:
            return unknown
        try:
            frame = gate.accept(raw, SimpleNamespace(_last_frame_time=stamp), client_size=window.size)
        except (RuntimeError, ValueError):
            return unknown
        if binding() != window:
            return unknown
        number = read_uid(frame)
        if not isinstance(number, str) or not re.fullmatch('[0-9]{6,24}', number):
            return unknown
        if first is not None and first != number:
            return unknown
        first = number
    end = now()
    elapsed = clock() - start
    if (binding() != window or local_cycle(end) != cycle or not 0 < elapsed <= 10
            or abs((end - initial).total_seconds() - elapsed) > 1):
        return unknown
    digest = _account_digest(path, first, create)
    return CheckpointIdentity(cycle, digest) if digest else unknown
