"""Suivi des erreurs dans Sentry (SENTRY_DSN) : pages en erreur et toute erreur (niveau ERROR) du journal.

Rien de personnel ne doit partir : ni adresse IP, ni compte, ni variables, ni corps de requête, ni adresse réelle
de la page (elle peut contenir le jeton d'un lien de partage), ni valeurs SQL, ni adresses e-mail."""
import re

import sentry_sdk
from flask import has_request_context, request

EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# « DETAIL: … » de PostgreSQL et « [parameters: …] » de SQLAlchemy citent les valeurs des lignes.
SQL_DETAIL = re.compile(r"DETAIL:[^\n]*")
SQL_PARAMETERS = re.compile(r"\[parameters: .*?\](?=\n|\Z)", re.S)
FLASK_PAGE = re.compile(r"^Exception on \S+")


def clean(text):
    if not isinstance(text, str):
        return text
    text = SQL_DETAIL.sub("DETAIL: [masqué]", text)
    text = SQL_PARAMETERS.sub("[parameters: masqués]", text)
    return EMAIL.sub("[e-mail]", FLASK_PAGE.sub("Exception on [page]", text))


def before_send(event, hint):
    record = (hint or {}).get("log_record")
    if getattr(record, "no_alert", False):
        return None  # échec passager d'une tâche fréquente (app/jobs.py)
    event.pop("request", None)
    event.pop("user", None)
    event.pop("breadcrumbs", None)
    if has_request_context():
        rule = request.url_rule.rule if request.url_rule else "(adresse inconnue)"
        event["request"] = {"method": request.method, "url": rule}
    for exc in (event.get("exception") or {}).get("values") or []:
        exc["value"] = clean(exc.get("value"))
    entry = event.get("logentry")
    if entry:
        entry["message"] = clean(entry.get("message"))
        if "formatted" in entry:
            entry["formatted"] = clean(entry["formatted"])
        if isinstance(entry.get("params"), (list, tuple)):
            entry["params"] = [clean(str(p)) for p in entry["params"]]
    if isinstance(event.get("message"), str):
        event["message"] = clean(event["message"])
    event.pop("extra", None)
    return event


def init_app(app, **options):
    if not app.config["SENTRY_DSN"]:
        return
    sentry_sdk.init(
        dsn=app.config["SENTRY_DSN"],
        environment=app.config["CONFIG_NAME"],
        traces_sample_rate=app.config["SENTRY_TRACES_SAMPLE_RATE"],
        send_default_pii=False,
        include_local_variables=False,
        max_request_body_size="never",
        before_breadcrumb=lambda crumb, hint: None,
        before_send=before_send,
        before_send_transaction=before_send,
        **options,
    )
