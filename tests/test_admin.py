from kit import web


def test_admin_page_shows_status_to_an_editor(settings, kit_rules):
    client = web.create_app(settings, kit_rules).test_client()
    html = client.get("/admin/").get_data(as_text=True)
    assert "Administration" in html and "fixtures" in html
    assert "Admission criteria" in html and "Admin" in client.get("/board").get_data(
        as_text=True
    )


def test_admin_page_is_hidden_from_anonymous_visitors(make_settings, kit_rules):
    s = make_settings(KIT_PUBLIC="1", KIT_SECRET_KEY="k" * 40)
    client = web.create_app(s, kit_rules).test_client()
    assert client.get("/admin/").status_code == 403
    assert "/admin/" not in client.get("/board").get_data(as_text=True)
