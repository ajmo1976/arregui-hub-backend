import boto3
import uuid
import os
import io
from typing import Optional
from fastapi import UploadFile
from botocore.exceptions import ClientError
from ..core.config import settings
import logging

logger = logging.getLogger(__name__)

def get_s3_client():
    if not settings.AWS_ACCESS_KEY_ID or not settings.AWS_SECRET_ACCESS_KEY:
        return None
        
    return boto3.client(
        's3',
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY,
        region_name=settings.AWS_REGION_NAME
    )

async def upload_bytes_to_s3(
    raw_bytes: bytes,
    original_filename: str,
    content_type: str = "application/octet-stream",
    prefix: str = "uploads",
) -> Optional[str]:
    """
    Sube bytes en memoria a S3 y retorna la URL pública o relativa.
    Si AWS no está configurado o falla, hace fallback al almacenamiento local.
    """
    ext = os.path.splitext(original_filename or "")[1] or ".bin"
    filename = f"{prefix}/{uuid.uuid4()}{ext}"

    s3_client = get_s3_client()
    if s3_client:
        try:
            s3_client.upload_fileobj(
                io.BytesIO(raw_bytes),
                settings.AWS_BUCKET_NAME,
                filename,
                ExtraArgs={'ContentType': content_type or 'application/octet-stream'}
            )
            return f"https://{settings.AWS_BUCKET_NAME}.s3.{settings.AWS_REGION_NAME}.amazonaws.com/{filename}"
        except Exception as e:
            logger.error(f"Error subiendo archivo a S3 (usando almacenamiento local): {e}")

    upload_dir = f"static/{prefix}"
    if not os.path.exists(upload_dir):
        os.makedirs(upload_dir)

    file_path = os.path.join("static", filename)
    with open(file_path, "wb") as buffer:
        buffer.write(raw_bytes)

    return f"/static/{filename}"


async def upload_file_to_s3(file: UploadFile, prefix="uploads") -> Optional[str]:
    """
    Subir un archivo a S3 y retornar la URL pública o relativa.
    Si AWS no está configurado o falla, hace fallback al almacenamiento local.
    """
    # Read bytes once so boto3 closing the stream on error never breaks fallback
    file.file.seek(0)
    raw_bytes = file.file.read()
    return await upload_bytes_to_s3(
        raw_bytes=raw_bytes,
        original_filename=file.filename or "file.bin",
        content_type=file.content_type or "application/octet-stream",
        prefix=prefix,
    )
