"""The code-level honesty guards: Luca must never claim a change it did not make."""
import pytest

from src.agent import _claims_change, _claims_media_forward, is_pleasantry


@pytest.mark.parametrize("reply, user_text", [
    ("Notiert ✓", "Tom braucht Mittwoch sein Sportzeug"),
    # A bare tick answering a substantive message is treated as a claim.
    ("Alles klar ✓", "Lina hat Donnerstag 15 Uhr Zahnarzt, bitte merken"),
])
def test_detects_claimed_change(reply, user_text):
    assert _claims_change(reply, user_text)


@pytest.mark.parametrize("reply, user_text", [
    ("Gern!", "danke"),
    ("Alles klar ✓", "ok"),   # a short tick to a short message is just politeness
    ("", "irgendwas"),
])
def test_ignores_non_claims(reply, user_text):
    assert not _claims_change(reply, user_text)


def test_media_forward_claim_is_caught():
    assert _claims_media_forward("Bild weitergeleitet ✓")


def test_text_relay_is_not_a_media_claim():
    assert not _claims_media_forward("Ich habe ihm Bescheid gegeben")


@pytest.mark.parametrize("text, expected", [
    ("danke dir!", True),
    ("Tom braucht Sportzeug", False),
])
def test_pleasantry_detection(text, expected):
    assert is_pleasantry(text) is expected
