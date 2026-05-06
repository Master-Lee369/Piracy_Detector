# piracy_app/models.py
import os
import uuid
from django.conf import settings
from django.db import models
from django.db.models.signals import post_save
from django.dispatch import receiver


def original_upload_to(instance, filename):
    ext = os.path.splitext(filename)[1].lower()
    return f"originals/user_{instance.owner_id}/{uuid.uuid4().hex}{ext}"


def scan_upload_to(instance, filename):
    ext = os.path.splitext(filename)[1].lower()
    return f"scans/user_{instance.user_id}/{uuid.uuid4().hex}{ext}"


class UserProfile(models.Model):
    ROLE_CHOICES = (
        ("USER", "Normal User"),
        ("OWNER", "Content Owner"),
    )

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="userprofile")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default="USER")
    piracy_strikes = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.user.username} ({self.role})"


class OriginalAsset(models.Model):
    MODALITY_CHOICES = (
        ("image", "Image"),
        ("audio", "Audio"),
        ("video", "Video"),
        ("document", "Document"),
        ("software", "Software"),
        ("unknown", "Unknown"),
    )

    STATUS_CHOICES = (
        ("uploaded", "Uploaded"),
        ("processing", "Processing"),
        ("ready", "Ready"),
        ("failed", "Failed"),
    )

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="original_assets")
    title = models.CharField(max_length=255)
    file = models.FileField(upload_to=original_upload_to)
    modality = models.CharField(max_length=20, choices=MODALITY_CHOICES, default="unknown", db_index=True)
    mime = models.CharField(max_length=150, blank=True)
    sha256 = models.CharField(max_length=64, blank=True, db_index=True)
    byte_size = models.BigIntegerField(default=0)
    duration_seconds = models.FloatField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="uploaded", db_index=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.title} [{self.modality}]"


class AssetFingerprint(models.Model):
    asset = models.OneToOneField(OriginalAsset, on_delete=models.CASCADE, related_name="fingerprint")
    data = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Fingerprint for {self.asset_id}"


class ScanJob(models.Model):
    STATUS_CHOICES = (
        ("uploaded", "Uploaded"),
        ("processing", "Processing"),
        ("ready", "Ready"),
        ("failed", "Failed"),
    )

    VERDICT_CHOICES = (
        ("clean", "Clean"),
        ("needs_review", "Needs review"),
        ("pirated", "Pirated"),
        ("unknown", "Unknown"),
    )

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="scan_jobs")
    file = models.FileField(upload_to=scan_upload_to)
    modality = models.CharField(max_length=20, choices=OriginalAsset.MODALITY_CHOICES, default="unknown", db_index=True)
    mime = models.CharField(max_length=150, blank=True)
    sha256 = models.CharField(max_length=64, blank=True, db_index=True)
    byte_size = models.BigIntegerField(default=0)
    duration_seconds = models.FloatField(null=True, blank=True)

    top_asset = models.ForeignKey(
        OriginalAsset,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="top_matched_scans",
    )
    top_score = models.FloatField(default=0.0)
    verdict = models.CharField(max_length=20, choices=VERDICT_CHOICES, default="unknown", db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="uploaded", db_index=True)

    query_fingerprint = models.JSONField(default=dict, blank=True)
    result_json = models.JSONField(default=dict, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Scan #{self.pk} - {self.user.username}"


class MatchResult(models.Model):
    VERDICT_CHOICES = (
        ("clean", "Clean"),
        ("needs_review", "Needs review"),
        ("pirated", "Pirated"),
    )

    scan = models.ForeignKey(ScanJob, on_delete=models.CASCADE, related_name="matches")
    asset = models.ForeignKey(OriginalAsset, on_delete=models.CASCADE, related_name="matches")
    score = models.FloatField(default=0.0)
    ml_probability = models.FloatField(null=True, blank=True)
    verdict = models.CharField(max_length=20, choices=VERDICT_CHOICES, default="clean")
    features = models.JSONField(default=dict, blank=True)

    admin_label = models.BooleanField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reviewed_match_results",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-score", "-created_at"]

    def __str__(self):
        return f"Scan {self.scan_id} -> Asset {self.asset_id} ({self.verdict})"


class AlertLog(models.Model):
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    asset = models.ForeignKey(OriginalAsset, null=True, blank=True, on_delete=models.SET_NULL)
    scan = models.ForeignKey(ScanJob, null=True, blank=True, on_delete=models.SET_NULL)
    channel = models.CharField(max_length=40, default="email")
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Alert {self.pk} via {self.channel}"


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def create_user_profile(sender, instance, created, **kwargs):
    if created:
        UserProfile.objects.create(user=instance)


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def save_user_profile(sender, instance, **kwargs):
    if hasattr(instance, "userprofile"):
        instance.userprofile.save()
