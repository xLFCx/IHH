import tarfile

import pytest

from contrib import store
from kit import config, version


def submit(root, base, state="received", who="Ana"):
    files = [{"path": "kit/web.py", "content": "PAGE = 2\n"}]
    return store.create_patch(root, who, "ux", base, "Title", "Why", files, state, [])


def test_publish_makes_a_snapshot_a_manifest_and_a_bundle(src, root):
    base = store.publish_base(src, root)
    assert base == version.tree_id(src) == store.current_base(root)
    tree = store.base_dir(root, base) / "tree"
    assert (tree / "kit" / "web.py").read_text() == "PAGE = 1\n"
    assert (tree / "CLAUDE.md").read_text() == "Rules\n"
    assert not (tree / "team").exists() and not (tree / "app.env").exists()
    with tarfile.open(store.base_dir(root, base) / "bundle.tar.gz") as tar:
        names = sorted(tar.getnames())
    assert "kit/web.py" in names and "CLAUDE.md" in names and "app.env" not in names


def test_publishing_the_same_source_twice_gives_identical_bytes(src, root, tmp_path):
    first = store.publish_base(src, root)
    other = tmp_path / "data2"
    assert store.publish_base(src, other) == first
    a = (store.base_dir(root, first) / "bundle.tar.gz").read_bytes()
    assert a == (store.base_dir(other, first) / "bundle.tar.gz").read_bytes()


@pytest.mark.parametrize(
    "text", ["HOST = '10.0.0.67'\n", "# see pve-forge\n", "PATH = '/root/x'\n"]
)
def test_publish_refuses_source_that_names_the_fleet(src, root, text):
    (src / "kit" / "web.py").write_text(text)
    with pytest.raises(store.FleetDetail, match="kit/web.py"):
        store.publish_base(src, root)
    assert store.current_base(root) is None


def test_the_real_kit_names_nothing_from_the_fleet():
    assert store.fleet_details(config.ROOT) == []


def test_patch_round_trip(src, root):
    base = store.publish_base(src, root)
    meta = submit(root, base)
    assert meta["state"] == "received" and meta["files"] == [
        {"path": "kit/web.py", "deleted": False}
    ]
    saved = store.patch_dir(root, meta["id"]) / "files" / "kit" / "web.py"
    assert saved.read_text() == "PAGE = 2\n"
    assert store.get_patch(root, meta["id"])["title"] == "Title"
    assert [m["id"] for m in store.list_patches(root)] == [meta["id"]]
    assert store.recent_count(root, "Ana", 3600) == 1
    assert store.recent_count(root, "Ben", 3600) == 0


def test_set_state_records_note_and_checks(src, root):
    meta = submit(root, store.publish_base(src, root))
    out = store.set_state(
        root, meta["id"], "checks_failed", "see output", {"tests": "1 failed"}
    )
    assert (out["state"], out["note"], out["checks"]) == (
        "checks_failed",
        "see output",
        {"tests": "1 failed"},
    )
    with pytest.raises(ValueError):
        store.set_state(root, meta["id"], "shipped")


@pytest.mark.parametrize("pid", ["../x", "", "20261017120000-zzzzzz", "a/b"])
def test_bad_ids_find_nothing(root, pid):
    assert store.get_patch(root, pid) is None


def test_a_new_base_marks_waiting_patches_stale(src, root):
    base = store.publish_base(src, root)
    waiting = submit(root, base, "awaiting_review")
    done = submit(root, base, "accepted")
    (src / "kit" / "web.py").write_text("PAGE = 3\n")
    new = store.publish_base(src, root)
    assert new != base
    assert store.get_patch(root, waiting["id"])["state"] == "stale"
    assert new in store.get_patch(root, waiting["id"])["note"]
    assert store.get_patch(root, done["id"])["state"] == "accepted"


def test_a_failed_write_leaves_nothing_behind(src, root):
    base = store.publish_base(src, root)
    files = [
        {"path": "kit/a", "content": "x"},
        {"path": "kit/a/b", "content": "y"},
    ]
    with pytest.raises(OSError):
        store.create_patch(root, "Ana", "ux", base, "T", "d", files, "received", [])
    assert list((root / "patches").iterdir()) == []


@pytest.mark.parametrize(
    "text",
    [
        "a = '172.16.4.2'\n",
        "p = '/var/www/x'\n",
        "p = '/opt/thing/x'\n",
        "u = 'svc-web'\n",
        "# like wcagrepair\n",
        "# sitedialect\n",
    ],
)
def test_the_fleet_scan_knows_more_of_the_fleet(src, root, text):
    (src / "kit" / "web.py").write_text(text)
    with pytest.raises(store.FleetDetail):
        store.publish_base(src, root)
