from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .serializers import LoyaltyAccountSerializer
from .services import get_or_create_loyalty_account


class LoyaltyMeView(APIView):
    """Return the authenticated customer's frequent-flyer tier, miles balance, and recent ledger."""

    permission_classes = [IsAuthenticated]

    def get(self, request):
        account = get_or_create_loyalty_account(request.user)
        return Response(LoyaltyAccountSerializer(account).data)
