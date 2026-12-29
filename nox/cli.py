from __future__ import annotations

import logging
import sys
from pathlib import Path

from rich.console import Console
from rich.text import Text

from . import __version__
from . import package as package_manager
from .constants import (
    INFO_FILENAME, LIBRARY_METADATA_FILENAME, MODULE_SCOPE, SOURCE_GLOB,
    STYLE_ACCENT, STYLE_ERROR, STYLE_SUCCESS,
)
from .debug import configure_debug
from .errors import NoxRuntimeError, NoxSyntaxError
from .formatter import format_targets
from .interpreter import Interpreter
from .lexer import Lexer
from .parser import Parser
from .static_analysis import undefined_names
from .tls import update_ca_bundle

LIBRARY_NAME_HELP = "Library name"
_ERR_MARKER = ">"
_logger = logging.getLogger("nox.cli")


def _message(message: str, style: str = "cyan") -> None:
    console.print(Text(message, style=style))


def _field(label: str, value: str) -> None:
    text = Text(f"{label}: ", style="bold")
    text.append(value, style="cyan")
    console.print(text)


def _show_version() -> None:
    import platform

    version = Text("Nox version: ")
    version.append(f"v{_read_version_from_info_cfg()}", style=STYLE_ACCENT)
    console.print(version)
    platform_text = Text("Platform: ")
    platform_text.append(f"{platform.system()} {platform.machine()}", style="cyan")
    console.print(platform_text)


def _confirm_operation(message: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        _message("Use --yes to confirm this operation in non-interactive mode.", "yellow")
        return False
    try:
        return input(message + " [y/N] ").strip().lower() in {"y", "yes"}
    except (EOFError, KeyboardInterrupt):
        return False


def _manage_command(args) -> int:
    try:
        if args.command == "init":
            from .project_init import initialize_project

            for path in initialize_project(Path(args.directory), args.name):
                _message(f"Created {path}", "green")
            return 0
        if args.command == "upgrade":
            from .file_associations import _standalone_executable
            from .self_update import apply_release, find_release

            if not args.check and _standalone_executable() is None:
                raise ValueError("Self-update requires a standalone Nox executable; use --check to check releases")
            release = find_release(args.prerelease)
            if release is None:
                _message("Nox is up to date.", "green")
                return 0
            _field("Available release", release["tag_name"])
            if args.check:
                return 0
            if not _confirm_operation("Install this release?", args.yes):
                _message("Update cancelled.", "yellow")
                return 1
            apply_release(release)
            _message("Update staged. Restart Nox to use the new version.", "green")
            return 0
        if args.command == "uninstall":
            from .file_associations import _standalone_executable
            from .self_uninstall import uninstall

            if _standalone_executable() is None:
                raise ValueError("Uninstall requires a standalone Nox executable")
            if not _confirm_operation("Remove this Nox executable and its registration?", args.yes):
                _message("Uninstall cancelled.", "yellow")
                return 1
            uninstall()
            _message("Nox uninstall requested. Existing projects and libraries were preserved.", "green")
            return 0
    except Exception as exc:  # noqa: BLE001 - report command failures at the CLI boundary.
        _print_error("Error", str(exc))
        return 1
    return 1


def _ensure_utf8() -> None:
    import io
    import os
    import sys

    os.environ["PYTHONIOENCODING"] = "utf-8"

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
                continue
            except (OSError, ValueError, AttributeError) as exc:
                _logger.log(
                    5,
                    "could not reconfigure %s as UTF-8: %s",
                    getattr(stream, "name", "output stream"),
                    exc,
                )
        try:
            if hasattr(stream, "buffer"):
                wrapped = io.TextIOWrapper(
                    stream.buffer, encoding="utf-8", errors="replace"
                )
                if stream is sys.stdout:
                    sys.stdout = wrapped
                else:
                    sys.stderr = wrapped
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            _logger.log(
                5,
                "could not wrap %s as UTF-8: %s",
                getattr(stream, "name", "output stream"),
                exc,
            )


_ensure_utf8()


def _create_console() -> Console:
    import os

    force_ascii = os.getenv("Nox_ASCII", "").lower() in {"1", "true", "yes"}
    if force_ascii:
        return Console(
            legacy_windows=False, force_terminal=True, color_system="standard"
        )

    return Console(legacy_windows=False, force_terminal=True, color_system="truecolor")


console = _create_console()


def _exe_dir() -> Path:
    from .file_associations import _standalone_executable

    executable = _standalone_executable()
    return executable.parent if executable else Path(__file__).resolve().parent.parent


def _read_version_from_info_cfg() -> str:
    candidates = [
        Path(__file__).resolve().parent / INFO_FILENAME,
        _exe_dir() / "nox" / INFO_FILENAME,
        _exe_dir() / INFO_FILENAME,
    ]

    for path in candidates:
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue

        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if "=" in line:
                key, value = line.split("=", 1)
            elif ":" in line:
                key, value = line.split(":", 1)
            else:
                continue
            if key.strip().lower() == "version":
                parsed = value.strip().strip("'\"")
                if parsed:
                    return parsed

    return "unknown"


def _default_bytecode_cache_dir(source_file: Path) -> Path:
    return source_file.parent / "__noxcache__"


def _default_bytecode_path(source_file: Path) -> Path:
    cache_dir = _default_bytecode_cache_dir(source_file)
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir / f"{source_file.stem}.noxc"


def _library_root() -> Path:
    return package_manager.libraries_root()


def _read_library_meta(path: Path) -> dict[str, str]:
    meta: dict[str, str] = {}
    try:
        for raw in (path / LIBRARY_METADATA_FILENAME).read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            meta[key.strip().lower()] = value.strip().strip("'\"")
    except FileNotFoundError:
        pass
    except OSError as exc:
        _logger.debug("Cannot read library metadata from %s: %s", path, exc)
    return meta


def _find_library_command(command: str) -> tuple[Path, dict[str, str]] | None:
    root = _library_root()
    if not root.exists():
        return None
    for library_dir in root.iterdir():
        if not library_dir.is_dir():
            continue
        meta = _read_library_meta(library_dir)
        if meta.get("command") != command:
            continue
        entry = meta.get("entry")
        if not entry:
            raise RuntimeError(
                f"Library '{library_dir.name}' declares a command but no entry"
            )
        entry_path = (library_dir / entry).resolve()
        if not entry_path.is_file() or library_dir.resolve() not in entry_path.parents:
            raise RuntimeError(f"Invalid command entry in library '{library_dir.name}'")
        return entry_path, meta
    return None


def _run_library_command(command: str, command_args: list[str]) -> int | None:
    found = _find_library_command(command)
    if found is None:
        return None
    entry_path, _meta = found
    source = entry_path.read_text(encoding="utf-8")
    run_source(
        source, base_dir=entry_path.parent, current_file=entry_path, argv=command_args
    )
    return 0


def _read_project_config(cwd: Path | None = None) -> dict:
    import tomllib

    path = (cwd or Path.cwd()) / "nox.toml"
    if not path.exists():
        return {}
    with path.open("rb") as stream:
        return tomllib.load(stream)


def run_source(
    source: str,
    base_dir: Path | None = None,
    current_file: Path | None = None,
    argv: list[str] | None = None,
) -> None:
    tokens = Lexer(source).tokenize()
    program = Parser(tokens).parse()

    if current_file is not None and current_file.suffix.lower() == ".nox":
        try:
            from .bytecode import compile_nox_file, is_noxc_current

            compiled_path = _default_bytecode_path(current_file)
            if not is_noxc_current(source, current_file, compiled_path):
                compile_nox_file(source, str(current_file), str(compiled_path))
        except Exception as exc:
            _logger.log(
                5,
                "bytecode cache compile failed for %s: %s",
                current_file,
                exc,
                exc_info=True,
            )

    Interpreter(base_dir=base_dir, current_file=current_file, argv=argv).run(program)


def _indent_width(line: str) -> int:
    width = 0
    for ch in line:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4 - (width % 4)
        else:
            break
    return width


def _repl_continuation_kind(lines: list[str]) -> str | None:
    headers: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if _indent_width(line) != 0:
            continue
        headers.append(stripped)

    if not headers:
        return None

    first = headers[0]
    last = headers[-1]

    if first.startswith("if "):
        if last.startswith("else:"):
            return None
        return "if"

    if first == "try:":
        if last.startswith("finally:"):
            return None
        return "try"

    return None


def _is_repl_continuation(stripped: str, kind: str | None) -> bool:
    if kind == "if":
        return stripped.startswith("else if ") or stripped == "else:"
    if kind == "try":
        return stripped == "except:" or stripped == "finally:"
    return False


def _print_repl_help() -> None:
    _message("REPL commands:", STYLE_ACCENT)
    console.print(Text("  help  Show this help", style="cyan"))
    console.print(Text("  quit  Exit the REPL", style="cyan"))
    console.print(Text("  exit  Exit the REPL", style="cyan"))
    _message("Tips:", STYLE_ACCENT)
    console.print("  Expressions print their result automatically.")
    console.print(
        "  After block bodies, press Enter to continue with else/else if/"
        "except/finally."
    )
    console.print(
        "  Press Enter again to execute the block if there is no continuation."
    )


def _run_repl() -> int:
    _message(f"Nox {__version__}", STYLE_ACCENT)
    _message("Use help for commands, quit or exit to leave.", "dim")

    interpreter = Interpreter(base_dir=Path.cwd(), current_file=Path("<repl>"))
    primary_prompt = ">>> "
    secondary_prompt = "... "
    carry_line: str | None = None

    while True:
        try:
            lines: list[str] = []
            prompt = primary_prompt
            expecting_block = False
            continuation_kind: str | None = None
            waiting_for_continuation = False

            while True:
                if carry_line is not None:
                    line = carry_line
                    carry_line = None
                else:
                    line = input(prompt)
                stripped = line.strip()

                if not lines and stripped in {"quit", "exit"}:
                    return 0
                if not lines and stripped == "help":
                    _print_repl_help()
                    break
                if not lines and stripped == "":
                    break

                if waiting_for_continuation:
                    if stripped == "":
                        break
                    if not _is_repl_continuation(stripped, continuation_kind):
                        carry_line = line
                        break
                    waiting_for_continuation = False
                    expecting_block = False

                if expecting_block and stripped and not line[:1].isspace():
                    line = "    " + line

                if stripped == "":
                    continuation_kind = _repl_continuation_kind(lines)
                    if continuation_kind is not None:
                        waiting_for_continuation = True
                        prompt = secondary_prompt
                        continue
                    break

                lines.append(line)
                prompt = secondary_prompt
                expecting_block = line.rstrip().endswith(":")
                if expecting_block:
                    continue
                if len(lines) == 1:
                    break

            if not lines:
                continue

            tokens = Lexer("\n".join(lines)).tokenize()
            program = Parser(tokens).parse()
            result = interpreter.run_repl(program)
            if result is not None:
                console.print(repr(result))
        except EOFError:
            console.print()
            return 0
        except KeyboardInterrupt:
            console.print()
            continue
        except NoxSyntaxError as exc:
            _print_error("SyntaxError", str(exc))
        except NoxRuntimeError as exc:
            error_name = getattr(exc, "display_name", "RuntimeError")
            _print_error(error_name, str(exc))
        except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
            _print_error("Internal Error", str(exc))


def _resolve_run_target(path: str, cwd: Path | None = None) -> Path:
    base = cwd or Path.cwd()
    target = Path(path)
    if not target.is_absolute():
        target = base / path

    if not target.exists():
        exe = Path(sys.argv[0]).resolve()
        if exe.suffix in (".exe",) or (not exe.suffix and exe.stat().st_mode & 0o111):
            alt = exe.parent / path
        else:
            alt = Path(__file__).resolve().parent.parent / path
        if alt.exists():
            target = alt

    if target.is_dir():
        for name in ("__main__.nox", "main.nox", "app.nox"):
            if (target / name).exists():
                return target / name
        raise RuntimeError("Directory has no __main__.nox, main.nox, or app.nox")

    if not target.exists():
        raise FileNotFoundError(f"No such file or directory: '{path}'")

    return target


def _collect_nox_targets(targets: list[str]) -> list[str]:
    resolved: list[str] = []
    for target in targets:
        path = Path(target)
        if not path.is_absolute():
            path = Path.cwd() / target
        if path.exists():
            if path.is_dir():
                resolved.extend(str(p) for p in sorted(path.glob(SOURCE_GLOB)))
            else:
                resolved.append(str(path))
        else:
            resolved.append(str(path))
    return resolved


def _collect_test_targets(targets: list[str]) -> list[str]:
    resolved: list[str] = []
    for target in targets:
        path = Path(target)
        if not path.is_absolute():
            path = Path.cwd() / target
        if path.exists():
            if path.is_dir():
                resolved.extend(str(p) for p in sorted(path.glob("test_*.nox")))
                resolved.extend(str(p) for p in sorted(path.glob("*_test.nox")))
            else:
                resolved.append(str(path))
        else:
            resolved.append(str(path))
    return resolved


def _format_code_snippet(
    path: str, line: int | None, context: int = 3
) -> tuple[list[tuple[int, str]], int]:
    if line is None:
        return [], 0
    try:
        source = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return [], 0
    lines = source.splitlines()
    if line < 1 or line > len(lines):
        return [], 0
    start = max(line - context - 1, 0)
    end = min(line + context, len(lines))
    snippet = [(idx + 1, lines[idx]) for idx in range(start, end)]
    return snippet, start + 1


def _render_traceback_panel(
    path: str,
    line: int | None,
    scope: str | None,
    lines: list[tuple[int, str]],
    highlight_line: int | None,
) -> None:
    line_text = str(line) if line is not None else "?"

    header = Text()
    header.append("Error", style=STYLE_ERROR)
    header.append(" in ")
    header.append(path, style="yellow")
    header.append(" at line ")
    header.append(line_text, style="magenta")
    if scope and scope != MODULE_SCOPE:
        header.append(" in ")
        header.append(scope, style="green")

    console.print("[bold red]Traceback:[/bold red]")
    indented_header = Text("  ")
    indented_header.append_text(header)
    indented_header.append(":")
    console.print(indented_header)
    if lines:
        for ln, content in lines:
            is_err = ln == highlight_line
            marker = _ERR_MARKER if is_err else " "
            row = Text()
            if is_err:
                row.append(f"    {marker} {ln}", style=STYLE_ERROR)
                row.append(f" {content}", style="bold")
            else:
                row.append(f"    {marker} {ln}", style="dim")
                row.append(f" {content}")
            console.print(row)


def _print_error(title: str, message: str) -> None:
    console.print(f"[bold red]{title}:[/bold red] {message}")


def _print_call_stack(exc: BaseException) -> None:
    stack = getattr(exc, "stack", None) or []
    if len(stack) < 2:
        return
    console.print("Call stack:", style="dim")
    for frame in reversed(stack[:-1]):
        line = frame.line if frame.line is not None else "?"
        console.print(f"  at {frame.name} ({frame.file}:{line})", style="dim")


def _print_exception_chain(exc: BaseException) -> None:
    current = getattr(exc, "original_exception", exc)
    seen = {id(current)}
    while True:
        cause = current.__cause__
        if cause is None and not current.__suppress_context__:
            cause = current.__context__
        if cause is None:
            return
        cause = getattr(cause, "original_exception", cause)
        if id(cause) in seen:
            return
        seen.add(id(cause))
        name = getattr(cause, "display_name", type(cause).__name__)
        console.print(f"Caused by {name}: {cause}", style="dim")
        current = cause


def main(argv: list[str] | None = None) -> int:
    import argparse
    import sys

    from .file_associations import register_standalone_installation

    original_cwd = Path.cwd()

    class NoxArgumentParser(argparse.ArgumentParser):
        def print_help(self, file=None):
            if file is not None and file is not sys.stdout:
                return super().print_help(file)
            import re

            help_text = Text(self.format_help())
            for match in re.finditer(r"(?m)^usage:|^[A-Za-z][ A-Za-z]*:$|--?[A-Za-z][\w-]*", help_text.plain):
                help_text.stylize(STYLE_ACCENT if match[0].endswith(":") else "cyan", match.start(), match.end())
            console.print(help_text, end="", soft_wrap=True)

    parser = NoxArgumentParser(prog="nox", description="Run Nox .nox scripts")
    parser.add_argument(
        "-V", "--version", action="store_true", help="Show Nox version and exit"
    )
    parser.add_argument(
        "--debug", nargs="?", const="core", choices=("core",),
        help="Enable detailed runtime logs",
    )
    subparsers = parser.add_subparsers(dest="command")
    try:
        subparsers.required = False
    except Exception as exc:
        _logger.log(
            5,
            "could not mark argparse subcommands as optional: %s",
            exc,
            exc_info=True,
        )

    run_parser = subparsers.add_parser("run", help="Run a .nox script or folder")
    run_parser.add_argument("file", help="Path to .nox file or folder")
    run_parser.add_argument(
        "--debug",
        nargs="?",
        const="core",
        choices=("core",),
        default=argparse.SUPPRESS,
        help="Enable detailed runtime logs (core)",
    )
    subparsers.add_parser("repl", help="Start the Nox REPL")
    subparsers.add_parser("info", help="Show runtime and library locations")
    clean_parser = subparsers.add_parser("clean", help="Remove Nox bytecode caches")
    clean_parser.add_argument("directory", nargs="?", default=".", help="Project directory")
    clean_parser.add_argument("--dry-run", action="store_true", help="List caches without removing them")
    init_parser = subparsers.add_parser("init", help="Create a minimal Nox project")
    init_parser.add_argument("directory", nargs="?", default=".")
    init_parser.add_argument("--name", help="Project name (defaults to directory name)")
    upgrade_parser = subparsers.add_parser("upgrade", help="Update standalone Nox")
    upgrade_parser.add_argument("--check", action="store_true", help="Check for updates only")
    upgrade_parser.add_argument("--prerelease", action="store_true", help="Include prereleases")
    upgrade_parser.add_argument("-y", "--yes", action="store_true", help="Confirm installation")
    uninstall_parser = subparsers.add_parser("uninstall", help="Remove standalone Nox")
    uninstall_parser.add_argument("-y", "--yes", action="store_true", help="Confirm removal")

    dump_parser = subparsers.add_parser(
        "dump", help="Write readable bytecode instructions to a neighboring .dump file"
    )
    dump_parser.add_argument("file", help="Path to the .noxc file")

    profile_parser = subparsers.add_parser("profile", help="Profile a .nox script")
    profile_parser.add_argument("file", help="Path to the .nox file")

    compile_parser = subparsers.add_parser(
        "compile", help="Compile a .nox file into a .noxc bytecode file"
    )
    compile_parser.add_argument("source", help="Path to the .nox source file")
    compile_parser.add_argument("output", nargs="?", help="Optional output .noxc path")

    fmt_parser = subparsers.add_parser("fmt", help="Format .nox files in place")
    fmt_parser.add_argument(
        "targets",
        nargs="*",
        help=(
            "File or folder paths (if empty, formats all .nox files "
            "in current directory)"
        ),
    )

    format_parser = subparsers.add_parser("format", help="Alias for fmt")
    format_parser.add_argument(
        "targets",
        nargs="*",
        help=(
            "File or folder paths (if empty, formats all .nox files "
            "in current directory)"
        ),
    )

    pkg_parser = subparsers.add_parser("package", aliases=["packages"], help="Manage Nox libraries")
    pkg_sub = pkg_parser.add_subparsers(dest="pkg_command")

    pkg_install = pkg_sub.add_parser("install", help="Install a library from GitHub")
    pkg_install.add_argument("specs", nargs="*", help="repo | user/repo | GitHub URL")

    pkg_sub.add_parser("list", help="List installed libraries")

    pkg_desc = pkg_sub.add_parser("description", help="Show library description")
    pkg_desc.add_argument("name", help=LIBRARY_NAME_HELP)

    pkg_desc_alias = pkg_sub.add_parser("desc", help="Alias for description")
    pkg_desc_alias.add_argument("name", help=LIBRARY_NAME_HELP)

    pkg_remove = pkg_sub.add_parser("remove", help="Remove an installed library")
    pkg_remove.add_argument("name", help=LIBRARY_NAME_HELP)
    pkg_update = pkg_sub.add_parser("update", help="Update installed libraries")
    pkg_update.add_argument("name", help="Library name or all")
    pkg_update.add_argument("--source", help="GitHub owner/repo for a library without a known origin")

    pkg_certs = pkg_sub.add_parser(
        "certs", aliases=["certificates"], help="Manage trusted CA certificates"
    )
    certs_sub = pkg_certs.add_subparsers(dest="certs_command")
    certs_sub.add_parser("update", help="Download and persist the latest CA bundle")

    lint_parser = subparsers.add_parser(
        "lint", help="Check .nox files for errors and warnings"
    )
    lint_parser.add_argument("targets", nargs="*", help="File or folder paths to check")

    test_parser = subparsers.add_parser("test", help="Run tests")
    test_parser.add_argument(
        "targets",
        nargs="*",
        help="Test file or folder paths (if empty, finds tests automatically)",
    )

    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    builtin_commands = {
        "run",
        "package",
        "packages",
        "repl",
        "dump",
        "profile",
        "fmt",
        "format",
        "lint",
        "test",
        "compile",
        "init",
        "upgrade",
        "uninstall",
        "info",
        "clean",
    }
    if (
        raw_argv
        and raw_argv[0] not in builtin_commands
        and not raw_argv[0].startswith("-")
    ):
        try:
            library_result = _run_library_command(raw_argv[0], raw_argv[1:])
            if library_result is not None:
                return library_result
        except NoxSyntaxError as exc:
            _print_error("SyntaxError", str(exc))
            return 2
        except NoxRuntimeError as exc:
            _print_error(getattr(exc, "display_name", "RuntimeError"), str(exc))
            _print_call_stack(exc)
            _print_exception_chain(exc)
            return 3
        except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
            _print_error("RuntimeError", str(exc))
            return 3
        raw_argv = ["run", *raw_argv]
    args = parser.parse_args(raw_argv)
    configure_debug(getattr(args, "debug", None))

    if args.command != "uninstall":
        register_standalone_installation()

    if args.version:
        _show_version()
        return 0

    if args.command in {"init", "upgrade", "uninstall"}:
        return _manage_command(args)

    if args.command in {"info", "clean"}:
        from .runtime_tools import clean_cache, runtime_info

        try:
            if args.command == "info":
                for label, value in runtime_info().items():
                    _field(label, value)
            else:
                caches = clean_cache(Path(args.directory), args.dry_run)
                for cache in caches:
                    _message(f"{'Would remove' if args.dry_run else 'Removed'} {cache}",
                             "yellow" if args.dry_run else "green")
                _message(f"{len(caches)} cache directories {'found' if args.dry_run else 'removed'}.")
            return 0
        except OSError as exc:
            _print_error("Error", str(exc))
            return 1

    if args.command is None:
        return _run_repl()

    if args.command == "dump":
        try:
            file_path = Path(args.file)
            if not file_path.exists():
                raise FileNotFoundError(f"No such file or directory: '{args.file}'")
            from .bytecode import disassemble, load_noxc

            code = load_noxc(file_path)
            dump_path = Path(f"{file_path}.dump")
            dump_path.write_text("\n".join(disassemble(code)) + "\n", encoding="utf-8")
            console.print(Text(f"Bytecode dump saved to {dump_path}", style="green"))
            return 0
        except FileNotFoundError as exc:
            _print_error("Permission Error", str(exc).replace("[Errno 2] ", ""))
            return 3
        except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
            _print_error("RuntimeError", str(exc))
            return 3

    if args.command == "profile":
        try:
            import cProfile
            import pstats
            import time

            source_path = _resolve_run_target(args.file, original_cwd)
            source = source_path.read_text(encoding="utf-8")
            profiler = cProfile.Profile()
            started = time.perf_counter()
            profiler.runcall(
                run_source,
                source,
                source_path.parent,
                source_path,
            )
            elapsed_ms = (time.perf_counter() - started) * 1000
            console.print(Text(f"Elapsed: {elapsed_ms:.3f} ms", style=STYLE_ACCENT))
            stats = pstats.Stats(profiler).sort_stats("cumulative")
            stats.print_stats(15)
            return 0
        except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
            _print_error("RuntimeError", str(exc))
            return 3

    if args.command == "compile":
        try:
            source_path = Path(args.source)
            if not source_path.exists():
                raise FileNotFoundError(f"No such file or directory: '{args.source}'")
            if args.output is None:
                output_path = str(_default_bytecode_path(source_path))
            else:
                output_path = args.output
            from .bytecode import compile_nox_file

            compiled = compile_nox_file(
                source_path.read_text(encoding="utf-8"), str(source_path), output_path
            )
            console.print(
                Text(f"Compiled {source_path} -> {compiled}", style=STYLE_SUCCESS)
            )
            return 0
        except FileNotFoundError as exc:
            _print_error("Permission Error", str(exc).replace("[Errno 2] ", ""))
            return 3
        except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
            _print_error("RuntimeError", str(exc))
            return 3

    if args.command in {"fmt", "format"}:
        try:
            targets = args.targets
            if not targets:
                cwd = Path.cwd()
                targets = [str(p) for p in cwd.glob(SOURCE_GLOB)]
                if not targets:
                    console.print(
                        Text(
                            "No .nox files found in current directory.", style="yellow"
                        )
                    )
                    return 0
            else:
                targets = _collect_nox_targets(targets)
                if not targets:
                    console.print(
                        Text(
                            "No .nox files found for the given path(s).", style="yellow"
                        )
                    )
                    return 0
            summary = format_targets(targets)
            if summary.formatted:
                console.print(
                    Text(
                        f"Formatted {len(summary.formatted)} file(s):",
                        style=STYLE_SUCCESS,
                    )
                )
                for path in summary.formatted:
                    console.print(Text(f"  {path}", style="green"))
            else:
                console.print(Text("All files are already formatted.", style="cyan"))

            if summary.skipped_comments:
                console.print(
                    Text("Skipped files (with comments):", style="bold yellow")
                )
                for path in summary.skipped_comments:
                    console.print(Text(f"  {path}", style="yellow"))
                console.print(
                    Text(
                        "Note: Comment-aware formatting is not supported yet.",
                        style="yellow",
                    )
                )
            return 0
        except NoxSyntaxError as exc:
            _print_error("SyntaxError", str(exc))
            return 2
        except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
            _print_error("RuntimeError", str(exc))
            return 3
    if args.command in {"package", "packages"}:
        try:
            if args.pkg_command == "install":
                specs = args.specs
                if not specs:
                    dependencies = _read_project_config(original_cwd).get(
                        "dependencies", {}
                    )
                    specs = [str(value) for value in dependencies.values()]
                if not specs:
                    _print_error("RuntimeError", "No dependencies found in nox.toml")
                    return 3
                return package_manager.install(specs)
            if args.pkg_command == "list":
                return package_manager.list_packages()
            if args.pkg_command in {"description", "desc"}:
                return package_manager.description(args.name)
            if args.pkg_command == "remove":
                return package_manager.remove(args.name)
            if args.pkg_command == "update":
                return package_manager.update_packages(args.name, args.source)
            if args.pkg_command in {"certs", "certificates"}:
                if args.certs_command != "update":
                    raise RuntimeError("Unknown certificates command")
                bundle = update_ca_bundle()
                _message(f"Trusted CA bundle updated: {bundle}", "green")
                return 0
            raise RuntimeError("Unknown package command")
        except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
            _print_error("RuntimeError", str(exc))
            return 3

    if args.command == "lint":
        try:
            if not args.targets:
                targets = [str(p) for p in Path.cwd().glob(SOURCE_GLOB)]
            else:
                targets = _collect_nox_targets(args.targets)
            if not targets:
                console.print(Text("No .nox files found.", style="yellow"))
                return 0

            errors_found = False
            warnings_found = False
            console.print(Text(f"Linting {len(targets)} file(s)...", style=STYLE_ACCENT))

            for target_path in targets:
                path = Path(target_path)
                if not path.exists():
                    text = Text(f"  {path}: ")
                    text.append("ERROR", style="red")
                    text.append(" File not found")
                    console.print(text)
                    errors_found = True
                    continue

                try:
                    source = path.read_text(encoding="utf-8")
                    tokens = Lexer(source).tokenize()
                    program = Parser(tokens).parse()
                    unresolved = undefined_names(program)
                    text = Text(f"  {path}: ")
                    text.append("OK", style="green")
                    console.print(text)
                    for name, line in unresolved:
                        warning = Text(f"    {path}")
                        if line is not None:
                            warning.append(f":{line}")
                        warning.append(": WARNING", style="yellow")
                        warning.append(f" Possibly undefined name '{name}'")
                        console.print(warning)
                        warnings_found = True
                except NoxSyntaxError as exc:
                    text = Text(f"  {path}: ")
                    text.append("ERROR", style="red")
                    text.append(f" {exc!s}")
                    console.print(text)
                    errors_found = True
                except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
                    text = Text(f"  {path}: ")
                    text.append("ERROR", style="red")
                    text.append(f" {exc!s}")
                    console.print(text)
                    errors_found = True

            if errors_found:
                console.print(Text("Linting completed with errors.", style=STYLE_ERROR))
                return 1
            elif warnings_found:
                console.print(
                    Text("Linting completed with warnings.", style="bold yellow")
                )
                return 0
            else:
                console.print(Text("All files passed linting.", style=STYLE_SUCCESS))
                return 0
        except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
            _print_error("RuntimeError", str(exc))
            return 3

    if args.command == "test":
        try:
            if not args.targets:
                cwd = Path.cwd()
                test_files = list(cwd.glob("test_*.nox")) + list(cwd.glob("*_test.nox"))
                if test_files:
                    targets = [str(p) for p in test_files]
                else:
                    console.print(
                        Text(
                            "No test files found. Looking for test_*.nox or *_test.nox",
                            style="yellow",
                        )
                    )
                    return 0
            else:
                targets = _collect_test_targets(args.targets)
                if not targets:
                    console.print(
                        Text(
                            "No test files found for the given path(s).", style="yellow"
                        )
                    )
                    return 0

            console.print(
                Text(f"Running {len(targets)} test file(s)...", style=STYLE_ACCENT)
            )

            passed = 0
            failed = 0

            for target_path in targets:
                path = Path(target_path)
                if not path.exists():
                    text = Text(f"  {path}: ")
                    text.append("SKIP", style="red")
                    text.append(" File not found")
                    console.print(text)
                    failed += 1
                    continue

                try:
                    console.print(Text(f"  Running {path}...", style="cyan"))
                    source = path.read_text(encoding="utf-8")
                    tokens = Lexer(source).tokenize()
                    program = Parser(tokens).parse()
                    Interpreter(base_dir=path.parent, current_file=path).run(program)
                    text = Text("    ")
                    text.append("PASSED", style="green")
                    console.print(text)
                    passed += 1
                except NoxSyntaxError as exc:
                    text = Text("    ")
                    text.append("FAILED", style="red")
                    text.append(f" SyntaxError: {exc!s}")
                    console.print(text)
                    failed += 1
                except NoxRuntimeError as exc:
                    text = Text("    ")
                    text.append("FAILED", style="red")
                    text.append(f" {exc!s}")
                    console.print(text)
                    failed += 1
                except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
                    text = Text("    ")
                    text.append("FAILED", style="red")
                    text.append(f" {exc!s}")
                    console.print(text)
                    failed += 1

            console.print("")
            if failed == 0:
                console.print(Text(f"All {passed} test(s) passed.", style=STYLE_SUCCESS))
                return 0
            else:
                console.print(
                    Text(f"{passed} passed, {failed} failed.", style=STYLE_ERROR)
                )
                return 1
        except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
            _print_error("RuntimeError", str(exc))
            return 3

    if args.command == "repl":
        return _run_repl()

    file_arg = args.file if args.command == "run" else None
    if file_arg is None:
        _print_error("RuntimeError", "missing script path")
        return 3

    resolved_path: Path | None = None

    try:
        resolved_path = _resolve_run_target(file_arg, original_cwd)
        if resolved_path.suffix.lower() == ".noxc":
            import logging

            from .bytecode import (
                UnsupportedBytecodeError,
                VirtualMachine,
                compile_nox_file,
                is_noxc_current,
                load_noxc,
            )

            logger = logging.getLogger("nox.vm")
            source_path = resolved_path.with_suffix(".nox")
            source = None
            if source_path.is_file():
                source = source_path.read_text(encoding="utf-8")
                if not is_noxc_current(source, source_path, resolved_path):
                    logger.log(
                        5,
                        "compiled file is stale; rebuilding from source=%s",
                        source_path,
                    )
                    try:
                        compile_nox_file(source, str(source_path), str(resolved_path))
                    except NotImplementedError as exc:
                        logger.log(
                            5,
                            "cannot compile source for VM (%s); "
                            "running source with AST",
                            exc,
                        )
                        run_source(
                            source,
                            base_dir=source_path.parent,
                            current_file=source_path,
                        )
                        return 0

            code = load_noxc(resolved_path)
            logger.log(5, "dispatch compiled_file=%s engine=vm", resolved_path)
            runtime = Interpreter(
                base_dir=resolved_path.parent, current_file=resolved_path
            )
            vm = VirtualMachine(
                globals_map=runtime.env.values,
                call_handler=runtime._invoke_callable,
                attribute_handler=runtime._get_vm_attribute,
            )
            try:
                vm.run(code)
            except UnsupportedBytecodeError as exc:
                if source is None:
                    logger.warning(
                        "VM cannot execute compiled file (%s); "
                        "source is unavailable for AST fallback",
                        exc,
                    )
                    raise
                logger.log(
                    5,
                    "VM cannot execute compiled file (%s); running source with AST",
                    exc,
                )
                run_source(
                    source, base_dir=source_path.parent, current_file=source_path
                )
            return 0

        source = resolved_path.read_text(encoding="utf-8")
        run_source(source, base_dir=resolved_path.parent, current_file=resolved_path)
        return 0
    except KeyboardInterrupt:
        return 0
    except NoxSyntaxError as exc:
        source_path = resolved_path if resolved_path is not None else Path(file_arg)
        source = source_path.read_text(encoding="utf-8")
        err_line = exc.line
        snippet, _ = _format_code_snippet(str(source_path), err_line, context=3)
        _render_traceback_panel(str(source_path), err_line, None, snippet, err_line)
        console.print()
        _print_error("SyntaxError", str(exc))
        return 2
    except NoxRuntimeError as exc:
        err_scope: str | None = None
        if exc.stack:
            top = exc.stack[-1]
            err_line = top.line if top.line is not None else exc.line
            err_file = top.file or (
                str(resolved_path) if resolved_path is not None else file_arg
            )
            err_scope = top.name
        else:
            err_line = exc.line
            err_file = str(resolved_path) if resolved_path is not None else file_arg

        if err_file:
            snippet, _ = _format_code_snippet(err_file, err_line, context=3)
            _render_traceback_panel(err_file, err_line, err_scope, snippet, err_line)
            console.print()

        error_name = getattr(exc, "display_name", "RuntimeError")
        _print_error(error_name, str(exc))
        _print_call_stack(exc)
        _print_exception_chain(exc)
        return 3
    except FileNotFoundError as exc:
        msg = str(exc)
        import re

        msg = re.sub(r"^\[Errno \d+\]\s*", "", msg)
        error_file = (
            str(resolved_path)
            if resolved_path is not None
            else str(file_arg or MODULE_SCOPE)
        )
        _render_traceback_panel(error_file, None, None, [], None)
        console.print()
        _print_error("FileNotFoundError", msg)
        return 3
    except Exception as exc:  # noqa: BLE001 - CLI reports unexpected failures at the command boundary
        error_file = (
            str(resolved_path)
            if resolved_path is not None
            else str(file_arg or MODULE_SCOPE)
        )
        error_line = getattr(exc, "line", None)
        snippet, _ = _format_code_snippet(error_file, error_line, context=3)
        _render_traceback_panel(error_file, error_line, None, snippet, error_line)
        console.print()
        _print_error(getattr(exc, "display_name", type(exc).__name__), str(exc))
        _print_call_stack(exc)
        _print_exception_chain(exc)
        return 3
