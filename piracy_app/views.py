# piracy_app/views.py
import csv
from django.conf import settings
from django.contrib.auth import authenticate, login, get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import LoginView
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST

from .forms import OriginalUploadForm, RegisterForm, ScanUploadForm
from .models import MatchResult, OriginalAsset, ScanJob
from .services import modality_from_name
from .tasks import (
    process_original_asset,
    process_original_asset_impl,
    process_scan_job,
    process_scan_job_impl,
)


def home(request):
    context = {
        "total_originals": OriginalAsset.objects.count(),
        "total_scans": ScanJob.objects.count(),
        "flagged_scans": ScanJob.objects.filter(verdict__in=["pirated", "needs_review"]).count(),
    }
    return render(request, "home.html", context)


def register_view(request):
    form = RegisterForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        User = get_user_model()

        user = User.objects.create_user(
            username=form.cleaned_data["username"],
            email=form.cleaned_data["email"],
            password=form.cleaned_data["password1"],
        )

        user.userprofile.role = form.cleaned_data["role"]
        user.userprofile.save(update_fields=["role"])

        auth_user = authenticate(
            request,
            username=form.cleaned_data["username"],
            password=form.cleaned_data["password1"],
        )

        if auth_user:
            login(request, auth_user)

        return redirect("dashboard")

    return render(request, "register.html", {"form": form})

class ProjectLoginView(LoginView):
    template_name = "login.html"


@login_required
def dashboard(request):
    profile = request.user.userprofile
    owner_assets = (
        OriginalAsset.objects.filter(owner=request.user).order_by("-created_at")[:10]
        if request.user.is_staff or profile.role == "OWNER"
        else []
    )
    my_scans = ScanJob.objects.filter(user=request.user).select_related("top_asset").order_by("-created_at")[:10]
    owner_hits = (
        MatchResult.objects.select_related("scan", "asset", "scan__user")
        .filter(asset__owner=request.user)
        .order_by("-created_at")[:10]
        if request.user.is_staff or profile.role == "OWNER"
        else []
    )

    context = {
        "profile": profile,
        "owner_assets": owner_assets,
        "my_scans": my_scans,
        "owner_hits": owner_hits,
        "owner_form": OriginalUploadForm(),
        "scan_form": ScanUploadForm(),
    }
    return render(request, "dashboard.html", context)


def _require_owner(request):
    return request.user.is_staff or request.user.userprofile.role == "OWNER"


@require_POST
@login_required
def upload_original_api(request):
    if not _require_owner(request):
        return JsonResponse({"ok": False, "error": "Only content owners can upload originals."}, status=403)

    form = OriginalUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        return JsonResponse({"ok": False, "errors": form.errors}, status=400)

    uploaded_file = form.cleaned_data["file"]
    modality = modality_from_name(uploaded_file.name, getattr(uploaded_file, "content_type", ""))

    if modality == "unknown":
        return JsonResponse({"ok": False, "error": "Unsupported file type."}, status=400)

    asset = OriginalAsset.objects.create(
        owner=request.user,
        title=form.cleaned_data["title"],
        file=uploaded_file,
        modality=modality,
        mime=getattr(uploaded_file, "content_type", "") or "",
        byte_size=getattr(uploaded_file, "size", 0),
        status="uploaded",
    )

    if settings.PIRACY_SYNC_TASKS:
        process_original_asset_impl(asset.id)
    else:
        process_original_asset.delay(asset.id)

    return JsonResponse({
        "ok": True,
        "asset_id": asset.id,
        "message": "Original content uploaded successfully.",
        "modality": asset.modality,
    })


@require_POST
@login_required
def scan_upload_api(request):
    form = ScanUploadForm(request.POST, request.FILES)
    if not form.is_valid():
        return JsonResponse({"ok": False, "errors": form.errors}, status=400)

    uploaded_file = form.cleaned_data["file"]
    modality = modality_from_name(uploaded_file.name, getattr(uploaded_file, "content_type", ""))

    if modality == "unknown":
        return JsonResponse({"ok": False, "error": "Unsupported file type."}, status=400)

    scan = ScanJob.objects.create(
        user=request.user,
        file=uploaded_file,
        modality=modality,
        mime=getattr(uploaded_file, "content_type", "") or "",
        byte_size=getattr(uploaded_file, "size", 0),
        status="uploaded",
        verdict="unknown",
    )

    if settings.PIRACY_SYNC_TASKS:
        process_scan_job_impl(scan.id)
    else:
        process_scan_job.delay(scan.id)

    return JsonResponse({
        "ok": True,
        "scan_id": scan.id,
        "message": "Scan submitted successfully.",
        "modality": scan.modality,
    })


@require_GET
@login_required
def scan_detail_api(request, scan_id):
    scan = get_object_or_404(ScanJob.objects.select_related("user", "top_asset"), pk=scan_id)

    if not (request.user.is_staff or scan.user_id == request.user.id):
        return JsonResponse({"ok": False, "error": "Forbidden"}, status=403)

    matches = []
    for match in scan.matches.select_related("asset", "asset__owner").all():
        matches.append({
            "id": match.id,
            "title": match.asset.title,
            "owner": match.asset.owner.username,
            "score": round(match.score * 100, 2),
            "ml_probability": round((match.ml_probability or 0.0) * 100, 2) if match.ml_probability is not None else None,
            "verdict": match.verdict,
            "features": match.features,
        })

    return JsonResponse({
        "ok": True,
        "id": scan.id,
        "status": scan.status,
        "verdict": scan.verdict,
        "top_score": round(scan.top_score * 100, 2),
        "matches": matches,
        "top_asset": scan.top_asset.title if scan.top_asset else None,
        "message": scan.result_json.get("message", ""),
    })


@require_GET
@login_required
def export_report_csv(request):
    if request.user.is_staff:
        rows = MatchResult.objects.select_related("scan", "scan__user", "asset", "asset__owner").all()
    elif request.user.userprofile.role == "OWNER":
        rows = MatchResult.objects.select_related("scan", "scan__user", "asset", "asset__owner").filter(asset__owner=request.user)
    else:
        rows = MatchResult.objects.select_related("scan", "scan__user", "asset", "asset__owner").filter(scan__user=request.user)

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="piracy_report.csv"'
    writer = csv.writer(response)
    writer.writerow([
        "scan_id", "uploader", "original_asset", "content_owner",
        "modality", "score_percent", "ml_probability_percent", "verdict", "admin_label"
    ])

    for row in rows:
        writer.writerow([
            row.scan_id,
            row.scan.user.username,
            row.asset.title,
            row.asset.owner.username,
            row.asset.modality,
            round(row.score * 100, 2),
            round((row.ml_probability or 0.0) * 100, 2) if row.ml_probability is not None else "",
            row.verdict,
            row.admin_label,
        ])
    return response
