import io
import logging
import os
import uuid
from functools import lru_cache
from typing import Optional, Tuple
from urllib.parse import unquote, urlparse

import boto3
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import UploadFile

from ..core.config import settings

logger = logging.getLogger(__name__)

# Known project S3 buckets (canonical host matching so we never sign/read third-party URLs)
def _known_buckets() -> set:
    buckets = {"arregui-hub-backend", "arregui-hub-backend-dev"}
    if settings.AWS_BUCKET_NAME:
        buckets.add(settings.AWS_BUCKET_NAME.strip())
    return buckets


def _is_cloud_runtime() -> bool:
    """True when running inside AWS App Runner / ECS / Lambda where local disk is ephemeral."""
    return bool(
        os.getenv("AWS_EXECUTION_ENV")
        or os.getenv("ECS_CONTAINER_METADATA_URI")
        or os.getenv("ECS_CONTAINER_METADATA_URI_V4")
        or os.getenv("AWS_APP_RUNNER_SERVICE_ID")
    )


@lru_cache(maxsize=1)
def _build_cached_s3_client():
    """
    Returns a cached boto3 S3 client using:
      1. Explicit AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (when set in .env), OR
      2. Default AWS credential chain (App Runner IAM Instance Role / ECS / ~/.aws).
    Uses SigV4 so presigned URLs work reliably in all regions.
    """
    cfg = BotoConfig(signature_version="s3v4")
    region = settings.AWS_REGION_NAME or "us-east-1"

    if settings.AWS_ACCESS_KEY_ID and settings.AWS_SECRET_ACCESS_KEY:
        return boto3.client(
            "s3",
            aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
            aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
            region_name=region,
            config=cfg,
        )

    if not settings.AWS_BUCKET_NAME:
        return None

    # Use boto3 default credential chain (supports AWS App Runner IAM Instance Role)
    session = boto3.session.Session(region_name=region)
    creds = session.get_credentials()
    if creds is None:
        return None
    return session.client("s3", region_name=region, config=cfg)


def get_s3_client():
    try:
        return _build_cached_s3_client()
    except Exception as e:
        logger.warning(f"No se pudo inicializar cliente S3: {e}")
        return None


def extract_s3_bucket_and_key(url: Optional[str]) -> Optional[Tuple[str, str]]:
    """
    Extracts (bucket, key) if `url` points to one of ArreguiHub's S3 buckets.
    Handles:
      - https://<bucket>.s3.<region>.amazonaws.com/<key>?...
      - https://<bucket>.s3.amazonaws.com/<key>?...
      - s3://<bucket>/<key>
    """
    if not url:
        return None
    raw = url.strip()
    if not raw:
        return None

    known = _known_buckets()

    if raw.startswith("s3://"):
        parsed = urlparse(raw)
        bucket = (parsed.netloc or "").strip()
        key = unquote((parsed.path or "").lstrip("/"))
        if bucket in known and key:
            return bucket, key
        return None

    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlparse(raw)
        host = (parsed.netloc or "").lower()
        key = unquote((parsed.path or "").lstrip("/"))
        if not key:
            return None

        # Virtual-hosted style: <bucket>.s3.<region>.amazonaws.com or <bucket>.s3.amazonaws.com
        for bucket in known:
            b_low = bucket.lower()
            if host == f"{b_low}.s3.amazonaws.com" or (
                host.startswith(f"{b_low}.s3.") and host.endswith(".amazonaws.com")
            ):
                return bucket, key

        # Path-style fallback: s3.<region>.amazonaws.com/<bucket>/<key>
        if host.startswith("s3.") and host.endswith(".amazonaws.com") and "/" in key:
            first, rest = key.split("/", 1)
            if first in known and rest:
                return first, rest

    return None


def normalize_asset_url(url: Optional[str]) -> Optional[str]:
    """
    Strips temporary S3 presigned query parameters (?X-Amz-...) before persisting to DB
    so database records always store stable canonical asset URLs.
    """
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None

    extracted = extract_s3_bucket_and_key(cleaned)
    if extracted:
        bucket, key = extracted
        region = settings.AWS_REGION_NAME or "us-east-1"
        return f"https://{bucket}.s3.{region}.amazonaws.com/{key}"

    return cleaned


def sign_asset_url(url: Optional[str], expires_in: int = 7200) -> Optional[str]:
    """
    Generates a temporary SigV4 Presigned URL for private S3 objects so the browser
    can render <img>, <iframe>, and 'Abrir original' safely without exposing the bucket publicly.
    Legacy /static/... or external URLs are returned unchanged.
    """
    if not url:
        return url
    extracted = extract_s3_bucket_and_key(url)
    if not extracted:
        return url

    s3_client = get_s3_client()
    if not s3_client:
        return url

    bucket, key = extracted
    try:
        return s3_client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": bucket,
                "Key": key,
                "ResponseContentDisposition": "inline",
            },
            ExpiresIn=expires_in,
        )
    except Exception as e:
        logger.warning(f"No se pudo firmar URL S3 ({bucket}/{key}): {e}")
        return url


def download_bytes_from_s3(url: Optional[str]) -> Optional[Tuple[bytes, str]]:
    """
    Downloads private S3 object bytes directly via boto3 (used by PDF generators).
    Returns (bytes, extension_lower) or None.
    """
    extracted = extract_s3_bucket_and_key(url)
    if not extracted:
        return None

    s3_client = get_s3_client()
    if not s3_client:
        logger.warning(f"Cliente S3 no disponible para descargar {url}")
        return None

    bucket, key = extracted
    ext = os.path.splitext(key)[1].lower()
    try:
        obj = s3_client.get_object(Bucket=bucket, Key=key)
        raw_bytes = obj["Body"].read()
        if not ext:
            ct = (obj.get("ContentType") or "").lower()
            if "pdf" in ct:
                ext = ".pdf"
            elif "png" in ct:
                ext = ".png"
            elif "webp" in ct:
                ext = ".webp"
            else:
                ext = ".jpg"
        return raw_bytes, ext
    except (ClientError, BotoCoreError, Exception) as e:
        logger.warning(f"No se pudo descargar objeto privado S3 s3://{bucket}/{key}: {e}")
        return None


async def upload_bytes_to_s3(
    raw_bytes: bytes,
    original_filename: str,
    content_type: str = "application/octet-stream",
    prefix: str = "uploads",
) -> Optional[str]:
    """
    Sube bytes en memoria al bucket S3 privado y retorna la URL canónica (sin firma).
    En entornos cloud (App Runner/ECS) falla explícitamente si S3 no responde para evitar
    pérdida silenciosa de archivos en disco efímero. En local hace fallback a static/.
    """
    ext = os.path.splitext(original_filename or "")[1].lower() or ".bin"
    filename = f"{prefix.strip('/')}/{uuid.uuid4()}{ext}"

    s3_client = get_s3_client()
    if s3_client and settings.AWS_BUCKET_NAME:
        try:
            s3_client.upload_fileobj(
                io.BytesIO(raw_bytes),
                settings.AWS_BUCKET_NAME,
                filename,
                ExtraArgs={"ContentType": content_type or "application/octet-stream"},
            )
            region = settings.AWS_REGION_NAME or "us-east-1"
            return f"https://{settings.AWS_BUCKET_NAME}.s3.{region}.amazonaws.com/{filename}"
        except Exception as e:
            logger.error(f"Error subiendo archivo a S3 ({settings.AWS_BUCKET_NAME}/{filename}): {e}")
            if _is_cloud_runtime():
                raise RuntimeError(
                    "No se pudo guardar el archivo adjunto en el almacenamiento seguro (S3). Intenta nuevamente."
                ) from e
    elif _is_cloud_runtime():
        logger.error("S3 no configurado o sin credenciales IAM en entorno cloud (App Runner/ECS).")
        raise RuntimeError(
            "El almacenamiento persistente (S3) no está configurado en el servidor."
        )

    # Local dev fallback (persistent local disk)
    upload_dir = os.path.join("static", prefix.strip("/"))
    os.makedirs(upload_dir, exist_ok=True)

    file_path = os.path.join("static", filename)
    with open(file_path, "wb") as buffer:
        buffer.write(raw_bytes)

    return f"/static/{filename}"


async def upload_file_to_s3(file: UploadFile, prefix="uploads") -> Optional[str]:
    """
    Subir un archivo a S3 y retornar la URL canónica (o relativa en desarrollo local).
    """
    file.file.seek(0)
    raw_bytes = file.file.read()
    return await upload_bytes_to_s3(
        raw_bytes=raw_bytes,
        original_filename=file.filename or "file.bin",
        content_type=file.content_type or "application/octet-stream",
        prefix=prefix,
    )
