import logging
import uuid
from pathlib import PurePath
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from fastapi import status as http
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from app.api.deps import CurrentUser
from app.core import ratelimit
from app.core.config import get_settings
from app.db.models import Image
from app.db.session import SessionDep
from app.imaging import ImageTooLargeError, InvalidImageError, clean_image
from app.schemas import ImageOut, ImagePage
from app.storage import Storage, StorageError, get_storage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/images", tags=["images"])

StorageDep = Annotated[Storage, Depends(get_storage)]


def to_out(image: Image, request: Request) -> ImageOut:
    url = request.url_for("get_image_content", image_id=image.id)
    return ImageOut.model_validate(
        {
            **{c: getattr(image, c) for c in ImageOut.model_fields if c != "content_url"},
            "content_url": str(url),
        }
    )


def clean_filename(name: str | None, extension: str) -> str:
    base = PurePath((name or "").replace("\\", "/")).name.strip()
    # Drop control characters; keep the rest of the name as the user gave it.
    base = "".join(ch for ch in base if ch.isprintable())[:255]
    return base or f"image.{extension}"


async def get_owned_image(image_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> Image:
    image = await session.get(Image, image_id)
    # Same 404 for "doesn't exist" and "belongs to someone else", so IDs can't be probed.
    if image is None or image.owner_id != user.id:
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Image not found")
    return image


OwnedImage = Annotated[Image, Depends(get_owned_image)]


@router.post("", response_model=ImageOut, status_code=http.HTTP_201_CREATED)
async def upload_image(
    request: Request,
    user: CurrentUser,
    session: SessionDep,
    storage: StorageDep,
    file: Annotated[UploadFile, File(description="JPEG, PNG, WebP or GIF")],
) -> ImageOut:
    settings = get_settings()
    await ratelimit.hit("upload", str(user.id), settings.rate_limit_upload_per_minute)
    data = await file.read(settings.max_upload_bytes + 1)
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(
            http.HTTP_413_CONTENT_TOO_LARGE,
            f"File is larger than {settings.max_upload_bytes} bytes",
        )
    if not data:
        raise HTTPException(http.HTTP_422_UNPROCESSABLE_CONTENT, "File is empty")

    # Re-encode without metadata (EXIF incl. GPS, XMP, comments); see app/imaging.py.
    try:
        info = await run_in_threadpool(clean_image, data, settings.max_image_pixels)
    except ImageTooLargeError as exc:
        raise HTTPException(http.HTTP_413_CONTENT_TOO_LARGE, str(exc)) from None
    except InvalidImageError as exc:
        raise HTTPException(http.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from None

    image_id = uuid.uuid4()
    image = Image(
        id=image_id,
        owner_id=user.id,
        filename=clean_filename(file.filename, info.extension),
        storage_key=f"{user.id}/{image_id}.{info.extension}",
        format=info.format,
        content_type=info.content_type,
        width=info.width,
        height=info.height,
        size_bytes=len(info.data),
        frame_count=info.frame_count,
    )

    # Write the file first; if the database insert then fails, remove the file again.
    await run_in_threadpool(storage.save, image.storage_key, info.data, info.content_type)
    try:
        session.add(image)
        await session.commit()
    except BaseException:
        await session.rollback()
        await run_in_threadpool(storage.delete, image.storage_key)
        raise
    await session.refresh(image)
    return to_out(image, request)


@router.get("", response_model=ImagePage)
async def list_images(
    request: Request,
    user: CurrentUser,
    session: SessionDep,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ImagePage:
    owned = Image.owner_id == user.id
    total = await session.scalar(select(func.count()).select_from(Image).where(owned))
    rows = await session.scalars(
        select(Image)
        .where(owned)
        .order_by(Image.created_at.desc(), Image.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    return ImagePage(
        items=[to_out(i, request) for i in rows], page=page, limit=limit, total=total or 0
    )


@router.get("/{image_id}", response_model=ImageOut)
async def get_image(request: Request, image: OwnedImage) -> ImageOut:
    return to_out(image, request)


@router.delete("/{image_id}", status_code=http.HTTP_204_NO_CONTENT)
async def delete_image(image: OwnedImage, session: SessionDep, storage: StorageDep) -> None:
    """Delete an image and its file. Images derived from it are kept (their parent_id is
    cleared)."""
    key = image.storage_key
    await session.delete(image)
    await session.commit()
    # Remove the file only after the row is gone, so a failure here can at worst leave
    # an orphaned file, never a database row pointing at a missing file.
    try:
        await run_in_threadpool(storage.delete, key)
    except Exception:
        logger.exception("Image %s deleted but its file %r could not be removed", image.id, key)


@router.get(
    "/{image_id}/content",
    response_class=Response,
    responses={200: {"content": {"image/*": {}}, "description": "The image file"}},
)
async def get_image_content(image: OwnedImage, storage: StorageDep) -> Response:
    try:
        data = await run_in_threadpool(storage.read, image.storage_key)
    except StorageError:
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Image file is missing") from None
    return Response(
        content=data,
        media_type=image.content_type,
        headers={
            "Content-Disposition": f"inline; filename*=UTF-8''{quote(image.filename)}",
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )
