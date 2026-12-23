import base64
import hashlib
import hmac
import json
from unittest import mock

from django.test import TestCase, override_settings

from apps.billing.models import Subscription
from apps.jobber.models import JobberAccount
from apps.tenants.models import Tenant

SECRET = 'jobber-test-secret-not-real'
URL = '/v1/jobber/webhook/'
WEBHOOK_LOGGER = 'apps.billing.services.enforcement'


def sign(body):
    digest = hmac.new(SECRET.encode(), body, hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def make_tenant(status=None, exempt=False, account_id='acc_1', row=True):
    tenant = Tenant.objects.create()
    JobberAccount.objects.create(
        tenant=tenant, jobber_account_id=account_id, access_token='x', refresh_token='y', is_active=True,
    )
    if row:
        Subscription.objects.create(tenant=tenant, status=status or '', billing_exempt=exempt)
    return tenant


@override_settings(JOBBER_CLIENT_SECRET=SECRET)
class JobberWebhookLockTests(TestCase):
    def setUp(self):
        submit = mock.patch('apps.jobber.api.webhook.submit_tenant_sync')
        in_flight = mock.patch('apps.jobber.api.webhook.tenant_sync_in_flight', return_value=False)
        self.submit = submit.start()
        in_flight.start()
        self.addCleanup(submit.stop)
        self.addCleanup(in_flight.stop)

    def post(self, topic='JOB_UPDATE', account_id='acc_1'):
        body = json.dumps({'data': {'webHookEvent': {'topic': topic, 'accountId': account_id}}}).encode()
        return self.client.post(
            URL, data=body, content_type='application/json', HTTP_X_JOBBER_HMAC_SHA256=sign(body),
        )

    def test_on_skips_a_locked_tenant_with_a_200_and_does_no_work(self):
        tenant = make_tenant('canceled')
        with override_settings(BILLING_ENFORCEMENT='on'):
            with self.assertLogs(WEBHOOK_LOGGER, level='INFO') as logs:
                response = self.post()
        self.assertEqual(response.status_code, 200)
        self.submit.assert_not_called()
        self.assertTrue(any(f'tenant={tenant.pk}' in line for line in logs.output))

    def test_on_skips_every_blocked_status(self):
        for index, status in enumerate(('past_due', 'unpaid', 'canceled', 'incomplete', 'incomplete_expired', 'paused', '')):
            with self.subTest(status=status), override_settings(BILLING_ENFORCEMENT='on'):
                self.submit.reset_mock()
                make_tenant(status, account_id=f'acc_s{index}')
                self.assertEqual(self.post(account_id=f'acc_s{index}').status_code, 200)
                self.submit.assert_not_called()

    def test_on_still_syncs_unlocked_exempt_and_row_less_tenants(self):
        cases = {
            'active': dict(status='active', account_id='acc_a'),
            'trialing': dict(status='trialing', account_id='acc_t'),
            'exempt': dict(status='canceled', exempt=True, account_id='acc_e'),
            'no row': dict(row=False, account_id='acc_n'),
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name), override_settings(BILLING_ENFORCEMENT='on'):
                self.submit.reset_mock()
                make_tenant(**kwargs)
                self.assertEqual(self.post(account_id=kwargs['account_id']).status_code, 200)
                self.submit.assert_called_once()

    def test_log_mode_logs_would_skip_and_processes_normally(self):
        make_tenant('past_due')
        with override_settings(BILLING_ENFORCEMENT='log'):
            with self.assertLogs(WEBHOOK_LOGGER, level='INFO') as logs:
                response = self.post()
        self.assertEqual(response.status_code, 200)
        self.submit.assert_called_once()
        self.assertTrue(any('would skip' in line for line in logs.output))

    def test_off_processes_a_locked_tenant_without_a_billing_query(self):
        make_tenant('canceled')
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with override_settings(BILLING_ENFORCEMENT='off'):
            with CaptureQueriesContext(connection) as queries:
                response = self.post()
        self.assertEqual(response.status_code, 200)
        self.submit.assert_called_once()
        self.assertFalse([q for q in queries if 'billing_subscriptions' in q['sql']])

    def test_a_locked_tenant_does_not_stop_another_tenants_sync(self):
        make_tenant('canceled', account_id='acc_locked')
        make_tenant('active', account_id='acc_ok')
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.post(account_id='acc_locked')
            self.submit.assert_not_called()
            self.post(account_id='acc_ok')
            self.submit.assert_called_once()

    def test_an_app_disconnect_is_still_processed_for_a_locked_tenant(self):
        make_tenant('canceled')
        with override_settings(BILLING_ENFORCEMENT='on'):
            response = self.post(topic='APP_DISCONNECT')
        self.assertEqual(response.status_code, 200)
        self.assertFalse(JobberAccount.objects.get(jobber_account_id='acc_1').is_active)

    def test_a_bad_signature_is_still_401(self):
        make_tenant('canceled')
        with override_settings(BILLING_ENFORCEMENT='on'):
            response = self.client.post(
                URL, data=b'{}', content_type='application/json', HTTP_X_JOBBER_HMAC_SHA256='bad',
            )
        self.assertEqual(response.status_code, 401)
