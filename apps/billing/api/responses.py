import logging

from rest_framework import status
from rest_framework.response import Response

from apps.billing.services.checkout import CheckoutUnavailable
from apps.billing.services.stripe_client import StripeError, StripeNotConfigured
from helpers.messages import MESSAGES

logger = logging.getLogger(__name__)

CODE_ACCOUNT_EXISTS = 'account_exists'
CODE_NOT_CONFIGURED = 'billing_not_configured'
CODE_UNAVAILABLE = 'billing_unavailable'
CODE_NO_BILLING_ACCOUNT = 'no_billing_account'
CODE_NOT_RESUBSCRIBABLE = 'not_resubscribable'


def error_response(code, message, http_status):
    """The project's failure envelope plus a machine-readable `code`."""
    return Response({'success': False, 'message': message, 'code': code}, status=http_status)


def not_found_response():
    """One body for every reason a lookup fails, so none can be told apart."""
    return Response({'success': False, 'message': MESSAGES['BILLING_NOT_FOUND']}, status=status.HTTP_404_NOT_FOUND)


def stripe_failure_response(exc, context):
    """
    Map a failure while talking to Stripe to a response, or return None when
    `exc` is not one. Only the exception type is logged, and Stripe's own
    message is never sent to the client.
    """
    if isinstance(exc, StripeNotConfigured):
        logger.error("%s: billing is not configured (%s).", context, type(exc).__name__)
        return error_response(CODE_NOT_CONFIGURED, MESSAGES['BILLING_NOT_CONFIGURED'], status.HTTP_503_SERVICE_UNAVAILABLE)
    if isinstance(exc, (StripeError, CheckoutUnavailable)):
        logger.error("%s: Stripe call failed (%s).", context, type(exc).__name__)
        return error_response(CODE_UNAVAILABLE, MESSAGES['BILLING_UNAVAILABLE'], status.HTTP_502_BAD_GATEWAY)
    return None


class NoStoreMixin:
    """Marks every response of the view, errors included, as not cacheable."""

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response
