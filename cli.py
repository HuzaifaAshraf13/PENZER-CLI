#!/usr/bin/env python3
"""PENZER-CLI: Autonomous Terminal Agent"""
import threading
import asyncio
import re
import json
import logging
import subprocess
import os
import sys
import signal
import warnings
import argparse
import contextlib
import io
from pathlib import Path

try:
    from authlib.deprecate import AuthlibDeprecationWarning
except Exception:
    AuthlibDeprecationWarning = DeprecationWarning

warnings.filterwarnings("ignore", category=AuthlibDeprecationWarning)
warnings.filterwarnings("ignore", message=".*doesn't match a supported version.*", category=Warning)
warnings.filterwarnings("ignore", category=Warning, module="requests")
from typing import Any, Callable
from rich.markdown import Markdown
from rich.panel import Panel
from rich.cells import cell_len
from logger import get_logger, console as console
from version import get_version, check_for_update, perform_update
from tools.executor import format_execution_state, kill_all_running, set_live_hooks
from config import PROFILE_OPTIONS, get_profile_settings, validate_config
from agent.activity_timeline import ActivityTimeline, set_activity_timeline, get_activity_timeline
from ui.terminal import InteractiveTerminal, is_supported_command, normalize_command

warnings.filterwarnings("ignore", message=".*authlib.*deprecated.*", category=DeprecationWarning)
warnings.filterwarnings("ignore", message=".*doesn't match a supported version.*", category=Warning)
warnings.filterwarnings("ignore", message=".*doesn't match a supported version.*", category=DeprecationWarning)

logger = get_logger("cli")

from agent.agent import PenzerAgent

for _log in [
    "agent.agent", "agent.penzermodule",
    "session.memory", "httpx",
    "tools.executor", "tools.plugins",
]:
    logging.getLogger(_log).setLevel(logging.WARNING)


def compose_summary_lines(matched: list[str] | None = None, trace: list | None = None, calls_used: int = 0, tokens_used: int = 0) -> list[str]:
    """Generate compact execution metadata without dumping tool output."""
    lines: list[str] = []
    if trace:
        executed: list[str] = []
        for entry in trace:
            if isinstance(entry, dict):
                name = str(entry.get("tool") or "tool")
                args = entry.get("args") or {}
                command = args.get("command") if isinstance(args, dict) else None
                label = f"{name}: {command}" if command else name
            else:
                label = str(entry)
            executed.append(label if len(label) <= 80 else label[:77] + "...")
        lines.append("[dim]Executed:[/] " + " · ".join(executed))
    if tokens_used:
        lines.append(f"[dim]LLM:[/] ~{tokens_used} tokens")
    return lines


def compose_turn_summary(trace: list | None = None, calls_used: int = 0, tokens_used: int = 0) -> str:
    """Build a compact completion line without exposing model reasoning."""
    trace = trace or []
    failures = sum(1 for entry in trace if isinstance(entry, dict) and not entry.get("success"))
    tool_count = len(trace)
    outcome = "completed" if not failures else f"completed with {failures} issue{'s' if failures != 1 else ''}"
    return (
        f"{outcome} · {tool_count} tool{'s' if tool_count != 1 else ''} · "
        f"{calls_used} model call{'s' if calls_used != 1 else ''} · ~{tokens_used} tokens"
    )


def _format_transient_output_status(label: str, line: str, reported_streams: set[str]) -> str | None:
    """Collapse noisy subprocess output into one status update per stream."""
    if not str(line or "").strip() or label in reported_streams:
        return None
    reported_streams.add(label)
    return f"Terminal {label}: receiving output…"


class LiveStatusView:
    def __init__(self) -> None:
        self.current = "Starting…"
        self.events: list[str] = []
        self._lock = threading.Lock()
        self.current_skill = ""
        self.task_goal = ""
        self.plan: list[dict[str, Any]] = []
        self.timeline = ActivityTimeline()
        set_activity_timeline(self.timeline)

    def begin_task(self, goal: str) -> None:
        with self._lock:
            self.task_goal = " ".join(str(goal or "").split())
            self.plan = []

    def update_plan(self, plan: list[dict]) -> None:
        with self._lock:
            self.plan = [dict(step) for step in plan]

    def _clean(self, text: str) -> str:
        text = str(text or "").strip()
        text = re.sub(r"\[(?:/?[A-Za-z0-9_]+|/?)\]", "", text)
        text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
        text = " ".join(text.split())
        if not text:
            return "Working…"

        m = re.search(r"([A-Za-z0-9_\- ]+?)\s+(done|failed|warning|running|success)\b", text, flags=re.I)
        if m:
            return f"{m.group(1).strip()} {m.group(2).lower()}"

        if re.search(r"Sensitive or install-related command detected\.|Approve this command\?|Command:\s*", text, flags=re.I):
            return "Approving command…"

        if len(text) > 90:
            text = text[:87] + "..."
        return text

    def update(self, message: str) -> None:
        if not message:
            return
        message = self._clean(message)
        with self._lock:
            if message == self.current and self.events and self.events[-1] == message:
                return
            self.current = message
            self.events.append(message)
            self.events = self.events[-6:]

    def render(self) -> str:
        with self._lock:
            current = self.current
            if self.current_skill:
                current = f"{self.current_skill} · {current}"
            task_goal = self.task_goal
            plan = [dict(step) for step in self.plan]

        parts = []
        if task_goal:
            parts.append(f"Task: {self._short_label(task_goal, 52)}")
        if plan:
            completed = sum(step.get("status") in {"done", "success"} for step in plan)
            active = next(
                (step for step in plan if step.get("status") in {"running", "blocked", "failed"}),
                None,
            )
            plan_text = f"Plan {completed}/{len(plan)}"
            if active and active.get("title"):
                plan_text += f" · {self._short_label(active['title'], 32)}"
            parts.append(plan_text)
        parts.append(f"Now: {self._short_label(current, 52)}")

        try:
            max_width = max(1, os.get_terminal_size().columns - 1)
        except OSError:
            max_width = 79
        separator_width = cell_len(" · ") * (len(parts) - 1)
        available = max_width - separator_width
        if available <= 0:
            return self._short_label(" · ".join(parts), max_width)
        weights = [0.4, 0.32, 0.28] if len(parts) == 3 else [0.55, 0.45]
        weights = weights[-len(parts):]
        weight_total = sum(weights)
        widths = [int(available * weight / weight_total) for weight in weights]
        widths[-1] = available - sum(widths[:-1])
        fitted = [
            part if cell_len(part) <= width else self._short_label(part, width)
            for part, width in zip(parts, widths)
        ]
        line = " · ".join(fitted)
        return line if cell_len(line) <= max_width else self._short_label(line, max_width)

    def status_line(self) -> str:
        return self.render()

    def _render_activity_bubble(self) -> str:
        total_events = len(self.timeline.events)
        active_events = sum(1 for event in self.timeline.events if event.get("status") == "running")
        completed_events = sum(1 for event in self.timeline.events if event.get("status") != "running")
        last_running = next((event for event in reversed(self.timeline.events) if event.get("status") == "running"), None)
        event = last_running or (self.timeline.events[-1] if self.timeline.events else None)
        if not event:
            return "[dim]No activity yet.[/]"
        status = event.get("status", "running")
        label = self._activity_label(event)
        progress_suffix = f"  [dim]({completed_events}/{total_events} completed, {active_events} running)[/]" if total_events > 1 else ""
        if status == "running":
            bubble = f"[bold blue]●[/] [bold]{label}[/bold]{progress_suffix}"
            bubble += "  [dim](type 'activity' to expand)[/]"
            return bubble
        if status == "success":
            return f"[bold green]✓ Completed[/bold green] in {self._compute_total_duration()}s  [dim]({completed_events}/{total_events} completed)[/dim]  [dim](type 'activity' to reopen)[/]"
        if status == "failed":
            return f"[bold red]✗ Failed[/bold red] — {label}  [dim]({total_events} events total)[/dim]  [dim](type 'activity' to inspect)[/]"
        return f"[bold yellow]⚠[/bold yellow] {label}  [dim]({total_events} events total)[/dim]  [dim](type 'activity' to inspect)[/]"

    def _short_label(self, text: str, max_chars: int = 40) -> str:
        clean = " ".join(str(text or "").split())
        if cell_len(clean) <= max_chars:
            return clean
        if max_chars <= 0:
            return ""
        if max_chars == 1:
            return "…"
        result = ""
        width = 0
        for character in clean:
            character_width = cell_len(character)
            if width + character_width > max_chars - 1:
                break
            result += character
            width += character_width
        return result.rstrip() + "…"

    def _activity_label(self, event: dict[str, Any]) -> str:
        event_type = event.get("event_type", "activity")
        details = event.get("details") or {}
        title = event.get("title") or event.get("message") or "Working"
        message = str(event.get("message") or "")
        if event_type == "progress":
            if message:
                return self._short_label(message, 60)
            return "Progress update…"
        if event_type == "terminal":
            if message:
                return f"Running command: {self._short_label(message, 50)}"
            return "Running command…"
        if event_type == "file_operation":
            operation = str(details.get("operation") or event.get("title") or "file").lower()
            path = details.get("path") or details.get("filepath") or details.get("file")
            filename = Path(path).name if path else None
            if operation in {"read", "list"}:
                return f"Reading {filename or 'files'}…"
            if operation in {"write", "replace", "append", "create", "delete"}:
                if filename:
                    return f"Updating {filename}…"
                return "Updating files…"
            return "Working with files…"
        if event_type == "search":
            query = details.get("query") or message
            if query:
                return f"Searching for {self._short_label(query, 40)}"
            return "Searching…"
        if event_type == "memory":
            return "Recalling memory…"
        if event_type == "plugin":
            return "Managing plugins…"
        if event_type == "thinking":
            return "Planning task…"
        if event_type == "tool":
            tool_name = details.get("tool") or event.get("title")
            if tool_name:
                return f"Executing {self._short_label(tool_name, 40)}…"
            return "Running tool…"
        if event_type == "summary":
            return "Finalizing results…"
        return title

    def _compute_total_duration(self) -> str:
        total = 0.0
        for event in self.timeline.events:
            duration = event.get("details", {}).get("duration_sec")
            if isinstance(duration, (int, float)):
                total += float(duration)
        return f"{total:.1f}"


def clean_response(text: str) -> str:
    """Clean and parse CLI response text with robust error handling.

    By the time a response reaches here, agent.run()/resume_last_task()
    has already returned — the run loop has fully finished (successfully,
    or by giving up/erroring out with an explanatory message). There is
    no legitimate case where the *final* result string still contains an
    unresolved tool call: agent.py's _loop() only exits with a final
    string once the model gave a real answer (_handle_empty_calls) or the
    run was stopped for a specific, already-explained reason (iteration
    limit, timeout, resource limit, etc). So if this text still parses as
    JSON containing a tool/tools/tool_calls key, that's not "the task is
    still executing" — it's evidence something upstream (most likely
    llm.py's response parser) failed to fully resolve a model response,
    and the raw JSON leaked through as the "final answer" by mistake.
    We still want a readable message here rather than dumping raw JSON at
    the user, but we log it so the actual cause (an llm.py/agent.py
    schema mismatch) doesn't go unnoticed.
    """
    if not text:
        return ""
    text = text.strip()
    text = text.replace("\\n", "\n")
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            # Accept "tool"/"tools" (llm.py's recognized schema) as well
            # as "tool_calls" (agent.py's history-entry key) — any of
            # these leaking through as a "final" response means the run
            # ended on an unresolved/garbled model turn rather than a
            # genuine answer, not that the task is actively in progress.
            if data.get("tool_calls") or data.get("tools") or data.get("tool"):
                logger.warning(
                    "clean_response received a final result still containing "
                    "an unresolved tool-call payload — this indicates the run "
                    "ended on a malformed LLM response rather than a real "
                    "final answer: %s", text[:200],
                )
                return "The task ended before producing a final answer (a malformed model response was returned). Please try rephrasing or running again."
            return data.get("answer") or data.get("thought") or data.get("content") or text
    except (json.JSONDecodeError, ValueError) as e:
        logger.debug(f"Failed to parse response JSON: {e}")
    except Exception as e:
        logger.warning(f"Unexpected error parsing response: {e}")
    # Fallback to basic cleaning if JSON parsing fails
    if text and text[0] in "⏳🔑🔐⚠️🔌⏱️🌐❌":
        return text
    text = re.sub(r'^(thought|answer)\s*:\s*', '', text, flags=re.IGNORECASE).strip()
    text = re.sub(r'```[\w]*\n?', '', text).strip()

    def strip_json_blocks(s: str) -> str:
        result, depth, in_string, escape = [], 0, False, False
        for ch in s:
            if escape:
                escape = False
                if depth > 0: continue
            elif ch == '\\' and in_string:
                escape = True
                if depth > 0: continue
            elif ch == '"' and not escape:
                in_string = not in_string
                if depth > 0: continue
            elif ch == '{' and not in_string:
                depth += 1
                continue
            elif ch == '}' and not in_string:
                depth = max(0, depth - 1)
                continue
            if depth == 0:
                result.append(ch)
        return ''.join(result).strip()

    text = strip_json_blocks(text)
    return text.strip() or "Done."


def build_help_text() -> str:
    return "\n".join([
        "[bold]Commands[/bold]",
        "• [dark_red]help[/dark_red]      Show this help",
        "• [dark_red]clear[/dark_red]     Clear the terminal",
        "• [dark_red]plugins[/dark_red]   List available plugin tools",
        "• [dark_red]apikey[/dark_red]    Manage API credentials",
        "• [dark_red]doctor[/dark_red]    Show startup health diagnostics",
        "• [dark_red]update[/dark_red]    Check for updates",
        "• [dark_red]state[/dark_red]     Show current execution state",
        "• [dark_red]plan[/dark_red]      Show the current execution plan",
        "• [dark_red]tasks[/dark_red]     Show durable task records",
        "• [dark_red]pause[/dark_red]     Pause the active task",
        "• [dark_red]cancel[/dark_red]    Cancel the active task",
        "• [dark_red]queue[/dark_red]     Show or queue a message",
        "• [dark_red]memory[/dark_red]    Show saved facts and memory state",
        "• [dark_red]checkpoints[/dark_red] Show saved checkpoints",
        "• [dark_red]context[/dark_red]     Show context budget and retrieval diagnostics",
        "• [dark_red]activity[/dark_red]  Show the execution activity drawer",
        "• [dark_red]jobs[/dark_red]      List background jobs; optionally filter by status",
        "• [dark_red]resume[/dark_red]    Resume last interrupted task",
        "• [dark_red]profile[/dark_red]   Show or switch the current CLI profile",
        "• [dark_red]benchmark[/dark_red]  Show a lightweight quality summary",
        "• [dark_red]workflow[/dark_red]  List or run reusable workflows",
        "• [dark_red]export[/dark_red]    Export the session to JSON or Markdown",
        "• [dark_red]attach[/dark_red]    Attach a local file to the session",
        "• [dark_red]logs[/dark_red]      Browse durable execution events",
        "• [dark_red]plugin[/dark_red]    Scaffold a plugin SDK module",
        "• [dark_red]capabilities[/dark_red] Inspect optional capability lifecycle",
        "• [dark_red]knowledge[/dark_red]  List knowledge sources and retrieval audits",
        "• [dark_red]dashboard[/dark_red] Show a runtime overview of memory, plugins, and health",
        "• [dark_red]exit[/dark_red]      Leave Penzer",
    ])


def build_session_summary(*, history_entries: int, memory_entries: int, checkpoint_count: int, profile_name: str, last_goal: str | None = None) -> str:
    """Build a compact CLI summary for the current session state."""
    lines = [
        f"Profile: {profile_name}",
        f"History entries: {history_entries}",
        f"Stored facts: {memory_entries}",
        f"Checkpoints: {checkpoint_count}",
    ]
    if last_goal:
        lines.append(f"Last goal: {last_goal}")
    return "\n".join(lines)


def build_dashboard_text(*, profile_name: str, history_entries: int, memory_entries: int, checkpoint_count: int, plugin_count: int, health_status: str, last_goal: str | None = None) -> str:
    """Build a richer CLI dashboard overview for the current runtime state."""
    lines = [
        "[bold]Dashboard[/bold]",
        f"Profile: {profile_name}",
        f"Health: {health_status}",
        f"History entries: {history_entries}",
        f"Stored facts: {memory_entries}",
        f"Checkpoints: {checkpoint_count}",
        f"Plugins: {plugin_count}",
    ]
    if last_goal:
        lines.append(f"Last goal: {last_goal}")
    return "\n".join(lines)


PENZER_LOGO = r"""
 ____   _____   _   _   _____   _____   ____
|  _ \ | ____| | \ | | |__  / | ____| |  _ \
| |_) ||  _|   |  \| |   / /  |  _|   | |_) |
|  __/ | |___  | |\  |  / /_  | |___  |  _ <
|_|    |_____| |_| \_| /____| |_____| |_| \_\
""".strip("\n")


def display_banner():
    console.print(f"[bold dark_red]{PENZER_LOGO}")
    console.print(Panel(
        "[bold white]Autonomous Terminal Agent[/bold white]\n"
        "[dim]Direct shell and file tools · bounded execution · evidence-first results[/dim]\n"
        f"[dim]v{get_version()} · /help for commands · Ctrl-D to exit[/dim]",
        border_style="dark_red",
        padding=(0, 1),
    ))


def display_help():
    console.print(Panel(build_help_text(), title="Help", border_style="dark_red", padding=(0, 1)))


def maybe_notify_update() -> None:
    try:
        result = check_for_update()
        if result.get("update_available"):
            console.print()
            console.print("[yellow]Update available:[/yellow] " + result.get("message", ""))
            console.print("[dim]Run update to install the latest version.[/dim]")
            console.print()
    except Exception:
        pass


PROJECT_ROOT = Path(__file__).resolve().parent


def _env_path() -> Path:
    return PROJECT_ROOT / ".env"


def _read_env() -> dict[str, str]:
    env = {}
    path = _env_path()
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line or line.strip().startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def _write_env(updates: dict[str, str]) -> None:
    path = _env_path()
    existing_lines = []
    existing_keys = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line or line.strip().startswith("#"):
                existing_lines.append(line)
                continue
            if "=" not in line:
                existing_lines.append(line)
                continue
            key, _ = line.split("=", 1)
            key = key.strip()
            if key in updates:
                existing_lines.append(f'{key}="{updates[key]}"')
                existing_keys.add(key)
            else:
                existing_lines.append(line)
    for key, value in updates.items():
        if key not in existing_keys:
            existing_lines.append(f'{key}="{value}"')
    path.write_text("\n".join(existing_lines).strip() + "\n", encoding="utf-8")


def _mask_key(key: str) -> str:
    if not key:
        return "(none)"
    return key if len(key) <= 8 else f"{key[:4]}...{key[-4:]}"


def _has_llm_config() -> bool:
    env = _read_env()
    local_server = (env.get("LOCAL_SERVER_URL") or env.get("LLM_LOCAL_SERVER_URL") or "").strip()
    api_key = (env.get("LLM_API_KEY") or env.get("API_KEY") or "").strip()
    api_url = (env.get("LLM_API_URL") or env.get("URL") or "").strip()
    return bool(local_server or (api_key and api_url))


def prompt_for_llm_credentials() -> dict[str, str]:
    while True:
        console.print("\n[bold yellow]LLM configuration required.[/bold yellow]")
        console.print("Choose how you want to configure Penzer:")
        console.print("  [dark_red]1[/dark_red] Use a local server URL")
        console.print("  [dark_red]2[/dark_red] Enter API key and API URL")
        console.print("  [dark_red]3[/dark_red] Exit")

        try:
            choice = console.input("[bold cyan]Select option [1-3]: [/bold cyan]").strip().lower()
        except (EOFError, KeyboardInterrupt):
            raise SystemExit("LLM configuration is required to start Penzer.")

        if choice in {"1", "local", "server"}:
            while True:
                try:
                    local_url = console.input("Enter LOCAL_SERVER_URL: ").strip()
                except (EOFError, KeyboardInterrupt):
                    raise SystemExit("LLM configuration is required to start Penzer.")
                if local_url:
                    _write_env({"LOCAL_SERVER_URL": local_url, "LLM_LOCAL_SERVER_URL": local_url})
                    console.print(f"[green]Saved LOCAL_SERVER_URL={local_url}[/green]")
                    return {"LOCAL_SERVER_URL": local_url}
                console.print("[red]LOCAL_SERVER_URL cannot be empty.[/red]")

        if choice in {"2", "api", "apikey"}:
            while True:
                try:
                    api_key = console.input("Enter LLM_API_KEY: ").strip()
                    api_url = console.input("Enter LLM_API_URL (for example https://api.openai.com/v1): ").strip()
                except (EOFError, KeyboardInterrupt):
                    raise SystemExit("LLM configuration is required to start Penzer.")
                if api_key and api_url:
                    _write_env({
                        "LLM_API_KEY": api_key,
                        "API_KEY": api_key,
                        "LLM_API_URL": api_url,
                        "URL": api_url,
                    })
                    console.print("[green]Saved API credentials to .env[/green]")
                    return {"LLM_API_KEY": api_key, "LLM_API_URL": api_url}
                console.print("[red]Both LLM_API_KEY and LLM_API_URL are required.[/red]")

        if choice in {"3", "exit", "quit", "q"}:
            raise SystemExit("LLM configuration is required to start Penzer.")

        console.print("[red]Please choose 1, 2, or 3.[/red]")


def _handle_apikey_command(user_input: str) -> None:
    tokens = user_input.split()
    if len(tokens) == 1 or tokens[1] in ("help", "show"):
        env = _read_env()
        local_url = env.get("LOCAL_SERVER_URL") or env.get("LLM_LOCAL_SERVER_URL", "(none)")
        api_key = env.get("LLM_API_KEY") or env.get("API_KEY", "")
        api_url = env.get("LLM_API_URL") or env.get("URL", "(none)")
        console.print("[white]API credentials in .env:[/white]")
        console.print(f"  LOCAL_SERVER_URL={local_url}")
        console.print(f"  LLM_API_KEY={_mask_key(api_key)}")
        console.print(f"  LLM_API_URL={api_url}")
        return
    if len(tokens) >= 3 and tokens[1] == "local":
        local_url = tokens[2]
        _write_env({"LOCAL_SERVER_URL": local_url, "LLM_LOCAL_SERVER_URL": local_url})
        console.print(f"[green]LOCAL_SERVER_URL set to {local_url}[/green]")
        return
    if len(tokens) >= 4 and tokens[1] in ("set", "update"):
        api_key = tokens[2]
        api_url = tokens[3]
        _write_env({
            "LLM_API_KEY": api_key,
            "API_KEY": api_key,
            "LLM_API_URL": api_url,
            "URL": api_url,
        })
        console.print("[green]LLM_API_KEY and LLM_API_URL updated in .env[/green]")
        return
    console.print("[yellow]Usage:[/yellow]")
    console.print("  apikey show")
    console.print("  apikey set <LLM_API_KEY> <LLM_API_URL>")
    console.print("  apikey local <LOCAL_SERVER_URL>")
    console.print("[dim]Example: apikey set mykey https://api.openai.com/v1[/dim]")


class ShutdownHandler:
    """Handles graceful shutdown of CLI components."""

    def __init__(self):
        self._should_exit = threading.Event()
        self._cleanup_handlers: list[Callable] = []

    def register_cleanup(self, handler: Callable):
        """Register a cleanup function to be called on shutdown."""
        self._cleanup_handlers.append(handler)

    def shutdown(self, signum=None, frame=None):
        """Initiate graceful shutdown."""
        if self._should_exit.is_set():
            return
        logger.info("Initiating graceful shutdown...")
        self._should_exit.set()
        # Run cleanup handlers in reverse order
        for handler in reversed(self._cleanup_handlers):
            try:
                handler()
            except Exception as e:
                logger.error(f"Cleanup handler failed: {e}")

    def should_exit(self) -> bool:
        """Check if shutdown was requested."""
        return self._should_exit.is_set()


def safe_subprocess_run(*args, **kwargs) -> subprocess.CompletedProcess:
    """Wrapper for subprocess.run with enhanced error handling."""
    try:
        return subprocess.run(*args, **kwargs, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as e:
        logger.error(f"Command failed: {e.cmd}")
        logger.debug(f"Error output: {e.stderr}")
        raise
    except Exception as e:
        logger.error(f"Unexpected subprocess error: {e}")
        raise


def run_doctor() -> dict:
    """Return a structured health report for startup-sensitive subsystems."""
    from pathlib import Path

    config_errors = validate_config()
    memory_ok = True
    memory_message = "memory store available"
    try:
        import session.memory_storage as storage
        storage._load()
    except Exception as exc:
        memory_ok = False
        memory_message = f"memory store unavailable: {exc}"

    plugin_ok = True
    plugin_message = "plugin directory readable"
    try:
        from tools.plugins import discover_plugins
        list(discover_plugins())
    except Exception as exc:
        plugin_ok = False
        plugin_message = f"plugin discovery failed: {exc}"

    tools_ok = True
    tools_message = "direct tool registry available"
    try:
        from agent.penzermodule.execution import DIRECT_TOOLS
        missing_tools = {"terminal", "browser", "file_editor"} - set(DIRECT_TOOLS)
        if missing_tools:
            raise RuntimeError(f"missing direct tools: {', '.join(sorted(missing_tools))}")
    except Exception as exc:
        tools_ok = False
        tools_message = f"direct tools unavailable: {exc}"

    roadmap_ok = True
    roadmap_message = "durable task, workflow, export and catalog subsystems available"
    try:
        from session.task_store import list_tasks
        from agent.workflows import list_workflows
        from session.export import list_attachments
        list_tasks()
        list_workflows()
        list_attachments()
    except Exception as exc:
        roadmap_ok = False
        roadmap_message = f"roadmap runtime unavailable: {exc}"

    checks = {
        "config": {
            "ok": not config_errors,
            "message": "; ".join(config_errors) if config_errors else "config validated",
        },
        "memory": {"ok": memory_ok, "message": memory_message},
        "plugins": {"ok": plugin_ok, "message": plugin_message},
        "tools": {"ok": tools_ok, "message": tools_message},
        "runtime_features": {"ok": roadmap_ok, "message": roadmap_message},
    }
    ok = all(check["ok"] for check in checks.values())
    return {
        "ok": ok,
        "checks": checks,
    }


# ─────────────────────────────────────────
# INTERRUPT HANDLING
# ─────────────────────────────────────────
# A real Ctrl+C (SIGINT) needs to reach two different places depending on
# what Penzer is doing at that instant:
#
#   1. A tool call is running (e.g. agent.run() -> terminal -> nmap via
#      asyncio.to_thread): the blocking subprocess is running in a worker
#      thread that asyncio cannot cancel on its own, so the signal has to
#      reach tools/executor.py's process registry directly and kill it,
#      then cancel the asyncio task waiting on it.
#
#   2. Penzer is idle at the "▸ " prompt: console.input() is a plain
#      blocking call, already handled by the existing
#      `except (EOFError, KeyboardInterrupt)` below — but only if a
#      KeyboardInterrupt actually gets raised. Installing a custom
#      signal.signal(SIGINT, ...) handler replaces Python's default
#      handler, and per PEP 475 an interrupted blocking call is
#      automatically retried unless the handler itself raises — so this
#      handler must explicitly re-raise KeyboardInterrupt for the idle
#      case, or Ctrl+C at the prompt would silently do nothing.
#
# One more wrinkle: when case 2's raise happens while asyncio's own
# scheduler is between coroutines (not inside any particular await), the
# exception can't be caught by any try/except written inside main() —
# only by wrapping the asyncio.run(main()) call itself, in
# main_entrypoint() below. Both catches are needed; neither alone is
# sufficient.
_current_task: "asyncio.Task | None" = None


def _sigint_handler(signum, frame):
    killed = kill_all_running()
    try:
        from agent.agent import request_all_agents_shutdown
        request_all_agents_shutdown()
    except Exception:
        logger.exception("SIGINT: could not request agent shutdown")
    try:
        from tools.terminal.interactive_session import close_all
        closed_interactive = close_all()
        if closed_interactive:
            logger.info("SIGINT: closed %d interactive session(s)", closed_interactive)
    except Exception:
        logger.exception("SIGINT: could not close interactive sessions")
    if killed:
        logger.info("SIGINT: killed %d running process(es)", killed)
    if _current_task is not None and not _current_task.done():
        _current_task.cancel()
    else:
        raise KeyboardInterrupt()


signal.signal(signal.SIGINT, _sigint_handler)


def _render_activity_event(
    terminal_ui: InteractiveTerminal,
    event: dict[str, Any],
    status_view: LiveStatusView | None = None,
) -> None:
    """Render low-frequency lifecycle events while a task is executing."""
    rendered = terminal_ui.format_event(event)
    if not rendered:
        return
    terminal_ui.set_status(terminal_ui.event_status(event))
    if status_view is not None:
        status_view.update(rendered)
        rendered = status_view.status_line()
    try:
        sys.stdout.write("\r\033[2K\r")
        sys.stdout.write(rendered)
        sys.stdout.flush()
    except Exception:
        logger.debug("Unable to render activity event", exc_info=True)


async def run_noninteractive(task: str, json_mode: bool = False) -> int:
    """Run one task without the prompt UI for scripts and CI."""
    if not _has_llm_config():
        message = "LLM configuration is missing. Configure .env before using non-interactive mode."
        if json_mode:
            print(json.dumps({"event": "error", "message": message}))
        else:
            console.print(f"[red]{message}[/red]")
        return 2

    timeline = ActivityTimeline()
    set_activity_timeline(timeline)

    def emit(event: dict) -> None:
        if json_mode:
            event = dict(event)
            details = dict(event.get("details") or {})
            for field in ("stdout", "stderr", "content", "result"):
                details.pop(field, None)
            if details:
                event["details"] = details
            else:
                event.pop("details", None)
        if json_mode:
            print(json.dumps(event, ensure_ascii=True), flush=True)
        else:
            title = event.get("title") or event.get("event_type", "activity")
            status = event.get("status", "running")
            print(f"[{status}] {title}", flush=True)

    timeline.set_stream_handler(emit)
    # LLM initialization has a legacy informational print; keep JSON stdout pure.
    with contextlib.redirect_stdout(io.StringIO()) if json_mode else contextlib.nullcontext():
        agent = await PenzerAgent().async_init()
    try:
        response = await agent.run(task)
    except asyncio.CancelledError:
        message = "Task cancelled."
        if json_mode:
            print(json.dumps({"event": "cancelled", "message": message}))
        else:
            print(message)
        return 130
    cleaned = clean_response(response or "No response.")
    failed = bool(getattr(agent, "_failed", False))
    result = {"event": "final_result", "result": cleaned, "status": "failed" if failed else "success"}
    if json_mode:
        print(json.dumps(result, ensure_ascii=True), flush=True)
    else:
        print(cleaned)
    return 1 if failed else 0


async def main(task: str | None = None, json_mode: bool = False):
    global _current_task
    try:
        if task:
            return await run_noninteractive(task, json_mode=json_mode)
        terminal_ui = InteractiveTerminal(cwd=PROJECT_ROOT)
        display_banner()
        if not _has_llm_config():
            prompt_for_llm_credentials()
        console.print("[red bold]Loading agent...[/red bold]")
        agent = await PenzerAgent().async_init()
        console.print("[bold green]✓ Ready[/bold green]")
        console.print("[dim]Type a task or run [dark_red]/help[/dark_red] for commands.[/dim]\n")
        recovery_record = agent.get_latest_task_record()
        if recovery_record and recovery_record.get("status") in {
            "interrupted", "in_progress", "failed", "awaiting_user_input",
        }:
            console.print(
                f"[yellow]Saved task available ({recovery_record.get('status')}): "
                f"{recovery_record.get('goal', '')}[/yellow]"
            )
            console.print("[dim]Use 'continue' or /resume to review it; it will not run automatically.[/dim]\n")
        maybe_notify_update()
        while True:
            try:
                user_input = (await terminal_ui.get_input()).strip()
            except (EOFError, KeyboardInterrupt):
                console.print("\n[dim]Session closed. Conversation and task state retained.[/dim]")
                break
            if not user_input:
                continue
            if user_input.startswith("/") and not is_supported_command(user_input):
                console.print("[yellow]Unknown command. Run /help to see available commands.[/yellow]")
                continue
            user_input = normalize_command(user_input)
            if user_input.lower() in ("exit", "quit"):
                console.print("[dim]Session closed. Conversation and task state retained.[/dim]")
                break
            if user_input.lower() == "help":
                display_help()
                continue
            if user_input.lower() == "clear":
                console.clear()
                continue
            if user_input.lower() == "plugins":
                from tools.plugins import list_plugin_metadata
                plugin_names = agent.list_plugin_tools()
                metadata = list_plugin_metadata()
                if plugin_names:
                    console.print("[white]Available plugin tools:[/white]")
                    for name in plugin_names:
                        console.print(f"  - {name}")
                else:
                    console.print("[dim]No plugin tools available yet.[/dim]")
                if metadata:
                    console.print()
                    console.print("[dark_red]Plugin modules:[/dark_red]")
                    for entry in metadata:
                        console.print(f"  - {entry['name']}: {', '.join(entry['functions']) or 'no functions'}")
                continue
            if user_input.lower().startswith("apikey"):
                _handle_apikey_command(user_input)
                continue
            if user_input.lower() == "doctor":
                report = run_doctor()
                status = "healthy" if report.get("ok") else "needs attention"
                panel_lines = [f"Status: {status}"]
                for name, entry in report.get("checks", {}).items():
                    panel_lines.append(f"- {name}: {'ok' if entry.get('ok') else 'issue'} — {entry.get('message', '')}")
                console.print(Panel("\n".join(panel_lines), title="Doctor", border_style="dark_red"))
                continue
            if user_input.lower() == "update":
                try:
                    result = perform_update()
                    style = "green" if result.get("success") else "red"
                    console.print(f"[{style}]{result.get('message', 'Update finished')}[/{style}]")
                except Exception as exc:
                    console.print(f"[red]Update failed: {exc}[/red]")
                continue
            if user_input.lower() == "state":
                console.print(Panel(format_execution_state(), title="Execution State", border_style="dark_red"))
                continue
            if user_input.lower() == "plan":
                plan = getattr(agent, "get_plan", lambda: [])()
                console.print(Panel(
                    InteractiveTerminal.format_plan(plan) if plan else "No plan created yet.",
                    title="Execution Plan", border_style="dark_red",
                ))
                continue
            if user_input.lower() in ("activity", "drawer"):
                timeline = get_activity_timeline()
                if timeline and timeline.events:
                    console.print(Panel(timeline.render_drawer(), title="Execution Activity", border_style="dark_red"))
                else:
                    console.print(Panel("No activity recorded yet.", title="Execution Activity", border_style="dark_red"))
                continue
            if user_input.lower() == "memory":
                from session.memory import kv_list, load_history
                history = load_history()
                stored_facts = kv_list()
                summary = build_session_summary(
                    history_entries=len(history),
                    memory_entries=max(1, len([line for line in str(stored_facts).splitlines() if line.strip()])),
                    checkpoint_count=len(load_checkpoints()) if "load_checkpoints" in globals() else 0,
                    profile_name=get_profile_settings()["name"],
                    last_goal=(history[-1].get("goal") if history else None),
                )
                console.print(Panel(
                    "\n".join([
                        "[bold]Stored facts[/bold]",
                        stored_facts or "(none)",
                        "",
                        summary,
                    ]),
                    title="Memory",
                    border_style="dark_red",
                ))
                continue
            if user_input.lower() == "checkpoints":
                from session.memory import load_checkpoints
                checkpoints = load_checkpoints()
                if checkpoints:
                    for idx, cp in enumerate(checkpoints, 1):
                        console.print(f"[dark_red]{idx}.[/dark_red] {cp.get('goal','')} — {cp.get('belief','')} @ {cp.get('timestamp','')}")
                else:
                    console.print("[dim]No checkpoints saved yet.[/dim]")
                continue
            if user_input.lower().startswith("jobs"):
                parts = user_input.split()
                allowed_statuses = {"running", "success", "failed", "killed", "finished"}
                if len(parts) > 2 or (len(parts) == 2 and parts[1].lower() not in allowed_statuses):
                    console.print("[yellow]Usage: /jobs [running|success|failed|killed|finished][/yellow]")
                    continue
                from tools.terminal.tool import terminal_list_jobs_direct
                status = parts[1].lower() if len(parts) == 2 else None
                result = terminal_list_jobs_direct(status=status)
                jobs = result.get("data", {}).get("jobs", [])
                console.print(InteractiveTerminal.format_jobs(jobs))
                continue
            if user_input.lower() == "tasks":
                from session.task_store import list_tasks
                tasks = list_tasks()
                if not tasks:
                    console.print("[dim]No durable tasks yet.[/dim]")
                else:
                    for task in tasks[:20]:
                        console.print(
                            f"- {task['task_id']} [{task['status']}] "
                            f"{task['original_request']}"
                        )
                continue
            if user_input.lower() == "pause":
                task = agent.pause_active_task()
                console.print(
                    "[yellow]Task paused and checkpointed.[/yellow]"
                    if task else "[dim]No active task to pause.[/dim]"
                )
                continue
            if user_input.lower().startswith("cancel"):
                task = agent.cancel_active_task()
                console.print(
                    "[yellow]Task cancelled.[/yellow]"
                    if task else "[dim]No active task to cancel.[/dim]"
                )
                continue
            if user_input.lower().startswith("queue"):
                parts = user_input.split(maxsplit=1)
                if len(parts) == 1:
                    task = getattr(agent, "_active_task", None)
                    queue = task.get("message_queue", []) if task else []
                    waiting = [item for item in queue if item.get("status") == "queued"]
                    console.print(
                        "\n".join(f"- {item['id']}: {item['message']}" for item in waiting)
                        if waiting else "[dim]Queue is empty.[/dim]"
                    )
                else:
                    queued = agent.queue_user_message(parts[1])
                    console.print(f"[dim]Queued message {queued['id']}.[/dim]")
                continue
            if user_input.lower().startswith("workflow"):
                parts = user_input.split(maxsplit=2)
                from agent.workflows import list_workflows
                if len(parts) == 1:
                    for workflow in list_workflows():
                        console.print(
                            f"- {workflow['workflow_id']} v{workflow.get('workflow_version', '1')}: "
                            f"{workflow.get('description', '')}"
                        )
                elif parts[1].lower() == "run" and len(parts) == 3:
                    run_parts = parts[2].split(maxsplit=1)
                    workflow_id = run_parts[0]
                    goal = run_parts[1] if len(run_parts) == 2 else f"Execute {workflow_id} workflow"
                    try:
                        task = agent.start_workflow(goal, workflow_id)
                        console.print(
                            f"[green]Started workflow[/green] {task['task_id']} "
                            f"with {len(task['objectives'])} objectives."
                        )
                        response = await agent.run(goal)
                        console.print(Markdown(clean_response(response or "Workflow completed.")))
                    except Exception as exc:
                        console.print(f"[red]Workflow execution failed:[/red] {exc}")
                else:
                    console.print("[yellow]Usage: /workflow | /workflow run <workflow-id>[/yellow]")
                continue
            if user_input.lower().startswith("export"):
                parts = user_input.split(maxsplit=2)
                from session.export import export_session
                destination = parts[1] if len(parts) >= 2 else ".penzer/session-export.json"
                export_format = "markdown" if destination.lower().endswith(".md") else "json"
                if len(parts) == 3:
                    export_format = "markdown" if parts[2].lower() == "markdown" else "json"
                result = export_session(destination, run_id=getattr(agent, "_run_id", None), format=export_format)
                console.print(f"[green]Exported session[/green] to {result['path']}")
                continue
            if user_input.lower().startswith("attach"):
                parts = user_input.split(maxsplit=1)
                if len(parts) != 2:
                    console.print("[yellow]Usage: /attach <path>[/yellow]")
                    continue
                from session.export import attach_file
                try:
                    attachment = attach_file(parts[1])
                    console.print(f"[green]Attached[/green] {attachment['name']} ({attachment['size']} bytes)")
                except Exception as exc:
                    console.print(f"[red]Attachment failed:[/red] {exc}")
                continue
            if user_input.lower().startswith("logs"):
                parts = user_input.split()
                limit = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else 100
                from session.export import browse_logs
                events = browse_logs(getattr(agent, "_run_id", None), limit=limit)
                if not events:
                    console.print("[dim]No execution logs found.[/dim]")
                else:
                    for event in events[-limit:]:
                        console.print(
                            f"[dim]{event.get('timestamp','')}[/dim] "
                            f"{event.get('event_type','event')}"
                        )
                continue
            if user_input.lower().startswith("plugin"):
                parts = user_input.split(maxsplit=2)
                if len(parts) < 2:
                    console.print("[yellow]Usage: /plugin scaffold <name> [description][/yellow]")
                    continue
                if parts[1].lower() != "scaffold" or len(parts) < 3:
                    console.print("[yellow]Usage: /plugin scaffold <name> [description][/yellow]")
                    continue
                from tools.plugins.sdk import scaffold_plugin
                try:
                    result = scaffold_plugin(parts[2].split(maxsplit=1)[0], parts[2].split(maxsplit=1)[1] if len(parts[2].split(maxsplit=1)) == 2 else "")
                    console.print(f"[green]Plugin scaffolded[/green]: {result['module']}")
                except Exception as exc:
                    console.print(f"[red]Plugin scaffold failed:[/red] {exc}")
                continue
            if user_input.lower().startswith("capabilities"):
                parts = user_input.split()
                if len(parts) == 3 and parts[1].lower() in {"start", "stop"}:
                    try:
                        if parts[1].lower() == "start":
                            capability = await agent.start_capability(parts[2])
                        else:
                            capability = await agent.stop_capability(parts[2])
                        console.print(f"- {capability['name']}: {capability['status']}")
                    except Exception as exc:
                        console.print(f"[red]Capability lifecycle failed:[/red] {exc}")
                else:
                    for capability in agent.list_capabilities():
                        console.print(f"- {capability['name']}: {capability['status']}")
                    if not agent.list_capabilities():
                        console.print("[dim]No optional capabilities registered.[/dim]")
                continue
            if user_input.lower() == "knowledge":
                from agent.knowledge_catalog import list_sources, retrieval_audit
                sources = list_sources()
                if sources:
                    for source in sources:
                        console.print(
                            f"- {source['source_id']} v{source['version']} "
                            f"retrievals={source['retrieval_count']} "
                            f"hash={source['content_hash'][:12]}"
                        )
                else:
                    console.print("[dim]No knowledge catalog sources registered.[/dim]")
                audits = retrieval_audit(limit=10)
                if audits:
                    console.print("[dim]Recent retrieval audits:[/dim]")
                    for audit in audits:
                        console.print(
                            f"- {audit['timestamp']} {audit['source_id']} "
                            f"role={audit['role']} selected={audit['selected']}"
                        )
                continue
            if user_input.lower() == "resume":
                record = agent.get_latest_task_record()
                if not record or record.get("status") == "completed":
                    console.print("[dim]No interrupted task to resume.[/dim]")
                    continue
                context_state = record.get("context_state") or {}
                resume_state = record.get("resume_state") or context_state.get("last_execution_state") or {}
                if record.get("status") == "awaiting_user_input":
                    console.print(Panel(
                        agent.get_task_recovery_summary(),
                        title="Task Recovery Needs Review",
                        border_style="yellow",
                    ))
                    continue
                console.print(Panel(
                    f"Last interrupted goal: [bold]{record.get('goal','')}[/bold]\n"
                    f"Current step: [bold]{resume_state.get('current_step','')}[/bold]\n"
                    f"Blocked: [bold]{', '.join(resume_state.get('blocked_steps', [])) or 'none'}[/bold]",
                    title="Resume Preview",
                    border_style="dark_red",
                ))
                try:
                    proceed = console.input("Resume this task? [y/N]: ").strip().lower() in {"y", "yes"}
                except (EOFError, KeyboardInterrupt):
                    console.print("\n[dim]Resume cancelled.[/dim]")
                    continue
                if not proceed:
                    console.print("[dim]Resume cancelled.[/dim]")
                    continue
                try:
                    _current_task = asyncio.ensure_future(agent.resume_last_task())
                    response = await _current_task
                except asyncio.CancelledError:
                    console.show_cursor(True)
                    console.file.flush()
                    console.print("\n[yellow]Interrupted.[/yellow]")
                    console.print("[dim]Task state retained for recovery.[/dim]")
                    return
                except Exception as e:
                    console.show_cursor(True)
                    console.file.flush()
                    console.print(f"\n[red]Error: {e}[/red]")
                    console.print("[dim]You can try another command.[/dim]")
                    continue
                finally:
                    _current_task = None
                console.print()
                console.print(Markdown(clean_response(response or "No response.")))
                continue
            if user_input.lower().startswith("profile"):
                parts = user_input.split()
                if len(parts) > 1:
                    profile = parts[1].lower()
                    if profile in PROFILE_OPTIONS:
                        os.environ["PENZER_PROFILE"] = profile
                        console.print(f"[green]Profile set to {profile}[/green]")
                    else:
                        console.print(f"[yellow]Unknown profile. Choose from: {', '.join(PROFILE_OPTIONS)}[/yellow]")
                else:
                    current_profile = get_profile_settings()["name"]
                    console.print(f"[dark_red]Current profile:[/dark_red] {current_profile}")
                    for name, description in PROFILE_OPTIONS.items():
                        console.print(f"  - {name}: {description}")
                continue
            if user_input.lower() == "context":
                metrics = agent.get_context_metrics()
                context_text = "\n".join(
                    f"{key}: {value}"
                    for key, value in sorted(metrics.items())
                )
                console.print(Panel(
                    context_text or "No context compilation metrics available.",
                    title="Context Diagnostics",
                    border_style="dark_red",
                ))
                continue
            if user_input.lower() == "dashboard":
                from session.memory import load_history, load_checkpoints
                from tools.plugins import list_plugin_metadata
                history = load_history()
                settings = get_profile_settings()
                doctor_report = run_doctor()
                plugin_count = len(list_plugin_metadata())
                dashboard = build_dashboard_text(
                    profile_name=settings["name"],
                    history_entries=len(history),
                    memory_entries=len(history),
                    checkpoint_count=len(load_checkpoints()),
                    plugin_count=plugin_count,
                    health_status="healthy" if doctor_report.get("ok") else "needs attention",
                    last_goal=(history[-1].get("goal") if history else None),
                )
                console.print(Panel(dashboard, title="Dashboard", border_style="dark_red"))
                continue

            if user_input.lower() == "benchmark":
                from session.memory import load_history, load_checkpoints
                from evals.benchmark_store import list_benchmarks
                history = load_history()
                settings = get_profile_settings()
                records = list_benchmarks(limit=10)
                benchmark_lines = []
                if records:
                    for record in records:
                        benchmark_lines.append(
                            f"- {record.get('benchmark_id')} "
                            f"{record.get('passed', 0)}/{record.get('total', 0)} passed "
                            f"mode={record.get('mode', 'unknown')}"
                        )
                else:
                    benchmark_lines.append("No benchmark runs recorded.")
                summary = build_session_summary(
                    history_entries=len(history),
                    memory_entries=len(history),
                    checkpoint_count=len(load_checkpoints()),
                    profile_name=settings["name"],
                    last_goal=(history[-1].get("goal") if history else None),
                )
                console.print(Panel(
                    "\n".join([
                        summary,
                        f"Approval required: {settings['approval_required']}",
                        "Memory-backed context: enabled",
                        "",
                        *benchmark_lines,
                    ]),
                    title="Benchmark Summary",
                    border_style="dark_red",
                ))
                continue
            calls_before  = getattr(agent.llm, "call_count", 0)
            tokens_before = getattr(agent.llm, "token_estimate", 0)
            status_view = LiveStatusView()
            status_view.begin_task(user_input)
            terminal_ui.begin_turn()
            turn_elapsed = "0s"
            terminal_ui.set_status("RUNNING")
            status_view.timeline.set_stream_handler(
                lambda event: _render_activity_event(terminal_ui, event, status_view)
            )
            # FIX 1: console.status() hides the cursor and takes over
            # terminal rendering while active. On long-running tool calls
            # (e.g. an nmap network scan run via asyncio.to_thread), the
            # cursor/render state was not reliably restored once the
            # block exited — the next console.input() prompt still
            # accepted keystrokes underneath, but nothing visibly drew on
            # screen. The try/finally guarantees the cursor is shown and
            # the stream flushed regardless of how the block exits.
            #
            # FIX 2: `_current_task` (module-level, see _sigint_handler
            # above) must point at this specific task while it runs, so a
            # real Ctrl+C can find and cancel it — and must be cleared
            # from the `finally` so a Ctrl+C arriving after this turn
            # finishes (the gap before the next prompt) takes the idle
            # path instead of trying to cancel a task that's already done.
            try:
                # Real agent CLIs keep the user informed with one short status line
                # that updates in place. No spinner, no noisy timeline, no internal
                # logger spam.
                last_rendered = ""
                previous_plan_callback = agent.on_plan

                def _render_status_line() -> None:
                    nonlocal last_rendered
                    rendered = status_view.status_line()
                    if rendered == last_rendered:
                        return
                    last_rendered = rendered
                    try:
                        sys.stdout.write("\r\033[2K")
                        sys.stdout.write(rendered)
                        sys.stdout.write("\r")
                        sys.stdout.flush()
                    except Exception:
                        pass

                def _on_status(msg: str) -> None:
                    if not msg:
                        return
                    status_view.update(msg)
                    _render_status_line()

                def _on_plan(plan: list[dict]) -> None:
                    status_view.update_plan(plan)
                    _render_status_line()

                agent.on_status = _on_status
                agent.on_plan = _on_plan
                noisy_streams: set[str] = set()

                def _on_output(label: str, line: str) -> None:
                    text = line.strip()
                    if not text:
                        return
                    looks_like_html = label == "stdout" and bool(
                        "<" in text
                        or ">" in text
                        or "&quot" in text.lower()
                        or "ifconfig.me" in text.lower()
                        or "need a robust api" in text.lower()
                        or "open sans" in text.lower()
                    )
                    if looks_like_html:
                        message = _format_transient_output_status(label, text, noisy_streams)
                        if message:
                            _on_status(message.replace("receiving output", "receiving response"))
                        return
                    _on_status(f"Terminal {label}: {text[:100]}")

                set_live_hooks(None, None, _on_output)
                _current_task = asyncio.ensure_future(agent.run(user_input))
                response = await _current_task
            except asyncio.CancelledError:
                # Reached when _sigint_handler cancelled _current_task
                # above. The handler already called kill_all_running()
                # before cancelling, so the subprocess is already dead —
                # this branch is just cleanup and messaging.
                console.show_cursor(True)
                console.file.flush()
                console.print("\n[yellow]Interrupted.[/yellow]")
                console.print("[dim]Task state retained for recovery.[/dim]")
                return
            except Exception as e:
                # Without this, any error from agent.run() — a flaky LLM
                # call, a tool bug, a malformed response — was uncaught
                # here and fell through to the outer `except Exception`
                # around the whole while loop, which ends main() entirely.
                # One bad command would silently end the whole session
                # instead of just failing that one turn.
                console.show_cursor(True)
                console.file.flush()
                console.print(f"\n[red]Error: {e}[/red]")
                console.print("[dim]You can try another command.[/dim]")
                continue
            finally:
                _current_task = None
                if "previous_plan_callback" in locals():
                    agent.on_plan = previous_plan_callback
                set_live_hooks(None, None, None)
                turn_elapsed = terminal_ui.turn_elapsed()
                terminal_ui.end_turn()
                # Clear the progress line before printing the final answer.
                try:
                    sys.stdout.write("\r\033[2K\r")
                    sys.stdout.flush()
                except Exception:
                    pass
                console.show_cursor(True)
                console.file.flush()
            calls_used  = getattr(agent.llm, "call_count", 0) - calls_before
            tokens_used = getattr(agent.llm, "token_estimate", 0) - tokens_before
            response = clean_response(response or "No response.")
            if response and response.strip():
                # Clears any transient working indicator before printing the final output.
                try:
                    sys.stdout.write("\r\033[2K\r")
                    sys.stdout.flush()
                except Exception:
                    pass
                console.print()
                console.print(Markdown(response))
            trace = getattr(agent, "_trace", [])
            summary_lines = compose_summary_lines(
                trace=trace,
                calls_used=calls_used,
                tokens_used=tokens_used,
            )
            if summary_lines:
                console.print()
                for line in summary_lines:
                    console.print(f"[dim]{line}[/dim]")
                console.print(f"[dim]Turn: {compose_turn_summary(trace, calls_used, tokens_used)} · {turn_elapsed}[/dim]")
            console.print()
    except Exception as e:
        console.print(f"\n[red bold]ERROR: {str(e)}[/red bold]")
        import traceback
        traceback.print_exc()


def main_entrypoint():
    parser = argparse.ArgumentParser(description="PENZER autonomous terminal agent")
    parser.add_argument("--json", action="store_true", dest="json_mode", help="emit structured JSON events")
    parser.add_argument("task", nargs="?", help="run one task without the interactive prompt")
    args = parser.parse_args()
    try:
        exit_code = asyncio.run(main(task=args.task, json_mode=args.json_mode))
        if exit_code is not None:
            return exit_code
    except KeyboardInterrupt:
        # Reached when Ctrl+C fires while idle (no task running for
        # _sigint_handler to cancel, so it re-raised KeyboardInterrupt
        # directly). That raise happens inside asyncio's own scheduler,
        # not inside any coroutine's stack, so no try/except inside
        # main() can ever catch it — only wrapping asyncio.run() itself,
        # here, can. Without this, Penzer would exit via an unhandled
        # traceback instead of a clean message.
        console.print("\n[dim]Interrupted. Goodbye.[/dim]")


if __name__ == "__main__":
    main_entrypoint()