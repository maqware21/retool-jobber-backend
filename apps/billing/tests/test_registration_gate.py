from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.billing.models import Subscription
from apps.billing.services.provisioning import Outcome, provision_from_checkout_session
from apps.billing.tests.lock_support import make_user
from apps.tenants.models import Tenant
from apps.users.models import User

URL = '/v1/registration/'
BODY = {'first_name': 'Ada', 'email': 'ada@example.com', 'password': 'Passw0rdX'}


class RegistrationGateTests(TestCase):
    def post(self, body=None):
        return self.client.post(URL, BODY if body is None else body, content_type='application/json')

    @override_settings(PUBLIC_REGISTRATION_ENABLED=False)
    def test_disabled_answers_403_with_the_documented_body(self):
        response = self.post()

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {
            'success': False,
            'message': 'Sign-up is not available here. Please start from our website.',
            'code': 'registration_disabled',
        })
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(Tenant.objects.count(), 0)

    @override_settings(PUBLIC_REGISTRATION_ENABLED=False)
    def test_disabled_answers_403_even_for_an_invalid_body(self):
        for body in ({}, {'email': 'nope'}):
            with self.subTest(body=body):
                self.assertEqual(self.post(body).status_code, 403)

    @override_settings(PUBLIC_REGISTRATION_ENABLED=True)
    def test_enabled_still_registers(self):
        response = self.post()
        self.assertEqual(response.status_code, 201)
        self.assertTrue(User.objects.filter(email='ada@example.com').exists())

    @override_settings(PUBLIC_REGISTRATION_ENABLED=True)
    def test_enabled_still_validates(self):
        self.assertEqual(self.post({}).status_code, 400)

    @override_settings(PUBLIC_REGISTRATION_ENABLED=False)
    def test_the_gate_applies_to_post_only_and_changes_no_other_method(self):
        self.assertEqual(self.client.get(URL).status_code, 405)

    @override_settings(PUBLIC_REGISTRATION_ENABLED=False)
    def test_an_admin_can_still_create_a_customer(self):
        admin = make_user('admin@example.com', role='admin')
        client = APIClient()
        client.force_authenticate(admin)

        response = client.post(
            '/v1/users/',
            {'first_name': 'New', 'email': 'created@example.com', 'role': 'customer'},
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertTrue(User.objects.filter(email='created@example.com').exists())

    @override_settings(PUBLIC_REGISTRATION_ENABLED=False)
    def test_stripe_provisioning_still_creates_tenant_user_and_subscription(self):
        result = provision_from_checkout_session({
            'id': 'cs_test_gate0001', 'mode': 'subscription', 'status': 'complete',
            'customer': 'cus_gate', 'subscription': 'sub_gate',
            'customer_details': {'email': 'paid@example.com', 'name': 'Pat Paid'}, 'metadata': {},
        })

        self.assertEqual(result.outcome, Outcome.PROVISIONED)
        user = User.objects.get(email='paid@example.com')
        self.assertIsNotNone(user.tenant_id)
        row = Subscription.objects.get(tenant_id=user.tenant_id)
        self.assertEqual(row.stripe_subscription_id, 'sub_gate')
        self.assertEqual(row.stripe_customer_id, 'cus_gate')
