"""Path validation for user-supplied files.

The recovery tools take file paths from the operator and hand them to
ffmpeg, ffprobe, and the filesystem. A path whose file name starts with
a dash would be parsed as an option by those tools, so such paths are
refused up front instead of being passed along.
"""

import os


def _option_safe_path(path):
    """The path unchanged, or raise ValueError when it cannot be handed
    to a tool as an argument: empty, not a string, or a file name
    starting with "-"."""
    if not isinstance(path, str) or not path:
        raise ValueError("path must be a non-empty string")
    if os.path.basename(path).startswith("-"):
        raise ValueError("path must not start with '-': " + path)
    return path
