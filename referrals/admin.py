from django.contrib import admin
from .models import ReferralCode, ReferralReconciliation, ReferralReward, ReferralSettings


@admin.register(ReferralSettings)
class ReferralSettingsAdmin(admin.ModelAdmin):
    list_display = ("is_enabled", "reward_amount", "minimum_order_amount", "updated_at")
    fields = ("is_enabled", "reward_amount", "minimum_order_amount")

    def has_add_permission(self, request):
        return not ReferralSettings.objects.filter(pk=1).exists()

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ReferralCode)
class ReferralCodeAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "code", "created_at")
    search_fields = ("user__email", "code")
    ordering = ("-created_at",)
    readonly_fields = ("user", "code", "created_at")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ReferralReward)
class ReferralRewardAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "referrer",
        "referred_user",
        "status",
        "reward_amount",
        "minimum_order_amount",
        "qualifying_order",
        "credited_at",
    )
    search_fields = (
        "referrer__email",
        "referred_user__email",
    )
    list_filter = ("is_credited",)
    ordering = ("-created_at",)
    readonly_fields = tuple(field.name for field in ReferralReward._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ReferralReconciliation)
class ReferralReconciliationAdmin(admin.ModelAdmin):
    list_display = ("reward", "reason", "retained_amount", "detected_at", "resolved_at")
    readonly_fields = ("reward", "reason", "retained_amount", "detected_at", "resolved_at", "resolution_note", "reviewed_by")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
