import pytest

from cbrd_dup.store import write_text_atomic


def test_write_text_atomic_replaces_without_leaving_temp_files(tmp_path):
    target = tmp_path / "nested" / "out.json"
    write_text_atomic(target, "first")
    assert target.read_text(encoding="utf-8") == "first"
    write_text_atomic(target, "second")
    assert target.read_text(encoding="utf-8") == "second"
    assert [p.name for p in target.parent.iterdir()] == ["out.json"]


def test_write_text_atomic_cleans_up_temp_file_on_error(tmp_path, monkeypatch):
    target = tmp_path / "out.json"

    def fail_replace(self, dst):
        raise OSError("replace failed")

    monkeypatch.setattr("pathlib.Path.replace", fail_replace)
    with pytest.raises(OSError, match="replace failed"):
        write_text_atomic(target, "payload")
    assert list(tmp_path.iterdir()) == []
