"""The `label` filter turns stored keys into words a coordinator reads."""

import pytest

from kit.web import label


@pytest.mark.parametrize(
    "key, shown",
    [
        ("id_documents", "ID documents"),
        ("tb_clearance", "TB clearance"),
        ("iv_therapy", "IV therapy"),
        ("adl_independent", "ADL independent"),
        ("member_id_present", "Member ID present"),
        ("needs_info", "Needs info"),
        ("clinical_review", "Clinical review"),
        ("accepted", "Accepted"),
        ("idle", "Idle"),  # only whole words are acronyms
    ],
)
def test_label_reads_naturally(key, shown):
    assert label(key) == shown
