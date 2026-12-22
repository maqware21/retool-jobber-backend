from unittest import mock


def run_inline(fn, *args):
    fn(*args)


class SyncBackgroundMixin:
    """
    Runs work queued on helpers.background_tasks in the calling thread, so a
    test sees its effects at once and on its own database connection.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        patcher = mock.patch('helpers.background_tasks.submit', side_effect=run_inline)
        patcher.start()
        cls.addClassCleanup(patcher.stop)


BILLING_TEST_SETTINGS = {
    'STRIPE_SECRET_KEY': 'test-key-not-real',
    'STRIPE_PRICE_ID': 'price_test_dummy',
    'STRIPE_TRIAL_DAYS': 14,
    'APP_BASE_URL': 'https://app.example.test',
    'WEBSITE_BASE_URL': 'https://www.example.test',
}

SESSION_URL = 'https://checkout.example.test/c/pay/cs_test_abc123'
PORTAL_URL = 'https://portal.example.test/session/abc123'


class StripeMockMixin:
    """
    For TestCase subclasses. Replaces Stripe settings with dummy values and
    the one place a Stripe client is built with a MagicMock, so tests assert
    on `self.stripe`. Any attempt to send an HTTP request fails the test.
    """

    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        from django.test import override_settings

        cache.clear()
        self.enterContext(override_settings(**BILLING_TEST_SETTINGS))

        self.stripe = mock.MagicMock()
        self.stripe.v1.customers.list.return_value = {'data': []}
        self.stripe.v1.subscriptions.list.return_value = {'data': []}
        self.stripe.v1.checkout.sessions.create.return_value = {'id': 'cs_test_abc123', 'url': SESSION_URL}
        self.stripe.v1.billing_portal.sessions.create.return_value = {'id': 'bps_1', 'url': PORTAL_URL}
        self.enterContext(mock.patch(
            'apps.billing.services.stripe_client.get_client', return_value=self.stripe,
        ))
        self.enterContext(mock.patch(
            'requests.sessions.Session.request',
            side_effect=AssertionError('an outbound HTTP request was attempted in a test'),
        ))
