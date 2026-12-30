"""Rappel avant le renouvellement d'un abonnement annuel (article L215-1 du Code de la consommation) : un
e-mail dédié, entre trois mois et un mois avant la date limite pour refuser le renouvellement."""
from datetime import timedelta
from decimal import Decimal

import stripe
from flask import current_app, render_template, url_for
from flask_babel import force_locale, format_currency, format_date
from flask_babel import gettext as _

from ..extensions import db
from ..mail import mail_enabled, send_email
from ..models import User, as_utc, utcnow
from . import stripe_sync

NOTICE_DAYS = 60  # premier essai ; il reste ainsi un mois pour réessayer dans le délai légal


def last_day_to_cancel(user):
    """Veille du renouvellement : le jour même, le prélèvement peut déjà avoir eu lieu."""
    return (as_utc(user.premium_until) - timedelta(days=1)).date()


def _send(user, sub):
    cfg = current_app.config
    price = sub["items"]["data"][0].get("price") or {}
    amount = (format_currency(Decimal(price["unit_amount"]) / 100, price["currency"].upper())
              if price.get("unit_amount") and price.get("currency") else None)
    base = cfg["APP_BASE_URL"]
    body = render_template("billing/email/renewal.txt", site=cfg["SITE_NAME"], amount=amount,
                           deadline=format_date(last_day_to_cancel(user), "long"),
                           renewal=format_date(as_utc(user.premium_until), "long"),
                           url=base + url_for("billing.index") if base else url_for("billing.index", _external=True))
    return send_email(user.email, _("Votre abonnement Premium annuel se renouvelle le %(date)s",
                                    date=format_date(as_utc(user.premium_until), "long")), body)


def _due(user, now):
    return (user.subscription_status in User.PREMIUM_STATUSES and user.subscription_interval == "year"
            and not user.cancel_at_period_end and user.premium_until is not None
            and now < as_utc(user.premium_until) <= now + timedelta(days=NOTICE_DAYS)
            and user.renewal_notice_for != user.premium_until)


def send_renewal_notices(now=None):
    """Envoie les rappels en attente ; renvoie leur nombre."""
    now = now or utcnow()
    if not mail_enabled():
        return 0
    users = db.session.execute(db.select(User).filter(
        User.is_blocked.is_(False), User.stripe_customer_id.is_not(None), User.subscription_interval == "year",
        User.premium_until > now, User.premium_until <= now + timedelta(days=NOTICE_DAYS))).scalars().all()
    sent = 0
    for user in users:
        if not _due(user, now):
            continue
        try:
            sub = stripe_sync.fetch_subscription(user.stripe_customer_id)
        except stripe.StripeError:
            current_app.logger.exception("Stripe : rappel de renouvellement du compte %s", user.id)
            continue  # nouvel essai la nuit suivante
        stripe_sync.apply_subscription(user, sub)
        if _due(user, now):
            # Tâche de nuit : pas de requête en cours, les adresses sont construites sur APP_BASE_URL.
            with current_app.test_request_context("/", base_url=current_app.config["APP_BASE_URL"] or "http://localhost"):
                with force_locale(user.locale):
                    ok = _send(user, sub)
            if ok:
                user.renewal_notice_for = user.premium_until
                sent += 1
        db.session.commit()
    return sent
