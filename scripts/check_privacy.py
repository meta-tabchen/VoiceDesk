"""Check staged Git blobs or a source ZIP without extracting files.

Usage: python scripts/check_privacy.py [--syntax] [--zip FILE]
No network calls or third-party dependencies. Review screenshots and example
data manually too. Pattern matching cannot establish complete anonymization.
"""
import argparse
import re
from pathlib import Path, PurePosixPath
import stat
import struct
import subprocess
import sys
import zipfile
import zlib

ROOT = Path(__file__).resolve().parents[1]
MAX_BYTES = 8 * 1024 * 1024
MAX_TOTAL = 128 * 1024 * 1024
IMAGES = {"docs/images/home.png", "docs/images/settings.png"}
TEXT = {".py", ".ps1", ".cmd", ".js", ".css", ".html", ".md", ".toml",
        ".yml", ".yaml", ".txt", ".sh", ".rst", ".ini"}
SPECIAL = {".gitignore", ".gitattributes", ".editorconfig", "LICENSE", "NOTICE"}
BLOCKED = {".git", ".venv", "__pycache__", "data", "models", "tmp", "vendor",
           "logs", "exports", "recordings", "audio", "node_modules", "dist", "build",
           "private", "backups", "cache", "secrets", ".ssh", ".idea", ".vscode"}
RULES = {
    "possible personal email": r"(?i)\b[\w.+-]+@(?!(?:example\.(?:org|net|com)|[\w.-]+\.invalid|users\.noreply\.github\.com)\b)[\w.-]+\.[a-z]{2,}\b",
    "possible mobile number": r"(?<![\w.])1[3-9]\d{9}(?!\w)",
    "Windows user directory": r"(?i)\b[a-z]:[\\/]+(?:users|documents and settings)[\\/]+[^\\/<>$\s]+",
    "machine-specific workspace": r"(?i)\b[a-z]:[\\/]+(?:codex|voicedesk(?:-local|-oss)?|speakerbench-local)[\\/]+",
    "local home directory": r"(?i)(?:^|[\s'\"(=])/(?:users|home)/[\w.-]+/",
    "private network address": r"(?<![\w.])(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}(?![\w.])",
    "private key": r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    "access token": r"(?<![\w-])(?:gh[pousr]_[\w]{30,}|github_pat_[\w]{30,}|hf_[\w]{25,}|sk-[\w-]{24,}|AKIA[A-Z0-9]{16}|xox[baprs]-[\w-]{16,})",
    "credential in URL": r"(?i)https?://[^\s/@:]+:[^\s/@]+@",
    "literal secret": r"""(?i)\b(?:api[_-]?key|password|access[_-]?token|client[_-]?secret|refresh[_-]?token|pairing[_-]?secret)\b['"]?\s*[:=]\s*['"][\w./+=~-]{12,}['"]""",
    "authorization header": r"(?i)\bBearer\s+[A-Za-z0-9._~-]{24,}",
    "embedded media": r"(?i)data:(?:audio|video|image|application/octet-stream)/?[\w.+-]*;base64,[a-z0-9+/]{128,}",
    "Git LFS pointer": r"^version https://git-lfs\.github\.com/spec/v1",
}
PATTERNS = [(label, re.compile(pattern)) for label, pattern in RULES.items()]


def check_name(name):
    parts = name.split("/")
    if any(not p or p in {".", ".."} or p.endswith((" ", ".")) or
           any(ord(c) < 32 or c in '\\:<>"|?*' for c in p) for p in parts):
        raise ValueError("Unsafe or ambiguous file path")
    if any(p.casefold() in BLOCKED or p.casefold().startswith((".env", ".venv")) for p in parts):
        raise ValueError("Private runtime directory or environment file")


def inspect_png(data):
    """Accept only the two documented screenshots and reject metadata chunks."""
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("Invalid PNG signature")
    offset = 8
    seen = set()
    while offset + 12 <= len(data):
        size, tag = struct.unpack_from(">I4s", data, offset)
        stop = offset + size + 8
        if tag not in {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"sRGB",
                       b"gAMA", b"pHYs", b"cHRM", b"bKGD", b"sBIT"}:
            raise ValueError("Unexpected image metadata; export a clean PNG")
        if stop + 4 > len(data) or zlib.crc32(data[offset+4:stop]) != struct.unpack_from(">I", data, stop)[0]:
            raise ValueError("Invalid PNG chunk")
        if not seen and (tag != b"IHDR" or size != 13):
            raise ValueError("Invalid PNG header")
        seen.add(tag)
        offset = stop + 4
        if tag == b"IEND":
            if size or b"IDAT" not in seen or offset != len(data):
                raise ValueError("Invalid PNG trailer")
            return
    raise ValueError("Truncated PNG")


def inspect(name, data, syntax):
    if name in IMAGES:
        inspect_png(data)
        return
    file = PurePosixPath(name)
    if file.suffix.lower() not in TEXT and file.name not in SPECIAL:
        raise ValueError("Unapproved file type")
    if b"\0" in data:
        raise ValueError("Unexpected binary file")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("Non-UTF-8 file") from None
    for number, line in enumerate(text.splitlines(), 1):
        for label, pattern in PATTERNS:
            if pattern.search(line):
                raise ValueError(f"line {number}: {label}")
    if syntax and file.suffix.lower() == ".py":
        try:
            compile(text, name, "exec")
        except SyntaxError as exc:
            raise ValueError(f"line {exc.lineno}: Python syntax error") from None


def staged():
    # Inspect the index, not untracked user files or unstaged replacements.
    items = subprocess.check_output(["git", "ls-files", "--stage", "-z"], cwd=ROOT)
    with subprocess.Popen(["git", "cat-file", "--batch"], cwd=ROOT, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE) as process:
        for item in items.split(b"\0"):
            if not item:
                continue
            fields, raw = item.split(b"\t", 1)
            mode, oid, stage = fields.split()
            if mode not in (b"100644", b"100755") or stage != b"0":
                raise ValueError("Symlink, submodule or unresolved index entry")
            name = raw.decode("utf-8")
            check_name(name)
            process.stdin.write(oid + b"\n")
            process.stdin.flush()
            header = process.stdout.readline().split()
            if len(header) != 3 or header[:2] != [oid, b"blob"]:
                raise ValueError("Unexpected Git object")
            size = int(header[2])
            if size > MAX_BYTES:
                process.kill()
                raise ValueError("Oversized tracked file")
            data = process.stdout.read(size)
            if len(data) != size or process.stdout.read(1) != b"\n":
                raise ValueError("Incomplete Git object")
            yield name, data
        process.stdin.close()
        if process.wait():
            raise ValueError("Git object scan failed")


def zipped(path):
    # Read members in memory. Do not use extractall, trust archive paths, or
    # permit case collisions that can overwrite files when unpacked on Windows.
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        for item in members:
            if item.orig_filename != item.filename:
                raise ValueError("Ambiguous ZIP member")
            check_name(item.filename.removesuffix("/"))
            mode = stat.S_IFMT(item.external_attr >> 16)
            if mode not in (0, stat.S_IFDIR if item.is_dir() else stat.S_IFREG):
                raise ValueError("Non-regular ZIP member")
            if item.flag_bits & 1 or item.file_size > MAX_BYTES or (item.is_dir() and item.file_size):
                raise ValueError("Encrypted, oversized or malformed ZIP entry")
        files = [item for item in members if not item.is_dir()]
        prefixes = {item.filename.partition("/")[0] for item in files}
        wrapped = (len(prefixes) == 1 and all("/" in item.filename for item in files)
                   and not prefixes.intersection({"docs", "tests", ".github", "scripts"}))
        for item in files:
            name = item.filename.partition("/")[2] if wrapped else item.filename
            with archive.open(item) as stream:
                data = stream.read(MAX_BYTES + 1)
            if len(data) != item.file_size:
                raise ValueError("ZIP entry length mismatch")
            yield name, data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zip", type=Path, help="Check a source ZIP instead of the Git index")
    parser.add_argument("--syntax", action="store_true", help="Also compile Python sources in memory")
    args = parser.parse_args()
    seen = set()
    failures = total = 0
    for name, data in zipped(args.zip) if args.zip else staged():
        if name.casefold() in seen:
            raise ValueError("Colliding file names")
        seen.add(name.casefold())
        total += len(data)
        if total > MAX_TOTAL:
            raise ValueError("Unusually large source tree")
        try:
            inspect(name, data, args.syntax)
        except ValueError as exc:
            # Do not echo matched content or unknown file names into public logs.
            label = name if PurePosixPath(name).suffix in TEXT else f"entry {len(seen)}"
            print(f"FAIL {label}: {exc}", file=sys.stderr)
            failures += 1
    if not seen:
        raise ValueError("No files to inspect")
    print(f"Inspected {len(seen)} files. Failures: {failures}.")
    return int(bool(failures))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError, zipfile.BadZipFile, subprocess.CalledProcessError) as exc:
        print("Check aborted:", str(exc) if type(exc) is ValueError else type(exc).__name__, file=sys.stderr)
        sys.exit(1)
