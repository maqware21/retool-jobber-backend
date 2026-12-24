from rest_framework import status
from rest_framework.views import APIView

from apps.billing.api.responses import NoStoreMixin
from apps.billing.api.self_service import IsCustomerRole
from apps.billing.services.enforcement import billing_state, get_tenant_access
from helpers.messages import MESSAGES
from helpers.utils import api_response_parser


class SubscriptionStateView(NoStoreMixin, APIView):
    """
    GET /v1/billing/subscription/

    The signed-in customer's billing state, the same object a 402 carries as
    `data`. It reads only the local Subscription row (no Stripe call) and
    reports the real state whatever BILLING_ENFORCEMENT is. It is lock
    exempt, and has no throttle of its own because the app calls it on every
    load.
    """
    billing_lock_exempt = True
    permission_classes = [IsCustomerRole]

    def get(self, request):
        state = billing_state(get_tenant_access(request.user.tenant_id))
        return api_response_parser(
            data=state, message=MESSAGES['SUCCESS'], status=status.HTTP_200_OK, success=True,
        )
