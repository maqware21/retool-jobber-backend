from rest_framework import status
from rest_framework.exceptions import APIException

from helpers.messages import MESSAGES

CODE_PAYMENT_REQUIRED = 'payment_required'


class PaymentRequired(APIException):
    """
    Raised when a tenant's subscription does not grant access. The exception
    handler turns it into HTTP 402 with a `code` and the tenant's billing
    state as `data`.
    """
    status_code = status.HTTP_402_PAYMENT_REQUIRED
    default_detail = MESSAGES['BILLING_PAYMENT_REQUIRED']
    default_code = CODE_PAYMENT_REQUIRED

    def __init__(self, billing_state):
        super().__init__()
        self.billing_state = billing_state
