"""
Subscription-based access control for tenants.

Every place that needs to know whether a tenant may use the product goes
through this module: the customer permission, the Jobber webhook, the
billing-state endpoint and the lock report. The status rules themselves
live in access.has_access and are not repeated here.
"""
import logging
from dataclasses import dataclass

from apps.billing.exceptions import PaymentRequired
from apps.billing.models import Subscription
from apps.billing.services.access import has_access
from apps.billing.services.provisioning import ENDED_STATUSES
from helpers.billing_enforcement import MODE_LOG, MODE_OFF, get_enforcement_mode

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TenantAccess:
    """
    is_billed is False for a tenant that is never locked: no tenant, no
    Subscription row, or an exempt row. For those, has_access is True.
    """
    is_billed: bool
    has_access: bool
    subscription: Subscription | None = None


NOT_BILLED = TenantAccess(is_billed=False, has_access=True)


def access_for_subscription(subscription):
    """The TenantAccess for an already loaded Subscription (or None)."""
    if subscription is None or subscription.billing_exempt:
        return NOT_BILLED
    return TenantAccess(is_billed=True, has_access=has_access(subscription), subscription=subscription)


def get_tenant_access(tenant_id):
    """
    The TenantAccess for a tenant. At most one query, and none for a user
    without a tenant.
    """
    if tenant_id is None:
        return NOT_BILLED
    return access_for_subscription(Subscription.objects.filter(tenant_id=tenant_id).first())


def _iso(value):
    return value.isoformat().replace('+00:00', 'Z') if value else None


def billing_state(access):
    """
    The billing state the frontend acts on. The same object is returned by
    GET /v1/billing/subscription/ and carried as `data` in a 402 body.
    """
    subscription = access.subscription
    if not access.is_billed or subscription is None:
        return {
            'is_billed': False,
            'status': None,
            'has_access': True,
            'trial_ends_at': None,
            'current_period_end': None,
            'cancel_at_period_end': False,
            'can_manage_billing': False,
            'can_resubscribe': False,
        }
    return {
        'is_billed': True,
        'status': subscription.status or None,
        'has_access': access.has_access,
        'trial_ends_at': _iso(subscription.trial_end) if subscription.status == 'trialing' else None,
        'current_period_end': _iso(subscription.current_period_end),
        'cancel_at_period_end': bool(subscription.cancel_at_period_end),
        'can_manage_billing': bool(subscription.stripe_customer_id),
        'can_resubscribe': subscription.status in ENDED_STATUSES,
    }


def lock_applies(tenant_id):
    """
    Decide whether the tenant is to be refused right now. Returns the
    TenantAccess when the tenant has no access and the mode is not 'off'
    (the caller then blocks or, in 'log' mode, only logs), else None. With
    the mode 'off' nothing is queried.
    """
    if get_enforcement_mode() == MODE_OFF:
        return None
    access = get_tenant_access(tenant_id)
    return None if access.has_access else access


def enforce_for_request(request, user):
    """
    Raise PaymentRequired when the user's tenant has no access and the mode
    is 'on'. In 'log' mode write one WARNING line and allow the request.
    """
    access = lock_applies(user.tenant_id)
    if access is None:
        return
    if get_enforcement_mode() == MODE_LOG:
        logger.warning(
            "billing log mode: would block tenant=%s user=%s status=%s method=%s path=%s",
            user.tenant_id, user.pk, access.subscription.status or '-', request.method, request.path,
        )
        return
    raise PaymentRequired(billing_state(access))


def should_skip_tenant_work(tenant_id, context):
    """
    True when background work for the tenant should be skipped because it
    has no access and the mode is 'on'. In 'log' mode it logs and returns
    False.
    """
    access = lock_applies(tenant_id)
    if access is None:
        return False
    if get_enforcement_mode() == MODE_LOG:
        logger.info("billing log mode: would skip %s for tenant=%s", context, tenant_id)
        return False
    logger.info("skipping %s for tenant=%s: subscription has no access", context, tenant_id)
    return True
