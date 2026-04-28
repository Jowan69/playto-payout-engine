"""
DRF views.

Authentication is intentionally minimal for the demo: each request must
include an `X-Merchant-Id` header naming the acting merchant. In production
this would be replaced by a signed API key; the rest of the design is
unchanged.
"""
import logging

from rest_framework import status
from rest_framework.exceptions import APIException, NotAuthenticated, NotFound
from rest_framework.response import Response
from rest_framework.views import APIView

from .exceptions import InsufficientBalance, InvalidBankAccount
from .idempotency import (
    IdempotencyConflict,
    IdempotencyExpired,
    IdempotencyInProgress,
    execute_idempotent,
)
from .ledger import get_available_paise, get_held_paise
from .models import BankAccount, LedgerEntry, Merchant, Payout
from .serializers import (
    BankAccountSerializer,
    LedgerEntrySerializer,
    MerchantSerializer,
    PayoutCreateSerializer,
    PayoutSerializer,
)

logger = logging.getLogger(__name__)


def get_merchant_from_request(request) -> Merchant:
    merchant_id = request.headers.get("X-Merchant-Id")
    if not merchant_id:
        raise NotAuthenticated("Missing X-Merchant-Id header.")
    try:
        return Merchant.objects.get(id=merchant_id)
    except (Merchant.DoesNotExist, ValueError) as e:
        raise NotFound("Merchant not found.") from e


class MerchantListView(APIView):
    """For the demo dropdown only — lists all merchants. Not a real API."""

    def get(self, _request):
        return Response(MerchantSerializer(Merchant.objects.all(), many=True).data)


class MerchantDetailView(APIView):
    def get(self, request):
        merchant = get_merchant_from_request(request)
        bank_accounts = merchant.bank_accounts.all()
        recent_entries = merchant.ledger_entries.all()[:25]
        return Response(
            {
                "merchant": MerchantSerializer(merchant).data,
                "available_paise": get_available_paise(merchant.id),
                "held_paise": get_held_paise(merchant.id),
                "bank_accounts": BankAccountSerializer(bank_accounts, many=True).data,
                "recent_ledger_entries": LedgerEntrySerializer(
                    recent_entries, many=True
                ).data,
            }
        )


class PayoutListCreateView(APIView):
    def get(self, request):
        merchant = get_merchant_from_request(request)
        payouts = merchant.payouts.all()[:50]
        return Response(PayoutSerializer(payouts, many=True).data)

    def post(self, request):
        merchant = get_merchant_from_request(request)
        idem_key = request.headers.get("Idempotency-Key")
        if not idem_key:
            return Response(
                {"error": "missing_idempotency_key", "detail": "Idempotency-Key header is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = PayoutCreateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(
                {"error": "invalid_request", "detail": serializer.errors},
                status=status.HTTP_400_BAD_REQUEST,
            )

        validated = serializer.validated_data

        def work():
            from .services import create_payout

            try:
                payout = create_payout(
                    merchant_id=merchant.id,
                    amount_paise=validated["amount_paise"],
                    bank_account_id=validated["bank_account_id"],
                )
                return PayoutSerializer(payout).data, status.HTTP_201_CREATED
            except InsufficientBalance as e:
                return (
                    {
                        "error": "insufficient_balance",
                        "requested_paise": e.requested_paise,
                        "available_paise": e.available_paise,
                    },
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                )
            except InvalidBankAccount as e:
                return (
                    {"error": "invalid_bank_account", "detail": str(e)},
                    status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

        try:
            body, http_status, replayed = execute_idempotent(
                merchant=merchant,
                key=idem_key,
                request_body=request.data,
                work=work,
            )
        except IdempotencyConflict as e:
            return Response(
                {"error": "idempotency_conflict", "detail": str(e)},
                status=status.HTTP_409_CONFLICT,
            )
        except IdempotencyExpired as e:
            return Response(
                {"error": "idempotency_expired", "detail": str(e)},
                status=status.HTTP_410_GONE,
            )
        except IdempotencyInProgress as e:
            return Response(
                {"error": "idempotency_in_progress", "detail": str(e)},
                status=status.HTTP_409_CONFLICT,
            )

        response = Response(body, status=http_status)
        if replayed:
            response["X-Idempotent-Replayed"] = "true"
        return response


class PayoutDetailView(APIView):
    def get(self, request, payout_id):
        merchant = get_merchant_from_request(request)
        try:
            payout = Payout.objects.get(id=payout_id, merchant=merchant)
        except Payout.DoesNotExist:
            raise NotFound("Payout not found.")
        return Response(PayoutSerializer(payout).data)


class LedgerView(APIView):
    def get(self, request):
        merchant = get_merchant_from_request(request)
        entries = merchant.ledger_entries.all()[:100]
        return Response(LedgerEntrySerializer(entries, many=True).data)


class TickView(APIView):
    """
    Drives one settlement pass. Intended to be called by the dashboard's
    poll loop when running in CELERY_TASK_ALWAYS_EAGER mode (no Celery
    beat scheduler). In production, Celery beat handles this automatically
    on a fixed schedule and this endpoint is unused.
    """

    def post(self, _request):
        from .tasks import kick_off_pending_payouts, sweep_stuck_payouts

        kick_off_pending_payouts()
        sweep_stuck_payouts()
        return Response({"status": "ticked"})