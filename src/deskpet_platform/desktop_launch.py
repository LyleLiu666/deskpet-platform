"""Open the desktop target associated with a notification."""
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID


def supports_desktop_launch():
    return sys.platform == "darwin" or os.name == "nt"


def _codex_session_url(session):
    try:
        thread = UUID(session)
    except (ValueError, AttributeError, TypeError):
        return None
    return f"codex://threads/{thread}" if str(thread) == session else None


MAC_CLIENTS = {
    "antigravity": "com.google.antigravity",
    "claude_code": "com.anthropic.claudefordesktop",
    "opencode": "ai.opencode.desktop",
    "workbuddy": "com.workbuddy.workbuddy",
    "workbuddy_ai": "com.workbuddy.workbuddy-ai",
}
MAC_TERMINALS = {
    "Apple_Terminal": "com.apple.Terminal",
    "iTerm.app": "com.googlecode.iterm2",
    "vscode": "com.microsoft.VSCode",
    "ghostty": "com.mitchellh.ghostty",
    "WezTerm": "com.github.wez.wezterm",
}


def terminal_host(source):
    """Capture the hook's host before the standalone receiver handles the click."""
    if sys.platform != "darwin":
        return None
    bundle = os.environ.get("__CFBundleIdentifier")
    if bundle == MAC_CLIENTS[source]:
        return None
    if bundle in MAC_TERMINALS.values():
        return bundle
    return MAC_TERMINALS.get(os.environ.get("TERM_PROGRAM"))


def _legacy_workbuddy_client(session):
    # Both editions used the same source before hooks recorded the launch host.
    from .workbuddy_feedback import EDITIONS

    if not isinstance(session, str) or Path(session).name != session:
        return None
    matches = [edition for edition, folder in EDITIONS.items()
               if any(path.stem == session for path in (Path.home() / folder / "projects").glob("*/*.jsonl"))]
    return matches[0] if len(matches) == 1 else None


def notification_launch_args(source, session, category, launch_host=None):
    if not supports_desktop_launch():
        return None
    if source == "codex":
        url = _codex_session_url(session)
        return (url,) if url else None
    if sys.platform == "darwin":
        if category == "response" and source in ("claude_code", "opencode") and launch_host in MAC_TERMINALS.values():
            return ("-b", launch_host)
        if category == "response" or source == "antigravity":
            client = source
            if source == "workbuddy":
                client = launch_host or _legacy_workbuddy_client(session)
                if client not in ("workbuddy", "workbuddy_ai"):
                    return None
            if client in MAC_CLIENTS:
                return ("-b", MAC_CLIENTS[client])
    return None


def launch_notification(args):
    if sys.platform == "darwin":
        subprocess.run(["/usr/bin/open", *args], check=True, timeout=2,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    elif os.name == "nt":
        os.startfile(args[0])
    else:
        return False
    return True
