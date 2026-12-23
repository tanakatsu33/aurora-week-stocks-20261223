"""Sandbox entrypoint for predicted-stocks-week-01 (Python stdlib only).

Copies PREDICTED.json byte-for-byte from the bot directory to the output directory.
It does nothing else: no network, no clock, no randomness, so two runs are identical.

Source directory: $MAKEFUN_BOT_DIR, else this file's folder (if it holds PREDICTED.json),
else /bot.  Output directory: $MAKEFUN_OUTPUT_DIR, else /output.

The output file is forced to mode 0644 and the output folder to 0755 after the copy,
regardless of umask, so a scorer running as a different user can read it.
"""

import os
import sys

FILE_NAME = "PREDICTED.json"
FILE_MODE = 0o644
DIR_MODE = 0o755


def source_path():
    env_dir = os.environ.get("MAKEFUN_BOT_DIR", "").strip()
    if env_dir:
        return os.path.join(env_dir, FILE_NAME)
    here = os.path.dirname(os.path.abspath(__file__))
    candidate = os.path.join(here, FILE_NAME)
    if os.path.isfile(candidate):
        return candidate
    return os.path.join("/bot", FILE_NAME)


def output_dir():
    return os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip() or "/output"


def main():
    src = source_path()
    out_dir = output_dir()
    dst = os.path.join(out_dir, FILE_NAME)

    try:
        with open(src, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        sys.stderr.write("main.py: cannot read %s: %s\n" % (src, exc))
        return 1

    os.makedirs(out_dir, exist_ok=True)
    try:
        os.chmod(out_dir, DIR_MODE)
    except OSError as exc:  # folder owned by someone else: the file mode still matters most
        sys.stderr.write("main.py: warning: chmod %s failed: %s\n" % (out_dir, exc))

    tmp = dst + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, FILE_MODE)
    try:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, FILE_MODE)  # umask may have stripped bits at creation time
    os.replace(tmp, dst)
    os.chmod(dst, FILE_MODE)

    with open(dst, "rb") as fh:
        if fh.read() != data:
            sys.stderr.write("main.py: verification failed for %s\n" % dst)
            return 1
    mode = os.stat(dst).st_mode & 0o777
    if mode != FILE_MODE:
        sys.stderr.write("main.py: unexpected mode %o on %s\n" % (mode, dst))
        return 1
    print("copied %d bytes to %s (mode %o)" % (len(data), dst, mode))
    return 0


if __name__ == "__main__":
    sys.exit(main())
