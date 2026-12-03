"""
macOS Session Discovery module for Prompt Bridge.
Inspects running terminal sessions, processes, working directories, and active coding agents.
"""

import hashlib
import os
import threading
import re
import time
import subprocess
from typing import List, Dict, Any, Optional, Tuple

from bridge.models import Target, SessionInfo


AGENT_PATTERNS: List[Tuple[str, str, str]] = [
    (r"\bclaude(\.js|\.mjs|\.ts)?\b|@anthropic-ai/claude-code", "Claude Code", "claude"),
    (r"\bcodex\b", "Codex", "codex"),
    (r"\bopencode\b", "OpenCode", "opencode"),
    (r"\baider\b", "Aider", "aider"),
    (r"\bagy\b|\bantigravity\b", "Antigravity", "agy"),
    (r"\bipython3?\b", "IPython", "python"),
    (r"\bpython3?(\.app)?\b", "Python", "python"),
    (r"\bnode\b", "Node", "node"),
    (r"-?zsh\b", "Zsh", "shell"),
    (r"-?bash\b", "Bash", "shell"),
    (r"-?fish\b", "Fish", "shell"),
    (r"-?sh\b", "Shell", "shell"),
]


REDACT_PATTERNS = [
    (r'(?i)(bearer\s+)[a-zA-Z0-9_\-\.]{8,}', r'\1[REDACTED]'),
    (r'(?i)(token[=:\s]+)[a-zA-Z0-9_\-\.]{8,}', r'\1[REDACTED]'),
    (r'(?i)(password[=:\s]+)[^\s]+', r'\1[REDACTED]'),
    (r'(?i)(key[=:\s]+)[a-zA-Z0-9_\-\.]{8,}', r'\1[REDACTED]'),
    (r'(?i)(secret[=:\s]+)[^\s]+', r'\1[REDACTED]'),
    (r'(?i)(ghp_[a-zA-Z0-9]{20,})', r'[REDACTED]'),
    (r'(?i)(sk-[a-zA-Z0-9]{20,})', r'[REDACTED]'),
    (r'(?i)(://[^:\s]+:)[^@\s]+(@)', r'\1[REDACTED]\2'),
]


def redact_sensitive_cmd(cmd: str) -> str:
    """Redacts API keys, passwords, and tokens from process argument lines."""
    if not cmd:
        return ""
    redacted = cmd
    for pattern, repl in REDACT_PATTERNS:
        redacted = re.sub(pattern, repl, redacted)
    return redacted


def classify_command(cmd_line: str) -> Tuple[str, str]:
    """Classifies a command line string into (agent_name, agent_type)."""
    for pattern, name, agent_type in AGENT_PATTERNS:
        if re.search(pattern, cmd_line, re.IGNORECASE):
            return name, agent_type
    return "Terminal Session", "terminal"


def pretty_path(path: str) -> str:
    """Replaces user home directory with ~ for compact display."""
    home = os.path.expanduser("~")
    return ("~" + path[len(home):]) if path and path.startswith(home) else (path or "")


class SessionDiscovery:
    """Discovers active macOS terminal sessions and running coding agents."""

    def __init__(self, cache_ttl: float = 1.5):
        self.cache_ttl = cache_ttl
        self._cache_lock = threading.Lock()
        self._last_discovery_time: float = 0.0
        self._cached_targets: List[Target] = []
        self._cached_sessions: Dict[str, SessionInfo] = {}

    def get_active_targets(self, force_refresh: bool = False) -> List[Target]:
        """Returns a list of active Target instances."""
        with self._cache_lock:
            if not force_refresh and time.monotonic() - self._last_discovery_time < self.cache_ttl:
                return list(self._cached_targets)
            targets, sessions = self._discover()
            self._cached_targets = targets
            self._cached_sessions = sessions
            self._last_discovery_time = time.monotonic()
            return list(targets)

    def get_session_for_tty(self, tty: str) -> Optional[SessionInfo]:
        """Returns runtime session info for a given TTY path."""
        self.get_active_targets()
        return self._cached_sessions.get(tty)

    def _discover(self) -> Tuple[List[Target], Dict[str, SessionInfo]]:
        """Performs full discovery across Terminal.app, iTerm, and OS process tree."""
        terminal_tabs = self._discover_apple_terminal()
        iterm_sessions = self._discover_iterm()
        procs_by_tty = self._discover_processes_by_tty()

        all_ttys = set(terminal_tabs.keys()) | set(iterm_sessions.keys()) | set(procs_by_tty.keys())
        user_ttys = [t for t in all_ttys if t.startswith("/dev/tty") or t.startswith("ttys")]
        normalized_ttys = set()
        for t in user_ttys:
            if not t.startswith("/dev/"):
                normalized_ttys.add(f"/dev/{t}")
            else:
                normalized_ttys.add(t)

        targets: List[Target] = []
        sessions_map: Dict[str, SessionInfo] = {}
        private_ttys = {tty for tty, procs in procs_by_tty.items()
                        if any(proc["pid"] == os.getpid() for proc in procs)}
        for fd in (0, 1, 2):
            if os.isatty(fd):
                private_ttys.add(os.ttyname(fd))

        for tty in sorted(normalized_ttys - private_ttys):
            tab_info = terminal_tabs.get(tty) or iterm_sessions.get(tty) or {}
            procs = procs_by_tty.get(tty, [])
            if not tab_info or not procs:
                continue
            app_name = tab_info["app"]

            # Prefer a recognized interactive agent in the foreground process group.
            foreground = sorted((proc for proc in procs if proc.get("foreground", True)),
                                key=lambda proc: proc["pid"])
            candidates = [(proc, *classify_command(proc["cmd"])) for proc in foreground]
            if not candidates:
                continue
            best_proc, agent_name, agent_type = next(
                (item for item in candidates if item[2] not in ("shell", "terminal")), candidates[0]
            )
            cwd = best_proc.get("cwd", "") or next(
                (proc["cwd"] for proc in foreground if proc.get("cwd")), ""
            )

            folder_name = os.path.basename(cwd) if cwd else ""
            if folder_name == os.environ.get("USER", ""):
                folder_name = "~"

            tty_short = tty.replace("/dev/", "")
            compact_cwd = pretty_path(cwd)

            # Build readable display names
            if compact_cwd:
                name_label = f"{agent_name} — {folder_name or compact_cwd}"
                full_display = f"{agent_name} — {compact_cwd} [{tty_short}]"
            else:
                name_label = f"{agent_name} ({tty_short})"
                full_display = f"{agent_name} [{tty_short}]"

            identity = f"{app_name}:{tty}:{best_proc['pid']}:{best_proc.get('started', '')}:{agent_type}"
            target_id = "session-" + hashlib.sha256(identity.encode()).hexdigest()[:32]

            is_busy = tab_info.get("busy", False)
            status = "busy" if is_busy else "ready"
            win_title = tab_info.get("win_name", "")
            raw_cmd = redact_sensitive_cmd(best_proc["cmd"]) if best_proc else ""
            # Clean cmd for UI
            short_cmd = raw_cmd.split()[0] if raw_cmd else ""
            if "/" in short_cmd:
                short_cmd = os.path.basename(short_cmd)

            sanitized_procs = [redact_sensitive_cmd(p["cmd"]) for p in procs]
            adapter_hint = "AppleTerminalAdapter" if app_name == "Terminal" else "ITermAdapter" if app_name == "iTerm" else "auto"

            target = Target(
                id=target_id,
                name=name_label,
                display_name=full_display,
                agent=agent_type,
                agent_name=agent_name,
                cwd=cwd,
                folder=folder_name,
                tty=tty,
                application=app_name,
                status=status,
                is_busy=is_busy,
                pid=best_proc["pid"] if best_proc else None,
                cmd=raw_cmd,
                win_idx=tab_info.get("win_idx"),
                tab_idx=tab_info.get("tab_idx"),
                adapter=adapter_hint,
                metadata={
                    "process_started": best_proc.get("started"),
                    "tty_short": tty_short,
                    "compact_cwd": compact_cwd,
                    "win_name": win_title,
                    "short_cmd": short_cmd,
                    "procs": sanitized_procs,
                }
            )
            targets.append(target)

            session = SessionInfo(
                tty=tty,
                application=app_name,
                win_idx=tab_info.get("win_idx"),
                tab_idx=tab_info.get("tab_idx"),
                win_name=win_title,
                selected=tab_info.get("selected", False),
                busy=is_busy,
                procs=sanitized_procs,
                pids=[p["pid"] for p in procs],
                cwd=cwd,
                foreground_pid=best_proc["pid"] if best_proc else None,
                foreground_cmd=raw_cmd
            )
            sessions_map[tty] = session

        # Disambiguate targets that share the same base key (agent and folder/cwd)
        group_counts: Dict[str, int] = {}
        for t in targets:
            key = f"{t.agent}:{t.folder or t.cwd or t.metadata.get('compact_cwd', '') or t.name}"
            group_counts[key] = group_counts.get(key, 0) + 1

        group_indices: Dict[str, int] = {}
        for t in targets:
            key = f"{t.agent}:{t.folder or t.cwd or t.metadata.get('compact_cwd', '') or t.name}"
            total = group_counts.get(key, 1)
            if total > 1:
                idx = group_indices.get(key, 0) + 1
                group_indices[key] = idx
                t.metadata["instance_index"] = idx
                t.metadata["instance_total"] = total
                compact = t.metadata.get("compact_cwd", "")
                t_label = t.folder or compact
                t_short = t.metadata.get("tty_short", "")
                t.name = f"{t.agent_name} — {t_label} #{idx}"
                t.display_name = f"{t.agent_name} #{idx} — {compact or t_label} [{t_short}]"

        return targets, sessions_map

    def _discover_apple_terminal(self) -> Dict[str, Dict[str, Any]]:
        """Queries Terminal.app tabs via AppleScript."""
        script = '''
        tell application "System Events"
            set termRunning to (count of (every process whose bundle identifier is "com.apple.Terminal")) > 0
        end tell
        if not termRunning then
            return ""
        end if

        tell application "Terminal"
            set outText to ""
            set wIdx to 1
            repeat with w in every window
                try
                    set tIdx to 1
                    repeat with t in every tab of w
                        set ttyName to tty of t
                        set isSelected to selected of t
                        set isBusy to busy of t
                        set outText to outText & wIdx & "<SEP>" & tIdx & "<SEP>" & ttyName & "<SEP>" & isSelected & "<SEP>" & isBusy & "<END_ROW>"
                        set tIdx to tIdx + 1
                    end repeat
                end try
                set wIdx to wIdx + 1
            end repeat
            return outText
        end tell
        '''
        tabs = {}
        try:
            res = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=2.5)
            if res.returncode == 0 and res.stdout.strip():
                for row in res.stdout.strip().split("<END_ROW>"):
                    if not row.strip():
                        continue
                    parts = row.strip().split("<SEP>")
                    if len(parts) == 5:
                        w_idx, t_idx, tty, sel, busy = parts
                        tabs[tty] = {
                            "app": "Terminal",
                            "win_idx": int(w_idx) if w_idx.isdigit() else 1,
                            "tab_idx": int(t_idx) if t_idx.isdigit() else 1,
                            "tty": tty,
                            "selected": sel.lower() == "true",
                            "busy": busy.lower() == "true",

                        }
        except Exception:
            pass
        return tabs

    def _discover_iterm(self) -> Dict[str, Dict[str, Any]]:
        """Queries iTerm2 sessions if running."""
        script = '''
        tell application "System Events"
            set itermRunning to (count of (every process whose bundle identifier is "com.googlecode.iterm2")) > 0
        end tell
        if not itermRunning then
            return ""
        end if

        tell application "iTerm"
            set outText to ""
            set wIdx to 1
            repeat with w in every window
                set tIdx to 1
                repeat with t in every tab of w
                    set sIdx to 1
                    repeat with s in every session of t
                        set ttyName to tty of s
                        set isAtPrompt to is at shell prompt of s
                        set outText to outText & wIdx & "<SEP>" & tIdx & "<SEP>" & sIdx & "<SEP>" & ttyName & "<SEP>" & (not isAtPrompt) & "<END_ROW>"
                        set sIdx to sIdx + 1
                    end repeat
                    set tIdx to tIdx + 1
                end repeat
                set wIdx to wIdx + 1
            end repeat
            return outText
        end tell
        '''
        sessions = {}
        try:
            res = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=2.5)
            if res.returncode == 0 and res.stdout.strip():
                for row in res.stdout.strip().split("<END_ROW>"):
                    if not row.strip():
                        continue
                    parts = row.strip().split("<SEP>")
                    if len(parts) == 5:
                        w_idx, t_idx, s_idx, tty, busy = parts
                        sessions[tty] = {
                            "app": "iTerm",
                            "win_idx": int(w_idx) if w_idx.isdigit() else 1,
                            "tab_idx": int(t_idx) if t_idx.isdigit() else 1,
                            "sess_idx": int(s_idx) if s_idx.isdigit() else 1,
                            "tty": tty,
                            "busy": busy.lower() == "true",
                        }
        except Exception:
            pass
        return sessions

    def _discover_processes_by_tty(self) -> Dict[str, List[Dict[str, Any]]]:
        """Discovers processes running on all TTYs and their working directories."""
        try:
            res = subprocess.run(
                ["/bin/ps", "-ax", "-o", "pid=,ppid=,tty=,pgid=,tpgid=,lstart=,args="],
                capture_output=True,
                text=True,
                check=True,
                timeout=2.5
            )
            lines = res.stdout.strip().splitlines()
        except Exception:
            return {}

        tty_procs: Dict[str, List[Dict[str, Any]]] = {}
        pids = []
        for line in lines:
            parts = line.strip().split(None, 10)
            if len(parts) == 11:
                try:
                    pid, ppid, tty, cmd = int(parts[0]), int(parts[1]), parts[2], parts[10]
                except ValueError:
                    continue
                if tty.startswith("??"):
                    continue
                tty_path = f"/dev/{tty}" if not tty.startswith("/dev/") else tty
                if tty_path not in tty_procs:
                    tty_procs[tty_path] = []
                tty_procs[tty_path].append({
                    "pid": pid,
                    "ppid": ppid,
                    "started": " ".join(parts[5:10]),
                    "foreground": parts[3] == parts[4],
                    "cmd": cmd
                })
                pids.append(pid)

        if pids:
            try:
                cwds = {}
                for i in range(0, len(pids), 50):
                    batch = pids[i:i+50]
                    pid_arg = ",".join(str(p) for p in batch)
                    lsof_res = subprocess.run(
                        ["/usr/sbin/lsof", "-a", "-d", "cwd", "-p", pid_arg, "-Fn"],
                        capture_output=True,
                        text=True,
                        timeout=2.0
                    )
                    cur_pid = None
                    for l in lsof_res.stdout.splitlines():
                        if l.startswith('p'):
                            try:
                                cur_pid = int(l[1:])
                            except ValueError:
                                cur_pid = None
                        elif l.startswith('n') and cur_pid is not None:
                            cwds[cur_pid] = l[1:]

                for tty_path, procs in tty_procs.items():
                    for p in procs:
                        p["cwd"] = cwds.get(p["pid"], "")
            except Exception:
                pass

        return tty_procs


def session_is_current(target: Target) -> bool:
    started = target.metadata.get("process_started")
    if not started:
        return not target.id.startswith("session-")
    try:
        result = subprocess.run(["/bin/ps", "-p", str(target.pid), "-o", "tty=,pgid=,tpgid=,lstart="],
                                capture_output=True, text=True, timeout=1)
    except (OSError, subprocess.TimeoutExpired):
        return False
    fields = result.stdout.split()
    if len(fields) != 8:
        return False
    tty, group, foreground_group, *timestamp = fields
    return (result.returncode == 0 and target.tty == f"/dev/{tty}"
            and group == foreground_group and " ".join(timestamp) == started)
