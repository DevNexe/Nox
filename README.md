<p align="center">
  <img src="./assets/banner.svg" alt="Nox — A clean, expressive programming language built from scratch." width="100%">
</p>

<div align="center">

[![License: MIT](https://img.shields.io/static/v1?label=license&message=MIT&color=111111&labelColor=111111&style=flat&logo=opensourceinitiative&logoColor=white)](LICENSE)
[![Python](https://img.shields.io/static/v1?label=python&message=3.12%2B&color=111111&labelColor=111111&style=flat&logo=python&logoColor=white)](https://python.org)
[![Platform](https://img.shields.io/static/v1?label=platform&message=Windows%20%7C%20Linux&color=111111&labelColor=111111&style=flat)](#)
[![Release](https://img.shields.io/github/v/release/DevNexe/Nox?label=latest%20release&color=111111&labelColor=111111&style=flat&logo=github&logoColor=white)](https://github.com/DevNexe/Nox/releases/latest)
[![Website](https://img.shields.io/badge/Nox%20website-111111?style=flat)](https://devnexe.github.io)
[![Docs](https://img.shields.io/badge/Nox%20documentation-111111?style=flat)](https://devnexe.github.io/docs/)

</div>

## What is Nox?

Nox is a Python-like programming language with its own parser, interpreter, bytecode compiler, and virtual machine.

## Requirements

- Python 3.12+ (if building/running from source)
- Windows or Linux

## Quick Start

Choose one of two ways to use Nox: **Standalone Executable** (no Python required) or **From Source**.

### Option A: Standalone Executable (Recommended for users)

Download the prebuilt binary (`nox.exe` on Windows, `nox` on Linux) and run it directly:

```bash
nox hello.nox
```

> **Note:** The standalone release contains only the Nox runtime. Libraries like `NoxDocs` are installed separately.

### Option B: From Source (Recommended for developers)

1. Clone the repository and run setup:
   ```bash
   git clone https://github.com/devnexe/nox
   cd nox
   python setup.py
   ```
   *The setup script creates a `.venv` and installs required dependencies.*

2. Activate the virtual environment:
   - **Windows (PowerShell):** `.venv\Scripts\Activate.ps1`
   - **Windows (CMD):** `.venv\Scripts\Activate.bat`
   - **Linux:** `source .venv/bin/activate`

3. Run Nox via Python:
   ```bash
   python -m nox hello.nox
   ```

---

## Usage

> Replace `nox` with `python -m nox` if running from source without an active alias/binary.

### Run Your First Code

1. Create a file named `hello.nox`:
   ```nox
   name = input("What's your name? ")
   display("Hello, " + name)
   ```

2. Execute the code:
   ```bash
   nox hello.nox
   ```

3. Launch the REPL (Interactive Mode):
   ```bash
   nox
   ```

### Running a Project Directory

Run a directory directly:
```bash
nox my_project
```
Nox automatically looks for an entry point in this order: `__main__.nox` → `main.nox` → `app.nox`.

### Command Line Reference

| Command | Description |
| :--- | :--- |
| `nox main.nox` | Execute a code |
| `nox` | Launch the REPL |
| `nox dump file.noxc` | Save bytecode instructions to `file.noxc.dump` |
| `nox profile main.nox` | Profile code performance |
| `nox fmt main.nox` | Format source code |
| `nox lint main.nox` | Run linter on code |
| `nox test` | Run test suite |
| `nox package list` | List installed packages |
| `nox package install` | Install dependencies from `nox.toml` |
| `nox package install <pkg>`| Install a specific package |
| `nox package certs update` | Update the trusted CA bundle |
| `nox init [directory]` | Create a project with `main.nox` and `nox.toml` |
| `nox upgrade` | Update the standalone executable from GitHub releases |
| `nox uninstall` | Remove this standalone executable and its registration |
| `nox --version` | Show version, build type, platform and executable path |
| `nox info` | Show runtime, library and project cache locations |
| `nox clean [directory]` | Remove `__noxcache__` directories recursively |
| `nox packages update all` | Update all installed libraries |
| `nox packages update <name>` | Update one installed library |

`package` and `packages` are interchangeable. Use `nox clean --dry-run`
to preview cache removal. The default directory is the current directory.

Library updates download the repository's current `main` or `master` branch.
An explicitly selected tag or branch is retained during updates.
Install directly from GitHub archives without Git using
`nox packages install NoxWeb@1.2.0`, `NoxWeb@v1.2.0`,
`NoxWeb@main`, or `NoxWeb@latest` for the first tag listed on GitHub.
If no tags are listed, `@latest` falls back to `main` or `master`.
Full repository names such as `owner/NoxWeb@1.2.0` are also supported.
The same notation works in `nox.toml` dependencies.
New installations record their repository in `.nox-origin`. Older installations
can use a GitHub `homepage` in `.nxinfo` or specify the repository once with
`nox packages update <name> --source owner/repo`. Failed updates preserve the
previous library. Updates replace local changes in the library directory.

Nox uses a bundled CA certificate list together with the system trust store for
verified HTTPS connections. The active bundle is stored in the user's Nox data
directory, not the operating system's temporary directory: `%LOCALAPPDATA%\Nox\certificates\cacert.pem`
on Windows, or `$XDG_DATA_HOME/Nox/certificates/cacert.pem` on Linux (defaulting
to `~/.local/share/Nox/certificates/cacert.pem`). Run
`nox package certs update` to refresh it over verified HTTPS.

### Project and runtime management

```bash
nox init my-app --name my-app
nox upgrade --check
nox upgrade --prerelease
nox uninstall
```

`init` defaults to the current directory and refuses to overwrite existing
`main.nox` or `nox.toml` files. `upgrade` selects stable releases by default.
Use `--prerelease` to include prereleases and `--yes` to confirm an update
without a prompt. Updates use the Windows and Linux release archives from
`devnexe/nox`. Restart Nox after updating.

`uninstall --yes` skips the confirmation prompt. Uninstall removes the current
standalone executable and its own PATH and file associations. Projects and
installed libraries are preserved. Removing a system PATH entry on Windows
requires administrator permissions. Source checkouts should be managed through
their original installation method.

### Running External Commands

Nox code can start a program directly with `process.run`, passing the
executable and each argument separately:

```nox
proc = process.run("git", "status", "--short")
proc.wait()
display(proc.output())
```

Use `process.shell` only when shell features such as pipes or redirection are
needed:

```nox
proc = process.shell("echo hello | findstr hello")
proc.wait()
display(proc.output())
```

`process.shell` executes its command through the operating system's shell. Do
not insert untrusted input into its command string. For commands built from
external values, prefer `process.run` and pass those values as separate
arguments.

---

## Project Configuration

Create a `nox.toml` file in your project root:

```toml
[project]
name = "my-app"
version = "0.1.0"

[dependencies]
# NoxWeb = "devnexe-alt/NoxWeb"
```

Install configured dependencies:
```bash
nox package install
```

### Library Commands (`.nxinfo`)

Libraries can expose custom CLI commands using a `.nxinfo` manifest:

```ini
name = NoxDocs
entry = main.nox
command = docs
```

Once installed, invoke the library command directly:
```bash
nox docs
```

Arguments passed after the command are available inside the code via the `argv` list:
```nox
if len(argv) > 0:
    display(argv[0])
```

---

## Bytecode Cache

Nox automatically compiles code and caches bytecode alongside source files:

```text
project/
├── app.nox
└── __noxcache__/
    ├── app.noxc
    └── app.noxc.sha256
```

*The cache is managed internally and does not require manual intervention.*

## File Associations

The standalone Nox executable registers `.nox` source files and `.noxc` bytecode files for the current user on its first launch. Each type uses its own Nox icon. Windows file registrations are stored under the current user's registry hive; Linux uses per-user desktop and MIME settings.

Standalone builds also register their directory in the user's PATH. When an older
Nox is found in PATH, its directory is removed from PATH and the new directory
is registered. Nox-owned file associations are updated when they point to an
older Nox executable. Associations belonging to other applications are preserved.
Newer or unrecognized programs named `nox` are left in place.

On Windows, removing an older entry from the system PATH requires administrator
permissions. If those permissions are unavailable, the system entry remains.
Open a new terminal to pick up PATH changes. On Linux, Nox maintains a section
in `~/.profile`, which is read by login shells. Other shell configurations may
need to source that file.

Windows may keep an existing protected default-app choice. If double-clicking a Nox file still opens another application, choose Nox once through **Open with** or **Default apps**.

---

## Documentation

Full documentation is distributed as the `NoxDocs` package.

1. Install the documentation package:
   ```bash
   nox package install NoxDocs
   ```
   *(For compiled binaries, `NoxDocs` must be installed in the same directory as the executable).*

2. Launch the documentation server:
   ```bash
   nox docs
   ```

3. Open **http://127.0.0.1:8080** in your browser to access guides on:
   - Getting Started & Syntax
   - Types & Functions
   - Control Flow
   - Standard Library & NoxWeb

---

## Libraries

> 📦 Official Nox libraries (NoxWeb, NoxDocs, etc.) are published at **[github.com/devnexe-alt](https://github.com/devnexe-alt)**.

---

## Project Status

Nox is under active development. The runtime utilizes both an AST interpreter and a bytecode Virtual Machine (VM). Advanced constructs may temporarily fall back to the AST interpreter.

## License

Distributed under the MIT License.

<p align="center">
  <a href="LICENSE">
    <img src="./assets/footer.svg" alt="Nox — Built from scratch. See LICENSE for details." width="100%">
  </a>
</p>
