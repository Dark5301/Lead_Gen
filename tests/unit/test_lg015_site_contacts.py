"""LG-015 B4: company channels and people named on the lead's own website."""

import re
from typing import Any

import pytest
from pydantic import HttpUrl
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RunUsage

from leadgen.agents.site_people import (
    SITE_PEOPLE_OUTPUT_TOOL,
    SitePeopleDeps,
    build_site_people_agent,
    run_site_people,
)
from leadgen.clients.tavily import SourceDocument
from leadgen.config.settings import LLMConfig
from leadgen.db.models import SITE_CONTACT_CHECKS
from leadgen.domain.errors import UpstreamError
from leadgen.domain.schemas import SitePeopleOutput
from leadgen.domain.site_contacts import (
    MAX_SITE_EMAILS,
    MAX_SITE_PEOPLE,
    MAX_SITE_PHONES,
    SITE_EMAIL_REGEX,
    SITE_PHONE_REGEX,
    InvalidSiteContactError,
    SiteContactItem,
    check_site_item,
)
from leadgen.services.site_contacts import ground_people
from leadgen.utils.domains import warm_psl
from leadgen.utils.site_contacts import (
    extract_channels,
    find_domain_emails,
    find_phones,
    page_kind,
)

DOMAIN = "akronbearing.com"
# Text in the shape of Akron Bearing's contact page.
AKRON = """\
## Contact Akron Bearing

**Vice-President, Inside Sales**
John Smith

**Vice-President/Purchasing/Inside Sales**
Mary Jones

Akron Bearing Co. | 1601 Main St, Akron, OH 44310
Phone: 800-686-9540 | Fax: 330-555-0199
Email sales@akronbearing.com for a quote.
"""


@pytest.fixture(autouse=True, scope="module")
def _psl() -> None:
    warm_psl()


# --- channels ------------------------------------------------------------------


def test_the_akron_text_gives_its_email_and_phone_but_not_the_fax() -> None:
    assert find_domain_emails(AKRON, DOMAIN) == ["sales@akronbearing.com"]
    assert find_phones(AKRON) == ["800-686-9540"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Call (330) 555-1234 today", ["(330) 555-1234"]),
        ("Call +1 330 555 1234 today", ["+1 330 555 1234"]),
        ("Mumbai office: +91 98765 43210", ["+91 98765 43210"]),
        ("Dial 330.555.1234", ["330.555.1234"]),
        ("Tel 022 2345 6789", ["022 2345 6789"]),
        ("Toll-free: 1-800-686-9540", ["1-800-686-9540"]),
        # The same number written twice is listed once.
        ("(330) 555-1234 or +1 330-555-1234", ["(330) 555-1234"]),
    ],
)
def test_phone_formats(text: str, expected: list[str]) -> None:
    found = find_phones(text)

    assert found == expected
    assert all(re.fullmatch(SITE_PHONE_REGEX, phone) for phone in found)


@pytest.mark.parametrize(
    "text",
    [
        "Fax: 330-555-0199",
        "Fax (330) 555-0199",
        "Phone 800-686-9540\nFax: 330-555-0199"[len("Phone 800-686-9540\n") :],
        "Order by 2024-01-15 or 12.05.2024",
        "Akron, OH 44310-1234",
        "Part no. 1234-5678-9012",
        "Order no. 4521 8890 1234 5",
        "We sold 1 000 000 000 bearings",
        "Serial 33055512345678901234",
        "Bare digits 3305551234 are not formatted",
    ],
)
def test_not_phones(text: str) -> None:
    assert find_phones(text) == []


@pytest.mark.parametrize(
    "text",
    [
        "Write to sales@otherbearing.com",
        "Write to akron.bearing@gmail.com",
        "Not an email: sales(at)akronbearing.com",
        "Image name logo@2x.png",
    ],
)
def test_emails_on_other_domains_or_webmail_are_skipped(text: str) -> None:
    assert find_domain_emails(text, DOMAIN) == []


def test_emails_are_normalized_and_subdomains_kept() -> None:
    text = "Mail JOHN.SMITH@AkronBearing.com or orders@shop.akronbearing.com"

    found = find_domain_emails(text, DOMAIN)

    assert found == ["john.smith@akronbearing.com", "orders@shop.akronbearing.com"]
    assert all(re.fullmatch(SITE_EMAIL_REGEX, email) for email in found)


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://akronbearing.com/contact-us", "contact"),
        ("https://akronbearing.com/contact/", "contact"),
        ("https://akronbearing.com/pages/contact.html", "contact"),
        ("https://akronbearing.com/request-a-quote", "quote"),
        ("https://akronbearing.com/rfq", "quote"),
        ("https://akronbearing.com/about", None),
        ("https://akronbearing.com/contactless-payments", None),
    ],
)
def test_page_kind(url: str, kind: str | None) -> None:
    assert page_kind(url) == kind


def test_extract_channels_reads_first_party_pages_only() -> None:
    pages = [
        ("https://www.akronbearing.com/contact-us", AKRON),
        ("https://directory.example/akron", "sales2@akronbearing.com 800-555-0100"),
        ("https://akronbearing.com/request-a-quote", "Quote desk 330-555-0100"),
    ]

    channels = extract_channels(pages, DOMAIN)

    assert [(c.kind, c.value, c.source_url) for c in channels] == [
        ("email", "sales@akronbearing.com", "https://www.akronbearing.com/contact-us"),
        ("phone", "800-686-9540", "https://www.akronbearing.com/contact-us"),
        ("phone", "330-555-0100", "https://akronbearing.com/request-a-quote"),
        (
            "contact_page",
            "https://www.akronbearing.com/contact-us",
            "https://www.akronbearing.com/contact-us",
        ),
    ]
    # The repr never shows a value.
    assert "akronbearing" not in repr(channels)


def test_extract_channels_caps_each_kind() -> None:
    text = " ".join(
        [f"user{i}@akronbearing.com" for i in range(9)]
        + [f"(330) 555-{1000 + i}" for i in range(9)]
    )

    channels = extract_channels([("https://akronbearing.com/team", text)], DOMAIN)

    assert sum(c.kind == "email" for c in channels) == MAX_SITE_EMAILS
    assert sum(c.kind == "phone" for c in channels) == MAX_SITE_PHONES


def test_no_email_is_ever_built() -> None:
    """A name and a domain on a page never become an address."""
    channels = extract_channels(
        [("https://akronbearing.com/team", "John Smith, Sales Manager")], DOMAIN
    )

    assert channels == []


# --- the Python copy of the CHECK constraints --------------------------------


def _item(**fields: Any) -> SiteContactItem:
    return SiteContactItem(**{"source_url": "https://akronbearing.com/c", **fields})


@pytest.mark.parametrize(
    "item",
    [
        _item(kind="email", value="sales@akronbearing.com"),
        _item(kind="phone", value="(330) 555-1234"),
        _item(kind="phone", value="+91 98765 43210"),
        _item(kind="contact_page", value="https://akronbearing.com/contact"),
        _item(kind="person", full_name="John Smith", role="Sales", quote="John"),
        _item(
            kind="person",
            full_name="John Smith",
            role="Sales",
            quote="John Smith, Sales",
            email="john@akronbearing.com",
        ),
    ],
)
def test_valid_items_pass(item: SiteContactItem) -> None:
    check_site_item(item)


@pytest.mark.parametrize(
    ("item", "reason"),
    [
        (_item(kind="fax", value="330-555-0199"), "kind_valid"),
        (
            _item(kind="email", value="x@a.com", source_url="ftp://a.com"),
            "source_url_shape",
        ),
        (_item(kind="email", value="Sales@akronbearing.com"), "email_normalized"),
        (_item(kind="email", value="not-an-email"), "email_normalized"),
        (_item(kind="phone", value="call us"), "phone_shape"),
        (_item(kind="phone", value="((330) 555-1234"), "phone_shape"),
        (_item(kind="contact_page", value="javascript:alert(1)"), "url_shape"),
        (_item(kind="email", value="   "), "channel_shape"),
        (_item(kind="phone", value="330-555-1234", role="Sales"), "channel_shape"),
        (_item(kind="person", full_name="  ", role="Sales", quote="q"), "person_shape"),
        (
            _item(kind="person", full_name="A B", role="R", quote="q", value="x"),
            "person_shape",
        ),
        (
            _item(kind="person", full_name="A B", role="R", quote="q", email="A@b.com"),
            "email_normalized",
        ),
        (_item(kind="person", full_name="A\x00B", role="R", quote="q"), "nul_free"),
        (_item(kind="email", value="a" * 3000), "channel_shape"),
    ],
)
def test_invalid_items_name_the_rule(item: SiteContactItem, reason: str) -> None:
    with pytest.raises(InvalidSiteContactError) as err:
        check_site_item(item)

    assert err.value.reason == reason
    # The message names the rule, never the data.
    assert str(err.value) == reason


def test_every_database_check_has_a_python_rule() -> None:
    python_rules = {
        "kind_valid",
        "source_url_shape",
        "person_shape",
        "channel_shape",
        "email_normalized",
        "phone_shape",
        "url_shape",
    }
    # position_range is enforced by the repository, which numbers the rows.
    assert set(SITE_CONTACT_CHECKS) == python_rules | {"position_range"}


def test_item_repr_hides_personal_data() -> None:
    item = _item(kind="person", full_name="John Smith", role="Sales", quote="q")

    assert "John" not in repr(item)


# --- people: grounding ------------------------------------------------------------


def _doc(url: str, text: str) -> SourceDocument:
    return SourceDocument(url=HttpUrl(url), title="Team", text=text, used_raw=False)


TEAM = """\
Our team

John Smith, Vice-President of Inside Sales, has led the desk since 1998.
Mary Jones (Purchasing Manager) buys from 40 makers. Reach her at
mary.jones@akronbearing.com or sales@akronbearing.com.
Robert Brown is our Warehouse Lead.
"""


def _deps(*docs: SourceDocument) -> SitePeopleDeps:
    return SitePeopleDeps.from_documents(domain=DOMAIN, documents=docs)


def _person(name: str, role: str, quote: str, index: int = 0) -> dict[str, Any]:
    return {"full_name": name, "role": role, "document_index": index, "quote": quote}


def _output(*people: dict[str, Any]) -> SitePeopleOutput:
    return SitePeopleOutput.model_validate({"people": list(people)})


def test_grounded_people_are_kept_with_their_source() -> None:
    deps = _deps(_doc("https://akronbearing.com/team", TEAM))
    out = _output(
        _person(
            "John Smith",
            "Vice-President of Inside Sales",
            "John Smith, Vice-President of Inside Sales, has led the desk",
        ),
        _person(
            "Robert Brown", "Warehouse Lead", "Robert Brown is our Warehouse Lead."
        ),
    )

    people = ground_people(out, deps)

    assert [(p.full_name, p.role, p.source_url, p.email) for p in people] == [
        (
            "John Smith",
            "Vice-President of Inside Sales",
            "https://akronbearing.com/team",
            None,
        ),
        ("Robert Brown", "Warehouse Lead", "https://akronbearing.com/team", None),
    ]
    assert "John" not in repr(people)


def test_a_person_gets_an_email_only_when_the_quote_shows_one() -> None:
    deps = _deps(_doc("https://akronbearing.com/team", TEAM))
    quote = (
        "Mary Jones (Purchasing Manager) buys from 40 makers. Reach her at\n"
        "mary.jones@akronbearing.com"
    )

    [mary] = ground_people(
        _output(_person("Mary Jones", "Purchasing Manager", quote)), deps
    )
    [john] = ground_people(
        _output(
            _person(
                "John Smith",
                "Vice-President of Inside Sales",
                "John Smith, Vice-President of Inside Sales",
            )
        ),
        deps,
    )

    assert mary.email == "mary.jones@akronbearing.com"
    assert john.email is None


@pytest.mark.parametrize(
    "person",
    [
        # Not verbatim in the document.
        _person("John Smith", "CEO", "John Smith, CEO of Akron Bearing"),
        # The name is not in the quote.
        _person("Jane Doe", "Warehouse Lead", "Robert Brown is our Warehouse Lead."),
        # The role is not in the quote.
        _person("Robert Brown", "Owner", "Robert Brown is our Warehouse Lead."),
        # A document that does not exist.
        _person("Robert Brown", "Warehouse Lead", "Robert Brown is our", index=5),
        # One word is not a person's name.
        _person("Robert", "Warehouse Lead", "Robert Brown is our Warehouse Lead."),
        # A title in bold, not a person.
        _person(
            "Vice-President, Inside Sales",
            "Inside Sales",
            "Vice-President, Inside Sales",
            index=0,
        ),
    ],
)
def test_ungrounded_people_are_dropped(person: dict[str, Any]) -> None:
    deps = _deps(_doc("https://akronbearing.com/team", TEAM + AKRON))

    assert ground_people(_output(person), deps) == []


def test_people_from_another_site_are_dropped() -> None:
    deps = _deps(_doc("https://directory.example/akron", TEAM))
    out = _output(
        _person("Robert Brown", "Warehouse Lead", "Robert Brown is our Warehouse Lead.")
    )

    assert ground_people(out, deps) == []


def test_people_are_deduplicated_and_capped() -> None:
    lines = [
        f"Person{chr(65 + i)} Surname, Manager of Unit {chr(65 + i)}."
        for i in range(12)
    ]
    deps = _deps(_doc("https://akronbearing.com/team", "\n".join(lines)))
    first = _person("PersonA Surname", "Manager of Unit A", lines[0])
    people = [first, first] + [
        _person(
            f"Person{chr(65 + i)} Surname", f"Manager of Unit {chr(65 + i)}", lines[i]
        )
        for i in range(1, 9)
    ]

    kept = ground_people(_output(*people), deps)

    assert len(kept) == 9
    assert len({p.full_name for p in kept}) == 9
    assert len(people) == MAX_SITE_PEOPLE


def test_the_output_schema_caps_people() -> None:
    with pytest.raises(ValueError, match="people"):
        _output(*[_person(f"A{i} B", "R", "q") for i in range(MAX_SITE_PEOPLE + 1)])


# --- people: the agent --------------------------------------------------------------


def _model(args: dict[str, Any], calls: list[str]) -> FunctionModel:
    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(info.output_tools[0].name)
        return ModelResponse(parts=[ToolCallPart(SITE_PEOPLE_OUTPUT_TOOL, args)])

    return FunctionModel(respond)


async def test_the_agent_returns_people_and_counts_requests(cfg: LLMConfig) -> None:
    deps = _deps(_doc("https://akronbearing.com/team", TEAM))
    calls: list[str] = []
    args = {
        "people": [
            _person(
                "Robert Brown", "Warehouse Lead", "Robert Brown is our Warehouse Lead."
            )
        ]
    }
    usage = RunUsage()

    run = await run_site_people(
        build_site_people_agent(cfg, "prompt"),
        model=_model(args, calls),
        cfg=cfg,
        deps=deps,
        usage=usage,
    )

    assert calls == [SITE_PEOPLE_OUTPUT_TOOL]
    assert run.requests == usage.requests == 1
    assert [p.full_name for p in run.output.people] == ["Robert Brown"]


async def test_a_failed_run_still_counts_its_requests(cfg: LLMConfig) -> None:
    deps = _deps(_doc("https://akronbearing.com/team", TEAM))
    calls: list[str] = []
    usage = RunUsage()

    with pytest.raises(UpstreamError):
        await run_site_people(
            build_site_people_agent(cfg, "prompt"),
            model=_model({"people": "not a list"}, calls),
            cfg=cfg,
            deps=deps,
            usage=usage,
        )

    assert usage.requests == len(calls) == 1 + cfg.agent_retries


def test_deps_need_documents() -> None:
    with pytest.raises(ValueError, match="empty documents"):
        SitePeopleDeps.from_documents(domain=DOMAIN, documents=[])
