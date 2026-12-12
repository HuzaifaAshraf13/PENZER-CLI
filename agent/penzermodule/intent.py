"""Small deterministic intent checks for the agent's tool-execution boundary."""

import re


_SMALL_TALK = re.compile(
    r"^(?:hi|hello|hey|hiya|howdy|good morning|good afternoon|good evening|"
    r"thanks|thank you|thx|ty|ok|okay|got it|understood|cool|great|"
    r"nice|sounds good|all right|alright)[.! ]*$",
    re.IGNORECASE,
)
_CONTINUATION = re.compile(
    r"^\s*(?:please\s+)?(?:continue|resume(?:\s+where we left off)?|pick up where we left off|"
    r"keep going)(?:\s+(?:the\s+)?(?:previous|last|current|interrupted|"
    r"ongoing)?\s*(?:task|work|it))?[.! ]*$",
    re.IGNORECASE,
)
_TASK_STATUS_QUERY = re.compile(
    r"\b(?:what (?:were we|was i) working on|what task (?:were we|was i) "
    r"working on|where did we leave off|what was the (?:last|previous) task|"
    r"what (?:did we|was i) last work on|"
    r"what (?:is|was) the status of (?:the )?(?:previous|last|current) task)\b",
    re.IGNORECASE,
)
_HISTORY_QUERY = re.compile(
    r"\b(?:what did we (?:discuss|talk about|do)|what were we (?:doing|"
    r"discussing)|summari[sz]e (?:our|the) (?:conversation|discussion)|"
    r"what do you remember|recall (?:our|the|what))\b",
    re.IGNORECASE,
)
_ACTION_VERBS = (
    r"scan|search|browse|look up|find|inspect|read|list|run|execute|test|"
    r"install|create|write|edit|fix|change|update|delete|remove|move|rename|"
    r"build|compile|debug|diagnose|verify|check|open|download|analy[sz]e|"
    r"implement|integrate|refactor|migrate|deploy"
)
_ACTION_REQUEST = re.compile(
    rf"^\s*(?:(?:task|request)\s*:\s*)?(?:(?:please|also|now|then|next)\s+)?(?:"
    rf"(?:can|could|would)\s+you\s+(?:please\s+)?(?:{_ACTION_VERBS})\b|"
    rf"(?:{_ACTION_VERBS})\b|"
    r"use\s+(?:the\s+)?(?:terminal|browser|file_editor|memory)\s+(?:tool\s+)?(?:to\s+)?|"
    rf"(?:i need you to|i want you to|help me)\s+(?:{_ACTION_VERBS})\b)",
    re.IGNORECASE,
)
_LIVE_INFORMATION_REQUEST = re.compile(
    r"\b(?:latest|current|today|right now|online|on the web|web search|"
    r"news|sources?|citations?)\b",
    re.IGNORECASE,
)


def is_small_talk(text: str) -> bool:
    return bool(_SMALL_TALK.fullmatch((text or "").strip()))


def is_continuation_request(text: str) -> bool:
    return bool(_CONTINUATION.fullmatch(text or ""))


def is_task_status_query(text: str) -> bool:
    return bool(_TASK_STATUS_QUERY.search(text or ""))


def allows_tool_execution(text: str) -> bool:
    """Allow tools only for an explicit action or a request for live information."""
    normalized = (text or "").strip()
    if not normalized or is_small_talk(normalized) or _HISTORY_QUERY.search(normalized):
        return False
    if _ACTION_REQUEST.search(normalized):
        return True
    if re.search(r"\b(?:what is|what's|find|check)\s+(?:my\s+)?(?:public\s+)?ip\b", normalized, re.I):
        return True
    return bool(_LIVE_INFORMATION_REQUEST.search(normalized))
