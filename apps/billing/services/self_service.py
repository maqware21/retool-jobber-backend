"""
Billing actions a signed-in customer takes on their own subscription: the
Stripe billing portal, and restarting an ended subscription.

The Stripe customer always comes from the caller's own Subscription row.
"""
from django.conf import settings

from apps.billing.services import stripe_client
from apps.billing.services.checkout import (
    METADATA_APP,
    METADATA_APP_VALUE,
    checkout_base_params,
    require_price,
    session_url,
    window_bucket,
)
from apps.billing.services.provisioning import (
    METADATA_FLOW,
    METADATA_FLOW_RESUBSCRIBE,
    METADATA_TENANT_ID,
)
from apps.billing.services.stripe_client import make_idempotency_key, to_plain

# A portal link is short-lived, so a repeat request must not get an old one.
PORTAL_WINDOW_SECONDS = 60

# Subscriptions in these statuses are still billing (or may still recover).
LIVE_STRIPE_STATUSES = frozenset({
    'trialing', 'active', 'past_due', 'unpaid', 'incomplete', 'paused',
})


def create_portal_session(subscription):
    """Create a billing portal session for the tenant's customer and return its url."""
    client = stripe_client.get_client()
    params = {
        'customer': subscription.stripe_customer_id,
        'return_url': settings.APP_BASE_URL.rstrip('/') + '/',
    }
    key = make_idempotency_key(
        'portal-session', subscription.stripe_customer_id, window_bucket(PORTAL_WINDOW_SECONDS),
    )
    session = client.v1.billing_portal.sessions.create(params, options={'idempotency_key': key})
    return session_url(session)


def has_live_stripe_subscription(client, customer_id):
    """
    True when Stripe still has a subscription for the customer that is not
    over. This guards against a stale local row: a customer who has just
    resubscribed must not be able to start a second subscription before the
    webhook has recorded the first.
    """
    found = to_plain(client.v1.subscriptions.list({'customer': customer_id, 'limit': 10}))
    return any(item.get('status') in LIVE_STRIPE_STATUSES for item in found.get('data') or [])


def create_resubscribe_session(subscription):
    """
    Create a Checkout Session for the tenant's existing customer, with no
    trial, and return its url. Returns None when Stripe already has a live
    subscription for the customer.
    """
    require_price()
    client = stripe_client.get_client()

    if has_live_stripe_subscription(client, subscription.stripe_customer_id):
        return None

    base = settings.APP_BASE_URL.rstrip('/')
    params = checkout_base_params()
    params['customer'] = subscription.stripe_customer_id
    params['metadata'] = {
        METADATA_APP: METADATA_APP_VALUE,
        METADATA_FLOW: METADATA_FLOW_RESUBSCRIBE,
        METADATA_TENANT_ID: str(subscription.tenant_id),
    }
    params['subscription_data'] = {'metadata': dict(params['metadata'])}
    params['success_url'] = base + '/?billing=resubscribed'
    params['cancel_url'] = base + '/'

    key = make_idempotency_key(
        'resubscribe-session', subscription.tenant_id, subscription.stripe_customer_id, window_bucket(),
    )
    session = client.v1.checkout.sessions.create(params, options={'idempotency_key': key})
    return session_url(session)
