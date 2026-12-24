from datetime import datetime, timezone

from django.contrib.auth.models import Permission
from rest_framework_simplejwt.tokens import RefreshToken

from apps.billing.models import Subscription
from apps.tenants.models import Tenant
from apps.users.models import User

# A light endpoint behind CustomerPermission that needs no Jobber connection.
PROTECTED_URL = '/v1/alerts/rules/'

LOCKED_STATUSES = ['past_due', 'unpaid', 'canceled', 'incomplete', 'incomplete_expired', 'paused', '']
ALLOWED_STATUSES = ['trialing', 'active']

TRIAL_END = datetime(2027, 1, 14, 12, 0, tzinfo=timezone.utc)
PERIOD_END = datetime(2027, 2, 1, 0, 0, tzinfo=timezone.utc)


def make_user(email, role='customer', tenant=None, **extra):
    """A user with no password hash, so creating one is fast."""
    user = User.objects.create(email=email, first_name='T', password='!', tenant=tenant, **extra)
    if role:
        user.user_permissions.add(Permission.objects.get(codename=role))
    return user


def make_billed_customer(email='owner@example.com', status='active', customer_id='auto', **row):
    """
    A customer user whose tenant has a non-exempt Subscription row. By
    default the Stripe customer id is derived from the email, so several
    customers in one test never share the unique id; pass None for none.
    """
    if customer_id == 'auto':
        customer_id = 'cus_' + email.split('@')[0]
    tenant = Tenant.objects.create()
    user = make_user(email, tenant=tenant)
    subscription = Subscription.objects.create(
        tenant=tenant, status=status, stripe_customer_id=customer_id, **row,
    )
    return user, subscription


def bearer(user):
    """Request kwargs carrying a real JWT access token for the user."""
    token = str(RefreshToken.for_user(user).access_token)
    return {'HTTP_AUTHORIZATION': f'Bearer {token}'}
