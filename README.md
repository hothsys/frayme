<p align="center">
  <img src="logo.svg" alt="Frayme logo" width="280">
</p>

<h1 align="center">Frayme</h1>

<p align="center">A web-based tool that recursively scans directories for corrupted video files and offers best-effort recovery.</p>

## Quick Start

macOS only. Install with git, which avoids the macOS block on downloaded ZIP files. In Terminal:

```sh
git clone https://github.com/hothsys/frayme.git
open frayme
```

On a new Mac, the first command may ask to install the Command Line Developer Tools. Click **Install**, wait for it to finish, then run the commands again.

Requires Python 3.7+ ([download](https://www.python.org/downloads/)) and FFmpeg (on macOS: install [Homebrew](https://brew.sh) if you do not have it, then `brew install ffmpeg`). Frayme runs as a local web server at `http://localhost:5901` and opens your browser when it starts. No pip install or other dependencies are needed.

To start, double-click **Frayme.app** in the folder that opens. Double-click it again to stop it or reopen the browser.

FFmpeg setup, changing the port and the rest are in [Getting started](docs/getting-started.md).

### If macOS blocks the app

A downloaded ZIP or AirDrop copy is quarantined (a `git clone` is not). If macOS says it "could not verify Frayme is free of malware", or the app says it can't find its project folder, open Terminal, type `cd ` (with a space), drag the project folder into the window, press Return, then run:

```sh
xattr -dr com.apple.quarantine .
```

Open the app again. **Open Anyway** in System Settings is not enough on its own: the app then runs from a temporary copy and can't find its files.

## Documentation

Full documentation lives in the [`docs/`](docs/) folder:

| Page | What it covers |
| --- | --- |
| [Getting started](docs/getting-started.md) | Requirements, FFmpeg install, starting and stopping |
| [Features](docs/features.md) | Feature overview |
| [Usage](docs/usage.md) | Scanning, statuses, recovering, the Recovery Queue, CSV export |
| [Command line](docs/command-line.md) | Recovering a whole folder without the browser |
| [Recovery](docs/recovery.md) | How recovery works and its limitations |
| [Logging](docs/logging.md) | Where the log file is, how to set the log level, and what is logged |
| [Development](docs/development.md) | Project structure and the test suite |

## License

This project is licensed under the [MIT](LICENSE.md) License. See the [LICENSE.md](LICENSE.md) file for details.
