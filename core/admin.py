from django.contrib import admin

from .models import LedgerEntry, Shop, User

admin.site.register(Shop)
admin.site.register(User)
admin.site.register(LedgerEntry)
