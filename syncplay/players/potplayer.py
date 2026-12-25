import os
import subprocess
import sys
import threading
import time

if not sys.platform.startswith("win"):
    raise ImportError("PotPlayer is only available on Windows")

import ctypes
import ctypes.wintypes as wintypes
import winreg

from syncplay import constants, utils
from syncplay.messages import getMessage
from syncplay.players.basePlayer import BasePlayer

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_LRESULT = ctypes.c_ssize_t
_WPARAM = ctypes.c_size_t
_LPARAM = ctypes.c_ssize_t
_WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM)

_WM_CLOSE = 0x0010
_WM_COPYDATA = 0x004A
_WM_DROPFILES = 0x0233
_WM_USER = 0x0400
_GHND_SHARE = 0x2042  # GMEM_MOVEABLE | GMEM_ZEROINIT | GMEM_DDESHARE
_SMTO_ABORTIFHUNG = 0x0002
_PM_REMOVE = 0x0001
_QS_ALLINPUT = 0x04FF
_MSGFLT_ALLOW = 1
_HWND_MESSAGE = wintypes.HWND(-3)


class _COPYDATASTRUCT(ctypes.Structure):
    _fields_ = [("dwData", ctypes.c_size_t), ("cbData", wintypes.DWORD), ("lpData", ctypes.c_void_p)]


class _DROPFILES(ctypes.Structure):
    _fields_ = [("pFiles", wintypes.DWORD), ("pt", wintypes.POINT), ("fNC", wintypes.BOOL), ("fWide", wintypes.BOOL)]


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH), ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR)
    ]


_user32.SendMessageTimeoutW.argtypes = [
    wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM, wintypes.UINT, wintypes.UINT, ctypes.POINTER(_LRESULT)]
_user32.SendMessageTimeoutW.restype = _LRESULT
_user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
_user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, _WPARAM, _LPARAM]
_user32.DefWindowProcW.restype = _LRESULT
_user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
_user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
_user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
_user32.IsWindow.argtypes = [wintypes.HWND]
_user32.DestroyWindow.argtypes = [wintypes.HWND]
_user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
_user32.RegisterClassW.restype = wintypes.ATOM
_user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
_user32.CreateWindowExW.restype = wintypes.HWND
_user32.ChangeWindowMessageFilterEx.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.DWORD, wintypes.LPVOID]
_user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
_user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
_user32.MsgWaitForMultipleObjects.argtypes = [wintypes.DWORD, wintypes.LPVOID, wintypes.BOOL, wintypes.DWORD, wintypes.DWORD]
_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = wintypes.HMODULE
_kernel32.WritePrivateProfileStringW.argtypes = [wintypes.LPCWSTR] * 4
_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
_kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalLock.restype = wintypes.LPVOID
_kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
_kernel32.GlobalFree.restype = wintypes.HGLOBAL


def _windowPid(hwnd):
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _windowClass(hwnd):
    buffer = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


def _windowText(hwnd):
    length = _user32.GetWindowTextLengthW(hwnd)
    buffer = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buffer, length + 1)
    return buffer.value


class _CopyDataReceiver(object):
    """Hidden message-only window collecting the WM_COPYDATA answers PotPlayer sends back."""

    _classCounter = 0
    _classLock = threading.Lock()

    def __init__(self):
        self.replies = {}
        self._wndProc = _WNDPROC(self._handleMessage)  # must stay referenced while the window exists
        with _CopyDataReceiver._classLock:
            _CopyDataReceiver._classCounter += 1
            className = "SyncplayPotPlayerReceiver{}_{}".format(os.getpid(), _CopyDataReceiver._classCounter)
        instance = _kernel32.GetModuleHandleW(None)
        windowClass = _WNDCLASSW(lpfnWndProc=self._wndProc, hInstance=instance, lpszClassName=className)
        if not _user32.RegisterClassW(ctypes.byref(windowClass)):
            raise ctypes.WinError(ctypes.get_last_error())
        self.hwnd = _user32.CreateWindowExW(0, className, className, 0, 0, 0, 0, 0, _HWND_MESSAGE, None, instance, None)
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        _user32.ChangeWindowMessageFilterEx(self.hwnd, _WM_COPYDATA, _MSGFLT_ALLOW, None)

    def _handleMessage(self, hwnd, message, wParam, lParam):
        if message == _WM_COPYDATA:
            data = ctypes.cast(lParam, ctypes.POINTER(_COPYDATASTRUCT)).contents
            self.replies[data.dwData] = ctypes.string_at(data.lpData, data.cbData) if data.cbData else b""
            return 1
        return _user32.DefWindowProcW(hwnd, message, wParam, lParam)

    def pump(self, timeout):
        message = wintypes.MSG()
        _user32.MsgWaitForMultipleObjects(0, None, False, max(0, int(timeout * 1000)), _QS_ALLINPUT)
        while _user32.PeekMessageW(ctypes.byref(message), None, 0, 0, _PM_REMOVE):
            _user32.TranslateMessage(ctypes.byref(message))
            _user32.DispatchMessageW(ctypes.byref(message))


_threadData = threading.local()
_allReceivers = []  # Never freed: a window procedure must outlive its window, even if a thread forgets to release it


def _receiver():
    if not hasattr(_threadData, "receiver"):
        _threadData.receiver = _CopyDataReceiver()
        _allReceivers.append(_threadData.receiver)
    return _threadData.receiver


def _releaseThreadReceiver():
    # Windows destroys a thread's windows when it exits, so do it ourselves while the callback is still safe to run
    receiver = getattr(_threadData, "receiver", None)
    if receiver is not None:
        del _threadData.receiver
        _user32.DestroyWindow(receiver.hwnd)


class PotPlayerApi(object):
    """One PotPlayer window, driven through the remote-control messages of the PotPlayer SDK."""

    POT_GET_TOTAL_TIME = 0x5002
    POT_GET_CURRENT_TIME = 0x5004
    POT_SET_CURRENT_TIME = 0x5005
    POT_GET_PLAY_STATUS = 0x5006
    POT_SET_PLAY_STATUS = 0x5007
    POT_GET_SPEED = 0x5015
    POT_SET_SPEED = 0x5016
    POT_GET_PLAYFILE_NAME = 0x6020
    POT_SET_SHOW_MESSAGE = 0x6040

    STATUS_STOPPED = -1
    STATUS_ENDED = 0  # Not in the SDK header: reported once playback reaches the end of the file
    STATUS_PAUSED = 1
    STATUS_PLAYING = 2

    WINDOW_CLASSES = ("PotPlayer64", "PotPlayer")
    TITLE_SUFFIX = " - PotPlayer"

    class NotRespondingError(Exception):
        pass

    def __init__(self, hwnd, process=None, newInstance=True):
        self.hwnd = hwnd
        self.pid = _windowPid(hwnd)
        self.process = process
        self.newInstance = newInstance

    @staticmethod
    def findWindows(pid=None):
        found = []

        def callback(hwnd, _):
            if _windowClass(hwnd) in PotPlayerApi.WINDOW_CLASSES and (pid is None or _windowPid(hwnd) == pid):
                found.append(hwnd)
            return True

        _user32.EnumWindows(_WNDENUMPROC(callback), 0)
        return found

    @staticmethod
    def launch(exePath, args, filePath, newInstance):
        """Start PotPlayer and bind to the window of the process we started.
        Without `/new` the instance also accepts files handed over with `/current`."""
        command = [exePath] + list(args) + ([filePath] if filePath else []) + (["/new"] if newInstance else [])
        process = subprocess.Popen(command)
        deadline = time.time() + constants.POTPLAYER_OPEN_MAX_WAIT_TIME
        while time.time() < deadline:
            windows = PotPlayerApi.findWindows(process.pid)
            if windows:
                api = PotPlayerApi(windows[0], process, newInstance)
                while time.time() < deadline:
                    try:
                        api.getStatus()
                        return api
                    except PotPlayerApi.NotRespondingError:
                        time.sleep(0.05)
                break
            if process.poll() is not None:
                break
            time.sleep(0.05)
        raise PotPlayerApi.NotRespondingError()

    def isAlive(self):
        return bool(_user32.IsWindow(self.hwnd))

    def _send(self, message, wParam, lParam):
        result = _LRESULT()
        sent = _user32.SendMessageTimeoutW(
            self.hwnd, message, wParam, lParam, _SMTO_ABORTIFHUNG, constants.POTPLAYER_COMMAND_TIMEOUT, ctypes.byref(result))
        if not sent:
            raise PotPlayerApi.NotRespondingError()
        return result.value

    def command(self, code, value=0):
        return self._send(_WM_USER, code, value)

    def _sendString(self, code, text):
        data = ctypes.create_string_buffer(text.encode("utf-8"))
        copyData = _COPYDATASTRUCT(code, ctypes.sizeof(data), ctypes.cast(data, ctypes.c_void_p))
        self._send(_WM_COPYDATA, _receiver().hwnd, ctypes.addressof(copyData))

    def _getString(self, code):
        receiver = _receiver()
        receiver.replies.pop(code, None)
        self.command(code, receiver.hwnd)
        deadline = time.time() + constants.POTPLAYER_COMMAND_TIMEOUT / 1000.0
        while code not in receiver.replies:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise PotPlayerApi.NotRespondingError()
            receiver.pump(min(remaining, 0.02))
        return receiver.replies.pop(code).rstrip(b"\0").decode("utf-8", "replace")

    def getStatus(self):
        return self.command(self.POT_GET_PLAY_STATUS)

    def getPositionMs(self):
        return self.command(self.POT_GET_CURRENT_TIME)

    def getDurationMs(self):
        return self.command(self.POT_GET_TOTAL_TIME)

    def getSpeed(self):
        return self.command(self.POT_GET_SPEED) or 1000  # Versions without this message answer 0

    def getFilePath(self):
        return self._getString(self.POT_GET_PLAYFILE_NAME)

    def getTitle(self):
        title = _windowText(self.hwnd).rstrip()
        if title.endswith(self.TITLE_SUFFIX):
            return title[:-len(self.TITLE_SUFFIX)].rstrip()
        return "" if title == self.TITLE_SUFFIX.strip(" -") else title

    def play(self):
        self.command(self.POT_SET_PLAY_STATUS, self.STATUS_PLAYING)

    def pause(self):
        self.command(self.POT_SET_PLAY_STATUS, self.STATUS_PAUSED)

    def seekMs(self, position):
        self.command(self.POT_SET_CURRENT_TIME, int(position))

    def setSpeed(self, rate):
        self.command(self.POT_SET_SPEED, int(round(rate * 1000)))

    def showMessage(self, text):
        self._sendString(self.POT_SET_SHOW_MESSAGE, text)

    def dropFile(self, path):
        """Open a local file in this window, as if it had been dragged onto it."""
        header = _DROPFILES(pFiles=ctypes.sizeof(_DROPFILES), fWide=True)
        data = bytes(header) + (path + "\0\0").encode("utf-16-le")
        handle = _kernel32.GlobalAlloc(_GHND_SHARE, len(data))
        if not handle:
            return False
        ctypes.memmove(_kernel32.GlobalLock(handle), data, len(data))
        _kernel32.GlobalUnlock(handle)
        if not _user32.PostMessageW(self.hwnd, _WM_DROPFILES, handle, 0):
            _kernel32.GlobalFree(handle)  # otherwise the receiving window frees it
            return False
        return True

    def close(self):
        _user32.PostMessageW(self.hwnd, _WM_CLOSE, 0, 0)


def _turnOffKeyframeJumping(playerPath):
    """PotPlayer jumps to the nearest earlier keyframe by default, often seconds away from the requested time.
    It reads this setting when it starts, from an .ini next to a portable copy or else from the registry."""
    name = os.path.splitext(os.path.basename(playerPath))[0]
    iniPath = os.path.join(os.path.dirname(os.path.abspath(playerPath)), name + ".ini")
    if os.path.isfile(iniPath):
        return bool(_kernel32.WritePrivateProfileStringW("Settings", "PlayUseKeyFrame", "0", iniPath))
    try:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, "Software\\DAUM\\{}\\Settings".format(name), 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(key, "PlayUseKeyFrame", 0, winreg.REG_DWORD, 0)
        return True
    except OSError:
        return False


class PotPlayer(BasePlayer):
    speedSupported = True
    alertOSDSupported = False
    customOpenDialog = False
    chatOSDSupported = False
    osdMessageSeparator = "; "

    def __init__(self, client, playerPath, args):
        from twisted.internet import reactor
        self.reactor = reactor
        self._client = client
        self._playerPath = playerPath
        self._args = list(args)
        self._api = None
        self._lock = threading.RLock()
        self._openLock = threading.Lock()
        self._stopped = threading.Event()
        self._snapsToKeyframes = False  # PotPlayer's "Use keyframe to jump to a time" seems to be on
        self._warnedAboutKeyframes = False
        self._commandSerial = 0  # bumped by every command we send, so polls started before it are dropped
        self._pendingOpens = 0  # files we were asked to open that PotPlayer has not switched to yet
        self._lastOpened = (None, 0.0)  # path and time of the last file handed to PotPlayer
        self._resetFileState()

    @staticmethod
    def run(client, playerPath, filePath, args):
        player = PotPlayer(client, PotPlayer.getExpandedPath(playerPath), args)
        player._start(filePath)
        return player

    def _start(self, filePath):
        # Like MPC, block until the player is up so the client never syncs against a missing player.
        # Only skip `/new` when no other PotPlayer is open, so we never hijack the user's own player.
        newInstance = bool(PotPlayerApi.findWindows())
        if not _turnOffKeyframeJumping(self._playerPath):
            self._debug("Could not turn off keyframe jumping in PotPlayer")
        try:
            api = PotPlayerApi.launch(self._playerPath, self._args, filePath, newInstance)
        except (PotPlayerApi.NotRespondingError, OSError):
            self._client.ui.showErrorMessage(getMessage("potplayer-launch-error"), True)
            self._client.stop(True)
            return
        with self._lock:
            self._api = api
            self._lastOpened = (filePath, time.time())
        self._debug("PotPlayer started (pid {}, {})".format(api.pid, "/new" if newInstance else "accepts /current"))
        self._client.initPlayer(self)
        threading.Thread(target=self._pollLoop, name="PotPlayer", daemon=True).start()

    def _debug(self, message):
        self.reactor.callFromThread(self._client.ui.showDebugMessage, message)

    # --- state ------------------------------------------------------------------------------------

    def _resetFileState(self):
        self._fileLoaded = False
        self._title = None
        self._status = PotPlayerApi.STATUS_STOPPED
        self._rawPosition = None
        self._rawPositionTime = 0.0  # when PotPlayer last refreshed the reported position
        self._anchorPosition = 0.0
        self._anchorTime = time.perf_counter()
        self._speed = 1000
        self._duration = 0
        self._seekTarget = None  # (target, time, raw position and its time before the seek) until it lands
        self._seekAgain = None
        self._pauseCommand = None  # [paused, time, seen in effect, already repeated] until it has settled
        self._eofReported = False
        self._loadingSince = None  # a new file was detected but PotPlayer is still starting it
        self._loadingPosition = None
        self._enforcePausedUntil = 0.0

    def _predictPosition(self, now):
        # PotPlayer only refreshes the reported time every ~500 ms, but each refresh is exact,
        # so we anchor on refreshes and interpolate in between.
        position = self._anchorPosition
        if self._status == PotPlayerApi.STATUS_PLAYING:
            position += (now - self._anchorTime) * self._speed
        if self._duration:
            position = min(position, self._duration)
        return max(position, 0.0)

    def _setAnchor(self, position, now):
        self._anchorPosition, self._anchorTime = float(position), now

    # --- polling ----------------------------------------------------------------------------------

    def _pollLoop(self):
        try:
            self._pollUntilStopped()
        finally:
            _releaseThreadReceiver()

    def _pollUntilStopped(self):
        iteration = 0
        while not self._stopped.is_set():
            api = self._api
            try:
                self._poll(api, fullRead=iteration % constants.POTPLAYER_FULL_POLL_EVERY == 0)
            except PotPlayerApi.NotRespondingError:
                if not api.isAlive() and api is self._api and not self._stopped.is_set():
                    self._stopped.set()
                    self.reactor.callFromThread(self._client.stop, False)
                    return
            except Exception as e:
                self._debug("PotPlayer polling error: {}".format(e))
                time.sleep(0.5)
            iteration += 1
            time.sleep(constants.POTPLAYER_POLL_INTERVAL)

    def _poll(self, api, fullRead):
        serial = self._commandSerial
        status = api.getStatus()
        rawPosition = api.getPositionMs()
        if fullRead or status != self._status:
            duration, speed, title = api.getDurationMs(), api.getSpeed(), api.getTitle()
        else:
            duration, speed, title = self._duration, self._speed, self._title
        now = time.perf_counter()
        newFile = False
        enforcePaused = seekAgain = None
        with self._lock:
            if api is not self._api or serial != self._commandSerial:
                return
            if duration <= 0 or status == PotPlayerApi.STATUS_STOPPED or not title:
                if self._title is not None:
                    self._resetFileState()
                return
            if status == PotPlayerApi.STATUS_ENDED and (title != self._title or self._loadingSince is not None):
                return  # also reported for a moment while a new file loads, which is not the end of a file
            if title != self._title:
                self._resetFileState()
                self._title, self._status, self._speed, self._duration = title, status, speed, duration
                self._rawPosition, self._rawPositionTime = rawPosition, now
                self._setAnchor(rawPosition, now)
                self._loadingSince, self._loadingPosition = now, rawPosition
            else:
                self._duration = duration
                if self._loadingSince is None:
                    status, enforcePaused = self._settlePauseCommand(status, now)
                self._updateClock(status, rawPosition, speed, now)
                if self._loadingSince is not None:
                    if self._hasStartedPlayback(status, rawPosition, now):
                        self._loadingSince = None
                        newFile = True
                seekAgain, self._seekAgain = self._seekAgain, None
        if newFile:
            self._onNewFile(api)
        elif seekAgain is not None:
            self.setPosition(seekAgain / 1000.0)
        elif enforcePaused is not None:
            self._debug("PotPlayer did not keep the play state, setting paused={} again".format(enforcePaused))
            self._applyPaused(enforcePaused, repeated=True)

    def _settlePauseCommand(self, status, now):
        """PotPlayer keeps reporting the old play state for up to half a second after a command.
        Report the commanded state meanwhile, or the client takes the old one for the user pressing a button.
        Returns the status to use and, if the command needs repeating, its value."""
        if self._pauseCommand is None or status not in (PotPlayerApi.STATUS_PAUSED, PotPlayerApi.STATUS_PLAYING):
            return status, None
        paused, commandTime, seen, repeated = self._pauseCommand
        elapsed = now - commandTime
        commanded = PotPlayerApi.STATUS_PAUSED if paused else PotPlayerApi.STATUS_PLAYING
        loading = now < self._enforcePausedUntil  # PotPlayer may still start playback by itself
        if status == commanded:
            self._pauseCommand[2] = True
            if elapsed > constants.POTPLAYER_COMMAND_SETTLE_TIME and not loading:
                self._pauseCommand = None
            return status, None
        if elapsed <= constants.POTPLAYER_COMMAND_SETTLE_TIME:
            return commanded, None
        if loading:
            return commanded, paused
        if seen or repeated:
            self._pauseCommand = None  # it took effect and was changed since, or PotPlayer refuses it
            return status, None
        return commanded, paused

    def _hasStartedPlayback(self, status, rawPosition, now):
        # PotPlayer ignores commands (and may resume an old position) until playback has really started
        waited = now - self._loadingSince
        if waited > constants.POTPLAYER_NEWFILE_SETTLE_TIMEOUT:
            return True
        if status == PotPlayerApi.STATUS_PLAYING:
            return rawPosition != self._loadingPosition
        return status == PotPlayerApi.STATUS_PAUSED and waited > 0.5

    def _updateClock(self, status, rawPosition, speed, now):
        predicted = self._predictPosition(now)
        if status == PotPlayerApi.STATUS_ENDED:
            # PotPlayer jumps back to 0 shortly after the end; keep reporting the end, or where we were told to go since
            self._status, self._rawPosition, self._rawPositionTime = status, rawPosition, now
            if self._seekTarget is None:
                self._setAnchor(self._duration, now)
            if not self._eofReported:
                self._eofReported = True
                self.reactor.callFromThread(self._client.eofReportedByPlayer)
            return
        if self._status == PotPlayerApi.STATUS_ENDED:
            self._eofReported = False
            if self._seekTarget is None:
                predicted = rawPosition
            else:
                self._seekAgain = self._seekTarget[0]  # playback restarts from 0 after the end
        if status != self._status or speed != self._speed:
            self._setAnchor(predicted, now)
            self._status, self._speed = status, speed
            self._rawPositionTime = now  # no refresh happened while paused
        refreshed = rawPosition != self._rawPosition
        if refreshed:
            self._rawPosition, self._rawPositionTime = rawPosition, now
        if self._seekTarget is not None:
            refreshed = self._hasSeekLanded(rawPosition, now)
        if refreshed:
            self._setAnchor(rawPosition, self._rawPositionTime)

    def _hasSeekLanded(self, rawPosition, now):
        """Until our seek shows up, the reported time still follows the old position; ignore it,
        so that it is not taken for a seek by the user."""
        target, seekTime, oldRaw, oldRawTime = self._seekTarget
        elapsed = now - seekTime
        margin = constants.POTPLAYER_SEEK_LANDING_MARGIN
        if target - margin <= rawPosition <= target + elapsed * self._speed + margin:
            self._seekTarget = None
            if abs(target - oldRaw) > constants.SEEK_THRESHOLD * 1000:
                self._snapsToKeyframes = False
            return rawPosition != oldRaw
        if elapsed < constants.POTPLAYER_COMMAND_SETTLE_TIME:
            return False
        # The reported time is refreshed every ~500 ms, so on the old timeline it can lag by that much
        lag = oldRaw + (now - oldRawTime) * self._speed - rawPosition
        onOldTimeline = rawPosition == oldRaw or -margin < lag < 500 + margin
        if onOldTimeline and elapsed < constants.POTPLAYER_SEEK_TIMEOUT:
            return False
        self._seekTarget = None
        if margin < target - rawPosition < constants.POTPLAYER_MAX_KEYFRAME_INTERVAL and target < self._duration - 2000:
            self._snapsToKeyframes = True
            if not self._warnedAboutKeyframes:
                self._warnedAboutKeyframes = True
                self.reactor.callFromThread(
                    self._client.ui.showErrorMessage, getMessage("potplayer-keyframe-seek-warning"))
        return True

    def _onNewFile(self, api):
        try:
            path = api.getFilePath()
        except PotPlayerApi.NotRespondingError:
            with self._lock:
                self._title = None  # retry on the next poll
            return
        with self._lock:
            duration = self._duration / 1000.0
        filename = path if utils.isURL(path) else os.path.basename(path)
        self._debug("PotPlayer loaded {} ({:.3f}s)".format(path, duration))
        self.reactor.callFromThread(self._client.updateFile, filename, duration, path)
        self.setPaused(self._client.getGlobalPaused())
        self.setPosition(self._client.getGlobalPosition())
        with self._lock:
            self._fileLoaded = True
            self._enforcePausedUntil = time.perf_counter() + constants.POTPLAYER_NEWFILE_ENFORCE_TIME

    # --- BasePlayer -------------------------------------------------------------------------------

    def askForStatus(self):
        with self._lock:
            loaded = self._fileLoaded and not self._pendingOpens
            now = time.perf_counter()
            paused = self._status != PotPlayerApi.STATUS_PLAYING
            if self._status == PotPlayerApi.STATUS_ENDED and self._pauseCommand is not None:
                wantsPause, commandTime = self._pauseCommand[:2]
                if not wantsPause and now - commandTime <= constants.POTPLAYER_COMMAND_SETTLE_TIME:
                    paused = False  # about to play again
            position = self._predictPosition(now) / 1000.0
        if loaded:
            self._client.updatePlayerStatus(paused, position)
        else:
            self._client.updatePlayerStatus(self._client.getGlobalPaused(), self._client.getGlobalPosition())

    def setPaused(self, value):
        self._applyPaused(value, repeated=False)

    def _applyPaused(self, value, repeated):
        with self._lock:
            api = self._api
            if api is None:
                return
            self._commandSerial += 1
            now = time.perf_counter()
            self._pauseCommand = [value, now, False, repeated]
            self._setAnchor(self._predictPosition(now), now)
            self._rawPositionTime = now
            if self._status != PotPlayerApi.STATUS_ENDED:
                self._status = PotPlayerApi.STATUS_PAUSED if value else PotPlayerApi.STATUS_PLAYING
        self._sendCommand(api.pause if value else api.play)

    def setPosition(self, value):
        target = max(0.0, value * 1000.0)
        with self._lock:
            api = self._api
            if api is None:
                return
            self._commandSerial += 1
            now = time.perf_counter()
            before = self._predictPosition(now)
            if self._snapsToKeyframes and abs(target - before) < constants.SEEK_THRESHOLD * 1000:
                # A small correction would land on an earlier keyframe and look like a new seek to everyone
                return
            if self._rawPosition is not None:
                self._seekTarget = (target, now, self._rawPosition, self._rawPositionTime)
            self._setAnchor(target, now)
        self._sendCommand(lambda: api.seekMs(target))

    def setSpeed(self, value):
        with self._lock:
            api = self._api
            if api is None:
                return
            self._commandSerial += 1
            now = time.perf_counter()
            self._setAnchor(self._predictPosition(now), now)
            self._rawPositionTime = now
            self._speed = int(round(value * 1000))
        self._sendCommand(lambda: api.setSpeed(value))

    def _sendCommand(self, action):
        try:
            action()
        except PotPlayerApi.NotRespondingError:
            pass
        with self._lock:
            # also drop polls that read PotPlayer while the command was still on its way
            self._commandSerial += 1

    def displayMessage(
        self, message,
        duration=(constants.OSD_DURATION * 1000), OSDType=constants.OSD_NOTIFICATION, mood=constants.MESSAGE_NEUTRAL
    ):
        api = self._api
        if api is None:
            return
        try:
            api.showMessage(message)
        except PotPlayerApi.NotRespondingError:
            pass

    def setFeatures(self, featureList):
        pass

    def drop(self):
        self._stopped.set()
        with self._lock:
            api = self._api
        if api is not None:
            api.close()

    def openFile(self, filePath, resetPosition=False):
        if not utils.isURL(filePath):
            normedPath = os.path.normpath(filePath)
            if os.path.isfile(normedPath):
                filePath = normedPath
        with self._lock:
            self._pendingOpens += 1
        threading.Thread(target=self._openFile, args=(filePath,), name="PotPlayer open file", daemon=True).start()

    def _openFile(self, filePath):
        try:
            with self._openLock:
                api = self._api
                if api is None or self._stopped.is_set():
                    return
                if self._isPlayingPath(api, filePath):
                    return  # already open; the client rewinds it itself
                lastPath, lastTime = self._lastOpened
                if (
                    lastPath and not self._fileLoaded and self._isSamePath(lastPath, filePath)
                    and time.time() - lastTime < constants.POTPLAYER_DROP_FILE_TIMEOUT
                ):
                    return  # still loading; the client asks for the first file more than once at startup
                self._lastOpened = (filePath, time.time())
                if self._openByDropping(api, filePath) or self._openInCurrentInstance(api, filePath):
                    with self._lock:
                        self._resetFileState()
                else:
                    self._openInNewInstance(filePath)
        finally:
            with self._lock:
                self._pendingOpens -= 1
            _releaseThreadReceiver()

    def _isPlayingPath(self, api, filePath):
        try:
            # An empty PotPlayer still reports the last file it played, so check something is open first
            return api.getDurationMs() > 0 and bool(api.getTitle()) and self._isSamePath(api.getFilePath(), filePath)
        except PotPlayerApi.NotRespondingError:
            return False

    @staticmethod
    def _isSamePath(first, second):
        if utils.isURL(first) or utils.isURL(second):
            return first == second
        return os.path.normcase(os.path.normpath(first)) == os.path.normcase(os.path.normpath(second))

    def _waitForPath(self, api, filePath, timeout):
        # Compare paths, not window titles: files in different folders can share a name
        deadline = time.time() + timeout
        while time.time() < deadline and not self._stopped.is_set():
            try:
                if self._isSamePath(api.getFilePath(), filePath):
                    return True
            except PotPlayerApi.NotRespondingError:
                pass  # busy loading
            time.sleep(0.05)
        return False

    def _openByDropping(self, api, filePath):
        """Works for every PotPlayer window, also with other instances open, but only for local files."""
        if utils.isURL(filePath) or not os.path.isfile(filePath) or not api.dropFile(os.path.abspath(filePath)):
            return False
        opened = self._waitForPath(api, os.path.abspath(filePath), constants.POTPLAYER_DROP_FILE_TIMEOUT)
        self._debug("PotPlayer {} dropped file {}".format("opened" if opened else "did not open", filePath))
        return opened

    def _openInCurrentInstance(self, api, filePath):
        """Hand the file to our own window with `/current`. Only safe when ours is the only PotPlayer
        window and was not started with `/new` (such instances never accept `/current`)."""
        if api.newInstance or PotPlayerApi.findWindows() != [api.hwnd]:
            return False
        helper = subprocess.Popen([self._playerPath, filePath, "/current"])
        if self._waitForPath(api, filePath, constants.POTPLAYER_OPEN_FILE_TIMEOUT):
            self._debug("PotPlayer opened {} in the same window".format(filePath))
            return True
        if helper.poll() is None:
            helper.kill()
        self._debug("PotPlayer did not take {} with /current, starting a new window".format(filePath))
        return False

    def _openInNewInstance(self, filePath):
        try:
            _turnOffKeyframeJumping(self._playerPath)
            newApi = PotPlayerApi.launch(self._playerPath, self._args, filePath, newInstance=True)
        except (PotPlayerApi.NotRespondingError, OSError):
            self.reactor.callFromThread(
                self._client.ui.showErrorMessage, getMessage("potplayer-file-open-error").format(filePath))
            return
        with self._lock:
            oldApi, self._api = self._api, newApi
            self._resetFileState()
        self._debug("PotPlayer switched to a new window (pid {}) for {}".format(newApi.pid, filePath))
        oldApi.close()

    @staticmethod
    def getDefaultPlayerPathsList():
        return constants.POTPLAYER_PATHS

    @staticmethod
    def getIconPath(path):
        return constants.POTPLAYER_ICONPATH

    @staticmethod
    def isValidPlayerPath(path):
        if PotPlayer.getExpandedPath(path):
            return True
        return False

    @staticmethod
    def getExpandedPath(path):
        if os.path.isfile(path) and os.path.basename(path).lower() in constants.POTPLAYER_EXECUTABLES:
            return path
        for executable in constants.POTPLAYER_EXECUTABLES:
            candidate = os.path.join(path, executable)
            if os.path.isfile(candidate):
                return candidate

    @staticmethod
    def getPlayerPathErrors(playerPath, filePath):
        return None
