"""
Guards the subscription lock: every view under /v1/ must be classified, so a
new tenant-data view cannot ship outside CustomerPermission unnoticed.
"""
from django.test import SimpleTestCase
from django.urls import get_resolver
from django.urls.resolvers import URLResolver
from rest_framework.permissions import AllowAny

from helpers.user_permissions import AdminPermission, CustomerPermission

# Views that are neither behind CustomerPermission, nor public, nor admin-only,
# each with the reason it needs no subscription lock.
ALLOWLIST = {
    'apps.users.api.login.LogoutView':
        'any signed-in user ends their own session; a locked customer must be able to sign out',
    'apps.users.api.profile.ProfileView':
        "the signed-in user's own profile; the app reads it at start-up",
    'apps.users.api.profile.ChangePasswordView':
        "the signed-in user's own password; must work for a locked customer",
    'apps.billing.api.self_service.PortalSessionView':
        'billing portal; a locked customer pays here (IsCustomerRole + billing_lock_exempt)',
    'apps.billing.api.self_service.ResubscribeSessionView':
        'restart an ended subscription (IsCustomerRole + billing_lock_exempt)',
    'apps.billing.api.subscription_state.SubscriptionStateView':
        "the customer's billing state (IsCustomerRole + billing_lock_exempt)",
    'apps.billing.api.webhook.StripeWebhookView':
        'Stripe webhook, authenticated by signature, not a user session',
    'apps.jobber.api.webhook.JobberWebhookView':
        'Jobber webhook, authenticated by HMAC signature; it skips locked tenants itself',
}

# Allowlisted billing views must carry the marker, so CustomerPermission
# would skip them even if they were switched to it.
MUST_BE_LOCK_EXEMPT = {
    'apps.billing.api.self_service.PortalSessionView',
    'apps.billing.api.self_service.ResubscribeSessionView',
    'apps.billing.api.subscription_state.SubscriptionStateView',
}


def walk(patterns, prefix=''):
    for pattern in patterns:
        if isinstance(pattern, URLResolver):
            yield from walk(pattern.url_patterns, prefix + str(pattern.pattern))
        else:
            yield prefix + str(pattern.pattern), pattern.callback


def v1_views():
    """{dotted view path: (class, [routes])} for every view under /v1/."""
    found = {}
    for route, callback in walk(get_resolver().url_patterns):
        if not route.startswith('v1/'):
            continue
        cls = getattr(callback, 'cls', None) or getattr(callback, 'view_class', None)
        path = f'{cls.__module__}.{cls.__name__}'
        found.setdefault(path, (cls, []))[1].append(route)
    return found


def classify(cls):
    permissions = getattr(cls, 'permission_classes', None)
    if permissions is None:
        return 'unclassified'
    if CustomerPermission in permissions:
        return 'customer'
    if not permissions or AllowAny in permissions:
        return 'public'
    if all(issubclass(p, AdminPermission) for p in permissions):
        return 'admin'
    return 'unclassified'


class LockCoverageTests(SimpleTestCase):
    def test_every_view_under_v1_is_classified_or_allowlisted(self):
        unclassified = {}
        for path, (cls, routes) in v1_views().items():
            if classify(cls) == 'unclassified' and path not in ALLOWLIST:
                unclassified[path] = routes
        self.assertEqual(
            unclassified, {},
            'These views are not behind CustomerPermission, public, or admin-only. '
            'Protect them with CustomerPermission or add them to ALLOWLIST with a reason.',
        )

    def test_the_allowlist_has_no_stale_entries(self):
        views = v1_views()
        self.assertEqual(sorted(set(ALLOWLIST) - set(views)), [])

    def test_every_allowlist_entry_has_a_reason(self):
        for path, reason in ALLOWLIST.items():
            self.assertTrue(reason.strip(), path)

    def test_an_allowlisted_view_that_is_actually_protected_is_not_hiding(self):
        views = v1_views()
        for path in ALLOWLIST:
            if path in views:
                self.assertEqual(
                    classify(views[path][0]), 'unclassified',
                    f'{path} is already classified; remove it from the allowlist',
                )

    def test_billing_self_service_views_carry_the_lock_exempt_marker(self):
        views = v1_views()
        for path in MUST_BE_LOCK_EXEMPT:
            self.assertTrue(getattr(views[path][0], 'billing_lock_exempt', False), path)

    def test_no_customer_permission_view_is_lock_exempt(self):
        # Every tenant-data view is locked; an exemption there would be a hole.
        exempt = [
            path for path, (cls, _) in v1_views().items()
            if classify(cls) == 'customer' and getattr(cls, 'billing_lock_exempt', False)
        ]
        self.assertEqual(exempt, [])

    def test_the_guard_sees_the_known_tenant_data_views(self):
        customer_views = {path for path, (cls, _) in v1_views().items() if classify(cls) == 'customer'}
        for expected in (
            'apps.jobber.api.jobs.JobberJobsView',
            'apps.jobber.api.technician_stats.JobberTechnicianStatsView',
            'apps.goals.api.team_goal.TeamGoalView',
            'apps.alerts.api.alert_rules.AlertRuleListView',
        ):
            self.assertIn(expected, customer_views)

    def test_classification_of_each_kind(self):
        views = v1_views()
        self.assertEqual(classify(views['apps.users.api.users.UserView'][0]), 'admin')
        self.assertEqual(classify(views['apps.users.api.login.LoginView'][0]), 'public')
        self.assertEqual(classify(views['rest_framework_simplejwt.views.TokenRefreshView'][0]), 'public')
        self.assertEqual(classify(views['apps.jobber.api.oauth.JobberCallbackView'][0]), 'public')
        self.assertEqual(classify(views['apps.alerts.api.triggered.AlertsTriggeredView'][0]), 'customer')

    def test_a_new_unprotected_view_would_be_caught(self):
        from rest_framework.permissions import IsAuthenticated
        from rest_framework.views import APIView

        class Sneaky(APIView):
            permission_classes = [IsAuthenticated]

        self.assertEqual(classify(Sneaky), 'unclassified')
