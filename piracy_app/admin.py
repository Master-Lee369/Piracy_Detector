# piracy_app/admin.py
from django.conf import settings
from django.contrib import admin
from .models import AlertLog, AssetFingerprint, MatchResult, OriginalAsset, ScanJob, UserProfile


@admin.action(description="Confirm selected results as pirated")
def confirm_pirated(modeladmin, request, queryset):
    seen_scans = set()
    for obj in queryset.select_related("scan__user__userprofile"):
        obj.admin_label = True
        obj.reviewed_by = request.user
        obj.save(update_fields=["admin_label", "reviewed_by"])

        if obj.scan_id not in seen_scans:
            profile = obj.scan.user.userprofile
            profile.piracy_strikes += 1
            profile.save(update_fields=["piracy_strikes"])

            if profile.piracy_strikes >= settings.PIRACY_STRIKE_BAN:
                profile.user.is_active = False
                profile.user.save(update_fields=["is_active"])

            seen_scans.add(obj.scan_id)


@admin.action(description="Confirm selected results as clean / false positive")
def confirm_clean(modeladmin, request, queryset):
    for obj in queryset:
        obj.admin_label = False
        obj.reviewed_by = request.user
        obj.save(update_fields=["admin_label", "reviewed_by"])


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "role", "piracy_strikes")
    search_fields = ("user__username", "user__email")


@admin.register(OriginalAsset)
class OriginalAssetAdmin(admin.ModelAdmin):
    list_display = ("id", "title", "owner", "modality", "status", "created_at")
    list_filter = ("modality", "status")
    search_fields = ("title", "owner__username", "sha256")


@admin.register(AssetFingerprint)
class AssetFingerprintAdmin(admin.ModelAdmin):
    list_display = ("id", "asset", "updated_at")


@admin.register(ScanJob)
class ScanJobAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "modality", "status", "verdict", "top_score", "created_at")
    list_filter = ("modality", "status", "verdict")
    search_fields = ("user__username", "sha256")


@admin.register(MatchResult)
class MatchResultAdmin(admin.ModelAdmin):
    list_display = ("id", "scan", "asset", "score", "ml_probability", "verdict", "admin_label", "reviewed_by")
    list_filter = ("verdict", "admin_label", "asset__modality")
    search_fields = ("scan__user__username", "asset__title", "asset__owner__username")
    actions = [confirm_pirated, confirm_clean]


@admin.register(AlertLog)
class AlertLogAdmin(admin.ModelAdmin):
    list_display = ("id", "recipient", "asset", "scan", "channel", "created_at")
    list_filter = ("channel",)
