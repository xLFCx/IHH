import pytest

from contrib import validate


def payload(*files, **over):
    data = {
        "base": "abc123",
        "title": "Tidy the header",
        "description": "Why and what.",
        "files": list(files) or [{"path": "kit/static/style.css", "content": "a{}\n"}],
    }
    data.update(over)
    return data


def test_clean_submission_in_lane_needs_nobody():
    clean, reasons = validate.check(payload(), "design")
    assert reasons == [] and clean["files"][0]["path"] == "kit/static/style.css"


@pytest.mark.parametrize(
    "lane,path,ok",
    [
        ("design", "kit/static/app.js", True),
        ("design", "kit/templates/base.html", True),
        ("design", "kit/templates/board.html", False),
        ("ux", "kit/templates/board.html", True),
        ("ux", "kit/web.py", True),
        ("ux", "kit/templates/base.html", False),
        ("ux", "kit/templates/admin/index.html", False),
        ("admin", "kit/admin.py", True),
        ("admin", "kit/templates/admin/users.html", True),
        ("admin", "kit/auth.py", False),
        ("login", "kit/auth.py", True),
        ("login", "kit/templates/auth/signin.html", True),
        ("login", "kit/web.py", False),
        ("design", "tests/test_design_header.py", True),
        ("design", "tests/conftest.py", False),
        ("lead", "kit/pipeline.py", True),
        ("lead", "requirements.txt", False),
    ],
)
def test_lanes(lane, path, ok):
    assert validate.in_lane(path, lane) is ok


def test_out_of_lane_waits_for_the_op():
    _, reasons = validate.check(
        payload({"path": "kit/pipeline.py", "content": "x = 1\n"}), "design"
    )
    assert reasons == ["kit/pipeline.py is outside the design lane"]


def test_dependencies_and_scripts_wait_for_the_op():
    _, reasons = validate.check(
        payload({"path": "requirements.txt", "content": "flask\n"}), "lead"
    )
    assert reasons == ["requirements.txt is outside the code folders"]


def test_a_deletion_is_allowed_and_carries_no_content():
    clean, _ = validate.check(
        payload({"path": "kit/static/old.css", "deleted": True}), "design"
    )
    assert clean["files"] == [{"path": "kit/static/old.css", "deleted": True}]


@pytest.mark.parametrize(
    "path",
    [
        "../etc/passwd",
        "kit/../../x",
        "/etc/passwd",
        "kit\\web.py",
        "kit//web.py",
        "./kit/web.py",
        "kit/.hidden",
        ".env",
        "kit/prod.env",
        "kit/web.py\x00.txt",
        "",
        "k" * 300,
        7,
    ],
)
def test_unsafe_paths_are_refused_outright(path):
    with pytest.raises(validate.Invalid):
        validate.check(payload({"path": path, "content": "x"}), "lead")


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        payload(title=""),
        payload(title="t" * 200),
        payload(description="d" * 5000),
        payload(base=""),
        payload(files=[]),
        payload(files="kit/web.py"),
        payload({"path": "kit/a.py"}),
        payload({"path": "kit/a.py", "content": 5}),
        payload({"path": "kit/a.py", "content": "x", "deleted": True}),
        payload({"path": "kit/a.py", "content": "bin\x00ary"}),
        payload(
            {"path": "kit/a.py", "content": "x"}, {"path": "kit/a.py", "content": "y"}
        ),
        payload({"path": "kit/a.py", "content": "x" * (validate.MAX_FILE_BYTES + 1)}),
        payload(
            *[
                {"path": f"kit/f{i}.py", "content": "x"}
                for i in range(validate.MAX_FILES + 1)
            ]
        ),
    ],
)
def test_malformed_submissions_are_refused_outright(bad):
    with pytest.raises(validate.Invalid):
        validate.check(bad, "lead")


def test_total_size_is_capped():
    big = "x" * (validate.MAX_FILE_BYTES - 10)
    files = [{"path": f"kit/f{i}.py", "content": big} for i in range(3)]
    with pytest.raises(validate.Invalid, match="too large"):
        validate.check(payload(*files), "lead")


@pytest.mark.parametrize(
    "over",
    [
        {"title": "Fix\n20261017120000-abc123  awaiting_review"},
        {"title": "Fix \x1b[1A\x1b[2K gone"},
        {"description": "ok\x1b[2J"},
        {"description": "right‮left"},
        {"title": "bell\x07"},
    ],
)
def test_text_that_could_redraw_the_reviewers_screen_is_refused(over):
    with pytest.raises(validate.Invalid):
        validate.check(payload(**over), "lead")


def test_a_description_may_have_several_lines():
    clean, _ = validate.check(payload(description="one\ntwo\n\tthree"), "lead")
    assert clean["description"] == "one\ntwo\n\tthree"


@pytest.mark.parametrize(
    "path",
    ["kit/a b.py", "kit/‮a.py", "kit/café.py", "kit/a\x7f.py", "kit/a$b.py"],
)
def test_paths_use_a_plain_character_set(path):
    with pytest.raises(validate.Invalid):
        validate.check(payload({"path": path, "content": "x"}), "lead")


def test_a_file_cannot_also_be_a_folder():
    files = [
        {"path": "kit/static/a", "content": "x"},
        {"path": "kit/static/a/b", "content": "y"},
    ]
    with pytest.raises(validate.Invalid, match="both a file and a folder"):
        validate.check(payload(*files), "lead")


def test_content_that_cannot_be_stored_as_text_is_refused():
    with pytest.raises(validate.Invalid):
        validate.check(payload({"path": "kit/a.py", "content": "bad \ud800"}), "lead")


def test_changing_or_deleting_an_existing_test_waits_for_the_op():
    existing = frozenset({"tests/test_security.py"})
    for item in (
        {"path": "tests/test_security.py", "content": "x = 1\n"},
        {"path": "tests/test_security.py", "deleted": True},
    ):
        _, reasons = validate.check(payload(item), "design", existing)
        assert reasons == [
            "tests/test_security.py is an existing test; changing it waits for the op"
        ]
    _, reasons = validate.check(
        payload({"path": "tests/test_new.py", "content": "x = 1\n"}), "design", existing
    )
    assert reasons == []
    _, reasons = validate.check(
        payload({"path": "tests/test_security.py", "content": "x = 1\n"}),
        "lead",
        existing,
    )
    assert reasons == []
