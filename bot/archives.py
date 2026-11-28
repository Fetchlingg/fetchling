"""Safe handling of archives sent to the bot (untrusted input)."""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath

_TAR_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")
_SEVENZ_SUFFIXES = (".7z", ".rar")
_SPLIT_RE = re.compile(r"\.(zip|7z)\.\d{3}$|\.part0*1\.rar$")
_CHUNK = 64 * 1024
_SEVENZ_TIMEOUT = 300


class ArchiveError(Exception):
    """code: too_many, too_large, unsafe, password, corrupt or unsupported."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code


def _seven_zip() -> str | None:
    return shutil.which("7z") or shutil.which("7zz")


def _kind(path: Path) -> str | None:
    name = path.name.lower()
    if name.endswith(".zip"):
        return "zip"
    if name.endswith(_TAR_SUFFIXES):
        return "tar"
    if name.endswith(_SEVENZ_SUFFIXES) or _SPLIT_RE.search(name):
        return "7z"
    return None


def is_archive(path: str | Path) -> bool:
    kind = _kind(Path(path))
    if kind == "7z":
        return _seven_zip() is not None
    return kind is not None


def _safe_rel(name: str) -> PurePosixPath:
    """Validate an archive member name and return it as a relative path."""
    norm = name.replace("\\", "/")
    if not norm or "\x00" in norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise ArchiveError("unsafe", f"absolute path: {name!r}")
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise ArchiveError("unsafe", f"path traversal: {name!r}")
    return PurePosixPath(*parts)


class _Budget:
    """Tracks entry count and bytes actually written."""

    def __init__(self, max_files: int, max_total: int) -> None:
        self.max_files, self.max_total = max_files, max_total
        self.files = 0
        self.declared = 0
        self.written = 0

    def add_entry(self, declared: int) -> None:
        self.files += 1
        self.declared += max(declared, 0)
        if self.files > self.max_files:
            raise ArchiveError("too_many")
        if self.declared > self.max_total:
            raise ArchiveError("too_large")

    def add_written(self, n: int) -> None:
        self.written += n
        if self.written > self.max_total:
            raise ArchiveError("too_large")


def _write_stream(src, target: Path, budget: _Budget) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "wb") as out:
        while chunk := src.read(_CHUNK):
            budget.add_written(len(chunk))
            out.write(chunk)


def _target(dest: Path, rel: PurePosixPath) -> Path:
    target = (dest / Path(*rel.parts)).resolve()
    if not target.is_relative_to(dest.resolve()):
        raise ArchiveError("unsafe", "escapes destination")
    return target


def _extract_zip(path: Path, dest: Path, budget: _Budget, password: str | None,
                 written: list[Path]) -> None:
    pwd = password.encode() if password else None
    with zipfile.ZipFile(path) as zf:
        infos = [i for i in zf.infolist() if not i.is_dir()]
        for info in zf.infolist():
            _safe_rel(info.filename)
            fmt = stat.S_IFMT(info.external_attr >> 16)
            if fmt and fmt not in (stat.S_IFREG, stat.S_IFDIR):
                raise ArchiveError("unsafe", f"special file: {info.filename!r}")
        for info in infos:
            budget.add_entry(info.file_size)
        for info in infos:
            target = _target(dest, _safe_rel(info.filename))
            with zf.open(info, pwd=pwd) as src:
                written.append(target)
                _write_stream(src, target, budget)


def _extract_tar(path: Path, dest: Path, budget: _Budget, written: list[Path]) -> None:
    # Members are streamed out by hand (never tf.extractall), so links and
    # special files cannot be materialised; the filter would be redundant.
    with tarfile.open(path, "r:*") as tf:
        members = tf.getmembers()
        for m in members:
            _safe_rel(m.name)
            if not (m.isfile() or m.isdir()):
                raise ArchiveError("unsafe", f"link or special file: {m.name!r}")
        files = [m for m in members if m.isfile()]
        for m in files:
            budget.add_entry(m.size)
        for m in files:
            target = _target(dest, _safe_rel(m.name))
            src = tf.extractfile(m)
            if src is None:
                raise ArchiveError("corrupt")
            written.append(target)
            with src:
                _write_stream(src, target, budget)


def _run_7z(binary: str, args: list[str]) -> subprocess.CompletedProcess:
    try:
        return subprocess.run([binary, *args], capture_output=True, text=True,
                              timeout=_SEVENZ_TIMEOUT, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise ArchiveError("corrupt", "7z timed out") from exc


def _extract_7z(path: Path, dest: Path, budget: _Budget, password: str | None,
                written: list[Path]) -> None:
    binary = _seven_zip()
    if binary is None:
        raise ArchiveError("unsupported", "no 7z binary")
    pw = "-p" + (password or "")
    src = str(path.resolve())
    # Cheap pre-check of declared sizes before anything is written.
    listing = _run_7z(binary, ["l", "-slt", pw, src])
    text = (listing.stdout + listing.stderr).lower()
    if "wrong password" in text or "enter password" in text:
        raise ArchiveError("password")
    sizes = [int(m) for m in re.findall(r"^Size = (\d+)$", listing.stdout, re.M)]
    if len(sizes) > budget.max_files + 1:
        raise ArchiveError("too_many")
    if sum(sizes) > budget.max_total:
        raise ArchiveError("too_large")

    tmp = Path(tempfile.mkdtemp(dir=dest, prefix=".x7z-"))
    try:
        res = _run_7z(binary, ["x", "-y", pw, f"-o{tmp}", src])
        out = (res.stdout + res.stderr).lower()
        if "wrong password" in out or "enter password" in out:
            raise ArchiveError("password")
        if res.returncode not in (0, 1):
            raise ArchiveError("corrupt", out[-200:])
        moves: list[tuple[Path, PurePosixPath]] = []
        for root, dirs, names in os.walk(tmp, followlinks=False):
            for n in dirs + names:
                if (Path(root) / n).is_symlink():
                    raise ArchiveError("unsafe", "symlink in archive")
            for n in names:
                p = Path(root) / n
                st = p.lstat()
                if not stat.S_ISREG(st.st_mode):
                    raise ArchiveError("unsafe", "special file in archive")
                budget.add_entry(st.st_size)
                budget.add_written(st.st_size)
                moves.append((p, _safe_rel(p.relative_to(tmp).as_posix())))
        for p, rel in moves:
            target = _target(dest, rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            written.append(target)
            shutil.move(str(p), str(target))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _cleanup(dest: Path, existed: bool, written: list[Path]) -> None:
    if not existed:
        shutil.rmtree(dest, ignore_errors=True)
        return
    for p in written:
        try:
            p.unlink()
        except OSError:
            pass


def extract(path: str | Path, dest_dir: str | Path, *, max_files: int = 200,
            max_total_bytes: int, password: str | None = None) -> list[Path]:
    """Extract an untrusted archive into dest_dir; regular files only."""
    path, dest = Path(path), Path(dest_dir)
    kind = _kind(path)
    if kind is None or (kind == "7z" and _seven_zip() is None):
        raise ArchiveError("unsupported")
    existed = dest.exists()
    dest.mkdir(parents=True, exist_ok=True)
    budget = _Budget(max_files, max_total_bytes)
    written: list[Path] = []
    try:
        if kind == "zip":
            _extract_zip(path, dest, budget, password, written)
        elif kind == "tar":
            _extract_tar(path, dest, budget, written)
        else:
            _extract_7z(path, dest, budget, password, written)
    except ArchiveError:
        _cleanup(dest, existed, written)
        raise
    except RuntimeError as exc:  # zipfile: password required / bad password
        _cleanup(dest, existed, written)
        if "password" in str(exc).lower():
            raise ArchiveError("password") from exc
        raise ArchiveError("corrupt", str(exc)) from exc
    except NotImplementedError as exc:
        _cleanup(dest, existed, written)
        raise ArchiveError("unsupported", str(exc)) from exc
    except (zipfile.BadZipFile, tarfile.TarError, zlib.error, EOFError, OSError) as exc:
        _cleanup(dest, existed, written)
        raise ArchiveError("corrupt", str(exc)) from exc
    return sorted({p for p in written if p.is_file() and not p.is_symlink()})


def make_zip(files: list[Path], dest: str | Path, *, max_total_bytes: int) -> Path:
    """Zip regular files under flat, de-duplicated names."""
    dest = Path(dest)
    files = [Path(f) for f in files]
    if any(not f.is_file() or f.is_symlink() for f in files):
        raise ArchiveError("unsafe", "only regular files can be zipped")
    if sum(f.stat().st_size for f in files) > max_total_bytes:
        raise ArchiveError("too_large")
    used: set[str] = set()
    try:
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in files:
                name, n = f.name, 2
                while name.lower() in used:
                    name = f"{f.stem} ({n}){f.suffix}"
                    n += 1
                used.add(name.lower())
                zf.write(f, name)
    except OSError as exc:
        dest.unlink(missing_ok=True)
        raise ArchiveError("corrupt", str(exc)) from exc
    return dest
