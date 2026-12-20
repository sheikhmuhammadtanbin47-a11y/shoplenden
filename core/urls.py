from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("set-password/", views.set_password_view, name="set_password"),
    # Forgot password: code to their Gmail, then new password.
    path("forgot-password/", views.forgot_password_view,
         name="forgot_password"),
    path("reset-password/", views.reset_password_view,
         name="reset_password"),
    path("register-shop/", views.register_shop, name="register_shop"),
    # Customer joins with shopkeeper referral ID; shopkeeper Accepts.
    path("join/", views.join_shop, name="join_shop"),
    path("join-requests/<int:pk>/accept/",
         views.join_request_decide, {"decision": "accept"},
         name="join_request_accept"),
    path("join-requests/<int:pk>/reject/",
         views.join_request_decide, {"decision": "reject"},
         name="join_request_reject"),
    path("shop-email/", views.update_shop_email, name="shop_email"),
    # No manual email sending: Add/Total sends proof mail by itself.
    path("dashboard/", views.dashboard, name="dashboard"),
    path("ai/", views.ai_bot, name="ai_bot"),
    path("customers/", views.customers, name="customers"),
    path("customers/<int:pk>/", views.customer_detail,
         name="customer_detail"),
    path("customers/<int:pk>/delete/", views.customer_delete,
         name="customer_delete"),
    path("history/", views.history_page, name="history"),
    path("staff/add/", views.add_staff, name="add_staff"),
    path("my-account/", views.my_account, name="my_account"),
    # Referral ID bar beside customer search: switch shop, no logout.
    path("referral-switch/", views.referral_switch,
         name="referral_switch"),
    path("entries/accept-all/", views.entry_accept_all,
         name="entry_accept_all"),
    path("entries/<int:pk>/accept/", views.entry_accept,
         name="entry_accept"),
    path("entries/<int:pk>/dispute/", views.entry_dispute,
         name="entry_dispute"),
    path("entries/<int:pk>/withdraw/", views.entry_withdraw,
         name="entry_withdraw"),
    path("api/sync/", views.sync_entries, name="sync_entries"),
    path("api/snapshot/", views.snapshot, name="snapshot"),
    path("api/live/", views.live_stats, name="live_stats"),
    path("manifest.json", views.manifest, name="manifest"),
    path("sw.js", views.service_worker, name="service_worker"),
    path("offline/", views.offline_page, name="offline"),
]
