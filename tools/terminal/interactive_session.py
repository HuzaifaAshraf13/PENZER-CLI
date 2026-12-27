"""Persistent interactive shell sessions (PTY-backed).

The one-shot `terminal()` tool spawns a fresh subprocess per call, so any
state that lives in a running process — a Python/node REPL, an ssh/psql
session, a long build watching its own output — is gone the moment that
call returns, and the agent has no way to send a second line into
something that's still running. This module keeps a real shell process
alive per session_id, backed by a pseudo-terminal, so `terminal(...,
interactive=True, session_id=...)` can write into it and read back
whatever new output appears instead of spawning and killing a process
per message.

Prompt detection here is a heuristic, not a parser: it waits for output
to go quiet for a short idle window (or a max wait, whichever comes
first) and returns whatever arrived. That's good enough for ordinary
commands. A command that goes quiet while still working (a long compile
with no progress output) will look "done" early — use a background job
for those instead.

Safety: every line written in here passes through the same
dangerous/sensitive/privilege-escalation checks tools/executor.py
applies to one-shot commands (see _safety_gate). Privilege escalation
(sudo/su/pkexec/doas) is refused outright rather than allowed to sit
inside a long-lived PTY, since a password prompt here would linger in
the session buffer the agent reads back, and nothing downstream can
verify who's actually typing the password.
"""
import os
import pty
import select
import signal
import subprocess
import threading
import time
from pathlib import Path

from tools.executor import (
    confirm_action,
    has_sudo_password_leak_risk,
    is_dangerous,
    is_sensitive,
    requires_privilege_escalation,
)
from config import get_profile_settings
from tools.sandbox import build_sandbox_command

_READ_CHUNK = 4096
_IDLE_DEFAULT = 0.4
_MAX_WAIT_DEFAULT = 20.0
_MAX_BUFFER = 200_000  # chars retained per session between reads


class InteractiveShell:
    def __init__(self, session_id: str, workdir: str):
        self.session_id = session_id
        self.workdir = workdir
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._closed = False

        master_fd, slave_fd = pty.openpty()
        self.master_fd = master_fd
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        shell_command = build_sandbox_command(
            ["/bin/bash", "--noprofile", "--norc"],
            workdir,
        )
        self.proc = subprocess.Popen(
            shell_command,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=workdir,
            env=env,
            start_new_session=True,
        )
        os.close(slave_fd)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _read_loop(self) -> None:
        while True:
            try:
                ready, _, _ = select.select([self.master_fd], [], [], 0.2)
            except (OSError, ValueError):
                break
            if ready:
                try:
                    chunk = os.read(self.master_fd, _READ_CHUNK)
                except OSError:
                    break
                if not chunk:
                    break
                with self._lock:
                    self._buf.extend(chunk)
                    overflow = len(self._buf) - _MAX_BUFFER
                    if overflow > 0:
                        del self._buf[:overflow]
            if self.proc.poll() is not None:
                break
        with self._lock:
            self._closed = True

    def is_alive(self) -> bool:
        return self.proc.poll() is None and not self._closed

    def write(self, text: str) -> None:
        if not self.is_alive():
            raise RuntimeError("session is not running")
        os.write(self.master_fd, (text + "\n").encode("utf-8", "replace"))

    def drain_quiet(self, idle: float = _IDLE_DEFAULT, max_wait: float = _MAX_WAIT_DEFAULT) -> str:
        start = time.monotonic()
        last_len = None
        stable_since = None
        while True:
            with self._lock:
                cur_len = len(self._buf)
            if cur_len == last_len:
                if stable_since is None:
                    stable_since = time.monotonic()
                elif time.monotonic() - stable_since >= idle:
                    break
            else:
                stable_since = None
            last_len = cur_len
            if time.monotonic() - start >= max_wait:
                break
            if not self.is_alive():
                break
            time.sleep(0.05)
        with self._lock:
            out = bytes(self._buf)
            self._buf.clear()
        return out.decode("utf-8", "replace")

    def close(self) -> None:
        if not self._closed:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
            except Exception:
                try:
                    self.proc.terminate()
                except Exception:
                    pass
            try:
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        try:
            os.close(self.master_fd)
        except Exception:
            pass
        self._closed = True


_sessions: dict[str, InteractiveShell] = {}
_registry_lock = threading.Lock()


def _safety_gate(command: str) -> tuple[bool, str]:
    """Mirror tools/executor.execute()'s gating for one-shot commands."""
    escalates, priv_tool = requires_privilege_escalation(command)
    if escalates:
        return False, (
            f"Refusing to send a {priv_tool} command into a persistent "
            "interactive session — a password prompt could sit in the "
            "session buffer. Run this in your own terminal instead."
        )
    if has_sudo_password_leak_risk(command):
        return False, "Refusing: this pipes a password into a command in plaintext."

    dangerous, pattern = is_dangerous(command)
    sensitive = is_sensitive(command)
    if dangerous or sensitive:
        if get_profile_settings().get("approval_required", True):
            reason = f"matches dangerous pattern '{pattern}'" if dangerous else "sensitive/install-related pattern"
            approved = confirm_action(
                command, reason=f"Interactive session command {reason}.", timeout=60
            )
            if not approved:
                return False, "Not approved."
    return True, ""


def get_or_create(session_id: str, workdir: str) -> InteractiveShell:
    with _registry_lock:
        shell = _sessions.get(session_id)
        if shell is not None and shell.is_alive():
            try:
                if Path(shell.workdir).resolve() != Path(workdir).resolve():
                    shell.close()
                    shell = None
            except (OSError, RuntimeError):
                shell.close()
                shell = None
        if shell is not None and shell.is_alive():
            return shell
        if shell is not None:
            shell.close()
        shell = InteractiveShell(session_id, workdir)
        _sessions[session_id] = shell
        return shell


def send(
    session_id: str,
    workdir: str,
    text: str,
    idle: float = _IDLE_DEFAULT,
    max_wait: float = _MAX_WAIT_DEFAULT,
) -> dict:
    allowed, reason = _safety_gate(text)
    if not allowed:
        return {"blocked": True, "reason": reason}
    shell = get_or_create(session_id, workdir)
    shell.write(text)
    output = shell.drain_quiet(idle=idle, max_wait=max_wait)
    return {"blocked": False, "output": output, "alive": shell.is_alive()}


def is_alive(session_id: str) -> bool:
    with _registry_lock:
        shell = _sessions.get(session_id)
    return bool(shell and shell.is_alive())


def close(session_id: str) -> bool:
    with _registry_lock:
        shell = _sessions.pop(session_id, None)
    if shell is None:
        return False
    shell.close()
    return True


def close_all() -> int:
    with _registry_lock:
        shells = list(_sessions.values())
        _sessions.clear()
    for s in shells:
        s.close()
    return len(shells)


def list_sessions() -> list[str]:
    with _registry_lock:
        return [sid for sid, s in _sessions.items() if s.is_alive()]
