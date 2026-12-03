"""
Domain models for Prompt Bridge.
"""

from dataclasses import dataclass, field, asdict
from typing import Optional, List, Dict, Any


@dataclass
class Target:
    """Represents a logical or discovered terminal agent target."""
    id: str
    name: str
    display_name: str
    agent: str  # e.g., "claude", "codex", "opencode", "agy", "shell", "legacy"
    agent_name: str  # e.g., "Claude Code", "Codex", "Zsh Shell"
    cwd: str = ""
    folder: str = ""
    tty: str = ""
    application: str = "Terminal"  # "Terminal", "iTerm", "Active Window"
    status: str = "available"  # "available", "ready", "busy", "offline"
    is_busy: bool = False
    pid: Optional[int] = None
    cmd: str = ""
    win_idx: Optional[int] = None
    tab_idx: Optional[int] = None
    adapter: str = "auto"
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_client_dict(self) -> Dict[str, Any]:
        data = self.to_dict()
        data.pop("cmd")
        data.pop("pid")
        data["metadata"] = {
            key: value for key, value in self.metadata.items()
            if key in ("compact_cwd", "tty_short", "alias_id", "instance_index", "instance_total")
        }
        return data


@dataclass
class SessionInfo:
    """Runtime information about an active terminal session."""
    tty: str
    application: str
    win_idx: Optional[int] = None
    tab_idx: Optional[int] = None
    win_name: str = ""
    selected: bool = False
    busy: bool = False
    procs: List[str] = field(default_factory=list)
    pids: List[int] = field(default_factory=list)
    cwd: str = ""
    foreground_pid: Optional[int] = None
    foreground_cmd: str = ""


@dataclass
class PromptRequest:
    """Incoming prompt delivery request."""
    prompt: str
    target: str = "auto"  # target ID, alias, or "focused"
    action: str = "execute"  # "execute", "paste_and_enter", "paste", "send"
    token: Optional[str] = None


def valid_prompt(request: PromptRequest) -> bool:
    return (
        isinstance(request.prompt, str)
        and len(request.prompt.encode("utf-8", errors="surrogatepass")) <= 64 * 1024
        and not any(0xD800 <= ord(char) <= 0xDFFF for char in request.prompt)
        and isinstance(request.target, str)
        and len(request.target) <= 512
        and request.action in ("execute", "paste_and_enter", "paste", "no_enter", "send", "interrupt", "raw_enter")
        and (bool(request.prompt) or request.action in ("interrupt", "raw_enter"))
    )


@dataclass
class DeliveryResult:
    """Result of prompt delivery."""
    success: bool
    target_id: str
    target_name: str = ""
    adapter_used: str = ""
    message: str = ""
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
