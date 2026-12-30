"""Local handoff, scoped to one user, session, installation and profile."""
from collections import deque
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from PyQt6.QtCore import QObject, QLockFile, QStandardPaths, QTimer
from app import APP_SLUG
from app.runtime import (
    PORTABLE_DATA_ERROR, directory_accepts_files, portable_data, process_is_running,
)

INSTANCE_LOCK_ERROR = '无法在当前用户可写的位置建立单实例锁。请检查本地数据目录的写入权限。'

WINDOW_OPEN_MODE_KEY = 'window/open_mode'
QUICK_START_KEY = 'window/quickStart'
WINDOW_OPEN_MODES = ('tab', 'window')


def window_open_mode(settings) -> str:
    mode = settings.value(WINDOW_OPEN_MODE_KEY, 'tab') if settings is not None else 'tab'
    return mode if mode in WINDOW_OPEN_MODES else 'tab'


def opens_in_new_window(settings) -> bool:
    return window_open_mode(settings) == 'window'


def quick_start_enabled(settings) -> bool:
    return settings.value(QUICK_START_KEY, False, type=bool)


def new_window_command(paths=None) -> list[str]:
    clean_paths = [os.path.abspath(path) for path in (paths or ()) if path]
    if getattr(sys, 'frozen', False):
        return [sys.executable, '--new-window', *clean_paths]
    entry = Path(__file__).resolve().parent.parent / 'run.py'
    return [sys.executable, str(entry), '--new-window', *clean_paths]


def launch_new_window(paths=None) -> None:
    command = new_window_command(paths)
    kwargs = {'close_fds': True}
    if sys.platform == 'win32':
        kwargs['creationflags'] = getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    subprocess.Popen(command, **kwargs)



def app_local_data_folder():
    location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    return Path(location) if location else None


def instance_directories():
    """普通权限可用的单实例目录，按优先级排列。

    标准路径为空时不能回落到当前目录：快捷方式的工作目录经常就是安装目录。
    """
    portable = portable_data()
    if portable is not None:
        yield portable
        return
    primary = app_local_data_folder()
    if primary is not None:
        yield primary
    local = os.environ.get('LOCALAPPDATA')
    if local:
        yield Path(local) / APP_SLUG / 'instance'
    yield Path.home() / f'.{APP_SLUG}' / 'instance'
    yield Path(tempfile.gettempdir()) / f'{APP_SLUG}-instance'


def _folder_key(folder) -> str:
    return os.path.normcase(os.path.abspath(str(folder)))


def _scope_for(folder: Path, suffix: str = ''):
    installation = (Path(sys.executable) if getattr(sys, 'frozen', False)
                    else Path(__file__).resolve().parent.parent)
    session = 0
    if sys.platform == 'win32':
        import ctypes
        value = ctypes.c_ulong()
        if ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(value)):
            session = value.value
    identity = f'{folder}:{session}:{os.path.normcase(str(installation))}'
    if suffix:
        identity = f'{identity}:{suffix}'
    name = 'ZhiXuPDF-' + hashlib.sha256(identity.encode()).hexdigest()[:24]
    folder.mkdir(parents=True, exist_ok=True)
    return name, folder / (name + '.lock')


def instance_scope():
    seen = set()
    for folder in instance_directories():
        key = _folder_key(folder)
        if key in seen:
            continue
        seen.add(key)
        if directory_accepts_files(folder):
            return _scope_for(folder)
    if portable_data() is not None:
        raise OSError(PORTABLE_DATA_ERROR)
    raise OSError(INSTANCE_LOCK_ERROR)


def _send(socket, lock, paths, deadline, *, standby_only=False):
    """A connected request must never be retried after an ambiguous write."""
    if sys.platform == 'win32':
        locked, pid, _, _ = lock.getLockInfo()
        if locked and 0 < pid < 0xffffffff:
            import ctypes
            ctypes.windll.user32.AllowSetForegroundWindow(pid)
    identifier = os.urandom(16).hex()
    payload = dict(version=1, id=identifier, paths=paths)
    if standby_only:
        payload['standbyOnly'] = True
    name = socket.serverName()
    accepted = _exchange(socket, payload, deadline)
    if accepted is not None:
        return accepted

    # A busy reader may already have queued the file. Ask only about that ID,
    # never submit the paths again or turn an unknown outcome into a new window.
    from PyQt6.QtNetwork import QLocalSocket
    check = QLocalSocket()
    try:
        check.connectToServer(name)
        if check.waitForConnected(250):
            query = dict(version=1, id=identifier, receiptOnly=True)
            if _exchange(check, query, time.monotonic() + 2) is True:
                return True
    finally:
        check.abort()
        socket.abort()
    raise RuntimeError('正在运行的纸序 PDF 未确认接收文件，请稍后重新打开。')


def _exchange(socket, payload, deadline) -> bool | None:
    packet = json.dumps(payload, ensure_ascii=False).encode('utf-8') + b'\n'
    if socket.write(packet) != len(packet):
        return None
    socket.waitForBytesWritten(max(1, int((deadline - time.monotonic()) * 1000)))
    data = bytearray()
    while True:
        data.extend(bytes(socket.readAll()))
        if len(data) > 4096:
            break
        if b'\n' in data:
            socket.disconnectFromServer()
            try:
                response = json.loads(data.split(b'\n', 1)[0])
            except (ValueError, UnicodeError):
                break
            if (isinstance(response, dict) and response.get('id') == payload['id']
                    and isinstance(response.get('accepted'), bool)):
                return response['accepted']
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        if not socket.waitForReadyRead(max(1, int(remaining * 1000))) and not socket.bytesAvailable():
            break
    return None


def forward_if_running(paths):
    """Probe an existing listener without taking its lock or constructing QApplication."""
    from app.runtime import preferences
    name, path = instance_scope()
    if not path.is_file():
        return False
    prefs = preferences()
    separate = opens_in_new_window(prefs)
    if separate and not quick_start_enabled(prefs):
        return False
    lock = QLockFile(str(path))
    locked, pid, _, _ = lock.getLockInfo()
    if not locked or not process_is_running(pid):
        return False
    from PyQt6.QtNetwork import QLocalSocket
    socket = QLocalSocket()
    socket.connectToServer(name)
    if not socket.waitForConnected(100):
        socket.abort()
        return False
    return _send(socket, lock, paths, time.monotonic() + 5, standby_only=separate)


class InstanceRouter(QObject):
    def __init__(self, application):
        super().__init__(application)
        self._tried_locks = set()
        self.name, path = instance_scope()
        self.lock = QLockFile(str(path))
        self.lock.setStaleLockTime(0)
        self.server = None
        self.pending: deque[tuple[list[str], int | None]] = deque()
        self.seen = deque(maxlen=256)
        self.window = None
        self.standby = None
        self.dispatching = False
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._drain)
        application.aboutToQuit.connect(self.close)

    def start_or_forward(self, paths):
        # 没有写权限时不能当成“另一个实例无响应”，否则界面线程会空等后直接退出。
        if self._acquire_lock():
            return True
        return self._forward(paths)

    def _peer_is_running(self) -> bool:
        if self.lock.error() != QLockFile.LockError.LockFailedError:
            return False
        try:
            locked, pid, _hostname, _application = self.lock.getLockInfo()
        except (TypeError, ValueError):
            return False
        return bool(locked) and process_is_running(pid)

    def _acquire_lock(self) -> bool:
        if self.lock.tryLock(0):
            return True
        if self._peer_is_running():
            return False
        return self._claim_another_lock()

    def _bind_lock(self, folder: Path, suffix: str):
        name, path = _scope_for(folder, suffix)
        key = os.path.normcase(str(path))
        if key in self._tried_locks:
            return None
        self._tried_locks.add(key)
        self.name = name
        self.lock = QLockFile(str(path))
        self.lock.setStaleLockTime(0)
        if self.lock.tryLock(0):
            return True
        if self._peer_is_running():
            return False
        return None

    def _claim_another_lock(self) -> bool:
        self._tried_locks.add(os.path.normcase(self.lock.fileName()))
        current = Path(self.lock.fileName()).parent
        # 同一目录里换一个锁文件，避免一次提权留下的锁把以后每次启动都赶走。
        if directory_accepts_files(current):
            result = self._bind_lock(current, 'user')
            if result is not None:
                if result:
                    from app.startup import mark
                    mark('instance_lock_fallback')
                return result
        seen = {_folder_key(current)}
        for folder in instance_directories():
            key = _folder_key(folder)
            if key in seen:
                continue
            seen.add(key)
            if not directory_accepts_files(folder):
                continue
            result = self._bind_lock(folder, '')
            if result is None:
                continue
            if result:
                from app.startup import mark
                mark('instance_lock_fallback')
            return result
        raise OSError(PORTABLE_DATA_ERROR if portable_data() is not None else INSTANCE_LOCK_ERROR)

    def _forward(self, paths):
        deadline = time.monotonic() + 5
        while True:
            if self.lock.tryLock(0):
                return True
            from PyQt6.QtNetwork import QLocalSocket
            socket = QLocalSocket()
            socket.connectToServer(self.name)
            if socket.waitForConnected(100):
                if _send(socket, self.lock, paths, deadline):
                    return False
                raise RuntimeError('正在运行的纸序 PDF 未确认接收文件，请稍后重新打开。')
            denied = socket.error() == QLocalSocket.LocalSocketError.SocketAccessError
            socket.abort()
            if denied:
                # 对方管道拒绝当前权限（通常是管理员身份的窗口）。改为自己打开。
                if self._claim_another_lock():
                    return True
                if not self._peer_is_running():
                    raise OSError(PORTABLE_DATA_ERROR if portable_data() is not None else INSTANCE_LOCK_ERROR)
                continue
            if time.monotonic() >= deadline:
                raise RuntimeError('正在运行的纸序 PDF 暂无响应，请关闭该窗口后重新打开。')
            time.sleep(.02)

    def attach(self, window):
        from PyQt6.QtNetwork import QLocalServer
        self.server = QLocalServer(self)
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        self.server.newConnection.connect(self._connected)
        if not self.server.listen(self.name):
            self.lock.unlock()
            raise RuntimeError('无法准备本机文件打开入口，请重新启动纸序 PDF。')
        self.bind_window(window)

    def bind_window(self, window):
        self.window = window
        window.destroyed.connect(self.close)
        if self.pending:
            self.timer.start(0)

    def try_attach_if_available(self, window) -> bool:
        if self.server is not None and self.server.isListening() and self.window is window:
            return True
        if not self.lock.tryLock(0):
            return False
        try:
            self.attach(window)
            return True
        except RuntimeError:
            self.close()
            return False

    def _accept_request(self, request, identifier):
        if request.get('version') != 1 or not isinstance(identifier, str) or len(identifier) != 32:
            return False
        # A tray reader can already be awake by the time a receipt is checked.
        if request.get('receiptOnly') is True:
            return identifier in self.seen
        paths = request.get('paths')
        if (not isinstance(paths, list) or len(paths) > 512
                or not all(isinstance(path, str) for path in paths)
                or not self.server.isListening()
                or (self.standby is None and (self.window is None or getattr(self.window, '_closing', False)))
                or (request.get('standbyOnly') and (self.standby is None or self.pending))):
            return False
        if identifier not in self.seen:
            self.enqueue(paths)
            self.seen.append(identifier)
        return True

    def _connected(self):
        while self.server.hasPendingConnections():
            socket = self.server.nextPendingConnection()
            buffer = bytearray()
            timeout = QTimer(socket)
            timeout.setSingleShot(True)
            timeout.timeout.connect(socket.abort)
            timeout.start(5000)
            def read(sock=socket, data=buffer, expiry=timeout):
                if b'\n' in data:  # One request per connection.
                    sock.abort()
                    return
                data.extend(bytes(sock.readAll()))
                if len(data) > 1024 * 1024:
                    sock.abort()
                    return
                if b'\n' not in data:
                    return
                try:
                    request = json.loads(data.split(b'\n', 1)[0])
                    identifier = request['id']
                except (ValueError, UnicodeError, KeyError, TypeError):
                    valid, identifier = False, ''
                else:
                    valid = self._accept_request(request, identifier)
                # Let the sender close after reading. Bound the lifetime of abandoned pipes.
                expiry.start(5000)
                sock.write(json.dumps(dict(id=identifier, accepted=valid, pid=os.getpid())).encode() + b'\n')
                sock.flush()
            socket.readyRead.connect(read)
            socket.disconnected.connect(socket.deleteLater)
            read()

    def enqueue(self, paths):
        from app.windowactivation import foreground_window
        # 每次打开单独记录，后来的请求不能替之前积压的请求抢回前台。
        self.pending.append((paths, foreground_window()))
        if not self.timer.isActive():
            self.timer.start(0)

    def _drain(self):
        if self.standby is not None and self.pending:
            self.standby.wake()
            return
        window = self.window
        if window is None or self.dispatching or not self.pending:
            return
        from PyQt6.QtWidgets import QApplication
        from app.windowactivation import show_requested_window
        if (getattr(window, '_closing', False) or getattr(window, '_saving', False) or window._opening_paths
                or getattr(window, '_workflow_waiting', False) or getattr(window, '_task_dialog', None) is not None
                or QApplication.activeModalWidget() is not None):
            self.timer.start(100)
            return
        paths, requested_from = self.pending.popleft()
        self.dispatching = True
        try:
            show_requested_window(window, requested_from=requested_from)
            if paths:
                window.open_files_in_tabs(paths)
        finally:
            self.dispatching = False
            if self.pending:
                self.timer.start(0)

    def stop_accepting(self):
        """Release routing for future opens, while delivering acknowledged requests."""
        if self.server is not None:
            self.server.close()
        if self.lock.isLocked():
            self.lock.unlock()
        if self.pending and not self.timer.isActive():
            self.timer.start(0)

    def close(self):
        self.timer.stop()
        self.window = None
        self.pending.clear()
        self.stop_accepting()
