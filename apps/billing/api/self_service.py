"""
Billing actions for a signed-in customer: the Stripe billing portal and
restarting an ended subscription.

BillingSelfServiceView is the one base class for both views. A customer
whose subscription has ended or failed must still reach them. The
subscription lock lives in CustomerPermission, which answers 402 when
BILLING_ENFORCEMENT is 'on'. These views avoid it in two ways: they use
IsCustomerRole (a plain role check), so CustomerPermission never runs for
them, and they carry `billing_lock_exempt = True`, which CustomerPermission
honors, so they stay reachable even if one of them is switched to it.
"""
import logging

from rest_framework import status
from rest_framework.permissions import BasePermission
from rest_framework.views import APIView

from apps.billing.api.responses import (
    CODE_NO_BILLING_ACCOUNT,
    CODE_NOT_RESUBSCRIBABLE,
    NoStoreMixin,
    error_response,
    stripe_failure_response,
)
from apps.billing.models import Subscription
from apps.billing.services import self_service
from apps.billing.services.provisioning import ENDED_STATUSES
from apps.billing.throttles import BillingSelfServiceThrottle
from helpers.api_exception import validator_errors
from helpers.messages import MESSAGES
from helpers.utils import api_response_parser

logger = logging.getLogger(__name__)

CUSTOMER_ROLE = 'customer'


class IsCustomerRole(BasePermission):
    """An authenticated user whose role is exactly 'customer'."""

    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.role == CUSTOMER_ROLE)


class BillingSelfServiceView(NoStoreMixin, APIView):
    billing_lock_exempt = True
    permission_classes = [IsCustomerRole]
    throttle_classes = [BillingSelfServiceThrottle]

    def get_subscription(self, request):
        """
        The caller's own tenant Subscription, or None. Nothing in the
        request is used to choose it.
        """
        if request.user.tenant_id is None:
            return None
        return Subscription.objects.filter(tenant_id=request.user.tenant_id).first()

    def billing_account(self, request):
        """
        (subscription, None) when the caller has a Stripe customer to act
        on, else (None, error response).
        """
        subscription = self.get_subscription(request)
        if subscription is None or subscription.billing_exempt or not subscription.stripe_customer_id:
            return None, error_response(
                CODE_NO_BILLING_ACCOUNT, MESSAGES['BILLING_NO_ACCOUNT'], status.HTTP_400_BAD_REQUEST,
            )
        return subscription, None

    def url_response(self, url):
        return api_response_parser(
            data={'url': url}, message=MESSAGES['SUCCESS'], status=status.HTTP_200_OK, success=True,
        )

    def failure_response(self, exc, context):
        failure = stripe_failure_response(exc, context)
        if failure is not None:
            return failure
        success, msg, st = validator_errors(exc)
        return api_response_parser(data={}, message=msg, status=st, success=success)


class PortalSessionView(BillingSelfServiceView):
    """
    POST /v1/billing/portal-session/

    Returns the url of a Stripe billing portal session for the caller's own
    customer. The body is not read.
    """

    def post(self, request):
        subscription, error = self.billing_account(request)
        if error is not None:
            return error
        try:
            return self.url_response(self_service.create_portal_session(subscription))
        except Exception as exc:
            return self.failure_response(exc, 'portal-session')


class ResubscribeSessionView(BillingSelfServiceView):
    """
    POST /v1/billing/resubscribe-session/

    For a customer whose subscription has ended: returns the url of a
    Checkout Session for their existing Stripe customer, with no trial. The
    body is not read.
    """

    def post(self, request):
        subscription, error = self.billing_account(request)
        if error is not None:
            return error
        if subscription.status not in ENDED_STATUSES:
            return self.not_resubscribable()
        try:
            url = self_service.create_resubscribe_session(subscription)
        except Exception as exc:
            return self.failure_response(exc, 'resubscribe-session')
        if url is None:
            return self.not_resubscribable()
        return self.url_response(url)

    def not_resubscribable(self):
        return error_response(
            CODE_NOT_RESUBSCRIBABLE, MESSAGES['BILLING_NOT_RESUBSCRIBABLE'], status.HTTP_409_CONFLICT,
        )
