from django.urls import path

from .views import (
    GoogleOAuthConfigView,
    GoogleOAuthLinkView,
    GoogleOAuthLoginView,
    LoginView,
    LogoutView,
    MeView,
    PasswordChangeView,
    PasswordResetConfirmView,
    PasswordResetRequestView,
    RegisterView,
    StaffUserDestroyView,
    StaffUserListCreateView,
    ThrottledTokenRefreshView,
)

urlpatterns = [
    path("auth/login/", LoginView.as_view(), name="auth-login"),
    path("auth/refresh/", ThrottledTokenRefreshView.as_view(), name="auth-refresh"),
    path("auth/logout/", LogoutView.as_view(), name="auth-logout"),
    path("auth/password/change/", PasswordChangeView.as_view(), name="auth-password-change"),
    path("auth/password/reset/", PasswordResetRequestView.as_view(), name="auth-password-reset"),
    path(
        "auth/password/reset/confirm/",
        PasswordResetConfirmView.as_view(),
        name="auth-password-reset-confirm",
    ),
    path("auth/register/", RegisterView.as_view(), name="auth-register"),
    path("auth/google/config/", GoogleOAuthConfigView.as_view(), name="auth-google-config"),
    path("auth/google/", GoogleOAuthLoginView.as_view(), name="auth-google-login"),
    path("auth/google/link/", GoogleOAuthLinkView.as_view(), name="auth-google-link"),
    path("auth/me/", MeView.as_view(), name="auth-me"),
    path("staff/users/", StaffUserListCreateView.as_view(), name="staff-user-list-create"),
    path("staff/users/<uuid:pk>/", StaffUserDestroyView.as_view(), name="staff-user-destroy"),
]
