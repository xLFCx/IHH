from kit import config, version


def make_tree(root):
    (root / "kit").mkdir()
    (root / "kit" / "a.py").write_text("x = 1\n")
    (root / "kit" / "__pycache__").mkdir()
    (root / "kit" / "__pycache__" / "a.pyc").write_bytes(b"\x00")
    (root / "data").mkdir()
    (root / "data" / "kit.db").write_bytes(b"db")
    (root / "README.md").write_text("hi\n")
    (root / "app.env").write_text("SECRET=1\n")


def test_manifest_lists_source_only(tmp_path):
    make_tree(tmp_path)
    assert sorted(version.manifest(tmp_path)) == ["README.md", "kit/a.py"]


def test_id_changes_with_content_and_is_stable(tmp_path):
    make_tree(tmp_path)
    first = version.tree_id(tmp_path)
    assert first == version.tree_id(tmp_path) and len(first) == 16
    (tmp_path / "kit" / "a.py").write_text("x = 2\n")
    assert version.tree_id(tmp_path) != first


def test_symlinks_are_not_followed(tmp_path):
    make_tree(tmp_path)
    (tmp_path / "kit" / "link.py").symlink_to(tmp_path / "app.env")
    assert "kit/link.py" not in version.manifest(tmp_path)


def test_real_tree_has_an_id():
    assert len(version.tree_id(config.ROOT)) == 16
