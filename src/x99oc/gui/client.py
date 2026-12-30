"""Requests to the helper, one at a time, without blocking the window."""

import json
from collections import deque
from collections.abc import Callable

from PySide6.QtCore import QObject, QProcess, QTimer, Signal

from ..helper import Helper, handle

HELPER = "/usr/lib/x99oc/x99oc-helper"
STOP = "/usr/lib/x99oc/x99oc-stress-stop"
PKEXEC = "/usr/bin/pkexec"

Callback = Callable[[object, str | None], None]


class Client(QObject):
    lost = Signal(str)  # the helper is gone; nothing more is sent until restart()

    def __init__(self):
        super().__init__()
        self._queue: deque[tuple[dict, Callback]] = deque()
        self._current: tuple[dict, Callback] | None = None
        self._next_id = 0
        self.alive = True

    @property
    def idle(self) -> bool:
        return self._current is None and not self._queue

    def request(self, op: str, args: dict, callback: Callback) -> None:
        if not self.alive:
            callback(None, "the helper is not running")
            return
        self._next_id += 1
        self._queue.append(({"id": self._next_id, "op": op, "args": args}, callback))
        self._pump()

    def _pump(self) -> None:
        if self._current is None and self._queue:
            self._current = self._queue.popleft()
            self._send(self._current[0])

    def _reply(self, reply: dict) -> None:
        if self._current is None or reply.get("id") != self._current[0]["id"]:
            return
        _, callback = self._current
        self._current = None
        callback(reply.get("result"), None if reply.get("ok") else reply.get("error"))
        self._pump()

    def _fail(self, message: str) -> None:
        self.alive = False
        pending = ([self._current] if self._current else []) + list(self._queue)
        self._current = None
        self._queue.clear()
        for _, callback in pending:
            callback(None, message)
        self.lost.emit(message)

    def _send(self, request: dict) -> None:
        raise NotImplementedError

    def stop_stress(self, callback: Callback) -> None:
        raise NotImplementedError

    def restart(self) -> None:
        self.alive = True

    def close(self) -> None:
        pass


class HelperClient(Client):
    """Talks to the root helper over a pipe. pkexec asks for the password once."""

    def __init__(self, command: list[str] | None = None):
        super().__init__()
        self.command = command or [PKEXEC, HELPER]
        self._process: QProcess | None = None

    def _send(self, request: dict) -> None:
        if self._process is None:
            self._process = QProcess(self)
            self._process.setProcessChannelMode(QProcess.ProcessChannelMode.ForwardedErrorChannel)
            self._process.readyReadStandardOutput.connect(self._read)
            self._process.finished.connect(self._finished)
            self._process.errorOccurred.connect(self._error)
            self._process.start(self.command[0], self.command[1:])
        self._process.write((json.dumps(request) + "\n").encode())

    def _read(self) -> None:
        while self._process and self._process.canReadLine():
            try:
                reply = json.loads(bytes(self._process.readLine()))
            except ValueError:
                continue
            self._reply(reply)

    def _finished(self, code: int, _status) -> None:
        self._process = None
        hint = " (authentication was cancelled or refused)" if code in (126, 127) else ""
        self._fail(f"the helper exited with code {code}{hint}")

    def _error(self, error) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._process = None
            self._fail(f"could not start {self.command[0]}; is x99oc installed?")

    def stop_stress(self, callback: Callback) -> None:
        # Its own executable, so it needs no password and does not wait in the queue.
        process = QProcess(self)

        def done(code, _status):
            callback({}, None if code == 0 else f"stop failed with code {code}")
            process.deleteLater()

        process.finished.connect(done)
        process.start(PKEXEC, [STOP])

    def close(self) -> None:
        if self._process:
            self._process.finished.disconnect()
            self._process.closeWriteChannel()  # the helper exits at end of input
            self._process.waitForFinished(5000)


class LocalClient(Client):
    """Runs a helper in this process. Only for the fake backend."""

    def __init__(self, helper: Helper):
        super().__init__()
        self.helper = helper

    def _send(self, request: dict) -> None:
        QTimer.singleShot(0, lambda: self._reply(handle(self.helper, json.dumps(request))))

    def stop_stress(self, callback: Callback) -> None:
        self.request("stress-stop", {}, callback)
