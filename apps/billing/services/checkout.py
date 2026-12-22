"""
Checkout for new customers: trial eligibility, the signup Checkout Session,
and the status lookup the welcome page polls.

Everything Stripe receives is built here from settings; nothing a client
sends can set a price, a trial length or a URL.
"""
import logging
import re
import time

from django.conf import settings

from apps.billing.models import Subscription
from apps.billing.services import stripe_client
from apps.billing.services.provisioning import METADATA_FLOW
from apps.billing.services.stripe_client import (
    StripeError,
    StripeNotConfigured,
    make_idempotency_key,
    to_plain,
)

logger = logging.getLogger(__name__)

METADATA_APP = 'app'
METADATA_APP_VALUE = 'techtrackpro'
METADATA_FLOW_SIGNUP = 'signup'

# Requests for the same email inside one window share an idempotency key, so
# a double click gets the same Checkout Session back. A later request gets a
# new key, and so a new session.
SESSION_WINDOW_SECONDS = 300

_SESSION_ID_PATTERN = re.compile(r'^cs_(?:test|live)_[A-Za-z0-9]{8,200}$')


class CheckoutUnavailable(Exception):
    """Stripe answered, but not with a usable Checkout Session."""


def require_price():
    if not settings.STRIPE_PRICE_ID:
        raise StripeNotConfigured('STRIPE_PRICE_ID is not set.')


def window_bucket(seconds=SESSION_WINDOW_SECONDS):
    return int(time.time() // seconds)


def checkout_base_params():
    """Parameters shared by every Checkout Session this app creates."""
    return {
        'mode': 'subscription',
        'line_items': [{'price': settings.STRIPE_PRICE_ID, 'quantity': 1}],
        'allowed_payment_method_types': ['card'],
        'payment_method_collection': 'always',
        'adaptive_pricing': {'enabled': False},
    }


def session_url(session):
    url = to_plain(session).get('url')
    if not url:
        raise CheckoutUnavailable('Stripe returned a Checkout Session without a url.')
    return url


def is_valid_session_id(value):
    return bool(value) and bool(_SESSION_ID_PATTERN.match(value))


def mask_email(email):
    """b***@gmail.com: first character of the local part, then the full domain."""
    if not email or '@' not in email:
        return ''
    local, _, domain = email.partition('@')
    if not local or not domain:
        return ''
    return f'{local[0]}***@{domain}'


def is_trial_eligible(client, email, typed_email):
    """
    True only for an email that no Subscription row and no Stripe customer
    has used before. The Stripe list filter is case-sensitive, so the
    lower-cased email and, when different, the email as typed are both
    checked. A Stripe failure propagates; it is never read as "eligible".
    """
    if Subscription.objects.filter(billing_email__iexact=email).exists():
        return False
    for candidate in dict.fromkeys([email, typed_email]):
        found = to_plain(client.v1.customers.list({'email': candidate, 'limit': 1}))
        if found.get('data'):
            return False
    return True


def create_signup_session(email, typed_email):
    """Create the Checkout Session for a new customer and return its url."""
    require_price()
    client = stripe_client.get_client()

    eligible = is_trial_eligible(client, email, typed_email)
    params = checkout_base_params()
    params['customer_email'] = email
    params['metadata'] = {METADATA_APP: METADATA_APP_VALUE, METADATA_FLOW: METADATA_FLOW_SIGNUP}
    params['subscription_data'] = {'metadata': dict(params['metadata'])}
    if eligible:
        params['subscription_data']['trial_period_days'] = settings.STRIPE_TRIAL_DAYS
    base = settings.APP_BASE_URL.rstrip('/')
    # Stripe replaces the placeholder itself, so it is sent exactly as written.
    params['success_url'] = base + '/welcome?session_id={CHECKOUT_SESSION_ID}'
    params['cancel_url'] = settings.WEBSITE_BASE_URL.rstrip('/') + '/#pricing'

    key = make_idempotency_key('checkout-session', email, 'trial' if eligible else 'no-trial', window_bucket())
    session = client.v1.checkout.sessions.create(params, options={'idempotency_key': key})
    return session_url(session)


def get_checkout_status(session_id):
    """
    The status of a Checkout Session for the welcome page, as
    {'state': 'ready' | 'pending', 'email_masked': str}, or None when the
    session is unknown, is not ours, or is not a completed subscription
    session. All of those are the same answer on purpose. A Stripe failure
    propagates.
    """
    row = Subscription.objects.filter(stripe_checkout_session_id=session_id).first()
    if row is not None:
        return {
            'state': 'ready' if row.status else 'pending',
            'email_masked': mask_email(row.billing_email),
        }

    client = stripe_client.get_client()
    try:
        session = to_plain(client.v1.checkout.sessions.retrieve(session_id))
    except StripeError as exc:
        if getattr(exc, 'http_status', None) == 404 or getattr(exc, 'code', None) == 'resource_missing':
            return None
        raise

    metadata = session.get('metadata') or {}
    if (
        metadata.get(METADATA_APP) != METADATA_APP_VALUE
        or session.get('mode') != 'subscription'
        or session.get('status') != 'complete'
    ):
        return None

    details = session.get('customer_details') or {}
    email = details.get('email') or session.get('customer_email') or ''
    return {'state': 'pending', 'email_masked': mask_email(email)}
