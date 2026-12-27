"""Interactive terminal shell.

The agent remains responsible for execution and state. This module owns only
input editing and the small amount of presentation state needed by the shell.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.styles import Style
from rich.markup import escape
from rich.table import Table


SLASH_COMMANDS = (
    "/help", "/memory", "/plan", "/clear", "/resume", "/exit", "/quit",
    "/plugins", "/doctor", "/activity", "/drawer", "/checkpoints", "/dashboard",
    "/benchmark", "/profile", "/apikey", "/update", "/state", "/jobs",
    "/tasks", "/pause", "/cancel", "/queue", "/workflow", "/export",
    "/attach", "/logs", "/plugin", "/capabilities", "/knowledge",
)
SUPPORTED_COMMANDS = frozenset(command[1:] for command in SLASH_COMMANDS)


def normalize_command(value: str) -> str:
    """Accept both documented slash commands and legacy bare commands."""
    value = value.strip()
    if value.startswith("/"):
        return value[1:].lstrip()
    return value


def is_supported_command(value: str) -> bool:
    """Return whether the first token maps to a built-in CLI command."""
    normalized = normalize_command(value)
    command = normalized.split(maxsplit=1)[0].lower() if normalized else ""
    return command in SUPPORTED_COMMANDS


class SlashCommandCompleter(Completer):
    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if " " in text or not text.startswith("/"):
            return
        for command in SLASH_COMMANDS:
            if command.startswith(text):
                yield Completion(command, start_position=-len(text))


class InteractiveTerminal:
    """Prompt-toolkit shell with history, multiline editing and status bar."""

    def __init__(self, *, cwd: Path | None = None) -> None:
        root = cwd or Path.cwd()
        history_path = root / "data" / "penzer_history"
        history_path.parent.mkdir(parents=True, exist_ok=True)
        self.status = "IDLE"
        self.turn_started_at: float | None = None
        self.session_id = os.urandom(2).hex()
        self._session = PromptSession(
            history=FileHistory(str(history_path)),
            completer=SlashCommandCompleter(),
            multiline=True,
            key_bindings=self._key_bindings(),
            style=Style.from_dict({
                "prompt": "#b3262e bold",
                "bottom-toolbar": "#8f5a5e",
            }),
        )
        self._session.app.full_screen = os.getenv("PENZER_FULLSCREEN", "0").lower() in {"1", "true", "yes"}
        self._session.app.enable_page_navigation_bindings = True

    def _key_bindings(self) -> KeyBindings:
        bindings = KeyBindings()

        @bindings.add("enter")
        def submit(event) -> None:
            event.current_buffer.validate_and_handle()

        @bindings.add("c-j")
        def newline(event) -> None:
            event.current_buffer.insert_text("\n")

        @bindings.add("escape", "enter")
        def shifted_enter(event) -> None:
            event.current_buffer.insert_text("\n")

        @bindings.add("c-l")
        def redraw(event) -> None:
            event.app.renderer.clear()

        @bindings.add("c-d")
        def exit_on_empty(event) -> None:
            if not event.app.current_buffer.text:
                event.app.exit(exception=EOFError())

        @bindings.add("escape")
        def cancel_input(event) -> None:
            event.app.current_buffer.reset()

        return bindings

    def set_status(self, value: str) -> None:
        self.status = value.upper()

    def begin_turn(self) -> None:
        self.turn_started_at = time.monotonic()
        self.set_status("RUNNING")

    def end_turn(self) -> None:
        self.turn_started_at = None
        self.set_status("IDLE")

    def turn_elapsed(self) -> str:
        if self.turn_started_at is None:
            return "0s"
        return f"{int(time.monotonic() - self.turn_started_at)}s"

    @staticmethod
    def format_event(event: dict) -> str:
        """Format one structured activity event without relying on color."""
        if event.get("event_type") == "terminal":
            return ""
        status = event.get("status", "running")
        symbol = {"running": "◐", "success": "✓", "failed": "×", "warning": "!"}.get(status, "•")
        title = event.get("title") or event.get("event_type", "activity")
        title = title.removesuffix(" activity")
        message = " ".join(str(event.get("message") or "").split())
        if status == "success":
            message = "completed"
        elif status == "failed":
            message = "failed"
        elif status == "warning":
            message = "needs attention"
        if len(message) > 100:
            message = message[:97] + "..."
        return f"{symbol} {title}" + (f" · {message}" if message else "")

    def event_status(self, event: dict) -> str:
        """Map activity outcomes to the compact agent state vocabulary."""
        if event.get("event_type") == "summary" and event.get("status") == "success":
            return "IDLE"
        return {
            "running": "RUNNING",
            "success": "RUNNING",
            "failed": "FAILED",
            "warning": "WAITING",
        }.get(event.get("status", "running"), "RUNNING")

    @staticmethod
    def format_plan(plan: list[dict]) -> str:
        """Render the agent's high-level plan without exposing reasoning."""
        symbols = {"done": "✓", "success": "✓", "running": "◐", "blocked": "×", "pending": "○"}
        lines = ["Planning"]
        for index, step in enumerate(plan, 1):
            status = step.get("status", "pending")
            symbol = symbols.get(status, "○")
            lines.append(f"  {index}. {symbol} {step.get('title', 'Untitled step')}")
        return "\n".join(lines)

    @staticmethod
    def format_jobs(jobs: list[dict]) -> Table | str:
        """Render concise background-job metadata without raw output logs."""
        if not jobs:
            return "No background jobs found."
        table = Table(title="Background Jobs", show_lines=False)
        table.add_column("Job ID", style="cyan", no_wrap=True)
        table.add_column("Status", no_wrap=True)
        table.add_column("Workflow")
        table.add_column("PID", justify="right")
        table.add_column("Command")
        for job in jobs:
            command = " ".join(str(job.get("command") or "").split())
            if len(command) > 72:
                command = command[:69] + "..."
            table.add_row(
                escape(str(job.get("job_id") or "")),
                escape(str(job.get("status") or "unknown")),
                escape(str(job.get("workflow") or "general")),
                escape(str(job.get("pid") or "")),
                escape(command),
            )
        return table

    def toolbar(self) -> str:
        try:
            width = os.get_terminal_size().columns if os.isatty(1) else 80
        except OSError:
            width = 80
        mode = "compact" if width < 90 else "interactive"
        cwd = str(Path.cwd()).replace(str(Path.home()), "~", 1)
        model = os.getenv("LLM_MODEL", "default")
        text = f"{self.status} · {model} · {cwd} · /help"
        return text if len(text) <= width - 2 else text[: max(20, width - 5)] + "..."

    async def get_input(self) -> str:
        return await self._session.prompt_async(
            message=[("class:prompt", "❯ ")],
            bottom_toolbar=self.toolbar,
        )

    def header(self, state: str = "IDLE") -> str:
        self.set_status(state)
        return f"PENZER  ·  session {self.session_id}  ·  {self.status}"