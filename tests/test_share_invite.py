"""Invitation à créer un compte sur les pages partagées."""
from datetime import date

import pytest

from app.models import Setting, ShareLink, TripShare

from .conftest import login, make_trip

INVITE = 'id="signupInvite"'
BUTTON = "Créer ma carte"


@pytest.fixture
def pages(user, db, monkeypatch):
    monkeypatch.setattr("app.utils.today", lambda: date(2025, 9, 1))  # bilan 2025 ouvert aux visiteurs
    trip = make_trip(user)
    link, share = ShareLink(user_id=user.id, show_trips=True), TripShare(user_id=user.id, trip_id=trip.id)
    user.public_name = "alice"
    db.session.add_all([link, share])
    db.session.commit()
    return [f"/s/{link.token}", f"/s/{link.token}/stats", f"/s/{link.token}/trips", f"/s/{link.token}/review/2025",
            f"/v/{share.token}", "/u/alice"]


def test_visitors_are_invited_on_every_shared_page(client, pages):
    for url in pages:
        response = client.get(url)
        assert response.status_code == 200, url
        assert response.text.count(INVITE) == 1 and BUTTON in response.text, url
        assert 'href="/auth/register"' in response.text, url


def test_no_invite_for_signed_in_users(client, pages):
    login(client)
    for url in pages:
        html = client.get(url).text
        assert INVITE not in html and BUTTON not in html, url


def test_no_invite_when_registration_is_closed(client, pages, db):
    Setting.set("registration_open", "0")
    db.session.commit()
    for url in pages:
        html = client.get(url).text
        assert INVITE not in html and BUTTON not in html, url


def test_no_invite_elsewhere(client, pages):
    for url in ("/", "/about", "/s/inconnu", "/auth/login"):
        assert INVITE not in client.get(url).text, url
