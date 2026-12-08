"""Staff set a referral's need tags by hand; the resources follow those tags.

Nothing is inferred: tags come from the packet reading until an editor saves a
set, and from then on the editor's set is used.
"""

import pytest

from kit import needs, pipeline, schema, web


@pytest.fixture
def rid(conn, settings, kit_rules, sample):
    referral_id, _ = pipeline.ingest_pdf(
        conn, settings, sample("01-clean-orange"), "01-clean-orange.pdf", "upload"
    )
    pipeline.process(conn, settings, kit_rules, referral_id)
    return referral_id


@pytest.fixture
def client(settings, kit_rules):
    app = web.create_app(settings, kit_rules)
    app.config["TESTING"] = True
    return app.test_client()


def test_without_a_saved_set_the_packet_tags_are_used(conn, rid):
    assert needs.latest(conn, rid) is None
    assert needs.effective(conn, rid, ["benefits", "id_documents"]) == [
        "benefits",
        "id_documents",
    ]


def test_a_saved_set_replaces_the_packet_tags_and_records_who(conn, rid):
    needs.save(conn, rid, ["domestic_violence", "shelter"], "Dana")
    assert needs.effective(conn, rid, ["benefits"]) == ["shelter", "domestic_violence"]
    saved = needs.latest(conn, rid)
    assert saved["tags"] == ["shelter", "domestic_violence"]
    assert saved["set_by"] == "Dana" and saved["set_at"]


def test_saving_no_tags_means_no_needs(conn, rid):
    needs.save(conn, rid, [], "Dana")
    assert needs.effective(conn, rid, ["benefits"]) == []


def test_the_newest_save_wins_and_history_is_kept(conn, rid):
    needs.save(conn, rid, ["food"], "Dana")
    needs.save(conn, rid, ["shelter"], "Lee")
    assert needs.effective(conn, rid, []) == ["shelter"]
    count = conn.execute(
        "SELECT COUNT(*) FROM need_set WHERE referral_id = ?", (rid,)
    ).fetchone()[0]
    assert count == 2


def test_an_unknown_tag_is_refused_and_nothing_is_saved(conn, rid):
    with pytest.raises(ValueError, match="meals"):
        needs.save(conn, rid, ["food", "meals"], "Dana")
    assert needs.latest(conn, rid) is None


def test_an_unknown_referral_is_refused(conn):
    with pytest.raises(LookupError):
        needs.save(conn, 9999, ["food"], "Dana")


def test_editor_ticks_tags_and_the_page_shows_their_resources(client, rid):
    response = client.post(
        f"/referrals/{rid}/needs", data={"tag": ["shelter", "domestic_violence"]}
    )
    assert response.status_code == 302
    page = client.get(f"/referrals/{rid}").get_data(as_text=True)
    assert "National Domestic Violence Hotline" in page
    assert "Yale Navigation Center" in page
    assert "County of Orange Social Services Agency" not in page
    assert "Needs set by coordinator" in page


def test_the_picker_lists_every_tag_with_the_current_ones_ticked(client, rid):
    page = client.get(f"/referrals/{rid}").get_data(as_text=True)
    for tag in schema.NEED_TAGS:
        assert f'value="{tag}"' in page, tag
    assert 'value="benefits" checked' in page
    assert 'value="shelter" checked' not in page
    assert "Needs as read from the packet" in page


def test_an_unknown_tag_in_the_form_is_a_400(client, conn, rid):
    response = client.post(f"/referrals/{rid}/needs", data={"tag": ["meals"]})
    assert response.status_code == 400
    assert needs.latest(conn, rid) is None


def test_a_visitor_who_is_not_an_editor_cannot_save(make_settings, kit_rules, conn):
    settings = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40)
    app = web.create_app(settings, kit_rules)
    app.config["TESTING"] = True
    response = app.test_client().post("/referrals/1/needs", data={"tag": ["food"]})
    assert response.status_code == 403


def _table_exists(conn) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'need_set'"
    ).fetchone()
    return row is not None


def test_an_existing_database_without_the_table_starts_and_serves(
    conn, settings, kit_rules, sample
):
    # A kit.db from before this change: referral data, no need_set table.
    referral_id, _ = pipeline.ingest_pdf(
        conn, settings, sample("01-clean-orange"), "01-clean-orange.pdf", "upload"
    )
    pipeline.process(conn, settings, kit_rules, referral_id)
    conn.execute("DROP TABLE IF EXISTS need_set")
    conn.commit()
    assert not _table_exists(conn)
    app = web.create_app(settings, kit_rules)
    app.config["TESTING"] = True
    page = app.test_client().get(f"/referrals/{referral_id}")
    assert page.status_code == 200
    assert "Needs as read from the packet" in page.get_data(as_text=True)


def test_a_database_that_already_has_saved_needs_keeps_them_on_restart(
    conn, settings, kit_rules, rid
):
    needs.save(conn, rid, ["veterans"], "Dana")
    for _ in range(2):  # two restarts against the same file
        app = web.create_app(settings, kit_rules)
        app.config["TESTING"] = True
        page = app.test_client().get(f"/referrals/{rid}").get_data(as_text=True)
        assert "Needs set by Dana" in page
        assert "Orange County Veterans Service Office" in page
    assert _table_exists(conn)
