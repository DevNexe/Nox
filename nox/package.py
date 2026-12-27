from __future__ import annotations

import re
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    ProgressColumn,
    Task,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)
from rich.text import Text

from .constants import INFO_FILENAME, LIBRARY_METADATA_FILENAME, LIBRARY_ORIGIN_FILENAME, STYLE_ACCENT
from .tls import create_ssl_context

NO_LIBRARIES_MESSAGE = "No libraries installed."

DEFAULT_GITHUB_USER = "devnexe-alt"
LIBRARIES_DIRNAME = "Libraries"
FORBIDDEN_NAME_PARTS = ("devnexe", "devnexe-alt")
FORBIDDEN_EXACT_NAMES = ("nox",)


def _create_console() -> Console:
    import os

    force_ascii = os.getenv("Nox_ASCII", "").lower() in {"1", "true", "yes"}
    if force_ascii:
        return Console(
            legacy_windows=False, force_terminal=True, color_system="standard"
        )
    return Console(legacy_windows=False, force_terminal=True, color_system="truecolor")


console = _create_console()


class _CurrentSizeColumn(ProgressColumn):
    def render(self, task: Task) -> Text:
        value = task.completed / 1024
        return Text(f"{value:.1f} kB", style="cyan")


class _SpeedColumn(ProgressColumn):
    def render(self, task: Task) -> Text:
        speed = task.speed
        if speed is None or speed <= 0:
            return Text("0.0 kB/s", style="green")
        kb = speed / 1024
        if kb < 1024:
            return Text(f"{kb:.1f} kB/s", style="green")
        return Text(f"{kb / 1024:.1f} MB/s", style="green")


def libraries_root() -> Path:
    from .file_associations import _standalone_executable

    exe = _standalone_executable()
    if exe:
        return exe.parent / LIBRARIES_DIRNAME
    return Path(__file__).resolve().parent.parent / LIBRARIES_DIRNAME


def _is_github_url(text: str) -> bool:
    return "github.com/" in text.lower()


def _normalize_repo_spec(spec: str) -> tuple[str, str]:
    cleaned = spec.strip()

    if _is_github_url(cleaned):
        if cleaned.startswith("github.com/"):
            cleaned = "https://" + cleaned
        if cleaned.startswith("http://github.com/"):
            cleaned = cleaned.replace("http://", "https://", 1)
        repo_url = cleaned
    else:
        if "/" in cleaned:
            repo_url = f"https://github.com/{cleaned}"
        else:
            repo_url = f"https://github.com/{DEFAULT_GITHUB_USER}/{cleaned}"

    repo_url = repo_url.removesuffix(".git")

    repo_name = repo_url.rstrip("/").split("/")[-1]
    return repo_url, repo_name


def _split_version_spec(spec: str) -> tuple[str, str | None]:
    repo, separator, ref = spec.rpartition("@")
    if not separator:
        return spec, None
    if not repo or not ref or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", ref) or ".." in ref:
        raise ValueError(f"Invalid package version: {spec}")
    return repo, ref


def _archive_urls(repo_url: str, ref: str | None) -> list[str]:
    base = repo_url.rstrip("/")
    if ref is None:
        return [base + "/archive/refs/heads/main.zip", base + "/archive/refs/heads/master.zip"]
    if ref == "latest":
        parsed = urllib.parse.urlsplit(base)
        repo_path = parsed.path.removesuffix(".git").rstrip("/")
        request = urllib.request.Request(
            "https://github.com" + repo_path + "/tags",
            headers={"User-Agent": "nox-package-manager"},
        )
        with urllib.request.urlopen(
            request, timeout=30, context=create_ssl_context()
        ) as response:
            page = response.read().decode("utf-8")
        class TagLinks(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tags: list[str] = []

            def handle_starttag(self, tag, attrs):
                if tag != "a":
                    return
                href = dict(attrs).get("href") or ""
                prefix = repo_path + "/releases/tag/"
                if href.casefold().startswith(prefix.casefold()):
                    name = urllib.parse.unquote(href[len(prefix):].split("?")[0])
                    if name and name not in self.tags:
                        self.tags.append(name)

        links = TagLinks()
        links.feed(page)
        if not links.tags:
            console.print(Text("No Git tags found; using main or master.", style="yellow"))
            return _archive_urls(base, None)
        ref = links.tags[0]
    encoded = urllib.parse.quote(ref, safe="")
    refs = [encoded]
    if re.fullmatch(r"\d+(?:\.\d+)*", ref):
        refs.append("v" + encoded)
    return [
        base + "/archive/refs/" + kind + "/" + value + ".zip"
        for value in refs for kind in ("tags", "heads")
    ]


def _read_simple_config(path: Path) -> dict[str, str]:
    def _strip_inline_comment(text: str) -> str:
        in_single = False
        in_double = False
        escaped = False
        for idx, ch in enumerate(text):
            if escaped:
                escaped = False
                continue
            if ch == "\\":
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
                continue
            if ch == '"' and not in_single:
                in_double = not in_double
                continue
            if ch == "#" and not in_single and not in_double:
                return text[:idx].rstrip()
        return text.rstrip()

    data: dict[str, str] = {}
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = _strip_inline_comment(raw).strip()
            if not line or line.startswith(("#", ";")):
                continue
            if "=" in line:
                key, value = line.split("=", 1)
            elif ":" in line:
                key, value = line.split(":", 1)
            else:
                continue
            data[key.strip().lower()] = value.strip().strip("'\"")
    except OSError:
        pass
    return data


def _parse_dependency_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    normalized = raw.replace("\r", "\n").replace(",", "\n").replace(";", "\n")
    items = [item.strip() for item in normalized.splitlines()]
    return [item for item in items if item]


def _dependency_specs(meta: dict[str, str]) -> list[str]:
    return _parse_dependency_list(
        meta.get("depends") or meta.get("dependencies") or meta.get("requires")
    )


def _maybe_read_text_ref(base_dir: Path, value: str | None) -> str | None:
    if not value:
        return None
    candidate = (base_dir / value).resolve()
    try:
        if candidate.exists() and candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    except OSError:
        pass
    return value


def _resolved_description(base_dir: Path, meta: dict[str, str]) -> str | None:
    raw = _maybe_read_text_ref(base_dir, meta.get("description"))
    if raw is None:
        return None

    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", text)
    text = re.sub(r"<img\b[^>]*>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s{0,3}>\s?", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*[-*+]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*\d+\.\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[*_~]+", "", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = "\n".join(line.strip() for line in text.splitlines())
    text = "\n".join(line for line in text.splitlines() if line)
    text = text.strip()
    return text or None


def _resolved_dependencies(base_dir: Path, meta: dict[str, str]) -> list[str]:
    raw = meta.get("depends") or meta.get("dependencies") or meta.get("requires")
    resolved = _maybe_read_text_ref(base_dir, raw)
    return _parse_dependency_list(resolved)


def _validate_entry_file(base_dir: Path, meta: dict[str, str]) -> Path:
    entry = meta.get("entry")
    if not entry:
        raise RuntimeError("Library .nxinfo must declare entry")
    package_root = base_dir.resolve()
    entry_path = (package_root / entry).resolve()
    if not entry_path.is_relative_to(package_root):
        raise RuntimeError("Library entry must stay inside the library directory")
    if not entry_path.exists() or not entry_path.is_file():
        raise RuntimeError(f"Library entry file not found: {entry}")
    return entry_path


def _parse_version_tuple(raw: str) -> tuple[int, ...]:
    parts: list[int] = []
    current = ""
    for ch in raw:
        if ch.isdigit():
            current += ch
            continue
        if current:
            parts.append(int(current))
            current = ""
    if current:
        parts.append(int(current))
    return tuple(parts)


def _current_nox_version() -> str:
    info_path = Path(__file__).resolve().parent / INFO_FILENAME
    meta = _read_simple_config(info_path)
    return meta.get("version", "unknown")


def _validate_library_name(name: str, source: str) -> None:
    normalized = name.strip().lower()
    if not normalized:
        raise RuntimeError(f"Invalid empty library name in {source}")
    if normalized in FORBIDDEN_EXACT_NAMES:
        raise RuntimeError(f"Forbidden library name '{name}' in {source}")
    for part in FORBIDDEN_NAME_PARTS:
        if part in normalized:
            raise RuntimeError(f"Forbidden library name '{name}' in {source}")


def _validate_nox_version(meta: dict[str, str]) -> None:
    current_raw = _current_nox_version()
    current = _parse_version_tuple(current_raw)
    if not current:
        return

    exact_raw = meta.get("nox_version") or meta.get("nox-version")
    min_raw = meta.get("min_nox_version") or meta.get("min-nox-version")
    max_raw = meta.get("max_nox_version") or meta.get("max-nox-version")
    requires_raw = meta.get("nox_requires") or meta.get("nox-requires")

    if requires_raw:
        parts = [
            part.strip()
            for part in requires_raw.replace(";", ",").split(",")
            if part.strip()
        ]
        for part in parts:
            if part.startswith(">="):
                min_raw = part[2:].strip()
            elif part.startswith("<="):
                max_raw = part[2:].strip()
            elif part.startswith("=="):
                exact_raw = part[2:].strip()
            elif part.startswith("="):
                exact_raw = part[1:].strip()

    if exact_raw:
        exact = _parse_version_tuple(exact_raw)
        if exact and current != exact:
            raise RuntimeError(
                f"Library requires Nox version {exact_raw}, "
                f"current version is {current_raw}"
            )

    if min_raw:
        minimum = _parse_version_tuple(min_raw)
        if minimum and current < minimum:
            raise RuntimeError(
                f"Library requires Nox >= {min_raw}, current version is {current_raw}"
            )

    if max_raw:
        maximum = _parse_version_tuple(max_raw)
        if maximum and current > maximum:
            raise RuntimeError(
                f"Library requires Nox <= {max_raw}, current version is {current_raw}"
            )


def _download_with_progress(label: str, url: str, destination: Path) -> None:
    parsed_url = urllib.parse.urlsplit(url)
    if parsed_url.scheme.lower() != "https" or parsed_url.hostname != "github.com":
        raise RuntimeError("Package downloads must use HTTPS URLs from github.com")

    req = urllib.request.Request(  # noqa: S310, RUF100
        url, headers={"User-Agent": "nox-package-manager"}
    )
    with urllib.request.urlopen(  # noqa: S310, RUF100
        req, timeout=30, context=create_ssl_context()
    ) as resp:
        total_header = resp.headers.get("Content-Length")
        total = int(total_header) if total_header and total_header.isdigit() else None
        with destination.open("wb") as f:
            if total is None:
                progress = Progress(
                    TextColumn(
                        "[bold yellow]Collecting[/bold yellow] "
                        "[bold]{task.fields[label]}[/bold] "
                        "[dim]-------------------------------------[/dim]"
                    ),
                    _CurrentSizeColumn(),
                    _SpeedColumn(),
                    console=console,
                    transient=False,
                )
            else:
                progress = Progress(
                    TextColumn(
                        "[bold yellow]Collecting[/bold yellow] "
                        "[bold]{task.fields[label]}[/bold]"
                    ),
                    BarColumn(bar_width=37),
                    DownloadColumn(),
                    TransferSpeedColumn(),
                    TimeRemainingColumn(),
                    console=console,
                    transient=False,
                )
            with progress:
                task_id = progress.add_task("download", total=total, label=label)
                while True:
                    chunk = resp.read(64 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    progress.update(task_id, advance=len(chunk))


def _format_installed_label(name: str, version: str | None) -> str:
    if version:
        return f"{name} {version}"
    return name


def _read_installed_meta(target_dir: Path) -> tuple[str, str | None]:
    meta = _read_simple_config(target_dir / LIBRARY_METADATA_FILENAME)
    return meta.get("name") or target_dir.name, meta.get("version")


def _install_dependencies(
    base_dir: Path,
    meta: dict[str, str],
    seen: set[str],
    stack: list[str],
    session: dict[str, object],
) -> None:
    deps = _resolved_dependencies(base_dir, meta)
    if not deps:
        return

    session["has_dependencies"] = True
    for dep in deps:
        _install_recursive(dep, seen, stack, session)


def _install_recursive(
    spec: str, seen: set[str], stack: list[str], session: dict[str, object],
    replace_existing: bool = False,
    target_override: Path | None = None,
) -> int:
    import zipfile

    repo_spec, ref = _split_version_spec(spec)
    repo_url, repo_name = _normalize_repo_spec(repo_spec)
    _validate_library_name(repo_name, "repository name")
    stack_key = repo_url.lower()
    if stack_key in stack:
        cycle = " -> ".join([*stack, stack_key])
        raise RuntimeError(f"Cyclic library dependency detected: {cycle}")
    if stack_key in seen:
        return 0

    libs_root = libraries_root()
    libs_root.mkdir(parents=True, exist_ok=True)
    target_dir = target_override or libs_root / repo_name
    tmp_root = libs_root / ".tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    tmp_path = tmp_root / repo_name

    if target_dir.exists() and ref and not replace_existing:
        origin_file = target_dir / LIBRARY_ORIGIN_FILENAME
        recorded = origin_file.read_text(encoding="utf-8").strip() if origin_file.is_file() else ""
        replace_existing = ref == "latest" or recorded.casefold() != f"{repo_url}@{ref}".casefold()

    if target_dir.exists() and not replace_existing:
        seen.add(stack_key)
        display_name, version = _read_installed_meta(target_dir)
        suffix = f" ({version})" if version else ""
        console.print(
            f"[green]Requirement already satisfied:[/green] "
            f"[bold]{display_name}[/bold] "
            f"[cyan]in[/cyan] [dim]{target_dir}[/dim]{suffix}"
        )
        return 0

    if tmp_path.exists():
        shutil.rmtree(tmp_path, ignore_errors=True)

    zip_path = tmp_root / f"{repo_name}.zip"
    zip_urls = _archive_urls(repo_url, ref)

    downloaded = False
    for url in zip_urls:
        try:
            _download_with_progress(repo_name, url, zip_path)
            downloaded = True
            break
        except (OSError, urllib.error.URLError):
            continue

    if not downloaded:
        raise RuntimeError(f"Failed to download repository archive: {ref or 'main/master'}")

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(tmp_root)
        extracted = next(tmp_root.glob(f"{repo_name}-*"), None)
        if extracted is None or not extracted.exists():
            raise RuntimeError("Failed to extract GitHub zip")
        if tmp_path.exists():
            shutil.rmtree(tmp_path, ignore_errors=True)
        shutil.move(str(extracted), str(tmp_path))
    finally:
        if zip_path.exists():
            zip_path.unlink(missing_ok=True)

    nxinfo = tmp_path / LIBRARY_METADATA_FILENAME
    if not nxinfo.exists():
        shutil.rmtree(tmp_path, ignore_errors=True)
        raise RuntimeError("Not a Nox library: .nxinfo not found")

    meta = _read_simple_config(nxinfo)
    display_name = meta.get("name") or repo_name
    version = meta.get("version")
    _validate_library_name(display_name, LIBRARY_METADATA_FILENAME)
    _validate_nox_version(meta)
    _validate_entry_file(tmp_path, meta)
    origin = repo_url + (f"@{ref}" if ref else "")
    (tmp_path / LIBRARY_ORIGIN_FILENAME).write_text(origin + "\n", encoding="utf-8")

    stack.append(stack_key)
    backup_root: Path | None = None
    installed_new = False
    try:
        if target_dir.exists():
            backup_root = Path(tempfile.mkdtemp(prefix="backup-", dir=tmp_root))
            shutil.move(str(target_dir), str(backup_root / target_dir.name))
        shutil.move(str(tmp_path), str(target_dir))
        installed_new = True
        git_dir = target_dir / ".git"
        if git_dir.exists():
            shutil.rmtree(git_dir, ignore_errors=True)

        installed = session.setdefault("installed", [])
        if isinstance(installed, list):
            installed.append((display_name, version))

        _install_dependencies(target_dir, meta, seen, stack, session)
        seen.add(stack_key)
        return 0
    except Exception:
        if installed_new:
            shutil.rmtree(target_dir)
        if backup_root and (backup_root / target_dir.name).exists():
            shutil.move(str(backup_root / target_dir.name), str(target_dir))
        raise
    finally:
        if backup_root and backup_root.exists() and not any(backup_root.iterdir()):
            backup_root.rmdir()
        elif backup_root and backup_root.exists() and installed_new and stack_key in seen:
            shutil.rmtree(backup_root)
        if tmp_path.exists():
            shutil.rmtree(tmp_path, ignore_errors=True)
        if stack and stack[-1] == stack_key:
            stack.pop()


def install(specs: str | list[str]) -> int:
    if isinstance(specs, str):
        spec_list = [specs]
    else:
        spec_list = list(specs)

    session: dict[str, object] = {"installed": [], "has_dependencies": False}
    seen: set[str] = set()
    result = 0
    for spec in spec_list:
        result = _install_recursive(spec, seen, [], session)

    installed = session.get("installed", [])
    if isinstance(installed, list) and installed:
        names = ", ".join(name for name, _version in installed)
        labels = ", ".join(
            _format_installed_label(name, version) for name, version in installed
        )
        console.print(f"[bold blue]Installing[/bold blue] [bold]{names}[/bold]")
        console.print()
        if bool(session.get("has_dependencies")):
            console.print("[bold magenta]Resolving dependencies ...[/bold magenta]")
            console.print()
        console.print(
            f"[bold green]Successfully installed[/bold green] [bold]{labels}[/bold]"
        )

    return result


def _installed_libraries() -> list[Path]:
    root = libraries_root()
    if not root.is_dir():
        return []
    return sorted(
        (p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")
         and (p / LIBRARY_METADATA_FILENAME).is_file()),
        key=lambda p: p.name.casefold(),
    )


def _update_source(directory: Path, supplied: str | None = None) -> str:
    origin_file = directory / LIBRARY_ORIGIN_FILENAME
    meta = _read_simple_config(directory / LIBRARY_METADATA_FILENAME)
    source = supplied
    if not source and origin_file.is_file():
        source = origin_file.read_text(encoding="utf-8").strip()
    if not source:
        homepage = meta.get("homepage", "")
        parsed = urllib.parse.urlsplit(homepage)
        parts = [part for part in parsed.path.split("/") if part]
        if parsed.hostname == "github.com" and len(parts) >= 2:
            source = f"https://github.com/{parts[0]}/{parts[1].removesuffix('.git')}"
    if not source:
        raise RuntimeError("Repository unknown; use packages update NAME --source OWNER/REPO")
    repo_spec, ref = _split_version_spec(source)
    url, repo_name = _normalize_repo_spec(repo_spec)
    parsed = urllib.parse.urlsplit(url)
    if parsed.hostname != "github.com" or parsed.scheme != "https":
        raise RuntimeError("Package source must be a GitHub repository")
    if repo_name.casefold() != directory.name.casefold():
        raise RuntimeError(f"Repository {repo_name} does not match installed directory {directory.name}")
    return url + (f"@{ref}" if ref else "")


def update_packages(name: str, source: str | None = None) -> int:
    libraries = _installed_libraries()
    if name.casefold() == "all":
        if source:
            raise ValueError("--source can only be used with one package")
    else:
        libraries = [
            p for p in libraries
            if name.casefold() in {p.name.casefold(), _read_installed_meta(p)[0].casefold()}
        ]
        if not libraries:
            raise RuntimeError(f"Library not found: {name}")
        if len(libraries) > 1:
            raise RuntimeError(f"Ambiguous library name: {name}")
    if not libraries:
        console.print(Text(NO_LIBRARIES_MESSAGE, style="yellow"))
        return 0

    failed = False
    for directory in libraries:
        try:
            repo = _update_source(directory, source)
            old_name, old_version = _read_installed_meta(directory)
            _install_recursive(repo, set(), [], {}, replace_existing=True, target_override=directory)
            _, new_version = _read_installed_meta(directory)
            console.print(Text(f"Updated {old_name}: {old_version or '?'} -> {new_version or '?'}", style="green"))
        except Exception as exc:  # noqa: BLE001 - continue updating remaining libraries.
            failed = True
            console.print(Text(f"Could not update {directory.name}: {exc}", style="red"))
    return 1 if failed else 0


def _find_installed_package_dir(name: str) -> Path:
    libs_root = libraries_root()
    if not libs_root.exists():
        raise RuntimeError(NO_LIBRARIES_MESSAGE)

    direct = libs_root / name
    if direct.exists() and direct.is_dir():
        return direct

    normalized = name.strip().lower()
    for candidate in libs_root.iterdir():
        if not candidate.is_dir():
            continue
        meta = _read_simple_config(candidate / LIBRARY_METADATA_FILENAME)
        display_name = meta.get("name", candidate.name).strip().lower()
        if candidate.name.lower() == normalized or display_name == normalized:
            return candidate

    raise RuntimeError(f"Library not found: {name}")


def list_packages() -> int:
    libs_root = libraries_root()
    if not libs_root.exists():
        console.print(Text(NO_LIBRARIES_MESSAGE, style="yellow"))
        return 0
    items = [
        p.name for p in libs_root.iterdir() if p.is_dir() and not p.name.startswith(".")
    ]
    if not items:
        console.print(Text(NO_LIBRARIES_MESSAGE, style="yellow"))
        return 0
    for name in sorted(items):
        nxinfo = libs_root / name / LIBRARY_METADATA_FILENAME
        meta = _read_simple_config(nxinfo)
        display_name = meta.get("name") or name
        version = meta.get("version")
        deps = _resolved_dependencies(libs_root / name, meta)
        tail_parts: list[str] = []
        for key in ("author", "license", "homepage", "author_email"):
            value = meta.get(key)
            if value:
                tail_parts.append(value)
        line = Text(display_name, style=STYLE_ACCENT)
        if version:
            line.append(f" {version}", style="green")
        if tail_parts:
            line.append(f" - {' | '.join(tail_parts)}", style="dim")
        if deps:
            line.append(f" [depends: {', '.join(deps)}]", style="yellow")
        console.print(line)
    return 0


def description(name: str) -> int:
    package_dir = _find_installed_package_dir(name)
    meta = _read_simple_config(package_dir / LIBRARY_METADATA_FILENAME)
    display_name = meta.get("name") or package_dir.name
    version = meta.get("version")
    desc = _resolved_description(package_dir, meta)

    header = display_name
    if version:
        header += f" {version}"
    console.print(Text(header, style=STYLE_ACCENT))

    if desc:
        console.print()
        console.print(desc)
    else:
        console.print()
        console.print(Text("No description.", style="yellow"))

    tail_parts: list[str] = []
    for key in ("author", "license", "homepage", "author_email"):
        value = meta.get(key)
        if value:
            tail_parts.append(f"{key}: {value}")
    if tail_parts:
        console.print()
        for item in tail_parts:
            console.print(Text(item, style="cyan"))

    deps = _resolved_dependencies(package_dir, meta)
    if deps:
        console.print()
        console.print(Text(f"depends: {', '.join(deps)}", style="yellow"))

    entry = meta.get("entry")
    if entry:
        console.print(Text(f"entry: {entry}", style="cyan"))

    return 0


def remove(name: str) -> int:

    libs_root = libraries_root()
    target_dir = libs_root / name
    if not target_dir.exists():
        raise RuntimeError(f"Library not found: {name}")
    shutil.rmtree(target_dir)
    console.print(Text(f"Removed {name}", style="green"))
    return 0
