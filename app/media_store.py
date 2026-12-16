"""顧客圖片私有保存：僅做留存與人工檢視，絕不送入模型。"""
from __future__ import annotations

import os
import io
import re
from pathlib import Path
from uuid import uuid4

from PIL import Image, UnidentifiedImageError

from .config import settings

ALLOWED_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


class MediaValidationError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def validate_image(data: bytes, content_type: str) -> str:
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    suffix = ALLOWED_TYPES.get(content_type)
    if not suffix:
        raise MediaValidationError("MEDIA_TYPE_DENIED", "只接受 JPG、PNG 或 WebP 圖片")
    if not data:
        raise MediaValidationError("MEDIA_EMPTY", "圖片內容是空的")
    if len(data) > settings.media_max_bytes:
        raise MediaValidationError("MEDIA_TOO_LARGE", "圖片不可超過 10 MB")
    expected_format = {".jpg": "JPEG", ".png": "PNG", ".webp": "WEBP"}[suffix]
    try:
        Image.MAX_IMAGE_PIXELS = 25_000_000
        with Image.open(io.BytesIO(data)) as image:
            if image.format != expected_format:
                raise MediaValidationError("MEDIA_SIGNATURE_INVALID", "圖片格式與檔案內容不一致")
            if image.width * image.height > 25_000_000:
                raise MediaValidationError("MEDIA_PIXELS_TOO_LARGE", "圖片解析尺寸過大")
            image.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise MediaValidationError("MEDIA_SIGNATURE_INVALID", "圖片格式與檔案內容不一致")
    return suffix


def save_private_image(tenant_id: int, data: bytes, content_type: str) -> tuple[str, int]:
    suffix = validate_image(data, content_type)
    root = Path(settings.media_storage_dir).resolve()
    folder = (root / str(tenant_id)).resolve()
    if root not in folder.parents:
        raise MediaValidationError("MEDIA_PATH_DENIED", "儲存路徑錯誤")
    folder.mkdir(parents=True, exist_ok=True)
    name = uuid4().hex + suffix
    target = folder / name
    temporary = folder / (name + ".tmp")
    with temporary.open("xb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(target)
    return f"{tenant_id}/{name}", len(data)


def resolve_private_image(tenant_id: int, storage_key: str) -> Path:
    root = Path(settings.media_storage_dir).resolve()
    if not re.fullmatch(rf"{tenant_id}/[0-9a-f]{{32}}\.(?:jpg|png|webp)", storage_key or ""):
        raise MediaValidationError("MEDIA_TENANT_PATH_DENIED", "圖片品牌路徑錯誤")
    target = (root / storage_key).resolve()
    if root not in target.parents or not target.is_file():
        raise MediaValidationError("MEDIA_PATH_DENIED", "找不到圖片")
    return target


async def create_record(pool, tenant_id: int, conversation_id: int, channel: str,
                        external_message_id: str | None) -> tuple[int, bool]:
    async with pool.acquire() as conn:
        record_id = await conn.fetchval("""
            INSERT INTO media_messages(tenant_id,conversation_id,channel,external_message_id,media_type)
            VALUES($1,$2,$3,$4,'image')
            ON CONFLICT(tenant_id,channel,external_message_id) DO NOTHING
            RETURNING id
        """, tenant_id, conversation_id, channel, external_message_id)
        if record_id is not None:
            return record_id, True
        # LINE 重送：已完成的資料不重抓；失敗或超過兩分鐘仍 received 的租約可原子接手。
        record_id = await conn.fetchval("""
            UPDATE media_messages SET status='received',error_code=NULL,created_at=NOW()
             WHERE tenant_id=$1 AND channel=$2 AND external_message_id=$3
               AND (status='failed' OR (status='received' AND created_at < NOW()-INTERVAL '2 minutes'))
            RETURNING id
        """, tenant_id, channel, external_message_id)
        if record_id is not None:
            return record_id, True
        record_id = await conn.fetchval("""SELECT id FROM media_messages
            WHERE tenant_id=$1 AND channel=$2 AND external_message_id=$3""",
                                        tenant_id, channel, external_message_id)
        return record_id, False


async def finish_record(pool, record_id: int, *, storage_key: str | None = None,
                        content_type: str | None = None, byte_size: int | None = None,
                        error_code: str | None = None) -> None:
    async with pool.acquire() as conn:
        await conn.execute("""
            UPDATE media_messages SET storage_key=$2,content_type=$3,byte_size=$4,
                status=CASE WHEN $5::text IS NULL THEN 'stored' ELSE 'failed' END,error_code=$5
            WHERE id=$1
        """, record_id, storage_key, content_type, byte_size, error_code)
