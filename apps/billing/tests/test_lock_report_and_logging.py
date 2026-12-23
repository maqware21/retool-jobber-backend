import io
import logging

from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext

from apps.billing.models import Subscription
from apps.tenants.models import Tenant
from apps.users.models import User


def run_report():
    out = io.StringIO()
    call_command('billing_lock_report', stdout=out)
    return out.getvalue()


class BillingLockReportTests(TestCase):
    def make(self, **row):
        tenant = Tenant.objects.create(business_name='Secret Plumbing Co')
        Subscription.objects.create(tenant=tenant, **row)
        return tenant

    def lines(self, output):
        return output.strip().splitlines()

    def test_it_lists_every_tenant_and_ends_with_counts(self):
        exempt = self.make(billing_exempt=True)
        active = self.make(status='active')
        trialing = self.make(status='trialing')
        past_due = self.make(status='past_due', needs_review=True)
        canceled = self.make(status='canceled')
        no_row = Tenant.objects.create()

        output = run_report()
        lines = self.lines(output)

        self.assertEqual(lines[0].split()[0], 'tenant_id')
        by_id = {line.split()[0]: line.split() for line in lines[1:-1]}
        self.assertEqual(by_id[str(exempt.pk)], [str(exempt.pk), 'True', '-', 'True', 'False'])
        self.assertEqual(by_id[str(active.pk)], [str(active.pk), 'False', 'active', 'True', 'False'])
        self.assertEqual(by_id[str(trialing.pk)], [str(trialing.pk), 'False', 'trialing', 'True', 'False'])
        self.assertEqual(by_id[str(past_due.pk)], [str(past_due.pk), 'False', 'past_due', 'False', 'True'])
        self.assertEqual(by_id[str(canceled.pk)], [str(canceled.pk), 'False', 'canceled', 'False', 'False'])
        self.assertEqual(by_id[str(no_row.pk)], [str(no_row.pk), '-', '-', 'True', '-'])
        self.assertEqual(lines[-1], 'total=6 exempt=1 no_subscription_row=1 would_be_locked=2')

    def test_a_blank_status_on_a_billed_row_would_be_locked(self):
        self.make(status='')
        self.assertIn('would_be_locked=1', run_report())

    def test_an_exempt_tenant_is_never_counted_as_locked(self):
        self.make(billing_exempt=True, status='canceled')
        output = run_report()
        self.assertIn('exempt=1', output)
        self.assertIn('would_be_locked=0', output)

    def test_it_prints_no_emails_or_names(self):
        tenant = self.make(status='canceled', billing_email='private.person@example.com')
        User.objects.create(email='owner@example.com', first_name='Hidden', password='!', tenant=tenant)

        output = run_report()

        for leaked in ('@', 'example.com', 'Hidden', 'Secret', 'Plumbing', 'private'):
            self.assertNotIn(leaked, output)

    def test_it_writes_nothing(self):
        self.make(status='canceled')
        before = list(Subscription.objects.values_list('pk', 'updated_at', 'status'))

        with CaptureQueriesContext(connection) as queries:
            run_report()

        self.assertEqual(list(Subscription.objects.values_list('pk', 'updated_at', 'status')), before)
        for query in queries:
            self.assertTrue(query['sql'].lstrip().upper().startswith('SELECT'), query['sql'])

    def test_it_ignores_the_enforcement_mode(self):
        from django.test import override_settings
        self.make(status='canceled')
        for mode in ('off', 'log', 'on'):
            with self.subTest(mode=mode), override_settings(BILLING_ENFORCEMENT=mode):
                self.assertIn('would_be_locked=1', run_report())

    def test_no_tenants_gives_zero_counts(self):
        self.assertEqual(
            self.lines(run_report())[-1], 'total=0 exempt=0 no_subscription_row=0 would_be_locked=0',
        )


class StripeLoggerLevelTests(SimpleTestCase):
    def test_the_stripe_logger_does_not_log_requests_at_info(self):
        logger = logging.getLogger('stripe')
        self.assertEqual(logger.getEffectiveLevel(), logging.WARNING)
        self.assertFalse(logger.isEnabledFor(logging.INFO))
        self.assertFalse(logger.isEnabledFor(logging.DEBUG))

    def test_warnings_and_errors_stay_visible(self):
        logger = logging.getLogger('stripe')
        self.assertTrue(logger.isEnabledFor(logging.WARNING))
        self.assertTrue(logger.isEnabledFor(logging.ERROR))
        self.assertTrue(logger.handlers, 'stripe warnings need a handler of their own')

    def test_the_configuration_says_so(self):
        config = settings.LOGGING['loggers']['stripe']
        self.assertEqual(config['level'], 'WARNING')
        self.assertTrue(config['handlers'])
