from django.urls import path

from .views import LoyaltyMeView

urlpatterns = [
    path("loyalty/me/", LoyaltyMeView.as_view(), name="loyalty-me"),
]
