from pathlib import Path

import pytest

from vela_core.changes import TurnChanges, undo
from vela_core.scope import OutOfScope, Scope


def test_folder_scope_contains_by_path_not_prefix(tmp_path):
    a, b = tmp_path / "工作", tmp_path / "工作2"
    a.mkdir(), b.mkdir()
    (b / "x.txt").write_text("x")
    s = Scope()
    s.add(str(a))
    assert s.writable(str(a / "new.txt"))
    with pytest.raises(OutOfScope):
        s.readable(str(b / "x.txt"))


def test_file_scope_allows_creating_next_to_it_but_not_touching_neighbours(tmp_path):
    f, other = tmp_path / "表.xlsx", tmp_path / "别人的.xlsx"
    f.write_bytes(b"1"), other.write_bytes(b"2")
    s = Scope()
    assert s.add(str(f)) == "file"
    assert s.readable(str(f)) == f
    assert s.writable(str(tmp_path / "汇总.xlsx"))
    with pytest.raises(OutOfScope):
        s.readable(str(other))
    with pytest.raises(OutOfScope):
        s.writable(str(other))


def test_adding_parent_folder_absorbs_files(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("a")
    s = Scope()
    s.add(str(f))
    s.add(str(tmp_path))
    assert s.files == [] and s.folders == [tmp_path]


def test_undo_restores_and_trashes_new_files(tmp_path):
    old, new = tmp_path / "old.txt", tmp_path / "new.txt"
    old.write_text("before")
    tc = TurnChanges(tmp_path / "snap")
    tc.before_write(old)
    old.write_text("after")
    tc.before_write(new)
    new.write_text("hi")
    tc.finalize()
    res = undo(tc, tmp_path / "trash")
    assert old.read_text() == "before" and not new.exists()
    assert len(res["removed"]) == 1 and len(res["restored"]) == 1


def test_undo_skips_file_changed_afterwards(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("v1")
    tc = TurnChanges(tmp_path / "snap")
    tc.before_write(f)
    f.write_text("v2")
    tc.finalize()
    f.write_text("v3 用户后来手改的")
    res = undo(tc, tmp_path / "trash")
    assert f.read_text() == "v3 用户后来手改的" and res["skipped"]


def test_script_run_changes_are_recorded_and_undoable(tmp_path):
    root = tmp_path / "d"
    root.mkdir()
    (root / "a.csv").write_text("1")
    tc = TurnChanges(tmp_path / "snap")
    before = tc.snapshot_folder(root)
    (root / "a.csv").write_text("2，被脚本原地改了")
    (root / "b.csv").write_text("new")
    changed = tc.diff_folder(root, before)
    assert sorted(Path(c).name for c in changed) == ["a.csv", "b.csv"]
    tc.finalize()
    undo(tc, tmp_path / "trash")
    assert (root / "a.csv").read_text() == "1" and not (root / "b.csv").exists()
    assert len(list((tmp_path / "snap").glob("pre_*"))) == 1  # 没被动过的预备份会删掉，只留 a.csv 的
