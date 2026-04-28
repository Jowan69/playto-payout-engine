from django.urls import path

from . import views

urlpatterns = [
    path("merchants", views.MerchantListView.as_view()),
    path("me", views.MerchantDetailView.as_view()),
    path("payouts", views.PayoutListCreateView.as_view()),
    path("payouts/<uuid:payout_id>", views.PayoutDetailView.as_view()),
    path("ledger", views.LedgerView.as_view()),
    path("_tick", views.TickView.as_view()),
]