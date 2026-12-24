import re

from django.core import mail
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from apps.billing.models import Subscription
from apps.billing.tests.lock_support import (
    ALLOWED_STATUSES,
    LOCKED_STATUSES,
    PERIOD_END,
    PROTECTED_URL,
    TRIAL_END,
    bearer,
    make_billed_customer,
    make_user,
)
from apps.billing.tests.support import StripeMockMixin, SyncBackgroundMixin
from apps.tenants.models import Tenant
from apps.users.models import User
from apps.users.services.password_reset import make_reset_link

PAYMENT_REQUIRED_MESSAGE = 'Your subscription is not active. Please complete payment to continue.'
ENFORCEMENT_LOGGER = 'apps.billing.services.enforcement'


class ModeMatrixTests(StripeMockMixin, TestCase):
    def get(self, user, url=PROTECTED_URL, **extra):
        return self.client.get(url, **bearer(user), **extra)

    def test_off_allows_every_status_and_logs_nothing(self):
        with override_settings(BILLING_ENFORCEMENT='off'):
            for status in ALLOWED_STATUSES + LOCKED_STATUSES:
                with self.subTest(status=status):
                    user, _ = make_billed_customer(f'off-{status or "blank"}@example.com', status=status)
                    with self.assertNoLogs(ENFORCEMENT_LOGGER, level='WARNING'):
                        self.assertEqual(self.get(user).status_code, 200)

    def test_on_allows_trialing_and_active(self):
        with override_settings(BILLING_ENFORCEMENT='on'):
            for status in ALLOWED_STATUSES:
                with self.subTest(status=status):
                    user, _ = make_billed_customer(f'on-{status}@example.com', status=status)
                    self.assertEqual(self.get(user).status_code, 200)

    def test_on_blocks_every_other_status_with_402(self):
        with override_settings(BILLING_ENFORCEMENT='on'):
            for status in LOCKED_STATUSES:
                with self.subTest(status=status):
                    user, _ = make_billed_customer(f'block-{status or "blank"}@example.com', status=status)
                    response = self.get(user)
                    self.assertEqual(response.status_code, 402)
                    self.assertEqual(response.json()['code'], 'payment_required')

    def test_log_allows_everything_and_logs_one_warning_for_each_blocked_status(self):
        with override_settings(BILLING_ENFORCEMENT='log'):
            for status in ALLOWED_STATUSES:
                with self.subTest(status=status):
                    user, _ = make_billed_customer(f'log-ok-{status}@example.com', status=status)
                    with self.assertNoLogs(ENFORCEMENT_LOGGER, level='WARNING'):
                        self.assertEqual(self.get(user).status_code, 200)
            for status in LOCKED_STATUSES:
                with self.subTest(status=status):
                    user, _ = make_billed_customer(f'log-{status or "blank"}@example.com', status=status)
                    with self.assertLogs(ENFORCEMENT_LOGGER, level='WARNING') as logs:
                        response = self.get(user, QUERY_STRING='secret=1&x=2')
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(len(logs.records), 1)

    def test_the_log_line_has_ids_status_method_and_a_path_without_the_query(self):
        user, subscription = make_billed_customer(status='past_due')
        with override_settings(BILLING_ENFORCEMENT='log'):
            with self.assertLogs(ENFORCEMENT_LOGGER, level='WARNING') as logs:
                self.get(user, QUERY_STRING='token=abc&secret=1')

        line = logs.records[0].getMessage()
        self.assertIn(f'tenant={subscription.tenant_id}', line)
        self.assertIn(f'user={user.pk}', line)
        self.assertIn('status=past_due', line)
        self.assertIn('method=GET', line)
        self.assertIn(f'path={PROTECTED_URL}', line)
        for leaked in ('?', 'token=', 'secret', '@', 'example.com'):
            self.assertNotIn(leaked, line)

    def test_a_blank_status_is_logged_with_a_placeholder(self):
        user, _ = make_billed_customer(status='')
        with override_settings(BILLING_ENFORCEMENT='log'):
            with self.assertLogs(ENFORCEMENT_LOGGER, level='WARNING') as logs:
                self.get(user)
        self.assertIn('status=-', logs.records[0].getMessage())

    def test_the_mode_is_read_at_request_time_and_ignores_case(self):
        user, _ = make_billed_customer(status='canceled')
        for raw, expected in ((' ON ', 402), ('Log', 200), ('', 200), ('on', 402), ('off', 200)):
            with self.subTest(raw=raw), override_settings(BILLING_ENFORCEMENT=raw):
                self.assertEqual(self.get(user).status_code, expected)

    def test_a_blocked_write_is_blocked_too(self):
        user, _ = make_billed_customer(status='canceled')
        with override_settings(BILLING_ENFORCEMENT='on'):
            response = self.client.post(PROTECTED_URL, {}, content_type='application/json', **bearer(user))
        self.assertEqual(response.status_code, 402)


class NeverLockedTests(StripeMockMixin, TestCase):
    def get(self, user, url=PROTECTED_URL):
        return self.client.get(url, **bearer(user))

    def test_an_exempt_tenant_is_never_locked_whatever_its_status(self):
        with override_settings(BILLING_ENFORCEMENT='on'):
            for status in ('', 'canceled', 'past_due', 'unpaid', 'incomplete_expired'):
                with self.subTest(status=status):
                    tenant = Tenant.objects.create()
                    user = make_user(f'exempt-{status or "blank"}@example.com', tenant=tenant)
                    Subscription.objects.create(tenant=tenant, billing_exempt=True, status=status)
                    self.assertEqual(self.get(user).status_code, 200)

    def test_a_tenant_with_no_subscription_row_is_never_locked(self):
        user = make_user('norow@example.com', tenant=Tenant.objects.create())
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(self.get(user).status_code, 200)

    def test_a_customer_with_no_tenant_is_never_locked(self):
        user = make_user('notenant@example.com')
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(self.get(user).status_code, 200)

    def test_admins_are_untouched(self):
        admin = make_user('admin@example.com', role='admin', tenant=Tenant.objects.create())
        Subscription.objects.create(tenant=admin.tenant, status='canceled')
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(self.get(admin, '/v1/users/').status_code, 200)
            # Existing behaviour: an admin is still not a customer.
            self.assertEqual(self.get(admin).status_code, 403)

    def test_a_superuser_is_never_locked_even_with_a_locked_tenant(self):
        tenant = Tenant.objects.create()
        Subscription.objects.create(tenant=tenant, status='canceled')
        superuser = make_user('root@example.com', role=None, tenant=tenant, is_superuser=True)
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(self.get(superuser).status_code, 200)
            self.assertEqual(self.get(superuser, '/v1/users/').status_code, 200)

    def test_a_user_with_both_the_admin_and_customer_role_is_untouched(self):
        user, _ = make_billed_customer(status='canceled')
        from django.contrib.auth.models import Permission
        user.user_permissions.add(Permission.objects.get(codename='admin'))
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(self.get(user).status_code, 200)

    def test_unauthenticated_stays_401_and_a_garbage_token_too(self):
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(self.client.get(PROTECTED_URL).status_code, 401)
            self.assertEqual(
                self.client.get(PROTECTED_URL, HTTP_AUTHORIZATION='Bearer nope').status_code, 401,
            )

    def test_a_user_without_any_role_is_still_403(self):
        user = make_user('norole@example.com', role=None, tenant=Tenant.objects.create())
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(self.get(user).status_code, 403)

    def test_a_locked_tenant_does_not_lock_another_tenants_user(self):
        locked, _ = make_billed_customer('locked@example.com', status='canceled')
        paying, _ = make_billed_customer('paying@example.com', status='active', customer_id='cus_other')
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(self.get(locked).status_code, 402)
            self.assertEqual(self.get(paying).status_code, 200)


class PaymentRequiredBodyTests(StripeMockMixin, TestCase):
    def test_the_402_body_is_exactly_the_documented_json(self):
        user, _ = make_billed_customer(
            status='past_due', current_period_end=PERIOD_END, cancel_at_period_end=False,
        )
        with override_settings(BILLING_ENFORCEMENT='on'):
            response = self.client.get(PROTECTED_URL, **bearer(user))

        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.json(), {
            'success': False,
            'message': PAYMENT_REQUIRED_MESSAGE,
            'code': 'payment_required',
            'data': {
                'is_billed': True,
                'status': 'past_due',
                'has_access': False,
                'trial_ends_at': None,
                'current_period_end': '2027-02-01T00:00:00Z',
                'cancel_at_period_end': False,
                'can_manage_billing': True,
                'can_resubscribe': False,
            },
        })

    def test_a_canceled_tenant_can_resubscribe_in_the_402_body(self):
        user, _ = make_billed_customer(status='canceled')
        with override_settings(BILLING_ENFORCEMENT='on'):
            data = self.client.get(PROTECTED_URL, **bearer(user)).json()['data']
        self.assertTrue(data['can_resubscribe'])
        self.assertTrue(data['can_manage_billing'])

    def test_the_402_data_equals_the_subscription_endpoint_data(self):
        for status in LOCKED_STATUSES:
            with self.subTest(status=status):
                user, _ = make_billed_customer(f'same-{status or "blank"}@example.com', status=status)
                with override_settings(BILLING_ENFORCEMENT='on'):
                    blocked = self.client.get(PROTECTED_URL, **bearer(user)).json()['data']
                state = self.client.get('/v1/billing/subscription/', **bearer(user)).json()['data']
                self.assertEqual(blocked, state)

    def test_other_error_responses_are_unchanged(self):
        unauth = self.client.get(PROTECTED_URL)
        self.assertEqual(unauth.json().keys(), {'success', 'message'})
        norole = make_user('norole@example.com', role=None)
        forbidden = self.client.get(PROTECTED_URL, **bearer(norole))
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(forbidden.json().keys(), {'success', 'message'})

    def test_the_402_response_is_not_cacheable_in_a_shared_cache(self):
        user, _ = make_billed_customer(status='canceled')
        with override_settings(BILLING_ENFORCEMENT='on'):
            response = self.client.get(PROTECTED_URL, **bearer(user))
        self.assertEqual(response.status_code, 402)
        self.assertNotIn('public', response.get('Cache-Control', ''))


class LockExemptViewsTests(StripeMockMixin, SyncBackgroundMixin, TestCase):
    """Everything a locked customer needs in order to sign in and pay."""

    def setUp(self):
        super().setUp()
        self.user = User.create(
            email='locked@example.com', first_name='L', password='Passw0rdX',
            permission='customer', check_validation=False,
        )
        self.user.tenant = Tenant.objects.create()
        self.user.save(update_fields=['tenant'])
        Subscription.objects.create(
            tenant=self.user.tenant, status='canceled', stripe_customer_id='cus_mine',
        )
        self.enterContext(override_settings(BILLING_ENFORCEMENT='on'))

    def test_control_a_protected_view_is_locked(self):
        self.assertEqual(self.client.get(PROTECTED_URL, **bearer(self.user)).status_code, 402)

    def test_login_works(self):
        response = self.client.post(
            '/v1/login/', {'email': 'locked@example.com', 'password': 'Passw0rdX'},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)

    def test_token_refresh_works(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        refresh = str(RefreshToken.for_user(self.user))
        response = self.client.post('/v1/token/refresh/', {'refresh': refresh}, content_type='application/json')
        self.assertEqual(response.status_code, 200)

    def test_logout_works(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        refresh = str(RefreshToken.for_user(self.user))
        response = self.client.post(
            '/v1/logout/', {'refresh': refresh}, content_type='application/json', **bearer(self.user),
        )
        self.assertEqual(response.status_code, 200)

    def test_forgot_and_reset_password_work(self):
        forgot = self.client.post(
            '/v1/forgot-password/', {'email': 'locked@example.com'}, content_type='application/json',
        )
        self.assertEqual(forgot.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)

        link = re.search(r'https?://\S+', mail.outbox[0].body).group(0)
        uid = re.search(r'uid=([^&\s]+)', link).group(1)
        token = re.search(r'token=([^&\s]+)', link).group(1)
        reset = self.client.post(
            '/v1/reset-password/', {'uid': uid, 'token': token, 'new_password': 'Br4ndNewPass'},
            content_type='application/json',
        )
        self.assertEqual(reset.status_code, 200)

    def test_change_password_works(self):
        response = self.client.post(
            '/v1/profile/change-password/',
            {'old_password': 'Passw0rdX', 'new_password': 'Br4ndNewPass'},
            content_type='application/json', **bearer(self.user),
        )
        self.assertEqual(response.status_code, 200)

    def test_own_profile_read_works(self):
        response = self.client.get('/v1/profile/', **bearer(self.user))
        self.assertEqual(response.status_code, 200)

    def test_portal_session_works(self):
        response = self.client.post('/v1/billing/portal-session/', {}, content_type='application/json', **bearer(self.user))
        self.assertEqual(response.status_code, 200)

    def test_resubscribe_session_works_for_a_canceled_tenant(self):
        response = self.client.post(
            '/v1/billing/resubscribe-session/', {}, content_type='application/json', **bearer(self.user),
        )
        self.assertEqual(response.status_code, 200)

    def test_the_subscription_state_endpoint_works(self):
        response = self.client.get('/v1/billing/subscription/', **bearer(self.user))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['data']['has_access'])


class LockExemptMarkerTests(StripeMockMixin, TestCase):
    def test_a_view_marked_lock_exempt_is_reachable_for_a_locked_tenant(self):
        from rest_framework.test import APIRequestFactory, force_authenticate
        from rest_framework.response import Response
        from rest_framework.views import APIView
        from helpers.user_permissions import CustomerPermission

        class Exempt(APIView):
            billing_lock_exempt = True
            permission_classes = [CustomerPermission]

            def get(self, request):
                return Response({'ok': True})

        class NotExempt(Exempt):
            billing_lock_exempt = False

        user, _ = make_billed_customer(status='canceled')
        request = APIRequestFactory().get('/x/')
        force_authenticate(request, user=user)
        with override_settings(BILLING_ENFORCEMENT='on'):
            self.assertEqual(Exempt.as_view()(request).status_code, 200)
            self.assertEqual(NotExempt.as_view()(request).status_code, 402)


class QueryCountTests(StripeMockMixin, TestCase):
    def count(self, user, mode):
        with override_settings(BILLING_ENFORCEMENT=mode):
            self.client.get(PROTECTED_URL, **bearer(user))  # warm anything cached per process
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(PROTECTED_URL, **bearer(user))
        return response, queries

    def test_off_adds_no_query_and_never_touches_the_subscription_table(self):
        user, _ = make_billed_customer(status='canceled')
        for status_user in (user, make_user('free@example.com')):
            _, queries = self.count(status_user, 'off')
            self.assertFalse(
                [q for q in queries if 'billing_subscriptions' in q['sql']],
                'mode off must not query subscriptions',
            )

    def test_on_and_log_add_at_most_one_query(self):
        active, _ = make_billed_customer('active@example.com', status='active')
        canceled, _ = make_billed_customer('canceled@example.com', status='canceled', customer_id='cus_c')
        for user in (active, canceled):
            _, off = self.count(user, 'off')
            for mode in ('on', 'log'):
                with self.subTest(mode=mode, user=user.email):
                    response, queries = self.count(user, mode)
                    self.assertLessEqual(len(queries) - len(off), 1)
                    self.assertEqual(
                        len([q for q in queries if 'billing_subscriptions' in q['sql']]), 1,
                    )

    def test_a_user_with_no_tenant_costs_nothing_extra_in_any_mode(self):
        user = make_user('free@example.com')
        _, off = self.count(user, 'off')
        for mode in ('on', 'log'):
            with self.subTest(mode=mode):
                _, queries = self.count(user, mode)
                self.assertEqual(len(queries), len(off))
