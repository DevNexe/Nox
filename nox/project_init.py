"""Create a minimal Nox project without overwriting existing files."""

from __future__ import annotations

import json
from pathlib import Path


def initialize_project(directory: Path, name: str | None = None) -> list[Path]:
    directory = directory.resolve()
    project_name = name or directory.name
    if not project_name.strip():
        raise ValueError("Project name cannot be empty")
    files = {
        directory / "nox.toml": (
            "[project]\n"
            f"name = {json.dumps(project_name, ensure_ascii=False)}\n"
            'version = "0.1.0"\n\n'
            "[dependencies]\n"
        ),
        directory / "main.nox": 'display("Hello from Nox!")\n',
    }
    existing = [str(path) for path in files if path.exists()]
    if existing:
        raise FileExistsError("Files already exist: " + ", ".join(existing))
    directory.mkdir(parents=True, exist_ok=True)
    created: list[Path] = []
    try:
        for path, content in files.items():
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                created.append(path)
                stream.write(content)
    except OSError:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return created
