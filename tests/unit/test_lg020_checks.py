"""LG-020 B3: names, passages, the company match and the checks in code."""

from datetime import date
from typing import Any

import pytest

from leadgen.domain.research_schemas import CompanyCard, FoundFact, PageNote
from leadgen.services import fact_checks
from leadgen.services.company_match import (
    match_company,
    same_company_name,
    shows_phone,
    shows_street,
    words_of,
)
from leadgen.services.fact_checks import (
    CheckedFact,
    ReadPage,
    grow_card,
    screen_fact,
)
from leadgen.utils.domains import domains_in_text
from leadgen.utils.passages import find_passage
from leadgen.utils.person_names import KnownNames, name_words
from tests.support.research import page

TODAY = date(2026, 12, 28)

# --- the company match (ticket A5.2) --------------------------------------------------

BARTLETT = CompanyCard(
    names=["Bartlett Bearing Company, Inc."],
    towns=["Philadelphia"],
    phones=["(215) 743-8963"],
    streets=["4320 H Street"],
    line_of_business="bearings and power transmission",
    people=["Jane Q. Bartlett"],
)
OHIO = CompanyCard(
    names=["Ohio Belting & Transmission"],
    towns=["Toledo"],
    phones=["800-227-1223"],
    streets=["300 N Westwood Ave"],
    line_of_business="power transmission",
)
TORK = CompanyCard(
    names=["Tork Products"],
    towns=["Fort Wayne"],
    line_of_business="power transmission products",
)


def _match(text: str, card: CompanyCard, domain: str = "acme.com", **note: Any) -> str:
    return match_company(
        PageNote.model_validate({"document_index": 0, "business": "same"} | note),
        card,
        domain=domain,
        page_text=text,
        linked_domains=domains_in_text(text),
    )


def test_an_erp_story_without_a_phone_passes() -> None:
    text = "Bartlett Bearing, a Philly distributor of bearings, moved to Eclipse."

    assert (
        _match(
            text,
            BARTLETT,
            name="Bartlett Bearing",
            town="Philly",
            card_town="Philadelphia",
            line_of_business="distributor of bearings",
        )
        == "same"
    )


def test_a_paper_towel_brand_of_the_same_name_fails() -> None:
    text = "Tork paper towel dispensers for every washroom. Tork is an Essity brand."

    assert (
        _match(text, TORK, name="Tork", line_of_business="paper towel", business="same")
        == "unproven"
    )
    assert _match(text, TORK, name="Tork", business="different") == "other"


def test_another_bearing_firm_in_another_town_fails() -> None:
    text = "Bearing Belt Chain, Las Vegas, sells bearings and belts."

    assert (
        _match(
            text,
            BARTLETT,
            name="Bearing Belt Chain",
            town="Las Vegas",
            line_of_business="bearings",
        )
        == "other"
    )


def test_a_neighbour_with_a_similar_name_fails() -> None:
    text = "Reliable Belting & Transmission of Toledo: power transmission since 1950."

    assert (
        _match(
            text,
            OHIO,
            name="Reliable Belting & Transmission",
            town="Toledo",
            line_of_business="power transmission",
        )
        == "unproven"
    )


def test_an_old_address_with_the_same_toll_free_number_passes() -> None:
    text = "Ohio Belting & Transmission, 12 Old Mill Rd, Toledo OH. Call 1.800.227.1223"

    assert _match(text, OHIO, name="Ohio Belting & Transmission", town="Toledo") == (
        "same"
    )


def test_an_invented_match_does_not_count() -> None:
    """Every detail the agent notes must itself stand on the page."""
    text = "A story about a supplier that moved to a new system."

    assert (
        _match(
            text,
            BARTLETT,
            name="Bartlett Bearing",
            town="Philadelphia",
            people=["Jane Bartlett"],
            line_of_business="bearings",
            phone="(215) 743-8963",
            address="4320 H Street",
            website="acme.com",
        )
        == "unproven"
    )
    # One invented detail next to a real name is not enough either.
    assert (
        _match(
            "Bartlett Bearing sells bearings.",
            BARTLETT,
            name="Bartlett Bearing",
            town="Philadelphia",
            line_of_business="bearings",
        )
        == "unproven"
    )
    # Naming a card entry that is not on the card does not make a town match.
    assert (
        _match(
            "Bartlett Bearing in Gotham sells bearings.",
            BARTLETT,
            name="Bartlett Bearing",
            town="Gotham",
            card_town="Gotham",
            line_of_business="bearings",
        )
        == "other"
    )


@pytest.mark.parametrize(
    "text",
    [
        "Customer: https://www.acme.com/about",
        "Write to sales@acme.com",
        "Reach them on 215.743.8963 ext 2",
        "Visit 4320 H St, Philadelphia, PA 19124",
    ],
)
def test_one_strong_match_is_enough(text: str) -> None:
    assert _match(text, BARTLETT, business="unclear") == "same"
    assert _match(text, BARTLETT, business="different") == "other"


def test_a_street_without_the_town_is_not_strong() -> None:
    assert _match("Visit 4320 H Street", BARTLETT, business="unclear") == "unproven"


def test_a_place_the_card_contradicts_beats_a_strong_match() -> None:
    text = "Customer https://www.acme.com in Las Vegas"

    assert _match(text, BARTLETT, town="Las Vegas") == "other"
    # A town that is not on the page contradicts nothing.
    assert _match(text, BARTLETT, town="Reno") == "same"


def test_a_name_with_a_person_and_a_town_passes() -> None:
    text = "Jane Bartlett runs Bartlett Bearing in Philadelphia, PA."
    note: dict[str, Any] = {
        "name": "Bartlett Bearing",
        "people": ["Jane Bartlett"],
        "business": "unclear",
    }

    assert _match(text, BARTLETT, **note) == "unproven"
    assert _match(text, BARTLETT, town="Philadelphia, PA", **note) == "same"


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("Ohio Belting & Transmission", "Ohio Belting and Transmission Co.", True),
        ("The Bartlett Bearing Company", "Bartlett Bearing", True),
        ("Bartlett Bearing Philadelphia", "Bartlett Bearing", True),
        ("Belting & Transmission", "Ohio Belting & Transmission", False),
        ("Ohio", "Ohio Belting & Transmission", False),
        ("Tork", "Tork", True),
        ("Tork", "Tork Products", False),
        ("LLC", "Acme", False),
    ],
)
def test_names_match_from_their_first_word(a: str, b: str, same: bool) -> None:
    assert same_company_name(a, b) is same_company_name(b, a) is same


@pytest.mark.parametrize(
    ("phone", "text", "same"),
    [
        ("+61 2 9999 1234", "Call (02) 9999 1234", True),
        ("0121 496 0000", "+44 (0)121 496 0000", True),
        ("(215) 743-8963", "+1 215 743 8963", True),
        ("(215) 743-8963", "215-743-8964", False),
        ("(215) 743-8963", "2157438963", True),
        # Too short to be sure.
        ("13 12 34", "Call 13 12 34", False),
    ],
)
def test_phones_are_compared_by_their_digits(phone: str, text: str, same: bool) -> None:
    assert shows_phone([phone], text) is same


@pytest.mark.parametrize(
    ("street", "text", "same"),
    [
        ("300 N Westwood Ave", "at 300 North Westwood Avenue.", True),
        ("300 N Westwood Ave", "at 1300 N Westwood Ave", False),
        ("Westwood Avenue", "Westwood Avenue", False),
    ],
)
def test_streets_are_compared_by_their_words(
    street: str, text: str, same: bool
) -> None:
    assert shows_street([street], text) is same


# --- people's names (R6) --------------------------------------------------------------


def _names(*people: str, company: str = "John Dunlap Supply") -> KnownNames:
    names = KnownNames()
    names.add_people(people)
    names.add_companies([company])
    return names


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("founded by JOHN  dunlap in 1950", True),
        ("John A. Dunlap, President", True),
        ("John Dunlap Supply opened in 1950", False),
        ("John Dunlap Supply was founded by John Dunlap", True),
        ("Dunlap opened", False),
        ("Johnny Dunlapson", False),
        ("Anne-Marie O\u2019Brien", True),
    ],
)
def test_a_full_name_is_found_but_not_the_companys(text: str, found: bool) -> None:
    names = _names("John Dunlap", "Anne-Marie O'Brien", "Cher")

    assert names.in_text(text) is found


def test_a_name_noted_with_an_initial_is_found_without_it() -> None:
    assert _names("John Q. Smith").in_text("John Smith")


def test_names_are_masked_and_everything_else_stays() -> None:
    names = _names("John Dunlap")

    assert (
        names.mask("John Dunlap Supply: ask John A. Dunlap.")
        == "John Dunlap Supply: ask [name]."
    )
    assert names.mask("Café №5") == "Café №5"
    assert KnownNames().mask("John Dunlap") == "John Dunlap"


@pytest.mark.parametrize(
    "noted",
    [
        "John Smith",
        "Dr. John Smith",
        "Mr. John Smith",
        "MR JOHN SMITH",
        "Prof. Dr.John Smith",
        "John Smith Jr.",
        "John Smith III",
        "John Smith, Ph.D.",
        "John Smith M.D.",
        "John Smith, President",
        "John Smith (Owner)",
        "John Smith (Owner",
        "John Smith - Owner",
        "John Smith \u2013 Owner",
        "John Smith \u2014 Owner",
        "John Smith | Owner",
        "Smith, John",
        "Smith, Dr. John A., President",
        "Smith Jr., John",
        "Dr. John A. Smith Jr., PE",
    ],
)
def test_a_name_is_found_without_its_title_suffix_and_role(noted: str) -> None:
    """R6: the agent copies names as written, and a quote may write them plainly."""
    names = _names(noted, company="John Smith Supply")

    assert name_words(noted) == ("john", "smith")
    assert names.in_text("founded by John Smith")
    assert names.mask("founded by John Smith in 1950") == "founded by [name] in 1950"
    # The company that bears the name is still no person.
    assert not names.in_text("John Smith Supply opened in 1950")


@pytest.mark.parametrize(
    "noted", ["Dr. Smith", "Smith, President of Acme", "John", "J. Smith, Owner", "Jr."]
)
def test_what_is_no_full_name_does_not_become_john_smith(noted: str) -> None:
    assert name_words(noted) != ("john", "smith")
    assert not _names(noted).in_text("the Smith family of Toledo")


@pytest.mark.parametrize(
    "noted", ["Smith, John", "Dr. Smith", "John (Jack) Smith", "Mary Drake", "Ian Sirk"]
)
def test_a_name_is_still_found_as_it_was_noted(noted: str) -> None:
    assert _names(noted).in_text(f"founded by {noted} in 1950")


def test_a_name_in_an_address_is_found() -> None:
    names = _names("Jane Doe", company="Acme")

    assert names.in_url("https://e.com/people/jane-doe")
    assert names.in_url("https://e.com/jane%20doe")
    assert not names.in_url("https://e.com/janedoe")


# --- passages -----------------------------------------------------------------------


def test_a_passage_is_the_pages_own_text_around_the_quote() -> None:
    text = "One two three. **Acme**  runs\nP21 in all branches. Four five six."

    passage = find_passage(text, "acme runs p21", side_chars=12)

    assert passage is not None
    assert passage.quote.strip("* ") == "Acme**  runs\nP21"
    assert "three." in passage.before
    assert "One" not in passage.before
    assert passage.after.startswith(" in all")
    assert passage.text() in text


def test_a_quote_that_is_not_there_has_no_passage() -> None:
    assert find_passage("Acme runs P21", "Acme runs SAP", side_chars=10) is None
    assert find_passage("a [\u2026] b", "a [\u2026] b", side_chars=10) is None


def test_a_long_page_is_searched_quickly() -> None:
    text = "word " * 1500 + "the needle here " + "word " * 1500

    passage = find_passage(text, "needle here", side_chars=0)

    assert passage is not None
    assert passage.quote.strip() == "needle here"


# --- one fact -----------------------------------------------------------------------

_TEXT = "Published May 5, 2024. Acme Supply runs Prophet 21 in Toledo. Belts and chain."


def _page(text: str = _TEXT, *, own: bool = False, **note: Any) -> ReadPage:
    read = ReadPage(
        index=0,
        document=page("https://acme.com/" if own else "https://epicor.com/story", text),
        shown=text,
        own_site=own,
        domain="acme.com" if own else "epicor.com",
    )
    if note:
        read.add_note(PageNote.model_validate({"document_index": 0} | note))
    return read


_CARD = CompanyCard(names=["Acme Supply"], towns=["Toledo"], line_of_business="belts")
_NOTE: dict[str, Any] = {
    "name": "Acme Supply",
    "town": "Toledo",
    "line_of_business": "Belts and chain",
    "business": "same",
}


def _screen(
    read: ReadPage, names: KnownNames | None = None, **fact: Any
) -> CheckedFact | str:
    values = {
        "piece": "software",
        "claim": "Runs Prophet 21",
        "quote": "Acme Supply runs Prophet 21",
        "document_index": 0,
        "page_date": "May 5, 2024",
    }
    return screen_fact(
        FoundFact.model_validate(values | fact),
        {0: read},
        _CARD,
        names or KnownNames(),
        domain="acme.com",
        today=TODAY,
    )


def test_a_good_fact_passes_with_its_date() -> None:
    checked = _screen(_page(**_NOTE))

    assert isinstance(checked, CheckedFact)
    assert checked.date is not None
    assert checked.date.iso() == "2024-05-05"
    item = checked.item()
    assert item is not None
    assert item.quote == "Acme Supply runs Prophet 21"
    assert item.date == "2024-05-05"


@pytest.mark.parametrize(
    ("fact", "reason"),
    [
        ({"document_index": 4}, fact_checks.NO_PAGE),
        ({"quote": "Acme Supply runs SAP"}, fact_checks.NOT_ON_PAGE),
        ({"quote": "May 5 [\u2026] Prophet"}, fact_checks.NOT_ON_PAGE),
        ({"quote": "runs ... Toledo"}, fact_checks.NOT_ON_PAGE),
        ({"claim": "Jane Doe chose P21"}, fact_checks.NAMES_A_PERSON),
    ],
)
def test_a_bad_fact_is_dropped_with_the_reason(
    fact: dict[str, Any], reason: str
) -> None:
    names = KnownNames()
    names.add_people(["Jane Doe"])

    assert _screen(_page(**_NOTE), names, **fact) == reason


def test_a_name_in_the_quote_drops_the_fact() -> None:
    names = KnownNames()
    names.add_people(["Prophet Runs", "Jane Doe"])
    read = _page("Jane Doe says Acme runs P21", own=True)

    assert (
        _screen(read, names, quote="Jane Doe says Acme runs P21")
        == fact_checks.NAMES_A_PERSON
    )


@pytest.mark.parametrize(
    ("note", "reason"),
    [
        ({}, fact_checks.NO_NOTE),
        (_NOTE | {"business": "different"}, fact_checks.OTHER_COMPANY),
        (_NOTE | {"name": "Someone Else"}, fact_checks.UNPROVEN_COMPANY),
    ],
)
def test_an_outside_page_must_be_about_this_company(
    note: dict[str, Any], reason: str
) -> None:
    assert _screen(_page(**note)) == reason


def test_the_companys_own_page_needs_no_note() -> None:
    assert isinstance(_screen(_page(own=True)), CheckedFact)


def test_different_can_never_be_taken_back() -> None:
    read = _page(**(_NOTE | {"business": "different"}))
    read.add_note(PageNote.model_validate({"document_index": 0} | _NOTE))

    assert _screen(read) == fact_checks.OTHER_COMPANY


@pytest.mark.parametrize("text", ["June 1, 2025", "3 days ago", "", None, "Toledo"])
def test_a_date_counts_only_when_the_page_says_it(text: str | None) -> None:
    checked = _screen(_page(**_NOTE), page_date=text)

    assert isinstance(checked, CheckedFact)
    assert checked.date is None


# --- the card ------------------------------------------------------------------------


def test_the_card_keeps_only_what_stands_on_an_own_page() -> None:
    own = [words_of("Acme Supply, 300 N Westwood Ave, Toledo. Tel (419) 555-1234")]
    found = CompanyCard(
        names=["Acme Supply", "ACME SUPPLY", "Evil Corp"],
        towns=["Toledo", "Gotham"],
        phones=["419.555.1234", "800 000 0000"],
        streets=["300 N Westwood Ave"],
        line_of_business="belts",
        people=["Jane Doe"],
    )

    card = grow_card(CompanyCard(towns=["Fort Wayne"]), found, own)

    assert card == CompanyCard(
        names=["Acme Supply"],
        towns=["Fort Wayne", "Toledo"],
        phones=["419.555.1234"],
        streets=["300 N Westwood Ave"],
    )
