"""
Legacy Paste Adapter.
Provides fallback / backward-compatible delivery to the currently focused macOS window using
the pasteboard and AppleScript System Events keystrokes.
"""

import subprocess
from bridge.adapters.clipboard import paste_with_clipboard
from typing import Optional

from bridge.adapters.base import TerminalAdapter, is_single_line_input
from bridge.models import Target, DeliveryResult


def _format_applescript_error(e: Exception) -> str:
    """Extracts stderr from CalledProcessError and checks for macOS permission issues."""
    if isinstance(e, subprocess.TimeoutExpired):
        return "macOS automation timed out. Check the destination before resending."
    if isinstance(e, subprocess.CalledProcessError) and e.stderr:
        err_msg = (e.stderr.decode("utf-8", errors="replace") if isinstance(e.stderr, bytes) else e.stderr).strip()
        if "1002" in err_msg or "not allowed to send keystrokes" in err_msg or "-1743" in err_msg:
            return (
                "macOS Accessibility permission required: Allow Terminal/IDE in "
                "System Settings -> Privacy & Security -> Accessibility to send keystrokes to active windows."
            )
        return f"AppleScript error: {err_msg}"
    return str(e) if isinstance(e, RuntimeError) else "macOS automation failed."


class LegacyPasteAdapter(TerminalAdapter):
    """Adapter that pastes into whatever macOS application currently has GUI focus."""

    @property
    def name(self) -> str:
        return "LegacyPasteAdapter"

    def can_handle(self, target: Target) -> bool:
        return target.id in ("focused", "active", "legacy") or target.agent == "legacy"

    def send(self, target: Target, text: str, action: str = "execute") -> DeliveryResult:
        if not text and action not in ("interrupt", "raw_enter"):
            return DeliveryResult(
                success=False,
                target_id=target.id,
                target_name="Focused Application",
                adapter_used=self.name,
                error="Prompt text is empty."
            )

        if action == "interrupt":
            try:
                applescript = 'tell application "System Events" to keystroke "c" using control down'
                subprocess.run(["/usr/bin/osascript", "-e", applescript], check=True, capture_output=True, timeout=3.0)
                return DeliveryResult(
                    success=True,
                    target_id=target.id,
                    target_name="Focused Application",
                    adapter_used=self.name,
                    message="Sent Ctrl+C interrupt to focused application"
                )
            except Exception as e:
                return DeliveryResult(
                    success=False,
                    target_id=target.id,
                    target_name="Focused Application",
                    adapter_used=self.name,
                    error=f"Interrupt failed: {_format_applescript_error(e)}"
                )

        if action == "raw_enter":
            try:
                applescript = 'tell application "System Events" to key code 36'
                subprocess.run(["/usr/bin/osascript", "-e", applescript], check=True, capture_output=True, timeout=3.0)
                return DeliveryResult(
                    success=True,
                    target_id=target.id,
                    target_name="Focused Application",
                    adapter_used=self.name,
                    message="Sent Return (Enter) to focused application"
                )
            except Exception as e:
                return DeliveryResult(
                    success=False,
                    target_id=target.id,
                    target_name="Focused Application",
                    adapter_used=self.name,
                    error=f"Return failed: {_format_applescript_error(e)}"
                )

        if action not in ("paste_and_enter", "execute") and not is_single_line_input(text):
            return DeliveryResult(False, target.id, target.name, self.name,
                                  error="Paste-only mode accepts single-line text.")
        submit = "\n        delay 0.05\n        if not frontmost then error \"Focused application changed\"\n        key code 36" if action in ("paste_and_enter", "execute") else ""
        script = f'''
        tell application "System Events"
            set activeApp to first application process whose frontmost is true
            tell activeApp
                if not frontmost then error "Focused application changed"
                keystroke "v" using command down{submit}
            end tell
        end tell
        return "OK"
        '''
        try:
            outcome = paste_with_clipboard(text, script)
            outcome.check_returncode()
            if outcome.stdout.strip() != "OK":
                raise RuntimeError("Delivery could not be confirmed")
            return DeliveryResult(True, target.id, "Focused Application", self.name,
                                  message="Pasted into currently focused Mac application")
        except (OSError, subprocess.SubprocessError, RuntimeError) as exc:
            return DeliveryResult(False, target.id, "Focused Application", self.name,
                                  error=f"Legacy paste failed: {_format_applescript_error(exc)}")
