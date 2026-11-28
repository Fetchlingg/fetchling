import io
import shutil
import tarfile
import zipfile

import pytest

from bot import archives
from bot.archives import ArchiveError, extract, is_archive, make_zip

BIG = 10_000_000


def _zip(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def test_zip_extract(tmp_path):
    z = _zip(tmp_path / "a.zip", {"one.txt": b"1", "sub/two.txt": b"22"})
    files = extract(z, tmp_path / "out", max_total_bytes=BIG)
    assert [p.name for p in files] == ["one.txt", "two.txt"]
    assert (tmp_path / "out" / "sub" / "two.txt").read_bytes() == b"22"


def test_tar_extract(tmp_path):
    t = tmp_path / "a.tar.gz"
    with tarfile.open(t, "w:gz") as tf:
        info = tarfile.TarInfo("d/x.txt")
        info.size = 3
        tf.addfile(info, io.BytesIO(b"abc"))
    files = extract(t, tmp_path / "out", max_total_bytes=BIG)
    assert [p.name for p in files] == ["x.txt"]
    assert files[0].read_bytes() == b"abc"


@pytest.mark.parametrize("name", ["../evil.txt", "a/../../evil.txt", "/abs.txt", "C:/abs.txt"])
def test_unsafe_zip_names(tmp_path, name):
    z = _zip(tmp_path / "a.zip", {name: b"x"})
    with pytest.raises(ArchiveError) as e:
        extract(z, tmp_path / "out", max_total_bytes=BIG)
    assert e.value.code == "unsafe"
    assert not (tmp_path / "evil.txt").exists()


def test_tar_symlink_refused(tmp_path):
    t = tmp_path / "a.tar"
    with tarfile.open(t, "w") as tf:
        info = tarfile.TarInfo("link")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(ArchiveError) as e:
        extract(t, tmp_path / "out", max_total_bytes=BIG)
    assert e.value.code == "unsafe"


def test_too_large_declared(tmp_path):
    z = _zip(tmp_path / "a.zip", {"big.bin": b"\0" * 5000})
    with pytest.raises(ArchiveError) as e:
        extract(z, tmp_path / "out", max_total_bytes=1000)
    assert e.value.code == "too_large"
    assert not (tmp_path / "out").exists()


def test_too_large_counts_written_bytes(tmp_path):
    # A stream longer than its declared size must still hit the cap.
    budget = archives._Budget(10, 1000)
    budget.add_entry(10)
    with pytest.raises(ArchiveError) as e:
        archives._write_stream(io.BytesIO(b"\0" * 5000), tmp_path / "x.bin", budget)
    assert e.value.code == "too_large"


def test_too_many(tmp_path):
    z = _zip(tmp_path / "a.zip", {f"{i}.txt": b"x" for i in range(5)})
    with pytest.raises(ArchiveError) as e:
        extract(z, tmp_path / "out", max_files=3, max_total_bytes=BIG)
    assert e.value.code == "too_many"


def test_corrupt_and_unsupported(tmp_path):
    bad = tmp_path / "bad.zip"
    bad.write_bytes(b"not a zip")
    with pytest.raises(ArchiveError) as e:
        extract(bad, tmp_path / "o1", max_total_bytes=BIG)
    assert e.value.code == "corrupt"
    txt = tmp_path / "a.txt"
    txt.write_text("x")
    with pytest.raises(ArchiveError) as e:
        extract(txt, tmp_path / "o2", max_total_bytes=BIG)
    assert e.value.code == "unsupported"


def test_password_error_mapping(tmp_path, monkeypatch):
    z = _zip(tmp_path / "a.zip", {"a.txt": b"x"})

    def boom(self, *a, **k):
        raise RuntimeError("File 'a.txt' is encrypted, password required for extraction")

    monkeypatch.setattr(zipfile.ZipFile, "open", boom)
    with pytest.raises(ArchiveError) as e:
        extract(z, tmp_path / "out", max_total_bytes=BIG)
    assert e.value.code == "password"


def test_is_archive(monkeypatch):
    assert is_archive("x.zip") and is_archive("x.TAR.GZ") and is_archive("x.tgz")
    assert not is_archive("x.mp4")
    monkeypatch.setattr(archives, "_seven_zip", lambda: None)
    assert not is_archive("x.7z") and not is_archive("x.rar")
    monkeypatch.setattr(archives, "_seven_zip", lambda: "7z")
    assert is_archive("x.7z") and is_archive("x.part1.rar") and is_archive("x.zip.001")


def test_make_zip_dedup_and_cap(tmp_path):
    a = tmp_path / "a" / "f.txt"
    b = tmp_path / "b" / "f.txt"
    for p, d in ((a, b"1"), (b, b"22")):
        p.parent.mkdir()
        p.write_bytes(d)
    out = make_zip([a, b], tmp_path / "o.zip", max_total_bytes=BIG)
    with zipfile.ZipFile(out) as zf:
        assert sorted(zf.namelist()) == ["f (2).txt", "f.txt"]
    with pytest.raises(ArchiveError) as e:
        make_zip([a, b], tmp_path / "p.zip", max_total_bytes=2)
    assert e.value.code == "too_large"


@pytest.mark.skipif(not (shutil.which("7z") or shutil.which("7zz")), reason="no 7z binary")
def test_7z_roundtrip(tmp_path):
    import subprocess
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.txt").write_text("hello")
    archive = tmp_path / "a.7z"
    subprocess.run([archives._seven_zip(), "a", str(archive), str(src / "a.txt")],
                   check=True, capture_output=True)
    files = extract(archive, tmp_path / "out", max_total_bytes=BIG)
    assert [p.name for p in files] == ["a.txt"]
