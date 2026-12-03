"""
iTerm2 Adapter.
Delivers input directly to a specific iTerm2 session or TTY without stealing GUI focus.
"""

import subprocess
from bridge.adapters.base import TerminalAdapter, is_single_line_input
from bridge.models import Target, DeliveryResult
from bridge.adapters.terminal import escape_for_applescript, sanitize_tty


class ITermAdapter(TerminalAdapter):
    """Adapter for iTerm2 terminal emulator."""

    @property
    def name(self) -> str:
        return "ITermAdapter"

    def can_handle(self, target: Target) -> bool:
        return target.application == "iTerm"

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

        if action == "interrupt":
            script = f'''
            tell application "iTerm"
                set foundSession to missing value
                repeat with w in windows
                    repeat with t in tabs of w
                        repeat with s in sessions of t
                            if tty of s is "{tty}" then
                                set foundSession to s
                                exit repeat
                            end if
                        end repeat
                        if foundSession is not missing value then exit repeat
                    end repeat
                    if foundSession is not missing value then exit repeat
                end repeat

                if foundSession is not missing value then
                    tell foundSession
                        write text (ASCII character 3) newline false
                    end tell
                    return "OK"
                else
                    return "ERROR: iTerm session not found"
                end if
            end tell
            '''
        elif action == "raw_enter":
            script = f'''
            tell application "iTerm"
                set foundSession to missing value
                repeat with w in windows
                    repeat with t in tabs of w
                        repeat with s in sessions of t
                            if tty of s is "{tty}" then
                                set foundSession to s
                                exit repeat
                            end if
                        end repeat
                        if foundSession is not missing value then exit repeat
                    end repeat
                    if foundSession is not missing value then exit repeat
                end repeat

                if foundSession is not missing value then
                    tell foundSession
                        write text "" newline true
                    end tell
                    return "OK"
                else
                    return "ERROR: iTerm session not found"
                end if
            end tell
            '''
        else:
            if action in ("paste", "no_enter") and not is_single_line_input(text):
                return DeliveryResult(False, target.id, target.name, self.name,
                                      error="Paste-only mode accepts single-line text.")
            escaped_text = escape_for_applescript(text)
            newline_bool = "false" if action in ("paste", "no_enter") else "true"

            script = f'''
            tell application "iTerm"
                set foundSession to missing value
                repeat with w in windows
                    repeat with t in tabs of w
                        repeat with s in sessions of t
                            if tty of s is "{tty}" then
                                set foundSession to s
                                exit repeat
                            end if
                        end repeat
                        if foundSession is not missing value then
                            exit repeat
                        end if
                    end repeat
                    if foundSession is not missing value then
                        exit repeat
                    end if
                end repeat

                if foundSession is not missing value then
                    tell foundSession
                        write text "{escaped_text}" newline {newline_bool}
                    end tell
                    return "OK"
                else
                    return "ERROR: iTerm session not found"
                end if
            end tell
            '''

        try:
            res = subprocess.run(
                ["/usr/bin/osascript", "-"],
                input=script,
                capture_output=True,
                text=True,
                timeout=5.0
            )

            stdout = res.stdout.strip()

            if res.returncode == 0 and stdout == "OK":
                return DeliveryResult(
                    success=True,
                    target_id=target.id,
                    target_name=target.name,
                    adapter_used=self.name,
                    message=f"Delivered directly to iTerm session {target.name} ({target.tty})"
                )
            else:
                err_msg = stdout if stdout.startswith("ERROR:") else "iTerm automation failed. Check macOS permissions."
                return DeliveryResult(
                    success=False,
                    target_id=target.id,
                    target_name=target.name,
                    adapter_used=self.name,
                    error=f"iTerm delivery failed: {err_msg}"
                )

        except subprocess.TimeoutExpired:
            return DeliveryResult(
                success=False,
                target_id=target.id,
                target_name=target.name,
                adapter_used=self.name,
                error="Timed out attempting to send prompt to iTerm2"
            )
        except Exception as e:
            return DeliveryResult(
                success=False,
                target_id=target.id,
                target_name=target.name,
                adapter_used=self.name,
                error=f"ITermAdapter exception: {str(e)}"
            )

    def get_history(self, target: Target, lines: int = 50) -> str:
        """Retrieves recent terminal output history from the iTerm2 session."""
        tty = sanitize_tty(target.tty)
        script = f'''
        tell application "iTerm"
            set foundSession to missing value
            repeat with w in windows
                repeat with t in tabs of w
                    repeat with s in sessions of t
                        if tty of s is "{tty}" then
                            set foundSession to s
                            exit repeat
                        end if
                    end repeat
                    if foundSession is not missing value then exit repeat
                end repeat
                if foundSession is not missing value then exit repeat
            end repeat
            if foundSession is not missing value then
                set outputText to text of foundSession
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

