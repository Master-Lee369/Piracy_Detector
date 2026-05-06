# piracy_app/services.py
import hashlib
import json
import mimetypes
import os
import re
import subprocess
import tempfile
from pathlib import Path

import acoustid
import cv2
import imagehash
import joblib
import librosa
import numpy as np
from datasketch import MinHash
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.mail import send_mail
from docx import Document as DocxDocument
from PIL import Image
from pypdf import PdfReader
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

try:
    from unstructured.partition.auto import partition
    HAS_UNSTRUCTURED = True
except Exception:
    HAS_UNSTRUCTURED = False

User = get_user_model()

FEATURE_ORDER = {
    "image": ["exact_match", "phash", "dhash", "whash", "orb_ratio"],
    "audio": ["exact_match", "chromaprint", "mfcc_cosine", "cens_cosine", "duration_ratio"],
    "video": ["exact_match", "frame_hash", "audio_score", "duration_ratio"],
    "document": ["exact_match", "minhash", "tfidf_cosine", "trigram", "containment"],
    "software": ["exact_match", "size_ratio", "tlsh_similarity"],
}


def model_artifact_path(modality: str) -> Path:
    path = Path(settings.MEDIA_ROOT) / "artifacts"
    path.mkdir(parents=True, exist_ok=True)
    return path / f"{modality}_lr.joblib"


def sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def modality_from_name(filename: str, mime: str = "") -> str:
    mime = mime or mimetypes.guess_type(filename)[0] or ""
    ext = Path(filename).suffix.lower()

    if mime.startswith("image/") or ext in {".jpg", ".jpeg", ".png", ".bmp", ".gif", ".webp", ".tif", ".tiff"}:
        return "image"
    if mime.startswith("audio/") or ext in {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac"}:
        return "audio"
    if mime.startswith("video/") or ext in {".mp4", ".mkv", ".mov", ".avi", ".webm"}:
        return "video"
    if mime in {"application/pdf"} or ext in {".pdf", ".docx", ".txt", ".md", ".rtf", ".log"}:
        return "document"
    if ext in {".exe", ".msi", ".apk", ".jar", ".dmg", ".pkg", ".deb", ".rpm"}:
        return "software"
    return "unknown"


def _run_command(command):
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def ffprobe_json(path: str) -> dict:
    try:
        output = _run_command(
            ["ffprobe", "-v", "error", "-show_format", "-show_streams", "-print_format", "json", path]
        )
        return json.loads(output)
    except Exception:
        return {}


def ffmpeg_decoded_sha256(path: str) -> str:
    try:
        output = _run_command(["ffmpeg", "-v", "error", "-i", path, "-f", "hash", "-hash", "sha256", "-"])
        if "=" in output:
            return output.split("=", 1)[1].strip()
    except Exception:
        pass
    return ""


def _cosine_from_lists(a, b) -> float:
    if not a or not b:
        return 0.0
    va = np.asarray(a, dtype=np.float32).reshape(1, -1)
    vb = np.asarray(b, dtype=np.float32).reshape(1, -1)
    if va.shape[1] != vb.shape[1]:
        return 0.0
    return float(cosine_similarity(va, vb)[0][0])


def _duration_ratio(a, b) -> float:
    if not a or not b:
        return 0.0
    hi = max(float(a), float(b))
    lo = min(float(a), float(b))
    return float(lo / hi) if hi else 0.0


def _hash_similarity(hex_a: str, hex_b: str) -> float:
    if not hex_a or not hex_b:
        return 0.0
    try:
        a = imagehash.hex_to_hash(hex_a)
        b = imagehash.hex_to_hash(hex_b)
        bits = int(a.hash.size)
        return max(0.0, 1.0 - ((a - b) / bits))
    except Exception:
        return 0.0


def _orb_descriptors(path: str):
    try:
        gray = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
        if gray is None:
            return []
        orb = cv2.ORB_create(nfeatures=512)
        _, desc = orb.detectAndCompute(gray, None)
        if desc is None:
            return []
        return desc[:128].tolist()
    except Exception:
        return []


def _orb_ratio(desc_a, desc_b) -> float:
    if not desc_a or not desc_b:
        return 0.0
    try:
        a = np.asarray(desc_a, dtype=np.uint8)
        b = np.asarray(desc_b, dtype=np.uint8)
        matcher = cv2.BFMatcher(cv2.NORM_HAMMING, crossCheck=True)
        matches = matcher.match(a, b)
        if not matches:
            return 0.0
        good = [m for m in matches if m.distance < 50]
        return min(1.0, len(good) / max(1, min(len(a), len(b))))
    except Exception:
        return 0.0


def image_fingerprint(path: str) -> dict:
    image = Image.open(path).convert("RGB")
    return {
        "sha256": sha256_file(path),
        "phash": str(imagehash.phash(image)),
        "dhash": str(imagehash.dhash(image)),
        "whash": str(imagehash.whash(image)),
        "descriptors": _orb_descriptors(path),
        "width": image.width,
        "height": image.height,
    }


def _audio_vector_features(path: str) -> dict:
    y, sr = librosa.load(path, sr=22050, mono=True)
    mfcc = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=20)
    cens = librosa.feature.chroma_cens(y=y, sr=sr)

    mfcc_vec = np.concatenate([mfcc.mean(axis=1), mfcc.std(axis=1)]).tolist()
    cens_vec = np.concatenate([cens.mean(axis=1), cens.std(axis=1)]).tolist()

    return {
        "mfcc_vec": mfcc_vec,
        "cens_vec": cens_vec,
        "duration_seconds": float(librosa.get_duration(y=y, sr=sr)),
    }


def audio_fingerprint(path: str) -> dict:
    if settings.FPCALC_PATH:
        os.environ["FPCALC"] = settings.FPCALC_PATH

    chromaprint_fp = ""
    chromaprint_duration = 0.0

    try:
        chromaprint_duration, chromaprint_fp = acoustid.fingerprint_file(path)
    except Exception:
        pass

    features = _audio_vector_features(path)
    duration_seconds = features.get("duration_seconds") or chromaprint_duration or 0.0

    return {
        "sha256": sha256_file(path),
        "decoded_sha256": ffmpeg_decoded_sha256(path),
        "chromaprint": chromaprint_fp,
        "duration_seconds": float(duration_seconds),
        "mfcc_vec": features["mfcc_vec"],
        "cens_vec": features["cens_vec"],
    }


def _extract_video_frames(path: str, fps: int = 1, max_frames: int = 24):
    tempdir = tempfile.TemporaryDirectory()
    pattern = os.path.join(tempdir.name, "%04d.jpg")
    try:
        _run_command(["ffmpeg", "-y", "-v", "error", "-i", path, "-vf", f"fps={fps}", "-frames:v", str(max_frames), pattern])
    except Exception:
        return tempdir, []

    frames = sorted(str(p) for p in Path(tempdir.name).glob("*.jpg"))
    return tempdir, frames


def _extract_video_audio(path: str):
    tempdir = tempfile.TemporaryDirectory()
    wav_path = os.path.join(tempdir.name, "audio.wav")
    try:
        _run_command(["ffmpeg", "-y", "-v", "error", "-i", path, "-vn", "-ac", "1", "-ar", "22050", wav_path])
        if os.path.exists(wav_path) and os.path.getsize(wav_path) > 0:
            return tempdir, wav_path
    except Exception:
        pass
    return tempdir, None


def video_fingerprint(path: str) -> dict:
    probe = ffprobe_json(path)
    duration_seconds = 0.0
    if probe.get("format", {}).get("duration"):
        duration_seconds = float(probe["format"]["duration"])

    frame_temp, frames = _extract_video_frames(path)
    frame_hashes = []
    for frame in frames:
        try:
            img = Image.open(frame).convert("RGB")
            frame_hashes.append(str(imagehash.phash(img)))
        except Exception:
            continue

    audio_temp, audio_path = _extract_video_audio(path)
    audio_payload = audio_fingerprint(audio_path) if audio_path else {}

    # temp objects intentionally returned after extraction and then cleaned up
    frame_temp.cleanup()
    audio_temp.cleanup()

    return {
        "sha256": sha256_file(path),
        "decoded_sha256": ffmpeg_decoded_sha256(path),
        "duration_seconds": duration_seconds,
        "frame_hashes": frame_hashes,
        "audio": audio_payload,
    }


def _normalize_text(text: str) -> str:
    text = (text or "").lower()
    text = re.sub(r"\s+", " ", text).strip()
    return text[:200000]


def _extract_document_text(path: str) -> str:
    ext = Path(path).suffix.lower()

    if HAS_UNSTRUCTURED:
        try:
            elements = partition(filename=path)
            text = "\n".join(str(el) for el in elements)
            if text.strip():
                return text
        except Exception:
            pass

    if ext == ".pdf":
        reader = PdfReader(path)
        return "\n".join((page.extract_text() or "") for page in reader.pages)

    if ext == ".docx":
        doc = DocxDocument(path)
        return "\n".join(p.text for p in doc.paragraphs)

    return Path(path).read_text(encoding="utf-8", errors="ignore")


def _word_shingles(text: str, size: int = 5):
    tokens = text.split()
    if len(tokens) < size:
        return {" ".join(tokens)} if tokens else set()
    return {" ".join(tokens[i:i + size]) for i in range(len(tokens) - size + 1)}


def _minhash_signature(text: str, num_perm: int = 64):
    mh = MinHash(num_perm=num_perm)
    for shingle in _word_shingles(text):
        mh.update(shingle.encode("utf-8"))
    return [int(x) for x in mh.hashvalues]


def _minhash_similarity(sig_a, sig_b) -> float:
    if not sig_a or not sig_b or len(sig_a) != len(sig_b):
        return 0.0
    equal = sum(1 for a, b in zip(sig_a, sig_b) if int(a) == int(b))
    return float(equal / len(sig_a))


def _trigram_similarity(text_a: str, text_b: str) -> float:
    def trigrams(s):
        s = f"  {s} "
        return {s[i:i + 3] for i in range(max(0, len(s) - 2))}

    a = trigrams(text_a)
    b = trigrams(text_b)
    if not a or not b:
        return 0.0
    return float(len(a & b) / len(a | b))


def _containment_ratio(text_a: str, text_b: str) -> float:
    a = set(text_a.split())
    b = set(text_b.split())
    if not a or not b:
        return 0.0
    return float(len(a & b) / max(1, min(len(a), len(b))))


def _tfidf_cosine(text_a: str, text_b: str) -> float:
    if not text_a.strip() or not text_b.strip():
        return 0.0
    try:
        vectorizer = TfidfVectorizer(ngram_range=(1, 2), stop_words="english", max_features=5000)
        matrix = vectorizer.fit_transform([text_a, text_b])
        return float(cosine_similarity(matrix[0], matrix[1])[0][0])
    except Exception:
        return 0.0


def document_fingerprint(path: str) -> dict:
    raw_text = _extract_document_text(path)
    text = _normalize_text(raw_text)
    return {
        "sha256": sha256_file(path),
        "text": text,
        "text_preview": text[:500],
        "minhash": _minhash_signature(text),
        "length": len(text),
    }


def _tlsh_hash(path: str) -> str:
    try:
        import tlsh
        data = Path(path).read_bytes()
        return tlsh.hash(data)
    except Exception:
        return ""


def _tlsh_similarity(hash_a: str, hash_b: str) -> float:
    try:
        import tlsh
        if not hash_a or not hash_b or hash_a == "TNULL" or hash_b == "TNULL":
            return 0.0
        diff = tlsh.diff(hash_a, hash_b)
        return float(1.0 / (1.0 + (diff / 100.0)))
    except Exception:
        return 0.0


def software_fingerprint(path: str) -> dict:
    stat = Path(path).stat()
    return {
        "sha256": sha256_file(path),
        "size_bytes": int(stat.st_size),
        "tlsh": _tlsh_hash(path),
    }


def extract_fingerprint(path: str, modality: str) -> dict:
    if modality == "image":
        return image_fingerprint(path)
    if modality == "audio":
        return audio_fingerprint(path)
    if modality == "video":
        return video_fingerprint(path)
    if modality == "document":
        return document_fingerprint(path)
    if modality == "software":
        return software_fingerprint(path)
    return {"sha256": sha256_file(path)}


def compare_fingerprints(modality: str, query_fp: dict, asset_fp: dict) -> dict:
    if modality == "image":
        exact_match = 1.0 if query_fp.get("sha256") == asset_fp.get("sha256") else 0.0
        phash = _hash_similarity(query_fp.get("phash", ""), asset_fp.get("phash", ""))
        dhash = _hash_similarity(query_fp.get("dhash", ""), asset_fp.get("dhash", ""))
        whash = _hash_similarity(query_fp.get("whash", ""), asset_fp.get("whash", ""))
        orb_ratio = _orb_ratio(query_fp.get("descriptors", []), asset_fp.get("descriptors", []))
        rule_score = 1.0 if exact_match else (0.40 * phash + 0.20 * dhash + 0.20 * whash + 0.20 * orb_ratio)
        return {
            "exact_match": exact_match,
            "phash": phash,
            "dhash": dhash,
            "whash": whash,
            "orb_ratio": orb_ratio,
            "rule_score": float(rule_score),
        }

    if modality == "audio":
        exact_match = 1.0 if (
            query_fp.get("sha256") == asset_fp.get("sha256")
            or (
                query_fp.get("decoded_sha256")
                and query_fp.get("decoded_sha256") == asset_fp.get("decoded_sha256")
            )
        ) else 0.0

        chromaprint_score = 0.0
        if query_fp.get("chromaprint") and asset_fp.get("chromaprint"):
            try:
                chromaprint_score = float(acoustid.compare_fingerprints(query_fp["chromaprint"], asset_fp["chromaprint"]))
                chromaprint_score = min(1.0, max(0.0, chromaprint_score))
            except Exception:
                chromaprint_score = 0.0

        mfcc_cosine = _cosine_from_lists(query_fp.get("mfcc_vec", []), asset_fp.get("mfcc_vec", []))
        cens_cosine = _cosine_from_lists(query_fp.get("cens_vec", []), asset_fp.get("cens_vec", []))
        duration_ratio = _duration_ratio(query_fp.get("duration_seconds"), asset_fp.get("duration_seconds"))

        rule_score = 1.0 if exact_match else (
            0.45 * chromaprint_score + 0.20 * mfcc_cosine + 0.25 * cens_cosine + 0.10 * duration_ratio
        )
        return {
            "exact_match": exact_match,
            "chromaprint": chromaprint_score,
            "mfcc_cosine": mfcc_cosine,
            "cens_cosine": cens_cosine,
            "duration_ratio": duration_ratio,
            "rule_score": float(rule_score),
        }

    if modality == "video":
        exact_match = 1.0 if (
            query_fp.get("sha256") == asset_fp.get("sha256")
            or (
                query_fp.get("decoded_sha256")
                and query_fp.get("decoded_sha256") == asset_fp.get("decoded_sha256")
            )
        ) else 0.0

        q_frames = query_fp.get("frame_hashes", [])
        a_frames = asset_fp.get("frame_hashes", [])
        frame_scores = []
        for qh in q_frames[:20]:
            frame_scores.append(max((_hash_similarity(qh, ah) for ah in a_frames), default=0.0))
        frame_hash = float(sum(frame_scores) / len(frame_scores)) if frame_scores else 0.0

        q_audio = query_fp.get("audio") or {}
        a_audio = asset_fp.get("audio") or {}
        audio_features = compare_fingerprints("audio", q_audio, a_audio) if q_audio and a_audio else {"rule_score": 0.0}
        audio_score = float(audio_features.get("rule_score", 0.0))
        duration_ratio = _duration_ratio(query_fp.get("duration_seconds"), asset_fp.get("duration_seconds"))

        rule_score = 1.0 if exact_match else (0.60 * frame_hash + 0.30 * audio_score + 0.10 * duration_ratio)
        return {
            "exact_match": exact_match,
            "frame_hash": frame_hash,
            "audio_score": audio_score,
            "duration_ratio": duration_ratio,
            "rule_score": float(rule_score),
        }

    if modality == "document":
        exact_match = 1.0 if query_fp.get("sha256") == asset_fp.get("sha256") else 0.0
        q_text = query_fp.get("text", "")
        a_text = asset_fp.get("text", "")

        minhash = _minhash_similarity(query_fp.get("minhash", []), asset_fp.get("minhash", []))
        tfidf_cosine = _tfidf_cosine(q_text, a_text)
        trigram = _trigram_similarity(q_text, a_text)
        containment = _containment_ratio(q_text, a_text)

        rule_score = 1.0 if exact_match else (
            0.35 * minhash + 0.35 * tfidf_cosine + 0.20 * trigram + 0.10 * containment
        )
        return {
            "exact_match": exact_match,
            "minhash": minhash,
            "tfidf_cosine": tfidf_cosine,
            "trigram": trigram,
            "containment": containment,
            "rule_score": float(rule_score),
        }

    if modality == "software":
        exact_match = 1.0 if query_fp.get("sha256") == asset_fp.get("sha256") else 0.0
        size_ratio = _duration_ratio(query_fp.get("size_bytes"), asset_fp.get("size_bytes"))
        tlsh_similarity = _tlsh_similarity(query_fp.get("tlsh", ""), asset_fp.get("tlsh", ""))
        rule_score = 1.0 if exact_match else (0.50 * tlsh_similarity + 0.50 * size_ratio)
        return {
            "exact_match": exact_match,
            "size_ratio": size_ratio,
            "tlsh_similarity": tlsh_similarity,
            "rule_score": float(rule_score),
        }

    return {"rule_score": 0.0}


def score_features(modality: str, features: dict) -> dict:
    artifact = model_artifact_path(modality)
    if artifact.exists():
        bundle = joblib.load(artifact)
        feature_order = bundle["feature_order"]
        model = bundle["model"]
        x = np.asarray([[features.get(name, 0.0) for name in feature_order]], dtype=np.float32)
        probability = float(model.predict_proba(x)[0][1])
        return {"engine": "ml", "score": probability, "ml_probability": probability}
    return {"engine": "rule", "score": float(features.get("rule_score", 0.0)), "ml_probability": None}


def verdict_from_score(score: float) -> str:
    if score >= settings.PIRACY_FLAG_THRESHOLD:
        return "pirated"
    if score >= settings.PIRACY_REVIEW_THRESHOLD:
        return "needs_review"
    return "clean"


def evaluate_scan(scan, query_fingerprint: dict):
    from .models import AssetFingerprint

    candidates = (
        AssetFingerprint.objects
        .select_related("asset", "asset__owner")
        .filter(asset__modality=scan.modality, asset__status="ready")
    )

    ranked = []
    for candidate in candidates:
        features = compare_fingerprints(scan.modality, query_fingerprint, candidate.data)
        scored = score_features(scan.modality, features)
        ranked.append({
            "asset": candidate.asset,
            "features": features,
            "score": scored["score"],
            "ml_probability": scored["ml_probability"],
            "verdict": verdict_from_score(scored["score"]),
        })

    ranked.sort(key=lambda item: item["score"], reverse=True)
    return ranked


def notify_flagged_result(scan, top_result):
    if top_result["verdict"] not in {"pirated", "needs_review"}:
        return

    asset = top_result["asset"]
    owner = asset.owner
    admins = list(User.objects.filter(is_staff=True).exclude(email="").values_list("email", flat=True))
    recipients = set(admins)
    if owner and owner.email:
        recipients.add(owner.email)

    if not recipients:
        return

    message = (
        f"Piracy alert\n\n"
        f"Uploader: {scan.user.username}\n"
        f"File modality: {scan.modality}\n"
        f"Matched original: {asset.title}\n"
        f"Owner: {owner.username}\n"
        f"Verdict: {top_result['verdict']}\n"
        f"Score: {top_result['score']:.4f}\n"
        f"Features: {json.dumps(top_result['features'], indent=2)}\n"
    )

    send_mail(
        subject=f"Piracy alert for {asset.title}",
        message=message,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=list(recipients),
        fail_silently=True,
    )

    from .models import AlertLog
    if owner:
        AlertLog.objects.create(recipient=owner, asset=asset, scan=scan, message=message)
