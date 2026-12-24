"""Bridges to other MixHub modules: handoff and notification channels."""
from __future__ import annotations


class IntegrationsMixin:
    """Handoff / channels entry points."""

    def handoff(self, body=None):
        from mixhub.handoff.relay import create_handoff
        body = body or {}
        dry = body.get("dry_run", False)
        if not isinstance(dry, bool):
            raise ValueError("dry_run must be boolean")
        sid = str(body.get("id") or body.get("session_id") or "").strip()
        to_tool = str(body.get("to") or body.get("to_tool") or "").strip()
        provider = str(body.get("provider") or "").strip()
        from_tool = str(body.get("from_tool") or body.get("tool") or "").strip()
        target_session_id = str(body.get("target_session_id") or body.get("to_session_id") or "").strip()
        mode = str(body.get("mode") or "auto").strip()
        note = str(body.get("note") or "").strip()
        if not sid or not to_tool:
            raise ValueError("Both id and to (target tool) are required")
        return create_handoff(
            self,
            session_id_or_prefix=sid,
            to_tool=to_tool,
            provider=provider,
            from_tool=from_tool,
            target_session_id=target_session_id,
            mode=mode,
            note=note,
            dry_run=dry,
        )

    def channel_manager(self):
        """Channels configured under this hub's home (`~/.config/mixhub/channels.json` and its older locations)."""
        from mixhub.channels.manager import ChannelManager
        return ChannelManager(home=self.home)
