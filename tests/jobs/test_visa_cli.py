"""python -m jobagent.jobs.visa --relabel (no database): which labels change, and the counts line."""

import pytest

from jobagent.db.repo import VisaFields
from jobagent.jobs import visa as cli

CITIZENS = "US citizen/visa only"


def rows() -> list[VisaFields]:
    return [
        VisaFields(1, "GB", "London, UK", None, CITIZENS, "No sponsorship"),  # -> Unknown
        VisaFields(2, "US", "San Francisco, CA", None, CITIZENS, "No sponsorship"),  # unchanged
        VisaFields(3, "IN", "Bengaluru, India", None, CITIZENS, "India-based"),  # unchanged
        VisaFields(4, "US", "New York, NY", None, CITIZENS, "Unknown"),  # the YC field fills it
    ]


def test_relabels_only_what_changes() -> None:
    assert cli.relabels(rows()) == {1: "Unknown", 4: "No sponsorship"}


SPONSOR_POSTING = "We offer full visa sponsorship for this role."


@pytest.mark.parametrize(
    ("country", "location", "visa_text"),
    [
        ("US", "New York, NY", CITIZENS),  # a board posting said it sponsors; its text is not stored
        ("GB", "London, UK", CITIZENS),
        ("GB", "London, UK", "US citizenship/visa not required"),
    ],
)
def test_a_label_from_an_unstored_description_is_kept(country: str, location: str, visa_text: str) -> None:
    row = VisaFields(9, country, location, None, visa_text, "Sponsors visa")
    assert cli.relabels([row]) == {}


def test_a_stored_description_is_read_when_the_yc_field_says_nothing_for_london() -> None:
    row = VisaFields(9, "GB", "London, UK", SPONSOR_POSTING, CITIZENS, "Sponsors visa")
    assert cli.relabels([row]) == {}  # citizens-only says nothing for London: the posting decides
    stale = VisaFields(9, "GB", "London, UK", SPONSOR_POSTING, CITIZENS, "No sponsorship")
    assert cli.relabels([stale]) == {9: "Sponsors visa"}


def test_counts_line() -> None:
    changes = cli.relabels(rows())
    assert cli.format_changes(rows(), changes, dry_run=True) == (
        "visa relabel (dry run): 4 jobs checked, 2 would change "
        "(No sponsorship -> Unknown 1, Unknown -> No sponsorship 1)"
    )
    assert cli.format_changes(rows(), {}, dry_run=False) == "visa relabel: 4 jobs checked, 0 changed (none)"


def test_needs_a_database(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--relabel", "--dry-run"]) == 2
    assert "DATABASE_URL is not set" in capsys.readouterr().err


def test_relabel_flag_is_required() -> None:
    with pytest.raises(SystemExit):
        cli.main(["--dry-run"])
