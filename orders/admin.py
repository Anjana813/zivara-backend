
from django.contrib import admin
from .models import (
    Order,
    OrderItem,
    ShippingAddress,
    OrderTracking,
    ReturnWindowException,
)

admin.site.register(Order)
admin.site.register(OrderItem)
admin.site.register(ShippingAddress)
admin.site.register(OrderTracking)


@admin.register(ReturnWindowException)
class ReturnWindowExceptionAdmin(admin.ModelAdmin):
    list_display = ("order", "kind", "approved_by", "is_active", "created_at")
    readonly_fields = ("approved_by", "created_at")

    def get_readonly_fields(self, request, obj=None):
        if obj:
            return self.readonly_fields + ("order", "kind", "reason")
        return self.readonly_fields

    def save_model(self, request, obj, form, change):
        if not change:
            obj.approved_by = request.user
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        return False
