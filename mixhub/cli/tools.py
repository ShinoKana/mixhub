#!/usr/bin/env python3
"""`mixhub.cli.tools`: commands delegating to another module's `main` (`hub sync-rules`, `notify`, `doctor`)."""

def run_sync_rules(argv):
    from mixhub.rules.sync import main
    return main(argv)


def run_notify(argv):
    from mixhub.channels.cli import main
    return main(argv)


def run_doctor(argv):
    from mixhub.ops.doctor import main
    return main(argv)


def run_carry(argv):
    from mixhub.move.git_carry import main
    return main(argv)


__all__ = ["run_carry", "run_doctor", "run_notify", "run_sync_rules"]


def run_restart_old(argv):
    """`mixhub restart-old [ID...] [--dry-run] [--json]`: one pass of `mixhub.hub.cli_restart.run_pass`."""
    import json
    import sys

    from mixhub.hub import cli_restart
    from mixhub.hub.hub import Hub

    bad = [a for a in argv if a.startswith("-") and a not in ("--dry-run", "--json")]
    if bad:
        sys.stderr.write("usage: mixhub restart-old [ID...] [--dry-run] [--json]\n")
        return 2
    ids = [a for a in argv if not a.startswith("-")]
    rows = cli_restart.run_pass(Hub(), ids=ids or None, dry_run="--dry-run" in argv)
    if "--json" in argv:
        sys.stdout.write(json.dumps({"ok": True, "sessions": rows}, ensure_ascii=False) + "\n")
    elif not rows:
        sys.stdout.write("every running Claude session is on the installed Claude Code\n")
    else:
        for r in rows:
            ver = f"{r.get('from', '')} -> {r.get('to', '')}" if r.get("from") else ""
            why = f"  ({r['why']})" if r.get("why") else ""
            sys.stdout.write(f"{r['action']:<13} {r['id'][:8]}  {ver:<18} {r.get('title', '')[:40]}{why}\n")
    return 1 if any(r["action"] == "failed" for r in rows) else 0
