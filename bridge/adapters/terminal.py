"""
Apple Terminal Adapter.
Delivers input directly to a specific Terminal.app tab or TTY session.
Supports both background direct execution (with Enter) and non-executing paste.
"""

import re
from bridge.adapters.clipboard import paste_with_clipboard
import subprocess
from bridge.adapters.base import TerminalAdapter, is_single_line_input
from bridge.models import Target, DeliveryResult


def sanitize_tty(tty: str) -> str:
    """Sanitizes TTY device path to alphanumeric and safe path characters."""
    if not tty or not re.fullmatch(r'[a-zA-Z0-9_/.-]+', tty):
        return ""
    return tty


def escape_for_applescript(text: str) -> str:
    """Escapes string characters for safe embedding inside an AppleScript literal."""
    # Strip null bytes and normalize unicode paragraph/line separators
    sanitized = text.replace('\0', '').replace('\u2028', '\n').replace('\u2029', '\n')
    escaped = sanitized.replace('\\', '\\\\').replace('"', '\\"').replace('\r\n', '\n').replace('\r', '\n')
    return escaped


class AppleTerminalAdapter(TerminalAdapter):
    """Adapter for macOS Terminal.app."""

    @property
    def name(self) -> str:
        return "AppleTerminalAdapter"

    def can_handle(self, target: Target) -> bool:
        if target.application == "Terminal" or target.tty.startswith("/dev/tty"):
            return True
        return False

    def send(self, target: Target, text: str, action: str = "execute") -> DeliveryResult:
        if not text and action not in ("interrupt", "raw_enter"):
            return DeliveryResult(
                success=False,
                target_id=target.id,
                target_name=target.name,
                adapter_used=self.name,
                error="Prompt text is empty."
            )

        tty = sanitize_tty(target.tty)
        if not tty:
            return DeliveryResult(False, target.id, target.name, self.name, error="Invalid terminal session.")
        win_idx = int(target.win_idx) if target.win_idx and str(target.win_idx).isdigit() else 0
        tab_idx = int(target.tab_idx) if target.tab_idx and str(target.tab_idx).isdigit() else 0
        tab_finder = f'''
        set foundTab to missing value
        if {win_idx} > 0 and {tab_idx} > 0 then
            try
                set candTab to tab {tab_idx} of window {win_idx}
                if tty of candTab is "{tty}" then
                    set foundTab to candTab
                end if
            end try
        end if
        if foundTab is missing value and "{tty}" is not "" then
            set wCount to count of windows
            repeat with i from 1 to wCount
                try
                    set tCount to count of tabs of window i
                    repeat with j from 1 to tCount
                        try
                            if tty of tab j of window i is "{tty}" then
                                set foundTab to tab j of window i
                                exit repeat
                            end if
                        end try
                    end repeat
                    if foundTab is not missing value then exit repeat
                end try
            end repeat
        end if
        '''

        # Check action mode
        if action == "interrupt":
            action_desc = "Interrupt (Ctrl+C)"
            script = f'''
            tell application "Terminal"
                {tab_finder}
                if foundTab is not missing value then
                    set selected of foundTab to true
                    set w to first window whose tabs contains foundTab
                    set index of w to 1
                    activate
                    if tty of selected tab of front window is not "{tty}" then return "ERROR: Terminal tab changed"
                    tell application "System Events"
                        tell process "Terminal"
                            if not frontmost then return "ERROR: Terminal is no longer focused"
                            keystroke "c" using control down
                        end tell
                    end tell
                    return "OK"
                else
                    return "ERROR: Terminal session not found"
                end if
            end tell
            '''
        elif action == "raw_enter":
            action_desc = "Return (Enter)"
            script = f'''
            tell application "Terminal"
                {tab_finder}
                if foundTab is not missing value then
                    set selected of foundTab to true
                    set w to first window whose tabs contains foundTab
                    set index of w to 1
                    activate
                    if tty of selected tab of front window is not "{tty}" then return "ERROR: Terminal tab changed"
                    tell application "System Events"
                        tell process "Terminal"
                            if not frontmost then return "ERROR: Terminal is no longer focused"
                            key code 36
                        end tell
                    end tell
                    return "OK"
                else
                    return "ERROR: Terminal session not found"
                end if
            end tell
            '''
        elif action in ("paste", "no_enter"):
            # Non-executing paste: put text on clipboard and paste via Cmd+V without sending Return
            action_desc = "Paste (No Enter)"
            if not is_single_line_input(text):
                return DeliveryResult(False, target.id, target.name, self.name,
                                      error="Paste-only mode accepts single-line text.")
            script = f'''
            tell application "Terminal"
                {tab_finder}
                if foundTab is missing value then return "ERROR: Terminal tab not found"
                set selected of foundTab to true
                set targetWindow to first window whose tabs contains foundTab
                set index of targetWindow to 1
                activate
                if tty of selected tab of front window is not "{tty}" then return "ERROR: Terminal tab changed"
                tell application "System Events"
                    tell process "Terminal"
                        if not frontmost then return "ERROR: Terminal is no longer focused"
                        keystroke "v" using command down
                    end tell
                end tell
                return "OK"
            end tell
            '''
        else:
            # Direct background execution with Enter (Default)
            action_desc = "Prompt (Execute)"
            escaped_text = escape_for_applescript(text)

            # Interactive CLI agents (Codex, Claude, OpenCode, Aider, Agy) run in raw mode
            # where `do script` populates the buffer but requires a Return keystroke (key code 36)
            # to submit. Standard shell prompts (zsh, bash) execute immediately on `do script`.
            is_interactive_agent = target.agent in ("codex", "claude", "opencode", "aider", "agy", "python", "node")

            press_enter_snippet = f"""
                    delay 0.05
                    set selected of foundTab to true
                    set w to first window whose tabs contains foundTab
                    set index of w to 1
                    activate
                    if tty of selected tab of front window is not "{tty}" then return "ERROR: Terminal tab changed"
                    tell application "System Events"
                        tell process "Terminal"
                            if not frontmost then return "ERROR: Terminal is no longer focused"
                            key code 36
                        end tell
                    end tell""" if is_interactive_agent else ""

            script = f'''
            tell application "Terminal"
                {tab_finder}
                if foundTab is not missing value then
                    do script "{escaped_text}" in foundTab{press_enter_snippet}
                    return "OK"
                else
                    return "ERROR: Terminal tab or session not found"
                end if
            end tell
            '''

        try:
            if action in ("paste", "no_enter"):
                res = paste_with_clipboard(text, script)
            else:
                res = subprocess.run(["/usr/bin/osascript", "-"], input=script,
                                     capture_output=True, text=True, timeout=5)

            stdout = res.stdout.strip()

            if res.returncode == 0 and stdout == "OK":
                return DeliveryResult(
                    success=True,
                    target_id=target.id,
                    target_name=target.name,
                    adapter_used=self.name,
                    message=f"Delivered to {target.name} ({target.tty or 'tab'})"
                )
            else:
                err_msg = stdout if stdout.startswith("ERROR:") else "Terminal automation failed. Check macOS permissions."
                return DeliveryResult(
                    success=False,
                    target_id=target.id,
                    target_name=target.name,
                    adapter_used=self.name,
                    error=err_msg
                )

        except subprocess.TimeoutExpired:
            return DeliveryResult(
                success=False,
                target_id=target.id,
                target_name=target.name,
                adapter_used=self.name,
                error="AppleScript timed out while sending prompt."
            )
        except Exception:
            return DeliveryResult(
                success=False,
                target_id=target.id,
                target_name=target.name,
                adapter_used=self.name,
                error="Terminal automation failed."
            )

    def get_history(self, target: Target, lines: int = 50) -> str:
        """Retrieves recent terminal output history from the target tab."""
        tty = sanitize_tty(target.tty)
        if not tty:
            return ""
        win_idx = int(target.win_idx) if target.win_idx and str(target.win_idx).isdigit() else 0
        tab_idx = int(target.tab_idx) if target.tab_idx and str(target.tab_idx).isdigit() else 0
        tab_finder = f'''
        set foundTab to missing value
        if {win_idx} > 0 and {tab_idx} > 0 then
            try
                set candTab to tab {tab_idx} of window {win_idx}
                if tty of candTab is "{tty}" then
                    set foundTab to candTab
                end if
            end try
        end if
        if foundTab is missing value and "{tty}" is not "" then
            set wCount to count of windows
            repeat with i from 1 to wCount
                try
                    set tCount to count of tabs of window i
                    repeat with j from 1 to tCount
                        try
                            if tty of tab j of window i is "{tty}" then
                                set foundTab to tab j of window i
                                exit repeat
                            end if
                        end try
                    end repeat
                    if foundTab is not missing value then exit repeat
                end try
            end repeat
        end if
        '''
        script = f'''
        tell application "Terminal"
            {tab_finder}
            if foundTab is not missing value then
                set outputText to history of foundTab
                if length of outputText > 100000 then set outputText to text -100000 thru -1 of outputText
                return outputText
            else
                return ""
            end if
        end tell
        '''
        try:
            res = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=3.0)
            if res.returncode == 0 and res.stdout:
                raw_lines = res.stdout.splitlines()
                while raw_lines and not raw_lines[-1].strip():
                    raw_lines.pop()
                return "\n".join(raw_lines[-lines:])
        except Exception:
            pass
        return ""

