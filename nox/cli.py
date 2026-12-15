from __future__ import annotations

from pathlib import Path
from typing import Optional

from .lexer import Lexer
from .parser import Parser
from .interpreter import Interpreter
from .errors import NoxSyntaxError, NoxRuntimeError
from . import __version__
from . import package as package_manager
from .formatter import format_targets
from .static_analysis import undefined_names
from .debug import configure_debug
import sys
from rich.console import Console
from rich.text import Text
from rich.table import Table
from rich.panel import Panel
from rich.columns import Columns

_ERR_MARKER = ">"

def _ensure_utf8() -> None:
    import sys
    import io
    import os

    os.environ["PYTHONIOENCODING"] = "utf-8"

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
                continue
            except Exception:
                pass
        try:
            if hasattr(stream, "buffer"):
                wrapped = io.TextIOWrapper(stream.buffer, encoding="utf-8", errors="replace")
                if stream is sys.stdout:
                    sys.stdout = wrapped
                else:
                    sys.stderr = wrapped
        except Exception:
            pass


_ensure_utf8()

def _create_console() -> Console:
    import os

    force_ascii = os.getenv("Nox_ASCII", "").lower() in {"1", "true", "yes"}
    if force_ascii:
        return Console(legacy_windows=True, force_terminal=True, color_system="standard")

    return Console(force_terminal=True, color_system="truecolor")


console = _create_console()

def _exe_dir() -> Path:
    try:
        import __compiled__
        import sys
        return Path(sys.executable).parent
    except ImportError:
        return Path(__file__).resolve().parent.parent


def _read_version_from_info_cfg() -> str:
    candidates = [
        Path(__file__).resolve().parent / "info.cfg",
        _exe_dir() / "nox" / "info.cfg",
        _exe_dir() / "info.cfg",
    ]

    for path in candidates:
        if not path.exists():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue

        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or line.startswith(";"):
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
    exe = Path(sys.argv[0]).resolve()
    if exe.suffix in (".exe",) or (not exe.suffix and exe.stat().st_mode & 0o111):
        return exe.parent / "Libraries"
    return Path(__file__).resolve().parent.parent / "Libraries"


def _read_library_meta(path: Path) -> dict[str, str]:
    meta: dict[str, str] = {}
    try:
        for raw in (path / ".nxinfo").read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            meta[key.strip().lower()] = value.strip().strip("'\"")
    except OSError:
        pass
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
            raise RuntimeError(f"Library '{library_dir.name}' declares a command but no entry")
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
    run_source(source, base_dir=entry_path.parent, current_file=entry_path, argv=command_args)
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
        except Exception:
            pass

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
    console.print("REPL commands:")
    console.print("  help  Show this help")
    console.print("  quit  Exit the REPL")
    console.print("  exit  Exit the REPL")
    console.print("Tips:")
    console.print("  Expressions print their result automatically.")
    console.print("  After block bodies, press Enter to continue with else/else if/except/finally.")
    console.print("  Press Enter again to execute the block if there is no continuation.")


def _run_repl() -> int:
    console.print(f"Nox {__version__}")
    console.print("Use help for commands, quit or exit to leave.")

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
        except Exception as exc:
            _print_error("Internal Error", str(exc))

def _resolve_run_target(path: str, cwd: Optional[Path] = None) -> Path:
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
                resolved.extend(str(p) for p in sorted(path.glob("*.nox")))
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


def _format_code_snippet(path: str, line: int | None, context: int = 3) -> tuple[list[tuple[int, str]], int]:
    if line is None:
        return [], 0
    try:
        source = Path(path).read_text(encoding="utf-8")
    except Exception:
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
    header.append("Error", style="bold red")
    header.append(" in ")
    header.append(path, style="yellow")
    header.append(" at line ")
    header.append(line_text, style="magenta")
    if scope and scope != "<module>":
        header.append(" in ")
        header.append(scope, style="green")

    console.print("[bold red]Traceback:[/bold red]")
    indented_header = Text("  ")
    indented_header.append_text(header)
    indented_header.append(":")
    console.print(indented_header)
    if lines:
        for ln, content in lines:
            is_err = (ln == highlight_line)
            marker = _ERR_MARKER if is_err else " "
            row = Text()
            if is_err:
                row.append(f"    {marker} {ln}", style="bold red")
                row.append(f" {content}", style="bold")
            else:
                row.append(f"    {marker} {ln}", style="dim")
                row.append(f" {content}")
            console.print(row)


def _print_error(title: str, message: str) -> None:
    console.print(f"[bold red]{title}:[/bold red] {message}")


def main(argv: Optional[list[str]] = None) -> int:
    import argparse
    import contextlib
    import io
    import sys

    from .file_associations import register_file_associations_on_first_launch

    register_file_associations_on_first_launch()
    original_cwd = Path.cwd()

    parser = argparse.ArgumentParser(prog="nox", description="Run Nox .nox scripts")
    parser.add_argument("-V", "--version", action="store_true", help="Show Nox version and exit")
    subparsers = parser.add_subparsers(dest="command")
    try:
        subparsers.required = False
    except Exception:
        pass

    run_parser = subparsers.add_parser("run", help="Run a .nox script or folder")
    run_parser.add_argument("file", help="Path to .nox file or folder")
    run_parser.add_argument(
        "--debug",
        nargs="?",
        const="core",
        choices=("core",),
        help="Enable detailed runtime logs (core)",
    )
    subparsers.add_parser("repl", help="Start the Nox REPL")

    dump_parser = subparsers.add_parser("dump", help="Write readable bytecode instructions to a neighboring .dump file")
    dump_parser.add_argument("file", help="Path to the .noxc file")

    profile_parser = subparsers.add_parser("profile", help="Profile a .nox script")
    profile_parser.add_argument("file", help="Path to the .nox file")

    compile_parser = subparsers.add_parser("compile", help="Compile a .nox file into a .noxc bytecode file")
    compile_parser.add_argument("source", help="Path to the .nox source file")
    compile_parser.add_argument("output", nargs="?", help="Optional output .noxc path")

    fmt_parser = subparsers.add_parser("fmt", help="Format .nox files in place")
    fmt_parser.add_argument("targets", nargs="*", help="File or folder paths (if empty, formats all .nox files in current directory)")

    format_parser = subparsers.add_parser("format", help="Alias for fmt")
    format_parser.add_argument("targets", nargs="*", help="File or folder paths (if empty, formats all .nox files in current directory)")

    pkg_parser = subparsers.add_parser("package", help="Manage Nox libraries")
    pkg_sub = pkg_parser.add_subparsers(dest="pkg_command")

    pkg_install = pkg_sub.add_parser("install", help="Install a library from GitHub")
    pkg_install.add_argument("specs", nargs="*", help="repo | user/repo | GitHub URL")

    pkg_sub.add_parser("list", help="List installed libraries")

    pkg_desc = pkg_sub.add_parser("description", help="Show library description")
    pkg_desc.add_argument("name", help="Library name")

    pkg_desc_alias = pkg_sub.add_parser("desc", help="Alias for description")
    pkg_desc_alias.add_argument("name", help="Library name")

    pkg_remove = pkg_sub.add_parser("remove", help="Remove an installed library")
    pkg_remove.add_argument("name", help="Library name")

    lint_parser = subparsers.add_parser("lint", help="Check .nox files for errors and warnings")
    lint_parser.add_argument("targets", nargs="*", help="File or folder paths to check")

    test_parser = subparsers.add_parser("test", help="Run tests")
    test_parser.add_argument("targets", nargs="*", help="Test file or folder paths (if empty, finds tests automatically)")

    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    builtin_commands = {"run", "package", "repl", "dump", "profile", "fmt", "format", "lint", "test", "compile"}
    if raw_argv and raw_argv[0] not in builtin_commands and not raw_argv[0].startswith("-"):
        try:
            library_result = _run_library_command(raw_argv[0], raw_argv[1:])
            if library_result is not None:
                return library_result
        except NoxSyntaxError as exc:
            _print_error("SyntaxError", str(exc))
            return 2
        except NoxRuntimeError as exc:
            _print_error(getattr(exc, "display_name", "RuntimeError"), str(exc))
            return 3
        except Exception as exc:
            _print_error("RuntimeError", str(exc))
            return 3
        raw_argv = ["run", *raw_argv]
    args = parser.parse_args(raw_argv)
    configure_debug(getattr(args, "debug", None))

    if args.version:
        version_text = Text("Nox version: ")
        version_text.append(f"v{_read_version_from_info_cfg()}", style="bold cyan")
        console.print(version_text)
        return 0

    if args.command is None:
        return _run_repl()

    if args.command == "dump":
        try:
            file_path = Path(args.file)
            if not file_path.exists():
                raise FileNotFoundError(f"No such file or directory: '{args.file}'")
            from .bytecode import load_noxc, disassemble
            code = load_noxc(file_path)
            dump_path = Path(f"{file_path}.dump")
            dump_path.write_text("\n".join(disassemble(code)) + "\n", encoding="utf-8")
            console.print(Text(f"Bytecode dump saved to {dump_path}", style="green"))
            return 0
        except FileNotFoundError as exc:
            _print_error("Permission Error", str(exc).replace("[Errno 2] ", ""))
            return 3
        except Exception as exc:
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
            console.print(Text(f"Elapsed: {elapsed_ms:.3f} ms", style="bold cyan"))
            stats = pstats.Stats(profiler).sort_stats("cumulative")
            stats.print_stats(15)
            return 0
        except Exception as exc:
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
            compiled = compile_nox_file(source_path.read_text(encoding="utf-8"), str(source_path), output_path)
            console.print(Text(f"Compiled {source_path} -> {compiled}", style="bold green"))
            return 0
        except FileNotFoundError as exc:
            _print_error("Permission Error", str(exc).replace("[Errno 2] ", ""))
            return 3
        except Exception as exc:
            _print_error("RuntimeError", str(exc))
            return 3

    if args.command in {"fmt", "format"}:
        try:
            targets = args.targets
            if not targets:
                cwd = Path.cwd()
                targets = [str(p) for p in cwd.glob("*.nox")]
                if not targets:
                    console.print(Text("No .nox files found in current directory.", style="yellow"))
                    return 0
            else:
                targets = _collect_nox_targets(targets)
                if not targets:
                    console.print(Text("No .nox files found for the given path(s).", style="yellow"))
                    return 0
            summary = format_targets(targets)
            if summary.formatted:
                console.print(Text(f"Formatted {len(summary.formatted)} file(s):", style="bold green"))
                for path in summary.formatted:
                    console.print(Text(f"  {path}", style="green"))
            else:
                console.print(Text("All files are already formatted.", style="cyan"))

            if summary.skipped_comments:
                console.print(Text("Skipped files (with comments):", style="bold yellow"))
                for path in summary.skipped_comments:
                    console.print(Text(f"  {path}", style="yellow"))
                console.print(Text("Note: Comment-aware formatting is not supported yet.", style="yellow"))
            return 0
        except NoxSyntaxError as exc:
            _print_error("SyntaxError", str(exc))
            return 2
        except Exception as exc:
            _print_error("RuntimeError", str(exc))
            return 3
    if args.command == "package":
        try:
            if args.pkg_command == "install":
                specs = args.specs
                if not specs:
                    dependencies = _read_project_config(original_cwd).get("dependencies", {})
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
            raise RuntimeError("Unknown package command")
        except Exception as exc:
            _print_error("RuntimeError", str(exc))
            return 3

    if args.command == "lint":
        try:
            if not args.targets:
                targets = [str(p) for p in Path.cwd().glob("*.nox")]
            else:
                targets = _collect_nox_targets(args.targets)
            if not targets:
                console.print(Text("No .nox files found.", style="yellow"))
                return 0

            errors_found = False
            warnings_found = False
            console.print(Text(f"Linting {len(targets)} file(s)...", style="bold cyan"))
            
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
                    text.append(f" {str(exc)}")
                    console.print(text)
                    errors_found = True
                except Exception as exc:
                    text = Text(f"  {path}: ")
                    text.append("ERROR", style="red")
                    text.append(f" {str(exc)}")
                    console.print(text)
                    errors_found = True

            if errors_found:
                console.print(Text("Linting completed with errors.", style="bold red"))
                return 1
            elif warnings_found:
                console.print(Text("Linting completed with warnings.", style="bold yellow"))
                return 0
            else:
                console.print(Text("All files passed linting.", style="bold green"))
                return 0
        except Exception as exc:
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
                    console.print(Text("No test files found. Looking for test_*.nox or *_test.nox", style="yellow"))
                    return 0
            else:
                targets = _collect_test_targets(args.targets)
                if not targets:
                    console.print(Text("No test files found for the given path(s).", style="yellow"))
                    return 0

            console.print(Text(f"Running {len(targets)} test file(s)...", style="bold cyan"))
            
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
                    text.append(f" SyntaxError: {str(exc)}")
                    console.print(text)
                    failed += 1
                except NoxRuntimeError as exc:
                    text = Text("    ")
                    text.append("FAILED", style="red")
                    text.append(f" {str(exc)}")
                    console.print(text)
                    failed += 1
                except Exception as exc:
                    text = Text("    ")
                    text.append("FAILED", style="red")
                    text.append(f" {str(exc)}")
                    console.print(text)
                    failed += 1

            console.print("")
            if failed == 0:
                console.print(Text(f"All {passed} test(s) passed.", style="bold green"))
                return 0
            else:
                console.print(Text(f"{passed} passed, {failed} failed.", style="bold red"))
                return 1
        except Exception as exc:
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
            from .bytecode import (
                UnsupportedBytecodeError,
                VirtualMachine,
                compile_nox_file,
                is_noxc_current,
                load_noxc,
            )
            import logging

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
                            "cannot compile source for VM (%s); running source with AST",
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
            runtime = Interpreter(base_dir=resolved_path.parent, current_file=resolved_path)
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
                        "VM cannot execute compiled file (%s); source is unavailable for AST fallback",
                        exc,
                    )
                    raise
                logger.log(
                    5,
                    "VM cannot execute compiled file (%s); running source with AST",
                    exc,
                )
                run_source(source, base_dir=source_path.parent, current_file=source_path)
            return 0

        source = resolved_path.read_text(encoding="utf-8")
        run_source(source, base_dir=resolved_path.parent, current_file=resolved_path)
        return 0
    except KeyboardInterrupt:
        return 0
    except NoxSyntaxError as exc:
        source_path = resolved_path if resolved_path is not None else Path(file_arg)
        source = source_path.read_text(encoding="utf-8")
        lines = source.splitlines()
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
            err_file = top.file or (str(resolved_path) if resolved_path is not None else file_arg)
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
        return 3
    except FileNotFoundError as exc:
        msg = str(exc)
        import re
        msg = re.sub(r"^\[Errno \d+\]\s*", "", msg)
        error_file = str(resolved_path) if resolved_path is not None else str(file_arg or "<module>")
        _render_traceback_panel(error_file, None, None, [], None)
        console.print()
        _print_error("FileNotFoundError", msg)
        return 3
    except Exception as exc:
        error_file = str(resolved_path) if resolved_path is not None else str(file_arg or "<module>")
        error_line = getattr(exc, "line", None)
        snippet, _ = _format_code_snippet(error_file, error_line, context=3)
        _render_traceback_panel(error_file, error_line, None, snippet, error_line)
        console.print()
        _print_error(getattr(exc, "display_name", type(exc).__name__), str(exc))
        return 3








