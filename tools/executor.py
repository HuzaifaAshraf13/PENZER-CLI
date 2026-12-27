"""
tools/executor.py

Unified safe executor — single entry point for all code/command execution.
All terminal, bash, and python calls route through here.
"""

import os
import re
import sys
import time
import signal
import subprocess
import logging
import resource
import threading
import queue
import json
from urllib.parse import urlsplit
from datetime import datetime
from pathlib import Path
from typing import Optional
from dataclasses import dataclass, field, asdict

from config import get_profile_settings
from agent.activity_timeline import emit_activity_event, update_activity_event
from tools.sandbox import build_sandbox_command

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────
# LIVE-DISPLAY PAUSE HOOKS
# ─────────────────────────────────────────
# confirm_action() below calls input() to ask for approval. Since
# execute() is always invoked via asyncio.to_thread from the terminal
# tool, that input() call runs on a worker thread — while cli.py's
# Rich console.status() spinner keeps repainting the terminal from its
# own internal refresh thread. Without pausing it, the approval prompt
# is written but immediately overwritten by the next spinner frame, so
# it's genuinely invisible: the user can't see what they're being asked
# to approve, and Penzer appears to hang. cli.py registers status.stop
# / status.start here (Rich's own documented pattern for prompting
# during a Live display) for the duration of each turn.
_pause_live = None
_resume_live = None
_output_live = None
_approved_network_hosts: set[str] = set()

# Serializes every confirm_action() call — dangerous, sensitive, AND
# privileged confirmations all go through this same lock. Without it,
# two confirmations firing concurrently (e.g. batched sudo calls at once)
# would both call input() on the same real stdin at the same time: two
# prompts interleaved on screen, keystrokes meant for one prompt landing
# in the other. This makes concurrent confirmations queue instead of
# collide — the second caller's prompt simply waits its turn.
_confirm_lock = threading.RLock()


def set_live_hooks(pause, resume, output=None) -> None:
    global _pause_live, _resume_live, _output_live
    _pause_live = pause
    _resume_live = resume
    _output_live = output


# ─────────────────────────────────────────
# LIMITS
# ─────────────────────────────────────────
DEFAULT_TIMEOUT   = 60       # seconds
MAX_TIMEOUT       = 3600     # 1 hour hard cap
MAX_OUTPUT        = 50_000   # chars
MAX_STDERR_OUTPUT = 10_000   # chars
MAX_MEMORY_MB     = 512      # MB RAM limit per process

DANGEROUS_PATTERNS = [
    "rm -rf", "rm -f", "mkfs", "dd if=",
    ":(){:|:&};:", "chmod -R 777", "> /dev/sda",
    "shutdown", "reboot", "halt", "poweroff",
    "iptables -F", "ufw disable",
]

SENSITIVE_PATTERNS = [
    "pip install", "pip3 install", "python -m pip install",
    "apt install", "apt-get install", "yum install", "dnf install",
    "brew install", "npm install", "curl -fsSL", "curl | bash",
    "wget -qO-", "wget ", "git clone", "ssh ", "scp ", "rsync ",
    "http://", "https://",
]

# NOTE: DANGEROUS_PATTERNS / SENSITIVE_PATTERNS are substring checks on
# the raw command text. They are a UX nudge (surface a confirmation
# prompt for common risky forms), NOT a security boundary — trivial
# obfuscation (quoting, $IFS, base64 payloads, extra whitespace) can
# bypass them silently. The actual control point is confirm_action()
# plus whatever sandboxing/permissions the OS user account already has.
# Do not treat an empty match here as "this command is safe."

# ─────────────────────────────────────────
# PRIVILEGE ESCALATION (sudo / su / pkexec / doas)
# ─────────────────────────────────────────
# Separate from DANGEROUS_PATTERNS/SENSITIVE_PATTERNS on purpose: those
# two run through the normal piped Popen below once approved. Privilege
# escalation runs through a DIFFERENT path (_run_privileged_interactive)
# that never pipes stdin/stdout/stderr — it inherits the real controlling
# terminal directly. That matters because sudo (and su/pkexec/doas) read
# and write their password prompt via /dev/tty, not via the process's
# stdin/stdout fds, whenever a real controlling terminal is available.
# By leaving those fds un-redirected instead of using subprocess.PIPE:
#   - the password prompt appears on the user's own screen, and their
#     keystrokes go straight to the kernel tty driver with echo off
#   - this Python process — and therefore every place that logs command
#     output (_change_log, agent.history, step/episodic memory) — never
#     reads, buffers, or sees the password at any point
#   - the command's real stdout/stderr also go straight to the screen
#     instead of being captured, which is intentional here: a piped
#     stderr is exactly the channel that would otherwise let the
#     password prompt (or anything else sensitive) get logged
#
# So: detect it, ask the user to confirm they even want to proceed, and
# if approved run it via direct terminal inheritance rather than through
# the normal piped path. `force=True` does NOT bypass the confirmation
# (force only bypasses the dangerous/sensitive *content* checks below);
# this isn't a content filter, it's a different execution mode.
PRIVILEGE_PATTERN = re.compile(r'(?:^|[;&|\n]\s*)(sudo|su|pkexec|doas)\b', re.IGNORECASE)

# Patterns that pipe or type a password straight into the command string
# itself (e.g. `echo mypassword | sudo -S ...`, `sudo --stdin`). These
# get a harder, unconditional refusal regardless of the terminal-
# inheritance path above — because the plaintext password is already
# sitting in `command` by the time we see it, as PLAIN TEXT in a string
# that gets logged to _change_log/history/memory. Terminal inheritance
# only protects a password the user types interactively at a real
# prompt; it does nothing for one already embedded in the command.
# NOTE: like the dangerous/sensitive lists above, this is a best-effort
# detector for known forms (-S/--stdin/heredoc/pipe-from-echo), not an
# exhaustive guarantee — e.g. SUDO_ASKPASS tricks or combined short
# flags (-Sk) aren't matched. It catches the common, careless case.
SUDO_PASSWORD_LEAK_PATTERN = re.compile(
    r'(sudo\s+(-S\b|--stdin\b)|\bsudo\b.*<<<|(echo|printf)\s+\S+\s*\|\s*sudo\b)',
    re.IGNORECASE,
)

# How long to wait for a privileged command to finish, including the
# time it takes a human to notice the password prompt and type it. Much
# longer than DEFAULT_TIMEOUT (60s) — that's sized for non-interactive
# commands, not "human has to go find their password."
#
# This value (and only this value) is allowed to exceed MAX_TIMEOUT for
# the privileged-interactive path specifically — see the timeout clamp
# comment in execute() below. Every other execution path is hard-capped
# at MAX_TIMEOUT regardless of what the caller passes in.
SUDO_INTERACTIVE_TIMEOUT = 300


def requires_privilege_escalation(command: str) -> tuple[bool, str]:
    m = PRIVILEGE_PATTERN.search(command)
    if m:
        return True, m.group(1).lower()
    return False, ""


def has_sudo_password_leak_risk(command: str) -> bool:
    return bool(SUDO_PASSWORD_LEAK_PATTERN.search(command))


# Captured once at import time — the process's real OS working directory
# at startup. Used as the anchor for the approval-audit log path so that
# audit records always land in the same place regardless of how the
# *tracked* `_cwd` (which changes as the agent runs `cd`) drifts over
# the session. Previously `_APPROVAL_AUDIT_PATH` was built from a bare
# relative `Path("logs")`, which resolves against the process's actual
# OS cwd at the moment `open()` is called — not against `_cwd` — so if
# those two ever diverged, audit entries could silently end up in an
# unexpected directory.
_INITIAL_CWD = os.getcwd()

_cwd = _INITIAL_CWD
_change_log: list = []
_exec_count: int = 0
_exec_budget: int = 100  # max executions per session
_execution_state: dict = {}

# Guards read-then-increment of _exec_count / _exec_budget so concurrent
# execute() calls (e.g. from batched/parallel tool calls) can't both pass
# the budget check before either has incremented, letting the session
# run over budget. Separate from _confirm_lock / _running_lock since
# this guards a different critical section (budget bookkeeping, not
# stdin or the process registry).
_budget_lock = threading.Lock()

_APPROVAL_AUDIT_PATH = Path(_INITIAL_CWD) / "logs" / "approval_audit.jsonl"
_APPROVAL_AUDIT_LOCK = threading.RLock()

# ─────────────────────────────────────────
# RUNNING PROCESS REGISTRY
# ─────────────────────────────────────────
# Every Popen launched by execute() is registered here for the duration
# of its run. This is what makes Ctrl+C actually able to kill a running
# nmap scan (or anything else) instead of just abandoning it in the
# background — asyncio.to_thread cannot cancel the thread it's running
# in, so cancellation has to reach the OS process directly, from outside
# the blocked thread. cli.py calls kill_all_running() from its
# KeyboardInterrupt handler to do exactly that.
_running_lock = threading.Lock()
_running_procs: dict[int, subprocess.Popen] = {}
_proc_id_counter = 0


def _register_proc(proc: subprocess.Popen) -> int:
    global _proc_id_counter
    with _running_lock:
        _proc_id_counter += 1
        pid_key = _proc_id_counter
        _running_procs[pid_key] = proc
    return pid_key


def _unregister_proc(pid_key: int) -> None:
    with _running_lock:
        _running_procs.pop(pid_key, None)


def kill_all_running() -> int:
    """
    Forcibly terminate every command currently in flight. Kills the whole
    process group (not just the direct child) so tools that spawn their
    own subprocesses — nmap included — don't leave orphans behind.

    Returns the number of processes killed.
    """
    with _running_lock:
        procs = list(_running_procs.items())
    killed = 0
    for pid_key, proc in procs:
        try:
            if proc.poll() is None:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    proc.kill()
                killed += 1
        except Exception as e:
            logger.debug("kill_all_running: failed to kill pid %s: %s", pid_key, e)
        finally:
            _unregister_proc(pid_key)
    return killed


def has_running() -> bool:
    with _running_lock:
        return len(_running_procs) > 0


@dataclass
class ExecutionState:
    goal: str = ""
    current_step: str = ""
    completed_steps: list[str] = field(default_factory=list)
    blocked_steps: list[str] = field(default_factory=list)
    next_action: str = ""
    needs_confirmation: bool = False
    confirmation_reason: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# ─────────────────────────────────────────
# SAFETY
# ─────────────────────────────────────────
def is_dangerous(command: str) -> tuple[bool, str]:
    lowered = command.lower()
    for p in DANGEROUS_PATTERNS:
        if p.lower() in lowered:
            return True, p
    return False, ""


CONFIRM_TIMEOUT_DEFAULT = 120  # seconds — how long we wait for a yes/no
# before treating "no answer" as "not approved". Matches the AI-agent
# governance standard that approval requests must not be valid/pending
# indefinitely — previously confirm_action's input() call had no bound
# at all, so a human walking away mid-prompt left the worker thread
# (and, transitively, anything waiting on it) blocked forever.


def _read_line_with_timeout(prompt: str, timeout: Optional[float]):
    """
    Reads one line of input without blocking the caller indefinitely.

    Runs the actual input() call on a background thread and waits on it
    through a queue with a timeout — if nobody answers in time, this
    returns None and the CALLER stops waiting.

    Note this does NOT kill the background thread on timeout — Python
    threads blocked in input() can't be forcibly cancelled, so it keeps
    running and will silently consume whatever the user eventually
    types later. That's an accepted, pre-existing characteristic of any
    thread-based approach to bounding a blocking call, not something
    this introduces; what changes is that the caller's decision is no
    longer held hostage to it — a timeout is treated as "not answered"
    and the run moves on instead of hanging.

    Residual risk: if a NEW call to this function starts before an
    earlier orphaned thread's input() has resolved, both threads are
    technically reading from the same real stdin. _confirm_lock
    serializes the prompts *shown* to the user, but it cannot cancel an
    already-orphaned background thread, so in rare cases a stray
    keystroke sequence could be consumed by the stale thread instead of
    the active prompt. This is a known limitation of bounding a
    blocking call this way in Python, not something fixable without
    dropping input() for a cancellable I/O primitive.
    """
    if timeout is None:
        try:
            return input(prompt)
        except (EOFError, KeyboardInterrupt):
            return None

    q: "queue.Queue" = queue.Queue(maxsize=1)

    def _reader():
        try:
            q.put(input(prompt))
        except Exception:
            q.put(None)

    threading.Thread(target=_reader, daemon=True).start()
    try:
        return q.get(timeout=timeout)
    except queue.Empty:
        return None
    except KeyboardInterrupt:
        return None


def _append_approval_audit(entry: dict) -> None:
    """Persist an append-only JSONL audit record to disk."""
    try:
        _APPROVAL_AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        with _APPROVAL_AUDIT_LOCK:
            with open(_APPROVAL_AUDIT_PATH, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, sort_keys=True) + "\n")
    except Exception as exc:
        logger.warning("approval audit write failed: %s", exc)


def _log_approval_decision(command: str, category: str, decision: str, reason: str = "") -> None:
    """
    Records the approval DECISION itself — approved, denied, or
    no_response — into the audit trail, not just successful executions.
    Before this, declining a command (or a prompt timing out) left no
    trace anywhere; only successful runs ever got a _change_log entry.

    This is what "audit trail" means in AI-agent governance guidance
    (capture what was proposed and what was decided, even when the
    answer was no) — see the module-level research note above
    PRIVILEGE_PATTERN for more context. No authenticated multi-user
    "approver identity" exists in this local single-user CLI context;
    what we do have — timestamp, category, command, outcome — is what
    gets recorded.
    """
    global _change_log
    entry = {
        "type": "approval_decision",
        "category": category,       # "privileged" | "dangerous" | "sensitive"
        "command": command[:200],
        "decision": decision,       # "approved" | "denied" | "no_response"
        "reason": (reason or "")[:200],
        "timestamp": datetime.now().isoformat(),
    }
    _change_log.append(entry)
    _append_approval_audit(entry)


def confirm_action(
    command: str,
    reason: str = "",
    resume_after: bool = True,
    timeout: Optional[float] = None,
) -> bool:
    """Prompt the user for explicit approval before running a risky command.

    timeout: if given, stop waiting after this many seconds and treat
    the lack of an answer as "not approved" (fail closed) rather than
    blocking forever — see _read_line_with_timeout.

    resume_after=False: leaves the live display paused after answering,
    instead of resuming it in the finally block below. Used by the
    privilege-escalation path in execute(), where the real sudo password
    prompt happens immediately after this yes/no — resuming the Rich
    spinner right here would start repainting the terminal at exactly
    the moment sudo tries to print its own prompt to it, visually
    swallowing it. The caller is then responsible for calling
    _resume_live() itself once the whole interactive sequence is done
    (see _run_privileged_interactive's caller in execute()).
    """
    prompt = "\n! Approval required\n"
    if reason:
        prompt += f"  {reason}\n"
    prompt += f"  $ {command}\n"
    prompt += "  Allow? [y/N]: "
    if timeout is not None:
        prompt += f"(auto-deny in {int(timeout)}s) "

    response = None
    with _confirm_lock:
        if _pause_live is not None:
            try:
                _pause_live()
            except Exception:
                pass
        try:
            response = _read_line_with_timeout(prompt, timeout)
        finally:
            if resume_after and _resume_live is not None:
                try:
                    _resume_live()
                except Exception:
                    pass

        if sys.stdout.isatty():
            # Remove the temporary approval block after the decision; keep
            # the decision itself in the audit file, not in the conversation.
            try:
                for _ in range(5):
                    sys.stdout.write("\r\033[2K\033[1A")
                sys.stdout.write("\r\033[2K")
                sys.stdout.flush()
            except Exception:
                pass

    if response is None:
        return False
    return response.strip().lower() in {"y", "yes"}


def is_sensitive(command: str) -> bool:
    lowered = command.lower()
    for pattern in SENSITIVE_PATTERNS:
        if pattern in {"wget ", "ssh ", "scp ", "rsync "}:
            executable = pattern.strip()
            if re.search(rf"(?<!which )(?<!command -v )\b{re.escape(executable)}\s+", lowered):
                return True
            continue
        if pattern.lower() in lowered:
            return True
    return False


def _network_hosts(command: str) -> set[str]:
    hosts = set()
    for value in re.findall(r"https?://[^\s'\"]+", command.lower()):
        host = urlsplit(value.rstrip(".,);]")).hostname
        if host:
            hosts.add(host)
    for host in re.findall(r"(?<![A-Za-z0-9.-])(?:ifconfig\.me|api\.ipify\.org)(?![A-Za-z0-9.-])", command.lower()):
        hosts.add(host)
    return hosts


def approve_background_command(command: str, approval_required: bool = True) -> tuple[bool, str]:
    """Apply the normal safety gate before a detached command is launched."""
    escalates, _priv_tool = requires_privilege_escalation(command)
    if escalates:
        return False, "Background privileged commands are not supported; run them directly in your terminal."
    dangerous, _pattern = is_dangerous(command)
    if dangerous:
        if not approval_required:
            return False, "Dangerous background commands require explicit approval mode."
        if not confirm_action(command, "Dangerous command detected.", timeout=CONFIRM_TIMEOUT_DEFAULT):
            return False, "Dangerous command not approved."
    if is_sensitive(command):
        if not approval_required:
            return False, "Sensitive background commands require explicit approval mode."
        if not confirm_action(command, "Sensitive or install-related command detected.", timeout=CONFIRM_TIMEOUT_DEFAULT):
            return False, "Sensitive command not approved."
    return True, ""


def _set_limits():
    """Apply resource limits to subprocess. Also puts the child in its
    own process group (via start_new_session in Popen) so a kill can
    target the whole group, not just this one PID."""
    try:
        mem = MAX_MEMORY_MB * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    except Exception as exc:
        logger.debug("_set_limits: failed to apply RLIMIT_AS: %s", exc)


def _check_and_reserve_budget() -> bool:
    """
    Atomically checks the execution budget and, if there's room,
    reserves a slot by incrementing _exec_count immediately — before
    the caller does any actual work. Without this being atomic,
    concurrent execute() calls (batched/parallel tool calls) could both
    read _exec_count < _exec_budget as true before either had
    incremented, letting the session run past budget by up to
    (concurrency - 1) calls.

    Returns True if a slot was reserved, False if the budget is
    exhausted (nothing is incremented in that case).
    """
    global _exec_count
    with _budget_lock:
        if _exec_count >= _exec_budget:
            return False
        _exec_count += 1
        return True


# ─────────────────────────────────────────
# CORE EXECUTOR
# ─────────────────────────────────────────
def execute(
    command: str,
    mode: str = "bash",          # "bash" | "python"
    timeout: int = DEFAULT_TIMEOUT,
    workdir: Optional[str] = None,
    force: bool = False,
    venv_path: Optional[str] = None,
    approval_required: Optional[bool] = None,
    confirmation_reason: str = "",
    state: Optional[dict] = None,
) -> dict:
    """
    Unified executor for bash commands and Python code.

    Args:
        command: Bash command or Python code to run
        mode: "bash" or "python"
        timeout: Seconds before kill (capped at MAX_TIMEOUT — except for
            the privilege-escalation path, which is allowed to run up to
            SUDO_INTERACTIVE_TIMEOUT to give a human time to type a
            password; see the comment at that branch below)
        workdir: Working directory override
        force: Bypass dangerous command check. Does NOT bypass the
            privilege-escalation check below — see PRIVILEGE_PATTERN
            docstring for why that one is architectural, not a content
            filter `force` is meant to override.
        venv_path: Path to Python binary (for venv support)
        state: Optional partial execution-state update, merged into the
            existing tracked state (NOT a wholesale replacement — see
            update_execution_state). Applied before the command runs.

    Returns:
        dict with stdout, stderr, exit_code, cwd, mode
    """
    global _cwd, _change_log

    if approval_required is None:
        approval_required = get_profile_settings().get("approval_required", True)

    if not command or not command.strip():
        return _error("No command provided")

    # Apply any caller-supplied state update up front via a MERGE, not a
    # replace — update_execution_state() merges into the existing dict,
    # so it can never silently discard needs_confirmation/
    # confirmation_reason flags that safety checks below are about to
    # set. (Previously this called set_execution_state(state), which
    # replaces _execution_state wholesale and — if it ran after the
    # dangerous/sensitive/privileged branches below had already flagged
    # needs_confirmation=True — would wipe that flag back out before the
    # caller ever saw it.)
    if state:
        update_execution_state(**state)

    # Budget check — atomic reserve, not read-then-increment, so
    # concurrent calls can't both slip through. See _check_and_reserve_budget.
    if not _check_and_reserve_budget():
        return _error(f"Execution budget exhausted ({_exec_budget} calls). Reset session to continue.")

    # ── Privilege escalation check — ALWAYS enforced, first, independent
    # of `force` and `approval_required`. See module-level comment above
    # PRIVILEGE_PATTERN for the full reasoning.
    escalates, priv_tool = requires_privilege_escalation(command)
    if escalates:
        if has_sudo_password_leak_risk(command):
            # Plaintext password is already sitting in `command` — refuse
            # unconditionally, no prompt, no echo of the command back.
            return _error(
                f"Refusing this command: it pipes a password into {priv_tool} "
                "non-interactively, which would leak the password into logs "
                "and memory. If you need to run this, do it directly in your "
                "own terminal, not through Penzer."
            )

        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            # No real controlling terminal attached to this process (e.g.
            # headless, under a supervisor, no pty). Promising "your
            # terminal will prompt you for a password" would be a lie in
            # this case, and spawning the process anyway would either
            # have sudo fail cryptically or silently inherit whatever
            # non-terminal stdin/stdout Penzer itself happens to have.
            # Refuse cleanly instead of pretending this can work.
            return _warn(
                f"Can't run {priv_tool} commands here — no interactive "
                "terminal is attached to this session, so there's nowhere "
                "safe for a password prompt to go. Run this yourself in "
                f"your own terminal:\n\n  {command}"
            )

        # A command can be BOTH privileged AND match a dangerous/sensitive
        # pattern (e.g. `sudo rm -rf /important`). The privilege check
        # runs first and gates the whole thing either way, but the
        # approval prompt below only mentioned "needs sudo" — silently
        # dropping the fact that it's ALSO a known-dangerous pattern.
        # That under-informs the person approving it. Surface both here.
        extra_risk = []
        _dangerous, _pattern = is_dangerous(command)
        if _dangerous:
            extra_risk.append(f"⚠ ALSO matches a known dangerous pattern: '{_pattern}'")
        if is_sensitive(command):
            extra_risk.append("⚠ ALSO matches a sensitive/install-related pattern")
        extra_risk_text = ("\n" + "\n".join(extra_risk) + "\n") if extra_risk else ""

        # Held for the WHOLE sequence (confirm -> real password prompt ->
        # command finishing), not just the confirm_action() call — see
        # _confirm_lock's module comment. RLock so confirm_action()'s own
        # internal `with _confirm_lock:` (same thread) doesn't deadlock
        # against this outer one.
        with _confirm_lock:
            update_execution_state(
                needs_confirmation=True,
                confirmation_reason=f"Requires {priv_tool} (elevated privileges).",
            )
            approved = confirm_action(
                command,
                f"This needs {priv_tool} / elevated privileges: {command}\n"
                f"{extra_risk_text}"
                f"If you approve, your terminal will prompt you for your "
                f"password directly — Penzer will not see, read, or store it.",
                resume_after=False,
                timeout=CONFIRM_TIMEOUT_DEFAULT,
            )
            audit_reason = f"requires {priv_tool}" + (
                f"; {'; '.join(extra_risk)}" if extra_risk else ""
            )
            if not approved:
                if _resume_live is not None:
                    try:
                        _resume_live()
                    except Exception:
                        pass
                _log_approval_decision(command, "privileged", "denied", audit_reason)
                return _warn(f"{priv_tool} command not approved. Execution cancelled by user.")

            _log_approval_decision(command, "privileged", "approved", audit_reason)
            try:
                # NOTE: intentionally NOT clamped to MAX_TIMEOUT — a human
                # typing a password needs more room than the normal
                # non-interactive cap allows. This is the one path where
                # exceeding MAX_TIMEOUT is deliberate; every other branch
                # below still clamps via min(timeout, MAX_TIMEOUT).
                return _run_privileged_interactive(
                    command, cwd=workdir or _cwd, timeout=max(timeout, SUDO_INTERACTIVE_TIMEOUT)
                )
            finally:
                # Resume only now — after the real password prompt and the
                # command itself have both finished — not right after the
                # yes/no like confirm_action's default behavior would.
                if _resume_live is not None:
                    try:
                        _resume_live()
                    except Exception:
                        pass

    # Safety check
    if not force:
        dangerous, pattern = is_dangerous(command)
        if dangerous:
            reason = f"Dangerous pattern '{pattern}' detected."
            if approval_required:
                update_execution_state(
                    needs_confirmation=True,
                    confirmation_reason=reason,
                )
                if confirm_action(command, reason, timeout=CONFIRM_TIMEOUT_DEFAULT):
                    force = True
                    _log_approval_decision(command, "dangerous", "approved", reason)
                else:
                    _log_approval_decision(command, "dangerous", "denied", reason)
                    return _warn(f"{reason} Execution cancelled by user.")
            else:
                return _warn(f"{reason} Set force=True to run.")

        sensitive = is_sensitive(command)
        if sensitive and approval_required:
            reason = "Sensitive or install-related command detected."
            hosts = _network_hosts(command)
            reused = bool(hosts & _approved_network_hosts)
            if reused:
                force = True
                _log_approval_decision(command, "sensitive", "approved", "reused approval for same network host")
            else:
                update_execution_state(
                    needs_confirmation=True,
                    confirmation_reason=reason,
                )
                if confirm_action(command, reason, timeout=CONFIRM_TIMEOUT_DEFAULT):
                    force = True
                    _approved_network_hosts.update(hosts)
                    _log_approval_decision(command, "sensitive", "approved", reason)
                else:
                    _log_approval_decision(command, "sensitive", "denied", reason)
                    return _warn(f"{reason} Execution cancelled by user.")

    # Resolve working directory
    cwd = workdir or _cwd
    timeout = max(1, min(timeout, MAX_TIMEOUT))

    # Build command
    if mode == "python":
        python_bin = venv_path or _find_venv_python(cwd) or "python3"
        cmd = [python_bin, "-c", command]
        tracks_cwd = False
    else:
        # cwd tracking: if the command looks like it might change directory,
        # append a marker line that prints the shell's OWN final `pwd` onto
        # the SAME invocation, instead of re-running the whole command a
        # second time afterward just to ask where it ended up. Re-running
        # was the previous approach and it silently double-executed any
        # side effects in the command (e.g. `rm file && cd ..` would have
        # deleted twice). Word-boundary matched so `echo "cd to the shop"`
        # doesn't trigger the extra marker for no reason.
        tracks_cwd = bool(re.search(r'(?:^|[;&|\n]\s*)cd(?:\s|$)', command))
        if tracks_cwd:
            shell_command = f'{command}\nprintf "\\n__EXECUTOR_PWD__%s\\n" "$(pwd)"'
        else:
            shell_command = command
        cmd = ["bash", "-c", shell_command]

    cmd = build_sandbox_command(cmd, cwd)

    logger.info(f"executor[{mode}][{cwd}]: {command[:150]}")

    activity_id = emit_activity_event(
        event_type="terminal",
        title="Terminal",
        message=command[:160],
        status="running",
        details={"mode": mode, "cwd": cwd},
    )

    start = time.time()
    proc = None
    pid_key = None
    try:
        # Popen (not subprocess.run) so the process object exists and is
        # registered *before* we block waiting on it — this is what lets
        # kill_all_running() reach it from another thread while
        # communicate() is still blocking here. start_new_session=True
        # puts it in its own process group so nmap (or anything it
        # spawns) dies with it, not just the immediate child.
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            cwd=cwd,
            preexec_fn=_set_limits,
            start_new_session=True,
        )
        pid_key = _register_proc(proc)

        stdout_parts: list[str] = []
        stderr_parts: list[str] = []

        def read_stream(stream, parts: list[str], label: str) -> None:
            for line in iter(stream.readline, ""):
                parts.append(line)
                if _output_live is not None:
                    try:
                        _output_live(label, line.rstrip("\n"))
                    except Exception:
                        logger.debug("Live output hook failed", exc_info=True)
            stream.close()

        stdout_reader = threading.Thread(target=read_stream, args=(proc.stdout, stdout_parts, "stdout"), daemon=True)
        stderr_reader = threading.Thread(target=read_stream, args=(proc.stderr, stderr_parts, "stderr"), daemon=True)
        stdout_reader.start()
        stderr_reader.start()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc)
            proc.wait(timeout=5)
            stdout_reader.join(timeout=1)
            stderr_reader.join(timeout=1)
            return _error(f"Timed out after {timeout}s")
        stdout_reader.join()
        stderr_reader.join()
        stdout = "".join(stdout_parts)
        stderr = "".join(stderr_parts)

        _change_log.append({
            "mode": mode,
            "command": command[:200],
            "exit_code": proc.returncode,
            "cwd": cwd,
        })

        # Pull the marker line (appended to the single invocation above)
        # back out of stdout, use it to update the tracked cwd, and strip
        # it so the caller never sees our internal marker text.
        if tracks_cwd:
            marker_match = re.search(r'__EXECUTOR_PWD__(.*)', stdout)
            if marker_match:
                new_cwd = marker_match.group(1).strip()
                stdout = stdout[:marker_match.start()].rstrip("\n")
                if new_cwd and os.path.isdir(new_cwd):
                    _cwd = new_cwd

        duration = round(time.time() - start, 2)

        stdout_truncated = len(stdout) > MAX_OUTPUT
        stderr_truncated = len(stderr) > MAX_STDERR_OUTPUT

        data = {
            "stdout":    stdout[:MAX_OUTPUT],
            "stderr":    stderr[:MAX_STDERR_OUTPUT],
            "stdout_truncated": stdout_truncated,
            "stderr_truncated": stderr_truncated,
            "exit_code": proc.returncode,
            "cwd":       _cwd,
            "mode":      mode,
            "exec_count": _exec_count,
            "duration_sec": duration,
        }

        update_execution_state(
            needs_confirmation=False,
            confirmation_reason="",
        )

        if activity_id:
            update_activity_event(
                activity_id,
                status="success" if proc.returncode == 0 else "warning",
                message=command[:160],
                details={
                    "mode": mode,
                    "cwd": _cwd,
                    "exit_code": proc.returncode,
                    "duration_sec": duration,
                    "stdout": stdout[:4000],
                    "stderr": stderr[:2000],
                },
            )

        return _success(data) if proc.returncode == 0 else _warn_data(data, f"Exit code {proc.returncode}")

    except Exception as e:
        if proc is not None:
            _kill_proc_group(proc)
        if activity_id:
            update_activity_event(activity_id, status="failed", message=str(e))
        return _error(str(e))
    finally:
        if pid_key is not None:
            _unregister_proc(pid_key)


def _run_privileged_interactive(command: str, cwd: str, timeout: int) -> dict:
    """
    Runs an approved privilege-escalation command (sudo/su/pkexec/doas)
    with stdin/stdout/stderr all left un-redirected — i.e. inherited
    directly from the real controlling terminal Penzer itself is running
    in — instead of the subprocess.PIPE capture every other command in
    this executor uses.

    Why this is safe: sudo (and su/pkexec/doas) read and write their
    password prompt via /dev/tty directly whenever a real controlling
    terminal is available, not via the process's stdin/stdout file
    descriptors. By leaving those fds un-redirected:
      - the prompt appears on the user's own screen, and their keystrokes
        go straight to the kernel tty driver (echo disabled by the tty
        itself, same as any normal password prompt)
      - this Python process never reads, buffers, stores, or forwards
        those keystrokes anywhere — not to a variable, not to a log, not
        to _change_log/history/memory. There is no code path here for
        the password to travel through, because there's no pipe for it
        to travel through.

    Trade-off, and why it's intentional: because stdout/stderr aren't
    captured, the command's real output goes straight to the screen
    instead of coming back to the agent as text — we only learn the
    exit code. That's the same property that keeps the password safe:
    a piped stderr is exactly the channel that would otherwise let the
    password prompt (or anything else the command prints) get logged.
    """
    global _change_log
    proc = None
    pid_key = None
    try:
        proc = subprocess.Popen(
            ["bash", "-c", command],
            cwd=cwd,
            stdin=None, stdout=None, stderr=None,  # inherit the real terminal, no capture
            start_new_session=True,
        )
        pid_key = _register_proc(proc)

        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_proc_group(proc)
            proc.wait(timeout=5)
            return _error(f"Timed out after {timeout}s waiting for the privileged command to finish.")

        _change_log.append({
            "mode": "bash",
            "command": command[:200],
            "exit_code": proc.returncode,
            "cwd": cwd,
            "privileged": True,
        })

        data = {
            "stdout": "(privileged command — output printed directly to your terminal, not captured)",
            "stderr": "",
            "exit_code": proc.returncode,
            "cwd": cwd,
            "mode": "bash",
            "exec_count": _exec_count,
        }
        update_execution_state(needs_confirmation=False, confirmation_reason="")
        return _success(data) if proc.returncode == 0 else _warn_data(data, f"Exit code {proc.returncode}")
    except Exception as e:
        if proc is not None:
            _kill_proc_group(proc)
        return _error(str(e))
    finally:
        if pid_key is not None:
            _unregister_proc(pid_key)


def _kill_proc_group(proc: subprocess.Popen) -> None:
    """Best-effort kill of the whole process group, falling back to a
    plain kill() if the group is already gone or we lack permission."""
    try:
        if proc.poll() is None:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except Exception as exc:
            logger.debug("_kill_proc_group: fallback kill() failed: %s", exc)
    except Exception as exc:
        logger.debug("_kill_proc_group: killpg failed (%s), falling back to kill()", exc)
        try:
            proc.kill()
        except Exception as exc2:
            logger.debug("_kill_proc_group: fallback kill() also failed: %s", exc2)


# ─────────────────────────────────────────
# HELPERS
# ─────────────────────────────────────────
def _find_venv_python(cwd: str) -> Optional[str]:
    for d in ["env", "venv", ".venv", ".env"]:
        p = os.path.join(cwd, d, "bin", "python")
        if os.path.isfile(p):
            return p
    return None


def get_change_log() -> list:
    return _change_log


def get_exec_count() -> int:
    return _exec_count


def set_exec_budget(budget: int) -> None:
    global _exec_budget
    _exec_budget = budget


def reset() -> None:
    """Reset session bookkeeping. Deliberately does NOT reset `_cwd` —
    the tracked working directory persists across a `reset()` unless the
    caller also passes a fresh workdir, since a "fresh session" doesn't
    necessarily mean "go back to wherever the process originally
    started." If you want the pre-session cwd back, pass
    workdir=_INITIAL_CWD explicitly on the next execute() call."""
    global _change_log, _exec_count, _execution_state
    _change_log = []
    _exec_count = 0
    _execution_state = {}


def set_execution_state(state: dict) -> None:
    """Replace the entire tracked execution-state dict wholesale.
    Prefer update_execution_state(**updates) for partial updates —
    this function intentionally clobbers everything, including any
    needs_confirmation/confirmation_reason flags a safety check may
    have just set, so only call it when you actually mean to discard
    prior state (e.g. starting a brand-new plan)."""
    global _execution_state
    _execution_state = state


def get_execution_state() -> dict:
    return _execution_state


def format_execution_state() -> str:
    state = get_execution_state().get("state", {}) if isinstance(get_execution_state(), dict) else {}
    goal = state.get("goal", "") or ""
    current_step = state.get("current_step", "") or ""
    completed = state.get("completed_steps", []) or []
    blocked = state.get("blocked_steps", []) or []
    next_action = state.get("next_action", "") or ""

    lines = []
    if goal:
        lines.append(f"Goal: {goal}")
    if current_step:
        lines.append(f"Current step: {current_step}")
    if completed:
        lines.append("Completed steps: " + " · ".join(completed[-3:]))
    if blocked:
        lines.append("Blocked steps: " + " · ".join(blocked[-3:]))
    if next_action:
        lines.append(f"Next action: {next_action}")
    if not lines:
        return "No execution state yet."
    return "\n".join(lines)


def update_execution_state(**updates) -> dict:
    """Merge `updates` into the existing tracked state (partial update),
    never replaces the whole dict — that's what set_execution_state is
    for. This is what lets execute() apply a caller-supplied `state=`
    argument and a safety check's needs_confirmation flag in the same
    call without one silently overwriting the other."""
    global _execution_state
    state = _execution_state.setdefault("state", ExecutionState().to_dict())
    if not isinstance(state, dict):
        state = {}
    state.update(updates)
    _execution_state["state"] = state
    return _execution_state


def _success(data: dict) -> dict:
    return {"status": "success", "data": data}


def _warn(msg: str) -> dict:
    return {"status": "warning", "data": {}, "message": msg}


def _warn_data(data: dict, msg: str) -> dict:
    return {"status": "warning", "data": data, "message": msg}


def _error(msg: str) -> dict:
    return {"status": "error", "data": {}, "message": msg}