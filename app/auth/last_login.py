"""Date de dernière connexion : formulaire de connexion, inscription ou cookie « Rester connecté »."""
from flask_login import user_logged_in, user_loaded_from_cookie

from ..extensions import db
from ..models import utcnow


def _record_login(sender, user, **extra):
    user.last_login_at = utcnow()
    db.session.commit()


def init_app(app):
    user_logged_in.connect(_record_login, app)
    user_loaded_from_cookie.connect(_record_login, app)
