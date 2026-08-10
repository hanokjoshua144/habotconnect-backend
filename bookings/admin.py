from django.contrib import admin

from .models import BookingRequest, LSAProfile, Parent, Payment, Skill

admin.site.register(Skill)
admin.site.register(Parent)
admin.site.register(LSAProfile)
admin.site.register(BookingRequest)
admin.site.register(Payment)
