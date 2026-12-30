"""Fin immédiate d'un abonnement avec remboursement au prorata : rétractation du client (14 jours) ou blocage
du compte par un administrateur.

La demande est enregistrée d'abord : elle vaut dès cet instant, même si Stripe ne répond pas. Son traitement
(résiliation, puis remboursement) peut être rejoué sans risque ; la tâche maintenance reprend chaque nuit ce
qui n'a pas abouti."""
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

import stripe
from babel.dates import format_datetime
from flask import current_app, render_template
from flask_babel import force_locale, format_currency, get_locale
from flask_babel import gettext as _

from ..extensions import db
from ..mail import send_email
from ..models import SubscriptionEnding, User, as_utc, utcnow
from . import stripe_sync

WITHDRAWAL_DAYS = 14
PARIS = ZoneInfo("Europe/Paris")
FIXED_HOLIDAYS = {(1, 1), (5, 1), (5, 8), (7, 14), (8, 15), (11, 1), (11, 11), (12, 25)}


def _easter(year):
    """Dimanche de Pâques (calendrier grégorien, algorithme de Meeus)."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def is_working_day(day):
    easter = _easter(day.year)
    holidays = {easter + timedelta(days=n) for n in (1, 39, 50)}  # lundi de Pâques, Ascension, lundi de Pentecôte
    return day.weekday() < 5 and (day.month, day.day) not in FIXED_HOLIDAYS and day not in holidays


def withdrawal_deadline(subscribed_at):
    """Dernier jour du délai : le jour de la souscription ne compte pas, et un délai qui finit un samedi, un
    dimanche ou un jour férié est prolongé jusqu'au jour ouvrable suivant."""
    day = as_utc(subscribed_at).astimezone(PARIS).date() + timedelta(days=WITHDRAWAL_DAYS)
    while not is_working_day(day):
        day += timedelta(days=1)
    return day


def can_withdraw(user, now=None):
    if user.subscription_status not in User.PREMIUM_STATUSES or not user.subscribed_at:
        return False
    end = datetime.combine(withdrawal_deadline(user.subscribed_at) + timedelta(days=1), time(), PARIS)
    return (now or utcnow()) < end and pending_ending(user) is None


def pending_ending(user):
    return db.session.execute(db.select(SubscriptionEnding).filter_by(user_id=user.id, done_at=None)
                              .limit(1)).scalar_one_or_none()


def request_ending(user, reason, refund=True):
    """Enregistre la demande ; None s'il n'y a pas d'abonnement en cours ou si une demande est déjà en attente."""
    # Verrou sur le compte : deux envois simultanés ne créent qu'une demande.
    db.session.refresh(user, with_for_update=True)
    if (not user.stripe_customer_id or user.subscription_status not in User.PREMIUM_STATUSES
            or pending_ending(user) is not None):
        db.session.rollback()
        return None
    ending = SubscriptionEnding(user_id=user.id, reason=reason, refund=refund,
                                stripe_customer_id=user.stripe_customer_id, requested_at=utcnow())
    db.session.add(ending)
    db.session.commit()
    return ending


def refund_quote(client, sub_id, at):
    """(montant en centimes, devise, paiement) : part de la dernière période payée restant à courir à `at`."""
    invoices = client.Invoice.list(subscription=sub_id, status="paid", limit=12, expand=["data.payments"]).data
    moment = int(at.timestamp())
    for inv in (i.to_dict() for i in invoices):
        for line in inv["lines"]["data"]:
            start, end = line["period"]["start"], line["period"]["end"]
            if not (start <= moment < end and inv["amount_paid"] > 0):
                continue
            intent = next((p["payment"]["payment_intent"] for p in (inv.get("payments") or {}).get("data", [])
                           if p["status"] == "paid" and p["payment"].get("payment_intent")), None)
            if intent is None:
                raise ValueError(f"facture {inv['id']} : paiement introuvable")
            share = Decimal(inv["amount_paid"]) * (end - moment) / (end - start)
            # Arrondi au centime supérieur, en faveur du client.
            return int(share.to_integral_value(rounding=ROUND_CEILING)), inv["currency"], intent
    return 0, None, None


def _process(ending):
    client = stripe_sync._client()
    if ending.stripe_subscription_id:
        sub = client.Subscription.retrieve(ending.stripe_subscription_id).to_dict()
    else:
        sub = stripe_sync.fetch_subscription(ending.stripe_customer_id)
    if sub is None:
        ending.amount = 0
        return
    ending.stripe_subscription_id = sub["id"]
    if sub["status"] not in ("canceled", "incomplete_expired"):
        # D'abord la résiliation : même si le remboursement échoue, plus aucun prélèvement n'aura lieu.
        client.Subscription.cancel(sub["id"], invoice_now=False, prorate=False)
    if not ending.refund:
        ending.amount = 0
        return
    ending.amount, currency, intent = refund_quote(client, sub["id"], as_utc(ending.requested_at))
    ending.currency = (currency or "").upper() or None
    if not ending.amount:
        return
    # Une réponse perdue ne doit pas donner deux remboursements : on cherche d'abord celui de cette demande.
    mine = str(ending.id)
    done = client.Refund.list(payment_intent=intent, limit=100).data
    if not any((r.to_dict().get("metadata") or {}).get("ending_id") == mine and r.status != "failed" for r in done):
        client.Refund.create(payment_intent=intent, amount=ending.amount, reason="requested_by_customer",
                             metadata={"ending_id": mine, "ending_reason": ending.reason},
                             idempotency_key=f"ending-{mine}-{int(as_utc(ending.requested_at).timestamp())}")


def process_ending(ending_id):
    """Résilie et rembourse ; False si c'est à reprendre plus tard (les administrateurs sont prévenus)."""
    # Verrou : la requête web et la tâche de nuit ne traitent jamais la même demande en même temps.
    ending = db.session.execute(db.select(SubscriptionEnding).filter_by(id=ending_id, done_at=None)
                                .with_for_update(skip_locked=True)).scalar_one_or_none()
    if ending is None:
        return False
    first_failure = ending.error is None
    try:
        _process(ending)
    except (stripe.StripeError, ValueError, KeyError) as exc:
        current_app.logger.exception("Stripe : fin d'abonnement n° %s", ending.id)
        ending.error = f"{type(exc).__name__} : {exc}"[:255]
        db.session.commit()
        if first_failure:
            _alert_admins(ending)
        return False
    ending.error, ending.done_at = None, utcnow()
    db.session.commit()
    try:
        stripe_sync.sync_customer(ending.stripe_customer_id)
        db.session.commit()
    except stripe.StripeError:
        db.session.rollback()  # le webhook mettra le compte à jour
        current_app.logger.exception("Stripe : relecture après la fin d'abonnement n° %s", ending.id)
    return True


def process_pending():
    """Reprend les demandes en attente ; renvoie (traitées, restantes)."""
    ids = db.session.execute(db.select(SubscriptionEnding.id).filter_by(done_at=None)
                             .order_by(SubscriptionEnding.id)).scalars().all()
    done = sum(process_ending(i) for i in ids)
    return done, len(ids) - done


def refund_text(ending):
    """Montant remboursé, mis en forme ; None s'il n'est pas (encore) connu ou s'il est nul."""
    if not ending.done_at or not ending.amount:
        return None
    return format_currency(Decimal(ending.amount) / 100, ending.currency)


def _paris_time(value):
    return format_datetime(as_utc(value), "long", tzinfo=PARIS, locale=get_locale())


def send_acknowledgement(user, ending, name, plan, subscribed_at):
    """Accusé de réception de la rétractation (contenu, date et heure), envoyé aussitôt au client."""
    with force_locale(user.locale):
        body = render_template("billing/email/withdrawal.txt", name=name, email=user.email, plan=plan,
                               subscribed=_paris_time(subscribed_at),
                               requested=_paris_time(ending.requested_at),
                               amount=refund_text(ending), done=ending.done_at is not None,
                               number=ending.id, site=current_app.config["SITE_NAME"])
        return send_email(user.email, _("Accusé de réception de votre rétractation"), body)


def _alert_admins(ending):
    for admin in db.session.execute(db.select(User).filter(User.is_admin.is_(True))).scalars().all():
        with force_locale(admin.locale):
            send_email(admin.email, _("[Premium] Remboursement à vérifier"),
                       render_template("billing/email/ending_failed.txt", ending=ending))
