"""
Set-password links and the emails that carry them.

One link format serves both the forgot-password email and the welcome email
for a new customer, whose password is unusable until they follow it. Links
carry a uid and a token from Django's default_token_generator: the token is
bound to the user's current password hash, so it stops working once the
password changes, and it expires after settings.PASSWORD_RESET_TIMEOUT.
"""
import hashlib
import logging
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken

from apps.users.models import User

logger = logging.getLogger(__name__)

# Frontend route that reads uid and token from the query string.
RESET_PATH = '/reset-password'

KIND_RESET = 'reset'
KIND_WELCOME = 'welcome'

# Emails one address can be sent per window, whether or not it has an account.
MAX_RESET_EMAILS_PER_ADDRESS = 3
RESET_EMAIL_WINDOW_SECONDS = 60 * 60
_ADDRESS_KEY_PREFIX = 'forgot-password-address:'

_SUBJECTS = {
    KIND_RESET: 'Reset your TechTrackPro password',
    KIND_WELCOME: 'Welcome to TechTrackPro: set your password',
}


def register_reset_request(email):
    """
    Count a forgot-password request for this address and return True while
    it is within MAX_RESET_EMAILS_PER_ADDRESS for the current window.

    Every request is counted, including those for addresses with no account,
    so the answer never depends on whether an account exists. The cache key
    holds a SHA-256 of the lower-cased address, never the address. The
    default cache is local memory, so counts are per worker process.
    """
    digest = hashlib.sha256(email.strip().lower().encode('utf-8')).hexdigest()
    key = _ADDRESS_KEY_PREFIX + digest
    cache.add(key, 0, timeout=RESET_EMAIL_WINDOW_SECONDS)
    try:
        count = cache.incr(key)
    except ValueError:
        # The key expired between add and incr.
        cache.set(key, 1, timeout=RESET_EMAIL_WINDOW_SECONDS)
        count = 1
    return count <= MAX_RESET_EMAILS_PER_ADDRESS


def revoke_refresh_tokens(user):
    """
    Blacklist every outstanding refresh token of the user, so sessions that
    existed before a password reset cannot be renewed. Safe to repeat.
    Access tokens already issued stay valid until they expire.
    """
    for token in OutstandingToken.objects.filter(user=user):
        BlacklistedToken.objects.get_or_create(token=token)


def make_reset_link(user):
    query = urlencode({
        'uid': urlsafe_base64_encode(force_bytes(user.pk)),
        'token': default_token_generator.make_token(user),
    })
    return f"{settings.APP_BASE_URL.rstrip('/')}{RESET_PATH}?{query}"


def get_user_for_reset(uid, token):
    """
    The active user the uid and token belong to, or None. A wrong uid, a
    malformed value, an inactive user, a bad token and an expired token are
    all the same None.
    """
    if not uid or not token:
        return None
    try:
        user_id = int(force_str(urlsafe_base64_decode(uid)))
    except (TypeError, ValueError, OverflowError, UnicodeDecodeError):
        return None
    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None or not default_token_generator.check_token(user, token):
        return None
    return user


def send_set_password_email(user, kind):
    """
    Send the plain-text and HTML email for `kind` to the user. Raises on a
    delivery failure; callers decide how to log it.
    """
    context = {
        'first_name': user.first_name,
        'link': make_reset_link(user),
        'valid_days': max(settings.PASSWORD_RESET_TIMEOUT // 86400, 1),
    }
    template = f'users/emails/{kind}'
    message = EmailMultiAlternatives(
        subject=_SUBJECTS[kind],
        body=render_to_string(f'{template}.txt', context),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[user.email],
    )
    message.attach_alternative(render_to_string(f'{template}.html', context), 'text/html')
    message.send(fail_silently=False)


def send_reset_email(user_id):
    """
    Background task for forgot-password. Anything that goes wrong is logged
    with the user id and the exception type only, never the address.
    """
    user = User.objects.filter(pk=user_id, is_active=True).first()
    if user is None:
        return
    try:
        send_set_password_email(user, KIND_RESET)
    except Exception as exc:
        logger.error(
            "Password reset email failed for user id=%s (%s).", user_id, type(exc).__name__,
        )
