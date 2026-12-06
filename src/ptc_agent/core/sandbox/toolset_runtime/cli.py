"""``converge`` and ``status``, each printing one JSON line the server reads."""

from __future__ import annotations

import argparse
import json
import sys

from . import converge, units


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="toolset_runtime")
    commands = parser.add_subparsers(dest="command", required=True)
    converge_command = commands.add_parser("converge")
    converge_command.add_argument(
        "--strict", action="store_true", help="exit 1 when any unit failed or the table was refused"
    )
    status_command = commands.add_parser("status")
    for command in (converge_command, status_command):
        command.add_argument("--root", default=units.DEFAULT_ROOT)
        command.add_argument("--units", default=None, help="a table other than the shipped one")
        # DALTON-HOOK(browser-kill-switch): allow omitting browser units when features.browser is off.
        command.add_argument(
            "--exclude", action="append", default=[], metavar="NAME", help="omit a unit by name"
        )
    args = parser.parse_args(argv)
    try:
        table = units.load(args.units)
        if args.exclude:  # DALTON-HOOK(browser-kill-switch): validate active subset is non-empty
            units.without(table, args.exclude)
    except units.UnitsError as exc:
        print(f"toolset: {exc}", file=sys.stderr)
        return 2
    if args.command == "status":
        # DALTON-HOOK(browser-kill-switch): pass exclude so status target matches active subset.
        print(json.dumps(converge.status(args.root, table, exclude=args.exclude), sort_keys=True))
        return 0
    # DALTON-HOOK(browser-kill-switch): pass full table + exclude so excluded units stay untouched.
    answer = converge.converge(args.root, table, exclude=args.exclude)
    print(answer.to_json())
    return 1 if args.strict and answer.failed else 0
