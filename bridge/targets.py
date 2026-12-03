"""
Target Manager for Prompt Bridge.
Manages target registration, dynamic resolution, static alias mapping, and status queries.
"""

import os
from dataclasses import replace
from typing import List, Optional, Dict, Any

from bridge.models import Target
from bridge.discovery import SessionDiscovery
from bridge.config import Config


def _create_focused_target() -> Target:
    return Target(
        id="focused",
        name="Focused Mac Application",
        display_name="Focused Application (Active Window)",
        agent="legacy",
        agent_name="Focused App",
        cwd="",
        folder="",
        tty="",
        application="Active Window",
        status="available",
        is_busy=False,
        adapter="LegacyPasteAdapter"
    )


class TargetManager:
    """Manages active terminal targets and resolves logical target names."""

    def __init__(self, discovery: SessionDiscovery, config: Config):
        self.discovery = discovery
        self.config = config

    def get_targets(self, force_refresh: bool = False) -> List[Target]:
        """Returns the full list of available targets including dynamic sessions and fallback."""
        discovered = self.discovery.get_active_targets(force_refresh=force_refresh)
        targets: List[Target] = []

        # 1. Apply any configured static alias rules to discovered targets
        for discovered_target in discovered:
            target = replace(discovered_target, metadata=dict(discovered_target.metadata))
            # Check if any static alias maps to this target (by cwd, tty, or folder)
            for alias_id, alias_cfg in self.config.static_targets.items():
                if self._matches_alias(target, alias_cfg):
                    if isinstance(alias_cfg.get("name"), str):
                        target.name = alias_cfg["name"]
                        target.display_name = f"{alias_cfg['name']} [{target.metadata.get('tty_short', '')}]"
                    target.metadata["alias_id"] = alias_id
            targets.append(target)

        # 2. Add Focused Application fallback if enabled
        if self.config.enable_legacy_paste:
            targets.append(_create_focused_target())

        return targets

    def resolve(self, target_id_or_alias: str) -> Optional[Target]:
        """
        Resolves a logical target ID, alias, TTY, or 'auto'/'focused' to an active Target.
        Uses warm cache first to avoid blocking prompt delivery.
        """
        if not target_id_or_alias or target_id_or_alias == "auto":
            return self._resolve_auto()

        if target_id_or_alias in ("focused", "active", "legacy"):
            return _create_focused_target() if self.config.enable_legacy_paste else None

        # 1. Try warm cached targets first (0ms latency)
        target = self._find_target(self.get_targets(force_refresh=False), target_id_or_alias)
        if target:
            return target

        # 2. Cold-start fallback: refresh once if not in cache
        return self._find_target(self.get_targets(force_refresh=True), target_id_or_alias)

    def _find_target(self, targets: List[Target], query: str) -> Optional[Target]:
        # 1. Exact ID match
        for t in targets:
            if t.id == query:
                return t

        if query.startswith("session-"):
            return None

        alias = self.config.get_static_target(query)
        if alias is not None:
            matches = [target for target in targets if self._matches_alias(target, alias)]
            return min(matches, key=lambda target: target.is_busy, default=None)

        # TTY match (e.g. "/dev/ttys001" or "ttys001")
        clean_tty = query if query.startswith("/dev/") else f"/dev/{query}"
        for t in targets:
            if t.tty == clean_tty or t.tty == query:
                return t

        # Folder or name match (prefer non-busy if multiple sessions match)
        lower_query = query.lower()
        candidates = [t for t in targets if t.folder.lower() == lower_query or t.name.lower() == lower_query]
        if candidates:
            idle_candidate = next((c for c in candidates if not c.is_busy), None)
            return idle_candidate or candidates[0]

        return None

    @staticmethod
    def _matches_alias(target: Target, alias: Dict[str, Any]) -> bool:
        fields = {"tty": target.tty, "cwd": target.cwd, "folder": target.folder, "agent": target.agent}
        rules = {key: value for key, value in alias.items() if key in fields}
        if not rules or any(not isinstance(value, str) or not value for value in rules.values()):
            return False
        if "cwd" in rules:
            rules["cwd"] = os.path.abspath(os.path.expanduser(rules["cwd"]))
        if "agent" in rules:
            rules["agent"] = rules["agent"].lower()
        return all(fields[key] == value for key, value in rules.items())

    def _resolve_auto(self) -> Optional[Target]:
        """Picks the most relevant active target automatically using warm cache."""
        targets = self.get_targets(force_refresh=False)
        if not targets:
            targets = self.get_targets(force_refresh=True)
        return self.pick_auto(targets)

    @staticmethod
    def pick_auto(targets: List[Target]) -> Optional[Target]:
        candidates = [target for target in targets if target.id != "focused"]
        if not candidates:
            return None

        def priority(target: Target):
            if target.agent in ("claude", "codex", "opencode", "aider", "agy"):
                rank = 0
            elif target.agent in ("python", "node"):
                rank = 1
            else:
                rank = 2
            return rank, target.is_busy

        return min(candidates, key=priority)
