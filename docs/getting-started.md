# Getting started

macOS is the only supported platform.

## Requirements

- **Python 3.7+** ([download](https://www.python.org/downloads/))
- **FFmpeg**: required for recovery and decode verification

Install FFmpeg with [Homebrew](https://brew.sh): `brew install ffmpeg`

**New Mac without Homebrew:** open Terminal and paste the install command from [brew.sh](https://brew.sh). When it finishes, run the commands it lists under "Next steps", then `brew install ffmpeg`, and restart Frayme.

Run `ffmpeg -version` to confirm it's on your `PATH`; Frayme finds it automatically. No pip install or other dependencies are needed.

## Starting and stopping

Frayme runs as a local web server at `http://localhost:5901` and opens your browser when it starts.

### macOS

Double-click **Frayme.app** in the project folder. Frayme starts in the background (no Terminal window) and your browser opens.

- **First launch:** if macOS asks whether Frayme can access your Downloads folder or a removable volume, click **Allow**. Frayme needs this to scan your videos. If macOS blocks the app, or it says it can't find its project folder, the download was quarantined (a `git clone` isn't). Open Terminal in the project folder, run `xattr -dr com.apple.quarantine .`, then open the app again.
- **To stop it or reopen the browser:** double-click Frayme.app again. A dialog says Frayme is already running and offers **Open in Browser** or **Stop Frayme**. If you clone to another directory and launch from there, the app detects the running instance globally (via `app.conf` port setting) and shows the same dialog.
- **Dock shortcut:** drag Frayme.app onto the Dock. Keep the app itself in the project folder, because it uses `frayme.sh` next to it.

Prefer a visible log? Double-click **Frayme.command** instead; it runs Frayme in a Terminal window, and pressing Return there stops it. You can also use the `frayme.sh` commands below.

### Terminal commands

From the project folder:

```sh
./frayme.sh start         # start in the background and open the browser
./frayme.sh stop          # stop it
./frayme.sh status        # check whether it's running
./frayme.sh logs          # follow the server log
./frayme.sh restart
```

Add a port number to `start` or `restart` (e.g. `./frayme.sh start 8080`) to use a different port. Alternatively, edit `app.conf` (`PORT=5901`) so Frayme.app and `frayme.sh` share the same setting.
