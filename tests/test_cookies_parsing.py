"""Offline regression tests for cookie parsing and merging."""

import json

import pytest

from bot import cookies


@pytest.mark.parametrize(
    ("field", "value"), [("domain", 5), ("path", 1), ("path", 0), ("name", None), ("value", 5), ("value", None)]
)
def test_json_skips_non_string_fields(field, value):
    good = {"domain": "example.com", "name": "good", "value": "test"}
    bad = {**good, "name": "bad", field: value}

    parsed = cookies.parse_json(json.dumps([bad, good]))

    assert [c.name for c in parsed] == ["good"]


def test_json_skips_fields_that_cannot_be_written_to_netscape():
    good = {"domain": "example.com", "path": "/", "name": "good", "value": "test"}
    invalid = [{**good, field: good[field] + char + "extra"} for field in good for char in ("\t", "\r", "\n", "\ud800")]

    assert [c.name for c in cookies.parse_json(json.dumps([*invalid, good]))] == ["good"]


def test_refresh_merges_other_files_after_a_serialization_error(tmp_path, monkeypatch, caplog):
    manager = cookies.CookieManager(tmp_path / "cookies", tmp_path / "data")
    good = {"domain": "example.com", "name": "good", "value": "test"}
    bad = {**good, "name": "bad", "value": "test-marker"}
    (manager.cookies_dir / "good.json").write_text(json.dumps([good]), encoding="utf-8")
    (manager.cookies_dir / "bad.json").write_text(json.dumps([{**good, "name": "partial"}, bad]), encoding="utf-8")
    cookie_line = cookies.Cookie.line

    def fail_on_bad_cookie(cookie):
        if cookie.name == "bad":
            raise ValueError(cookie.value)
        return cookie_line(cookie)

    monkeypatch.setattr(cookies.Cookie, "line", fail_on_bad_cookie)

    assert manager.refresh()
    assert [c.name for c in cookies.parse_any(manager.merged_path.read_bytes())] == ["good"]
    assert "bad.json" in caplog.text
    assert "test-marker" not in caplog.text


def test_save_upload_refuses_an_all_invalid_file(tmp_path):
    manager = cookies.CookieManager(tmp_path / "cookies", tmp_path / "data")
    data = json.dumps([{"domain": "example.com", "name": "bad", "path": 1}]).encode()

    with pytest.raises(ValueError, match="no cookies found"):
        manager.save_upload("bad.json", data)

    assert not list(manager.cookies_dir.iterdir())


def test_netscape_keeps_empty_expiry_as_a_session_cookie():
    parsed = cookies.parse_netscape(
        "example.com\tFALSE\t/\tTRUE\t\tsession\ttest\n"
        "example.com\tFALSE\t/\tTRUE\tbad\tinvalid\ttest\n"
        "example.com\tFALSE\t/\tTRUE\t0\textra-tab\ttest\textra\n"
    )

    assert [(c.name, c.expires) for c in parsed] == [("session", 0)]


def test_refresh_skips_local_files_over_the_upload_limit(tmp_path, monkeypatch, caplog):
    manager = cookies.CookieManager(tmp_path / "cookies", tmp_path / "data")
    row = b"example.com\tFALSE\t/\tTRUE\t0\tsession\ttest\n"
    monkeypatch.setattr(cookies, "MAX_UPLOAD_BYTES", len(row))
    (manager.cookies_dir / "at-limit.txt").write_bytes(row)
    (manager.cookies_dir / "over-limit.txt").write_bytes(row + b"\n")

    assert manager.refresh()
    assert [entry["file"] for entry in manager.status()] == ["at-limit.txt"]
    assert "over-limit.txt ignored: file is too large" in caplog.text


def test_netscape_keeps_bom_crlf_httponly_and_space_mangled_pastes():
    parsed = cookies.parse_any(
        b"\xef\xbb\xbf# Netscape HTTP Cookie File\r\n"
        b"#HttpOnly_.example.com\tTRUE\t/\tTRUE\t0\tprivate\ttest\r\n"
        b"example.com FALSE / TRUE 0 pasted test value\r\n"
    )

    assert [(c.name, c.value, c.http_only) for c in parsed] == [
        ("private", "test", True),
        ("pasted", "test value", False),
    ]


def test_json_wrapper_preserves_missing_zero_and_fractional_expiry():
    good = {"host": "example.com", "name": "good"}
    data = {"cookies": [good, {**good, "expirationDate": 0}, {**good, "expirationDate": 2_000_000_000.5}]}

    parsed = cookies.parse_any(b"\xef\xbb\xbf" + json.dumps(data).encode())

    assert [c.expires for c in parsed] == [0, 0, 2_000_000_000]
