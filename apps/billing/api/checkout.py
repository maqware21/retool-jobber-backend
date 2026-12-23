import logging

from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from apps.billing.api.responses import (
    CODE_ACCOUNT_EXISTS,
    NoStoreMixin,
    error_response,
    not_found_response,
    stripe_failure_response,
)
from apps.billing.serializers import CheckoutSessionSerializer
from apps.billing.services import checkout
from apps.billing.throttles import BillingCheckoutThrottle, BillingStatusThrottle
from apps.users.models import User
from helpers.api_exception import validator_errors
from helpers.messages import MESSAGES
from helpers.utils import api_response_parser

logger = logging.getLogger(__name__)


class CheckoutSessionView(NoStoreMixin, APIView):
    """
    POST /v1/billing/checkout-session/   Body: { "email": "..." }

    Public. Creates the Stripe Checkout Session for a new customer and
    returns its url. The trial is offered only to an email nobody has used.
    An email that already has an account gets a 409 and no Stripe call.
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [BillingCheckoutThrottle]

    def post(self, request):
        data = {}
        try:
            serializer = CheckoutSessionSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            typed_email = serializer.validated_data['email']
            email = typed_email.lower()

            if User.objects.filter(email__iexact=email).exists():
                return error_response(
                    CODE_ACCOUNT_EXISTS, MESSAGES['BILLING_ACCOUNT_EXISTS'], status.HTTP_409_CONFLICT,
                )

            url = checkout.create_signup_session(email, typed_email)
            return api_response_parser(
                data={'url': url}, message=MESSAGES['SUCCESS'], status=status.HTTP_200_OK, success=True,
            )
        except Exception as exc:
            failure = stripe_failure_response(exc, 'checkout-session')
            if failure is not None:
                return failure
            success, msg, st = validator_errors(exc)
            return api_response_parser(data=data, message=msg, status=st, success=success)


class CheckoutStatusView(NoStoreMixin, APIView):
    """
    GET /v1/billing/checkout-status/?session_id=cs_...

    Public and read-only. Tells the welcome page whether the account for a
    paid Checkout Session is ready yet. Every reason the session cannot be
    shown gets the same 404.
    """
    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [BillingStatusThrottle]

    def get(self, request):
        session_id = request.query_params.get('session_id', '')
        if not checkout.is_valid_session_id(session_id):
            return not_found_response()

        try:
            result = checkout.get_checkout_status(session_id)
        except Exception as exc:
            failure = stripe_failure_response(exc, 'checkout-status')
            if failure is not None:
                return failure
            raise

        if result is None:
            return not_found_response()
        return api_response_parser(
            data=result, message=MESSAGES['SUCCESS'], status=status.HTTP_200_OK, success=True,
        )
