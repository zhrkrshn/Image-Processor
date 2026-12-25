import uuid
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi import status as http
from sqlalchemy import func, select

from app.api.deps import CurrentUser
from app.api.images import OwnedImage
from app.core import ratelimit
from app.core.config import get_settings
from app.db.models import JobStatus, TransformJob
from app.db.session import SessionDep
from app.schemas import JobOut, JobPage
from app.transforms import TransformError, TransformRequest, plan
from app.worker import tasks

router = APIRouter(tags=["transforms"])


@router.post(
    "/images/{image_id}/transform", response_model=JobOut, status_code=http.HTTP_202_ACCEPTED
)
async def create_transform(
    body: TransformRequest,
    image: OwnedImage,
    user: CurrentUser,
    session: SessionDep,
    request: Request,
    response: Response,
) -> TransformJob:
    """Queue a transformation. The result is a new image; the original is not changed.

    Poll `GET /jobs/{id}` (also in the `Location` header) until `status` is `succeeded`
    or `failed`.
    """
    settings = get_settings()
    await ratelimit.hit("transform", str(user.id), settings.rate_limit_transform_per_minute)
    try:
        plan(
            body.operations,
            image.width,
            image.height,
            image.frame_count,
            image.format,
            settings.max_image_pixels,
        )
    except TransformError as exc:
        raise HTTPException(http.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None

    job = TransformJob(
        owner_id=user.id,
        source_image_id=image.id,
        operations=[op.model_dump(exclude_none=True) for op in body.operations],
        status=JobStatus.QUEUED,
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)

    try:
        tasks.enqueue_transform(job.id)
    except Exception:
        job.status = JobStatus.FAILED
        job.error = "The job queue is unavailable"
        await session.commit()
        raise HTTPException(
            http.HTTP_503_SERVICE_UNAVAILABLE, "The job queue is unavailable; try again later"
        ) from None

    response.headers["Location"] = str(request.url_for("get_job", job_id=job.id))
    return job


@router.get("/jobs", response_model=JobPage)
async def list_jobs(
    user: CurrentUser,
    session: SessionDep,
    page: Annotated[int, Query(ge=1)] = 1,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> JobPage:
    owned = TransformJob.owner_id == user.id
    total = await session.scalar(select(func.count()).select_from(TransformJob).where(owned))
    rows = await session.scalars(
        select(TransformJob)
        .where(owned)
        .order_by(TransformJob.created_at.desc(), TransformJob.id.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    return JobPage(
        items=[JobOut.model_validate(j) for j in rows], page=page, limit=limit, total=total or 0
    )


@router.get("/jobs/{job_id}", response_model=JobOut)
async def get_job(job_id: uuid.UUID, user: CurrentUser, session: SessionDep) -> TransformJob:
    job = await session.get(TransformJob, job_id)
    if job is None or job.owner_id != user.id:
        raise HTTPException(http.HTTP_404_NOT_FOUND, "Job not found")
    return job
