"""Rétractation en ligne, blocage d'un abonné et rappel de renouvellement : Stripe est simulé."""
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import stripe

from app.billing import endings, renewal, stripe_sync
from app.models import SubscriptionEnding, User, utcnow

from .conftest import login, make_user
from .test_billing import billing  # noqa: F401  (fixture)

DAY = 86400


class FakeStripe:
    """Abonnement payé d'avance, en mémoire ; `fail` nomme l'appel qui échoue."""

    def __init__(self, monkeypatch, interval="month", age_days=3, length=30, paid=200):
        now = int(utcnow().timestamp())
        self.start, self.end = now - age_days * DAY, now + (length - age_days) * DAY
        self.interval, self.paid, self.status = interval, paid, "active"
        self.cancelled, self.refunds, self.fail = 0, [], None
        monkeypatch.setattr(stripe.Subscription, "list", self._list)
        monkeypatch.setattr(stripe.Subscription, "retrieve", lambda sid: self.sub())
        monkeypatch.setattr(stripe.Subscription, "cancel", self._cancel)
        monkeypatch.setattr(stripe.Invoice, "list", self._invoices)
        monkeypatch.setattr(stripe.Refund, "list", lambda **kw: SimpleNamespace(data=list(self.refunds)))
        monkeypatch.setattr(stripe.Refund, "create", self._refund)

    def _check(self, name):
        if self.fail == name:
            raise stripe.APIConnectionError(f"panne {name}")

    def sub(self):
        return stripe.StripeObject.construct_from({
            "id": "sub_1", "status": self.status, "cancel_at_period_end": False, "start_date": self.start,
            "items": {"data": [{"current_period_end": self.end, "price": {
                "unit_amount": self.paid, "currency": "eur", "recurring": {"interval": self.interval}}}]}}, "k")

    def _list(self, **kw):
        self._check("subscription")
        return SimpleNamespace(data=[self.sub()])

    def _cancel(self, sid, **kw):
        self._check("cancel")
        assert self.status != "canceled", "déjà résilié"
        self.status, self.cancelled = "canceled", self.cancelled + 1

    def _invoices(self, **kw):
        assert kw["subscription"] == "sub_1" and kw["status"] == "paid"
        return SimpleNamespace(data=[stripe.StripeObject.construct_from({
            "id": "in_1", "amount_paid": self.paid, "currency": "eur",
            "lines": {"data": [{"period": {"start": self.start, "end": self.end}}]},
            "payments": {"data": [{"status": "paid", "payment": {"type": "payment_intent",
                                                                  "payment_intent": "pi_1"}}]}}, "k")])

    def _refund(self, **kw):
        self._check("refund")
        self.refunds.append(stripe.StripeObject.construct_from(
            {"id": "re_1", "status": "succeeded", "amount": kw["amount"], "metadata": kw["metadata"]}, "k"))
        self._check("lost-response")


def subscribe(user, db, fake):
    user.stripe_customer_id = "cus_1"
    stripe_sync.apply_subscription(user, fake.sub().to_dict())
    db.session.commit()


def outbox(app):
    return app.extensions.get("mail_outbox", [])


def the_ending(db):
    db.session.expire_all()
    return db.session.execute(db.select(SubscriptionEnding)).scalar_one()


# --- Délai ------------------------------------------------------------------------------------

@pytest.mark.parametrize("start,last", [
    ((2026, 12, 1, 10), date(2026, 12, 15)),   # mardi : 14 jours, celui de la souscription ne compte pas
    ((2026, 12, 5, 10), date(2026, 12, 21)),   # finit un samedi : reporté au lundi
    ((2026, 12, 11, 10), date(2026, 12, 28)),  # finit le 25 décembre, un vendredi : reporté au lundi
    ((2027, 3, 15, 10), date(2027, 3, 30)),    # finit le lundi de Pâques
    ((2026, 12, 1, 23, 30), date(2026, 12, 16)),  # déjà le lendemain à Paris
])
def test_withdrawal_deadline(start, last):
    assert endings.withdrawal_deadline(datetime(*start, tzinfo=timezone.utc)) == last


def test_can_withdraw_until_end_of_last_day(app, user, db, monkeypatch):
    subscribe(user, db, FakeStripe(monkeypatch))
    user.subscribed_at = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
    assert endings.can_withdraw(user, datetime(2026, 12, 15, 22, 59, tzinfo=timezone.utc))
    assert not endings.can_withdraw(user, datetime(2026, 12, 15, 23, 0, tzinfo=timezone.utc))


# --- Rétractation -----------------------------------------------------------------------------

def test_withdrawal_steps_refund_and_acknowledgement(auth_client, billing, user, db, monkeypatch):  # noqa: F811
    fake = FakeStripe(monkeypatch, age_days=3, length=30, paid=200)
    subscribe(user, db, fake)
    assert 'href="/billing/withdraw"' in auth_client.get("/billing/").text
    assert 'name="name"' in auth_client.get("/billing/withdraw").text
    review = auth_client.post("/billing/withdraw", data={"name": "Alice\n Martin"}).text
    assert "Confirmer la rétractation" in review and "Alice Martin" in review
    assert fake.cancelled == 0 and not fake.refunds and not outbox(billing)  # rien avant la confirmation

    page = auth_client.post("/billing/withdraw", data={"name": "Alice Martin", "confirm": "1"},
                            follow_redirects=True).text
    assert "rétractation est enregistrée" in page
    assert fake.cancelled == 1 and [r.amount for r in fake.refunds] == [180]  # 27 jours sur 30
    ending = the_ending(db)
    assert ending.done_at and ending.amount == 180 and ending.reason == "withdrawal"
    assert not db.session.get(User, user.id).is_premium
    (mail,) = outbox(billing)
    body = mail.get_content()
    assert mail["To"] == "alice@example.com"
    for text in ("Alice Martin", "Abonnement mensuel", "Rétractation reçue le", " +0", "1,80"):
        assert text in body, text
    # Second envoi : plus rien à rétracter.
    auth_client.post("/billing/withdraw", data={"name": "Alice Martin", "confirm": "1"})
    assert len(fake.refunds) == 1 and len(outbox(billing)) == 1


def test_withdrawal_refused_after_deadline(auth_client, billing, user, db, monkeypatch):  # noqa: F811
    fake = FakeStripe(monkeypatch, age_days=25)
    subscribe(user, db, fake)
    assert "/billing/withdraw" not in auth_client.get("/billing/").text
    auth_client.post("/billing/withdraw", data={"name": "Alice", "confirm": "1"})
    assert fake.cancelled == 0 and db.session.execute(db.select(SubscriptionEnding)).first() is None


@pytest.mark.parametrize("fail", ["subscription", "cancel", "refund", "lost-response"])
def test_failed_withdrawal_is_acknowledged_then_retried_once(auth_client, billing, user, db, monkeypatch, fail):  # noqa: F811
    make_user("root@example.com").is_admin = True
    db.session.commit()
    fake = FakeStripe(monkeypatch)
    subscribe(user, db, fake)
    fake.fail = fail
    page = auth_client.post("/billing/withdraw", data={"name": "Alice", "confirm": "1"}, follow_redirects=True).text
    assert "en cours de traitement" in page
    assert sorted(m["To"] for m in outbox(billing)) == ["alice@example.com", "root@example.com"]
    assert the_ending(db).done_at is None and "panne" in the_ending(db).error
    assert endings.process_pending() == (0, 1) or fail == "lost-response"
    assert len(outbox(billing)) == 2  # une seule alerte
    fake.fail = None
    endings.process_pending()
    assert the_ending(db).done_at and the_ending(db).error is None
    assert fake.cancelled == 1 and [r.amount for r in fake.refunds] == [180]
    assert endings.process_pending() == (0, 0)


def test_pending_ending_blocks_new_checkout(auth_client, billing, user, db, monkeypatch):  # noqa: F811
    fake = FakeStripe(monkeypatch)
    subscribe(user, db, fake)
    fake.fail = "refund"
    auth_client.post("/billing/withdraw", data={"name": "Alice", "confirm": "1"})
    user.subscription_status = "canceled"
    db.session.commit()
    monkeypatch.setattr(stripe_sync, "create_checkout_session", lambda *a, **kw: pytest.fail("en attente"))
    resp = auth_client.post("/billing/checkout", data={"plan": "monthly", "immediate_access": "1"})
    assert resp.location.endswith("/billing/")


def test_withdrawal_in_free_mode(auth_client, billing, user, db, monkeypatch):  # noqa: F811
    fake = FakeStripe(monkeypatch)
    subscribe(user, db, fake)
    monkeypatch.setattr("app.models.free_mode", lambda: True)
    resp = auth_client.post("/billing/withdraw", data={"name": "Alice", "confirm": "1"}, follow_redirects=True)
    assert resp.status_code == 200 and "rétractation est enregistrée" in resp.text and fake.cancelled == 1


def test_pending_refund_survives_account_deletion(billing, user, db, monkeypatch):  # noqa: F811
    fake = FakeStripe(monkeypatch)
    subscribe(user, db, fake)
    fake.fail = "refund"
    endings.process_ending(endings.request_ending(user, "withdrawal").id)
    db.session.delete(user)
    db.session.commit()
    fake.fail = None
    assert endings.process_pending() == (1, 0)
    assert the_ending(db).user_id is None and len(fake.refunds) == 1


# --- Blocage ----------------------------------------------------------------------------------

@pytest.mark.parametrize("data,refunded", [({}, [180]), ({"no_refund": "1"}, [])])
def test_blocking_ends_subscription(client, billing, user, db, monkeypatch, data, refunded):  # noqa: F811
    make_user("root@example.com").is_admin = True
    fake = FakeStripe(monkeypatch)
    subscribe(user, db, fake)
    login(client, "root@example.com")
    assert 'name="no_refund"' in client.get("/admin/").text
    client.post(f"/admin/users/{user.id}/block", data=data)
    db.session.expire_all()
    assert user.is_blocked and not user.is_premium
    assert fake.cancelled == 1 and [r.amount for r in fake.refunds] == refunded
    client.post(f"/admin/users/{user.id}/block")  # débloqué : l'abonnement ne reprend pas
    assert fake.cancelled == 1 and the_ending(db).reason == "blocked"


def test_blocking_without_subscription(client, billing, user, db):  # noqa: F811
    make_user("root@example.com").is_admin = True
    db.session.commit()
    login(client, "root@example.com")
    assert 'name="no_refund"' not in client.get("/admin/").text
    client.post(f"/admin/users/{user.id}/block")
    db.session.expire_all()
    assert user.is_blocked and db.session.execute(db.select(SubscriptionEnding)).first() is None


def test_unpaid_period_is_not_refunded(billing, user, db, monkeypatch):  # noqa: F811
    fake = FakeStripe(monkeypatch, paid=0)
    subscribe(user, db, fake)
    assert endings.process_ending(endings.request_ending(user, "blocked").id)
    assert fake.cancelled == 1 and not fake.refunds and the_ending(db).amount == 0


# --- Rappel de renouvellement -------------------------------------------------------------------

def test_yearly_renewal_notice_sent_once(billing, user, db, monkeypatch):  # noqa: F811
    billing.config["APP_BASE_URL"] = "https://travellog.example"
    fake = FakeStripe(monkeypatch, interval="year", age_days=300, length=365, paid=1200)
    subscribe(user, db, fake)
    assert renewal.send_renewal_notices() == 0  # encore 65 jours
    in_window = utcnow() + timedelta(days=6)
    assert renewal.send_renewal_notices(in_window) == 1
    assert renewal.send_renewal_notices(in_window) == 0
    (mail,) = outbox(billing)
    body = mail.get_content()
    assert "DATE LIMITE POUR REFUSER LE RENOUVELLEMENT" in body and "12,00" in body
    assert "https://travellog.example/billing/" in body
    # Au moins un mois avant la date limite.
    assert renewal.last_day_to_cancel(user) - in_window.date() >= timedelta(days=31)
    # L'année suivante, un nouveau rappel.
    fake.end += 365 * DAY
    subscribe(user, db, fake)
    assert renewal.send_renewal_notices(in_window + timedelta(days=365)) == 1


@pytest.mark.parametrize("change", ["monthly", "cancelled", "blocked", "cancelled-at-stripe"])
def test_no_renewal_notice(billing, user, db, monkeypatch, change):  # noqa: F811
    fake = FakeStripe(monkeypatch, interval="month" if change == "monthly" else "year", age_days=320, length=365)
    subscribe(user, db, fake)
    if change == "cancelled":
        user.cancel_at_period_end = True
    elif change == "blocked":
        user.is_blocked = True
    elif change == "cancelled-at-stripe":
        fake.status = "canceled"
    db.session.commit()
    assert renewal.send_renewal_notices() == 0 and not outbox(billing)


def test_renewal_notice_retried_after_stripe_error(billing, user, db, monkeypatch):  # noqa: F811
    fake = FakeStripe(monkeypatch, interval="year", age_days=320, length=365)
    subscribe(user, db, fake)
    fake.fail = "subscription"
    assert renewal.send_renewal_notices() == 0
    fake.fail = None
    assert renewal.send_renewal_notices() == 1
