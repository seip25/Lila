"""Shared interactive CLI prompt helpers for Lila Framework commands.

Every Lila CLI command can guide developers interactively when invoked from an
interactive terminal (TTY), while staying 100% non-interactive in CI, tests
(``CliRunner``), or whenever ``--yes`` / ``-y`` is passed.
"""

from __future__ import annotations

import getpass
import os
import re
import sys
from typing import Optional, Sequence, Tuple


def _typer():
    try:
        import typer

        return typer
    except Exception:
        return None


def is_interactive(yes: bool = False) -> bool:
    """Return True only when attached to an interactive TTY and not silenced."""
    if yes:
        return False
    if os.environ.get("CI") or os.environ.get("LILA_NON_INTERACTIVE"):
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except Exception:
        return False


def _echo(message: str, *, fg: Optional[str] = None, bold: bool = False) -> None:
    tp = _typer()
    if tp is not None:
        color = getattr(tp.colors, fg.upper(), None) if fg else None
        tp.secho(message, fg=color, bold=bold)
    else:
        print(message)


def banner(title: str, subtitle: str = "") -> None:
    """Print a clean, compact wizard header."""
    _echo(f"\n✨ {title}", fg="cyan", bold=True)
    if subtitle:
        _echo(f"   {subtitle}", fg="white")
    _echo("")


def ask_text(label: str, default: str = "", *, required: bool = False) -> str:
    """Prompt for a text value with optional default."""
    tp = _typer()
    while True:
        if tp is not None:
            raw = tp.prompt(label, default=default, show_default=bool(default))
        else:
            suffix = f" [{default}]" if default else ""
            raw = input(f"{label}{suffix}: ").strip() or default
        val = str(raw).strip()
        if val or not required:
            return val
        _echo("  ⚠️ This field is required.", fg="yellow")


def ask_int(
    label: str,
    default: int,
    *,
    min_value: Optional[int] = None,
    max_value: Optional[int] = None,
) -> int:
    """Prompt for an integer with optional bounds."""
    while True:
        raw = ask_text(label, default=str(default))
        try:
            value = int(raw)
        except ValueError:
            _echo("  ⚠️ Please enter a valid integer.", fg="yellow")
            continue
        if min_value is not None and value < min_value:
            _echo(f"  ⚠️ Value must be >= {min_value}.", fg="yellow")
            continue
        if max_value is not None and value > max_value:
            _echo(f"  ⚠️ Value must be <= {max_value}.", fg="yellow")
            continue
        return value


def ask_confirm(label: str, default: bool = True) -> bool:
    """Prompt for a yes/no confirmation."""
    tp = _typer()
    if tp is not None:
        return bool(tp.confirm(label, default=default))
    hint = "Y/n" if default else "y/N"
    raw = input(f"{label} [{hint}]: ").strip().lower()
    if not raw:
        return default
    return raw in ("y", "yes", "s", "si", "sí", "1", "true")


def ask_password(label: str, *, allow_empty: bool = False, confirm: bool = False) -> str:
    """Prompt for a secret without echoing characters."""
    while True:
        value = getpass.getpass(f"{label}: ")
        if not value:
            if allow_empty:
                return ""
            _echo("  ⚠️ Value cannot be empty.", fg="yellow")
            continue
        if confirm:
            again = getpass.getpass("Confirm password: ")
            if value != again:
                _echo("  ⚠️ Passwords do not match. Try again.", fg="yellow")
                continue
        return value


def ask_choice(
    label: str,
    choices: Sequence[Tuple[str, str]],
    default: Optional[str] = None,
) -> str:
    """Display a numbered menu and return the chosen key.

    Accepts the 1-based number, the key string, or Enter for the default.
    """
    if not choices:
        raise ValueError("choices cannot be empty")
    keys = [c[0] for c in choices]
    default_key = default if default in keys else keys[0]
    default_idx = keys.index(default_key) + 1

    _echo(f"{label}:", fg="cyan", bold=True)
    for idx, (key, desc) in enumerate(choices, start=1):
        marker = " (default)" if key == default_key else ""
        _echo(f"  {idx}. {desc}{marker}")

    key_lookup = {k.lower(): k for k in keys}
    while True:
        raw = ask_text("Select option", default=str(default_idx)).strip()
        if raw.isdigit():
            pos = int(raw)
            if 1 <= pos <= len(choices):
                return keys[pos - 1]
        lowered = raw.lower()
        if lowered in key_lookup:
            return key_lookup[lowered]
        _echo(f"  ⚠️ Enter a number between 1 and {len(choices)} (or one of: {', '.join(keys)}).", fg="yellow")


def parse_many(raw: str, keys: Sequence[str]) -> list[str]:
    """``"1,3"``, ``"login dashboard"`` or ``"login/dashboard"`` to keys, in menu order. ``all`` or empty: every key."""
    parts = [p for p in re.split(r"[\s,/+]+", str(raw or "").strip().lower()) if p]
    if not parts or "all" in parts or "todas" in parts:
        return list(keys)
    chosen = set()
    for part in parts:
        if part.isdigit() and 1 <= int(part) <= len(keys):
            chosen.add(keys[int(part) - 1])
        elif part in keys:
            chosen.add(part)
        else:
            raise ValueError(f"'{part}' is not an option. Use: all, {', '.join(keys)}.")
    return [k for k in keys if k in chosen]


def ask_many(label: str, choices: Sequence[Tuple[str, str]]) -> list[str]:
    """Numbered menu where several options can be chosen by number or name. Enter chooses all."""
    keys = [c[0] for c in choices]
    width = max(len(k) for k in keys)
    _echo(f"{label}:", fg="cyan", bold=True)
    for idx, (key, desc) in enumerate(choices, start=1):
        _echo(f"  {idx}. {key.ljust(width)}  {desc}")
    while True:
        try:
            return parse_many(ask_text("Numbers or names, separated by commas", default="all"), keys)
        except ValueError as exc:
            _echo(f"  ⚠️ {exc}", fg="yellow")


def ensure_gitignore_entry(entry: str, root: str = ".") -> bool:
    """Append ``entry`` to ``.gitignore`` if the file exists and lacks it.

    Returns True when the entry was added.
    """
    gi_path = os.path.join(root, ".gitignore")
    if not os.path.isfile(gi_path):
        return False
    try:
        with open(gi_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        lines = {line.strip() for line in content.splitlines()}
        norm = entry.strip()
        if norm in lines or norm.rstrip("/") in lines:
            return False
        prefix = "" if (not content or content.endswith("\n")) else "\n"
        with open(gi_path, "a", encoding="utf-8") as fh:
            fh.write(f"{prefix}{norm}\n")
        return True
    except OSError:
        return False
