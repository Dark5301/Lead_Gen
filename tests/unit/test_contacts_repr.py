import uuid
from datetime import UTC, datetime

from leadgen.db.models import Contact
from leadgen.domain.contacts import (
    ContactProvider,
    ContactSearchStatus,
    ContactSeniority,
    ContactVerificationStatus,
)
from leadgen.domain.schemas import (
    ContactCandidate,
    ContactList,
    ContactRead,
    SiteChannelRead,
    SitePersonRead,
    VerifiedContact,
    WebsiteContacts,
)
from leadgen.services.contacts import RankedCandidate

_NAME = "Zed Quux"
_EMAIL = "zed.quux@example.com"
_PHONE = "+14155550100"
_LINKEDIN = "https://www.linkedin.com/in/zedquux"
_TITLE = "Chief Executive Officer"


def _assert_masked(text: str) -> None:
    for secret in (_NAME, _EMAIL, _PHONE, _LINKEDIN, _TITLE, "zedquux", "Zed"):
        assert secret not in text


def test_candidate_repr_is_masked() -> None:
    candidate = ContactCandidate(
        full_name=_NAME,
        title=_TITLE,
        email=_EMAIL,
        phone=_PHONE,
        linkedin_url=_LINKEDIN,
        provider_confidence=80,
    )
    _assert_masked(repr(candidate))
    _assert_masked(str(candidate))
    _assert_masked(
        repr(
            RankedCandidate(
                candidate=candidate, tier=1, seniority=ContactSeniority.OWNER
            )
        )
    )


def test_verified_contact_repr_is_masked() -> None:
    contact = VerifiedContact(
        full_name=_NAME,
        title=_TITLE,
        seniority=ContactSeniority.C_LEVEL,
        persona_tier=1,
        email=_EMAIL,
        phone=_PHONE,
        linkedin_url=_LINKEDIN,
        verification_status=ContactVerificationStatus.VALID,
        source_provider=ContactProvider.HUNTER,
        provider_confidence=80,
        verified_at=datetime.now(UTC),
    )
    _assert_masked(repr(contact))


def test_contact_read_and_list_repr_are_masked() -> None:
    now = datetime.now(UTC)
    read = ContactRead(
        id=uuid.uuid4(),
        full_name=_NAME,
        title=_TITLE,
        seniority=ContactSeniority.C_LEVEL,
        persona_tier=1,
        email=_EMAIL,
        phone=_PHONE,
        linkedin_url=_LINKEDIN,
        verification_status=ContactVerificationStatus.VALID,
        source_provider=ContactProvider.HUNTER,
        provider_confidence=80,
        rank=1,
        verified_at=now,
        created_at=now,
        updated_at=now,
    )
    _assert_masked(repr(read))
    _assert_masked(
        repr(
            ContactList(
                lead_id=uuid.uuid4(),
                contacts_status=ContactSearchStatus.FOUND,
                items=[read],
                website=WebsiteContacts(
                    channels=[
                        SiteChannelRead(
                            id=uuid.uuid4(),
                            kind="email",
                            value=_EMAIL,
                            is_role_inbox=False,
                            source_url="https://acme.com/contact",
                            created_at=now,
                        )
                    ],
                    people=[
                        SitePersonRead(
                            id=uuid.uuid4(),
                            full_name=_NAME,
                            role=_TITLE,
                            quote=f"{_NAME}, {_TITLE}",
                            email=_EMAIL,
                            source_url="https://acme.com/team",
                            created_at=now,
                        )
                    ],
                ),
            )
        )
    )


def test_orm_contact_repr_is_masked() -> None:
    row = Contact(
        id=uuid.uuid4(),
        lead_id=uuid.uuid4(),
        full_name=_NAME,
        title=_TITLE,
        email=_EMAIL,
        phone=_PHONE,
        linkedin_url=_LINKEDIN,
        rank=1,
    )
    _assert_masked(repr(row))
    assert "rank=1" in repr(row)
