from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", views.login_view, name="login"),
    path("logout/", views.logout_view, name="logout"),
    path("set-password/", views.set_password_view, name="set_password"),
    path("register-shop/", views.register_shop, name="register_shop"),
    path("shop-email/", views.update_shop_email, name="shop_email"),
    # No manual email sending: Add/Total sends proof mail by itself.
    path("dashboard/", views.dashboard, name="dashboard"),
    path("ai/", views.ai_bot, name="ai_bot"),
    path("customers/", views.customers, name="customers"),
    path("customers/<int:pk>/", views.customer_detail,
         name="customer_detail"),
    path("staff/add/", views.add_staff, name="add_staff"),
    path("my-account/", views.my_account, name="my_account"),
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
