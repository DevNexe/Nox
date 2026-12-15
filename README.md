<div align="center">

<img src="nox/icon.ico" alt="Nox logo" width="100" />

# Nox

A Python-like scripting language for writing and running your own programs.

Created by [@DevNexe](https://github.com/DevNexe).

[![Latest release](https://img.shields.io/github/v/release/devnexe/nox?label=latest%20release)](https://github.com/devnexe/nox/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

</div>

## Download Nox

Nox is available as a standalone app for Windows and Linux. These builds do not require Python.

- [Download for Windows](https://github.com/devnexe/nox/releases/latest/download/nox_windows.zip)
- [Download for Linux](https://github.com/devnexe/nox/releases/latest/download/nox_linux.tar.gz)
- [See all releases](https://github.com/devnexe/nox/releases)

The current release is an alpha version and is under active development.

## Run your first script

Create a file called `hello.nox` and add:

```nox
name = input("What's your name? ")
display("Hello, " + name)
```

Open a terminal in the folder where you saved the file, then run Nox.

**Windows (PowerShell):**

```powershell
.\nox.exe hello.nox
```

**Linux:**

```bash
./nox hello.nox
```

The program asks for your name and prints a greeting.

## Interactive mode

Start Nox without a filename to open the interactive prompt:

```bash
nox
```

Type a Nox statement and press Enter to run it. On Windows, use `.\nox.exe` if the current folder is not in your PATH.

## Useful commands

| Command | What it does |
| --- | --- |
| `nox hello.nox` | Run a Nox script |
| `nox` | Open the interactive prompt |
| `nox fmt hello.nox` | Format a script |
| `nox lint hello.nox` | Check a script |
| `nox profile hello.nox` | Show profiling information |

On Windows, replace `nox` with `.\nox.exe` if needed.

## Documentation

Install the documentation package and start its local guide:

```bash
nox package install NoxDocs
nox docs
```

Then open [http://127.0.0.1:8080](http://127.0.0.1:8080) in your browser. The guide covers syntax, functions, control flow, and the standard library.

More Nox libraries are available from [devnexe-alt on GitHub](https://github.com/devnexe-alt).

## Need help?

- Browse the [Nox repository](https://github.com/devnexe/nox)
- Visit [@DevNexe's GitHub profile](https://github.com/DevNexe)
- Report a problem or ask a question in [Issues](https://github.com/devnexe/nox/issues)

## License

Nox is distributed under the MIT License. See [LICENSE](LICENSE).
