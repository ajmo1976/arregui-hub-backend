import boto3
import uuid
import os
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

async def upload_file_to_s3(file: UploadFile, prefix="uploads") -> Optional[str]:
    """
    Subir un archivo a S3 y retornar la URL pública o relativa.
    Si AWS no está configurado, hace fallback al subido local efímero.
    """
    ext = os.path.splitext(file.filename)[1]
    filename = f"{prefix}/{uuid.uuid4()}{ext}"

    s3_client = get_s3_client()
    
    if s3_client:
        try:
            # S3 upload
            file.file.seek(0)
            s3_client.upload_fileobj(
                file.file,
                settings.AWS_BUCKET_NAME,
                filename,
                ExtraArgs={'ContentType': file.content_type}
            )
            # Retorna URL estilo S3 
            url = f"https://{settings.AWS_BUCKET_NAME}.s3.{settings.AWS_REGION_NAME}.amazonaws.com/{filename}"
            return url
        except ClientError as e:
            logger.error(f"Error subiendo archivo a S3: {e}")
            # Falla controlada para seguir con local si S3 tiene error
            pass

    # Fallback storage local
    upload_dir = f"static/{prefix}"
    if not os.path.exists(upload_dir):
        os.makedirs(upload_dir)
        
    file_path = os.path.join("static", filename)
    file.file.seek(0)
    with open(file_path, "wb") as buffer:
        import shutil
        shutil.copyfileobj(file.file, buffer)

    return f"/static/{filename}"
