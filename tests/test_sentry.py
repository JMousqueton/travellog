"""Suivi des erreurs : ce qui part chez Sentry, et surtout ce qui n'y part pas (aucun envoi réel)."""
import json

import pytest
import sentry_sdk
from sentry_sdk.transport import Transport
from sqlalchemy import text

from app import jobs, sentry


@pytest.fixture
def events(app):
    sent = []

    class Memory(Transport):
        def capture_envelope(self, envelope):
            sent.extend(item.payload.json for item in envelope.items if item.type == "event")

    app.config.update(SENTRY_DSN="https://cle@example.invalid/1", PROPAGATE_EXCEPTIONS=False)
    sentry.init_app(app, transport=Memory)
    yield sent
    sentry_sdk.get_client().close()
    sentry_sdk.init()  # désactivé pour les autres tests


# Le rapport cite les lignes de code autour de l'erreur, donc celles de ce fichier : les valeurs cherchées sont
# fabriquées, pour ne pas y apparaître telles quelles.
TOKEN, QUERY, LOCAL, ADDRESS = (word[::-1] for word in ("terces-notej", "ehcrehc", "elacol-ruelav", "moc.elpmaxe@ecila"))
IP = ".".join(["203", "0", "113", "9"])


def boom(*args, **kwargs):
    secret_local = LOCAL  # noqa: F841
    raise RuntimeError(f"panne pour {ADDRESS}")


def test_error_page_reported_without_personal_data(app, auth_client, events, monkeypatch):
    monkeypatch.setitem(app.view_functions, "share.public_profile", boom)
    response = auth_client.get(f"/u/{TOKEN}?q={QUERY}", headers={"X-Forwarded-For": IP})
    assert response.status_code == 500
    (event,) = events
    assert event["exception"]["values"][-1]["type"] == "RuntimeError"
    assert event["request"] == {"method": "GET", "url": "/u/<name>"}
    raw = json.dumps(event)
    for private in (TOKEN, QUERY, LOCAL, ADDRESS, IP, "session="):
        assert private not in raw, private
    assert "RuntimeError" in raw and "panne pour [e-mail]" in raw


def test_logged_error_hides_sql_values_and_addresses(app, db, events):
    try:
        db.session.execute(text("SELECT CAST(:v AS integer)"), {"v": "lieu-prive"})
    except Exception as exc:
        db.session.rollback()
        cleaned = sentry.clean(str(exc))
    assert "[parameters: masqués]" in cleaned
    app.logger.error("Échec de l'envoi d'un e-mail à %s", "bob@example.com")
    assert len(events) == 1 and "bob@example.com" not in json.dumps(events)
    app.logger.warning("Simple avertissement")
    assert len(events) == 1


def test_clean():
    assert sentry.clean("Exception on /s/jeton [GET]") == "Exception on [page] [GET]"
    assert "Lyon" not in sentry.clean("clé en double\nDETAIL:  Key (name)=(Lyon) already exists.\n[SQL: x]")
    assert "Lyon" not in sentry.clean("[SQL: x]\n[parameters: {'a': 'Lyon]'}]\n(Background on this error)")
    assert sentry.clean(None) is None


def test_frequent_job_reported_once_per_outage(app, db, events, monkeypatch):
    def run(name, func):
        monkeypatch.setitem(jobs.JOBS, name, jobs.Job(name, jobs.JOBS[name].every, func, "x"))
        jobs.run_job(name)
    for _ in range(5):
        run("mail-import", boom)
    assert not events
    for _ in range(4):
        run("mail-import", boom)
    assert len(events) == 1
    run("mail-import", lambda: "ok")
    for _ in range(6):
        run("mail-import", boom)
    assert len(events) == 2
    run("backup", boom)
    assert len(events) == 3


def test_disabled_without_dsn(app, monkeypatch):
    monkeypatch.setattr(sentry_sdk, "init", lambda **kw: pytest.fail("Sentry désactivé"))
    sentry.init_app(app)


def test_privacy_page_mentions_sentry_only_when_enabled(app, client):
    assert "Sentry" not in client.get("/privacy").text
    app.config["SENTRY_DSN"] = "https://cle@example.invalid/1"
    assert "Sentry" in client.get("/privacy").text
