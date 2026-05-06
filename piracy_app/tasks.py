# piracy_app/tasks.py
from celery import shared_task
from .models import AssetFingerprint, MatchResult, OriginalAsset, ScanJob
from .services import evaluate_scan, extract_fingerprint, notify_flagged_result


def process_original_asset_impl(asset_id: int):
    asset = OriginalAsset.objects.get(pk=asset_id)
    asset.status = "processing"
    asset.save(update_fields=["status"])

    try:
        fingerprint_data = extract_fingerprint(asset.file.path, asset.modality)
        asset.sha256 = fingerprint_data.get("sha256", "")
        asset.byte_size = asset.file.size
        asset.duration_seconds = fingerprint_data.get("duration_seconds")
        asset.status = "ready"
        asset.metadata = {"ok": True}
        asset.save(update_fields=["sha256", "byte_size", "duration_seconds", "status", "metadata"])

        AssetFingerprint.objects.update_or_create(
            asset=asset,
            defaults={"data": fingerprint_data},
        )

    except Exception as exc:
        asset.status = "failed"
        asset.metadata = {"ok": False, "error": str(exc)}
        asset.save(update_fields=["status", "metadata"])
        raise


def process_scan_job_impl(scan_id: int):
    scan = ScanJob.objects.select_related("user").get(pk=scan_id)
    scan.status = "processing"
    scan.save(update_fields=["status"])

    try:
        query_fingerprint = extract_fingerprint(scan.file.path, scan.modality)
        scan.sha256 = query_fingerprint.get("sha256", "")
        scan.byte_size = scan.file.size
        scan.duration_seconds = query_fingerprint.get("duration_seconds")
        scan.query_fingerprint = query_fingerprint
        scan.save(update_fields=["sha256", "byte_size", "duration_seconds", "query_fingerprint"])

        ranked = evaluate_scan(scan, query_fingerprint)
        MatchResult.objects.filter(scan=scan).delete()

        serialized = []
        for item in ranked[:5]:
            match = MatchResult.objects.create(
                scan=scan,
                asset=item["asset"],
                score=item["score"],
                ml_probability=item["ml_probability"],
                verdict=item["verdict"],
                features=item["features"],
            )
            serialized.append({
                "id": match.id,
                "asset_id": item["asset"].id,
                "title": item["asset"].title,
                "owner": item["asset"].owner.username,
                "score": round(item["score"] * 100, 2),
                "ml_probability": round((item["ml_probability"] or 0.0) * 100, 2) if item["ml_probability"] is not None else None,
                "verdict": item["verdict"],
                "features": item["features"],
            })

        if ranked:
            top = ranked[0]
            scan.top_asset = top["asset"]
            scan.top_score = top["score"]
            scan.verdict = top["verdict"]
            scan.result_json = {"top_matches": serialized}
            notify_flagged_result(scan, top)
        else:
            scan.top_asset = None
            scan.top_score = 0.0
            scan.verdict = "clean"
            scan.result_json = {"top_matches": [], "message": "No registered originals for this modality yet."}

        scan.status = "ready"
        scan.save(update_fields=["top_asset", "top_score", "verdict", "result_json", "status"])

    except Exception as exc:
        scan.status = "failed"
        scan.verdict = "unknown"
        scan.metadata = {"ok": False, "error": str(exc)}
        scan.save(update_fields=["status", "verdict", "metadata"])
        raise


@shared_task(bind=True, autoretry_for=(Exception,), retry_backoff=True, retry_jitter=True, max_retries=3)
def process_original_asset(self, asset_id: int):
    return process_original_asset_impl(asset_id)


@shared_task(bind=True, autoretry_for=(Exception,), retry_backoff=True, retry_jitter=True, max_retries=3)
def process_scan_job(self, scan_id: int):
    return process_scan_job_impl(scan_id)
