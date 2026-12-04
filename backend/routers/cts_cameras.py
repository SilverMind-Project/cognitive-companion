"""CTS camera CRUD, health, and snapshot endpoints.

All write paths (POST, PATCH, DELETE) require ``cts.cameras.write``.
Read paths (GET, test-connect, snapshot) require ``cts.cameras.read``.

When ``cts.enabled=false`` every handler returns 404 with code
``cts.disabled`` so no CTS code runs.

Routes:
    GET    /api/v1/cts/cameras
    POST   /api/v1/cts/cameras
    GET    /api/v1/cts/cameras/{camera_id}
    PATCH  /api/v1/cts/cameras/{camera_id}
    DELETE /api/v1/cts/cameras/{camera_id}
    POST   /api/v1/cts/cameras/test-connect
    GET    /api/v1/cts/cameras/{camera_id}/snapshot
    GET    /api/v1/cts/cameras/{camera_id}/health
    POST   /api/v1/cts/cameras/{camera_id}/reload
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from backend.core.auth import AuthContext, require_permission
from backend.core.database import get_db
from backend.core.exceptions import ConflictError, NotFoundError, ValidationError
from backend.core.logging import get_logger
from backend.core.upstream_errors import UpstreamError, UpstreamTimeout, UpstreamUnavailable
from backend.integrations.ingress_admin_client import IngressAdminClient
from backend.models.cts_camera import CtsCamera
from backend.models.household_settings import HouseholdSettings
from backend.models.room import Room
from backend.routers.cts_deps import cts_enabled
from backend.routers.dependencies import get_ingress_admin_client
from backend.schemas.cts_camera import (
    CameraMarkerIn,
    CameraOpticsOut,
    CtsCameraCreate,
    CtsCameraOut,
    CtsCameraUpdate,
    OpticsPreviewRequest,
    RoomRef,
)
from backend.services.cts.camera_optics import (
    compute_camera_optics,
    sync_camera_observed_stream_size,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/cts/cameras", tags=["cts-cameras"])


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _upstream_to_http(exc: UpstreamError) -> HTTPException:
    code_map = {
        400: status.HTTP_400_BAD_REQUEST,
        403: status.HTTP_403_FORBIDDEN,
        404: status.HTTP_404_NOT_FOUND,
        409: status.HTTP_409_CONFLICT,
        503: status.HTTP_503_SERVICE_UNAVAILABLE,
        504: status.HTTP_504_GATEWAY_TIMEOUT,
    }
    http_code = code_map.get(exc.status, status.HTTP_502_BAD_GATEWAY)
    return HTTPException(
        status_code=http_code,
        detail={"code": str(exc.code), "service": exc.service, "message": str(exc)},
    )


def _resolve_room(db: Session, room_id: int | None) -> RoomRef | None:
    """Resolve a room_id to a RoomRef for API output."""
    if room_id is None:
        return None
    room = db.get(Room, room_id)
    if room is None:
        return None
    return RoomRef(id=room.id, name=room.name)


def _denormalise_room_name(db: Session, room_id: int) -> str:
    """Return the Room name for a room_id, raising when the room is invalid."""
    room = db.get(Room, room_id)
    if room is None:
        raise NotFoundError("Room", room_id)
    return room.name


def _has_committed_homography(cam: CtsCamera) -> bool:
    if cam.homography_matrix:
        return True
    if not cam.homography:
        return False
    method = cam.homography.get("method") if isinstance(cam.homography, dict) else None
    return method not in {"depth_auto", "depth_auto_draft"}


def _shared_floor_plan_id(db: Session | None) -> str:
    if db is None:
        return "household:1"
    settings = db.get(HouseholdSettings, 1)
    if settings and settings.floor_plan_key:
        return settings.floor_plan_key
    return "household:1"


def _to_out(cam: CtsCamera, db: Session | None = None) -> CtsCameraOut:
    residuals = cam.homography_residuals
    room = None
    if db is not None and cam.room_id is not None:
        room = _resolve_room(db, cam.room_id)
    floor_plan_id = _shared_floor_plan_id(db) if _has_committed_homography(cam) else None
    return CtsCameraOut(
        id=cam.id,
        name=cam.name,
        rtsp_url=cam.rtsp_url,
        room_name=cam.room_name or "",
        room_id=cam.room_id,
        enabled=cam.enabled,
        floor_plan_key=cam.floor_plan_key,
        rotation_degrees=cam.rotation_degrees,
        face_id_enabled=cam.face_id_enabled if cam.face_id_enabled is not None else True,
        face_id_min_raw_similarity=cam.face_id_min_raw_similarity,
        role=cam.role,
        horizontal_fov_deg=cam.horizontal_fov_deg,
        mounting_height_m=cam.mounting_height_m,
        tilt_deg=cam.tilt_deg,
        ir_capable=cam.ir_capable,
        room=room,
        has_homography=_has_committed_homography(cam),
        homography_residuals=residuals if residuals else None,
        homography_matrix=cam.homography_matrix,
        homography_residual_m=cam.homography_residual_m,
        homography_method=cam.homography_method,
        homography_set_at=cam.homography_set_at,
        homography_floor_plan_id=floor_plan_id,
        frame_natural_width=cam.frame_natural_width,
        frame_natural_height=cam.frame_natural_height,
        privacy_zone_count=len(cam.privacy_zones) if cam.privacy_zones else 0,
        privacy_zones=cam.privacy_zones or [],
        health=cam.health_json,
        snapshot_width=cam.snapshot_width,
        snapshot_height=cam.snapshot_height,
        visibility_polygon=cam.visibility_polygon,
        needs_recalibration=cam.needs_recalibration,
        drift_checked_at=cam.drift_checked_at,
        drift_reason=cam.drift_reason,
        created_at=cam.created_at,
        updated_at=cam.updated_at,
    )


# ---------------------------------------------------------------------------
# CRUD endpoints
# ---------------------------------------------------------------------------


@router.get("", response_model=list[CtsCameraOut])
def list_cameras(
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras.roster:read")),
) -> list[CtsCameraOut]:
    cts_enabled()
    return [_to_out(c, db) for c in db.query(CtsCamera).order_by(CtsCamera.name).all()]


@router.post("", response_model=CtsCameraOut, status_code=status.HTTP_201_CREATED)
def create_camera(
    payload: CtsCameraCreate,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:write")),
) -> CtsCameraOut:
    cts_enabled()
    if db.get(CtsCamera, payload.id):
        raise ConflictError(f"Camera '{payload.id}' already exists")
    model_data = payload.model_dump()
    # Denormalise room_name from room_id, or require an explicit custom name.
    if model_data.get("room_id") is not None:
        model_data["room_name"] = _denormalise_room_name(db, model_data["room_id"])
    elif not model_data.get("room_name"):
        raise ValidationError("Select a room or provide a custom location name")
    cam = CtsCamera(**model_data)
    db.add(cam)
    db.commit()
    db.refresh(cam)
    logger.info("cts_camera_created", camera_id=cam.id)
    return _to_out(cam, db)


@router.post("/optics-preview", response_model=CameraOpticsOut)
def preview_camera_optics(
    payload: OpticsPreviewRequest,
    _auth: AuthContext = Depends(require_permission("cts.cameras:write")),
) -> CameraOpticsOut:
    """Stateless placement calculator preview for unsaved camera profile values."""
    cts_enabled()
    return compute_camera_optics(
        horizontal_fov_deg=payload.horizontal_fov_deg,
        frame_natural_width=payload.frame_natural_width,
        frame_natural_height=payload.frame_natural_height,
    )


@router.get("/{camera_id}/optics", response_model=CameraOpticsOut)
async def get_camera_optics(
    camera_id: str,
    request: Request,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:read")),
) -> CameraOpticsOut:
    """Return derived pinhole optics for a stored camera, syncing CTS stream size if available."""
    cts_enabled()
    cam = db.get(CtsCamera, camera_id)
    if not cam:
        raise NotFoundError("Camera", camera_id)
    orchestrator = request.app.state.orchestrator_client
    obs_w, obs_h, mismatch = await sync_camera_observed_stream_size(cam, db, orchestrator)
    return compute_camera_optics(
        camera_id=cam.id,
        horizontal_fov_deg=cam.horizontal_fov_deg,
        frame_natural_width=cam.frame_natural_width,
        frame_natural_height=cam.frame_natural_height,
        observed_stream_width=obs_w,
        observed_stream_height=obs_h,
        stream_size_mismatch=mismatch,
    )


@router.get("/{camera_id}", response_model=CtsCameraOut)
def get_camera(
    camera_id: str,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:read")),
) -> CtsCameraOut:
    cts_enabled()
    cam = db.get(CtsCamera, camera_id)
    if not cam:
        raise NotFoundError("Camera", camera_id)
    return _to_out(cam, db)


@router.patch("/{camera_id}", response_model=CtsCameraOut)
def update_camera(
    camera_id: str,
    payload: CtsCameraUpdate,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:write")),
) -> CtsCameraOut:
    cts_enabled()
    cam = db.get(CtsCamera, camera_id)
    if not cam:
        raise NotFoundError("Camera", camera_id)
    update_data = payload.model_dump(exclude_unset=True)
    # Denormalise room_name from room_id
    if "room_id" in update_data:
        if update_data["room_id"] is not None:
            update_data["room_name"] = _denormalise_room_name(db, update_data["room_id"])
        elif "room_name" not in update_data:
            update_data["room_name"] = ""
    for field, value in update_data.items():
        setattr(cam, field, value)
    db.commit()
    db.refresh(cam)
    logger.info("cts_camera_updated", camera_id=camera_id)
    return _to_out(cam, db)


@router.delete("/{camera_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_camera(
    camera_id: str,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:write")),
) -> None:
    cts_enabled()
    cam = db.get(CtsCamera, camera_id)
    if not cam:
        raise NotFoundError("Camera", camera_id)
    db.delete(cam)
    db.commit()
    logger.info("cts_camera_deleted", camera_id=camera_id)


@router.put("/{camera_id}/marker", status_code=status.HTTP_204_NO_CONTENT)
def put_camera_marker(
    camera_id: str,
    payload: CameraMarkerIn,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:write")),
) -> None:
    cts_enabled()
    cam = db.get(CtsCamera, camera_id)
    if not cam:
        raise NotFoundError("Camera", camera_id)
    cam.marker_x_norm = payload.x_norm
    cam.marker_y_norm = payload.y_norm
    cam.marker_heading_deg = payload.heading_deg
    cam.marker_set_at = datetime.now(UTC)
    db.commit()
    logger.info("cts_camera_marker_updated", camera_id=camera_id)


@router.delete("/{camera_id}/marker", status_code=status.HTTP_204_NO_CONTENT)
def delete_camera_marker(
    camera_id: str,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:write")),
) -> None:
    cts_enabled()
    cam = db.get(CtsCamera, camera_id)
    if not cam:
        raise NotFoundError("Camera", camera_id)
    cam.marker_x_norm = None
    cam.marker_y_norm = None
    cam.marker_heading_deg = None
    cam.marker_set_at = None
    db.commit()
    logger.info("cts_camera_marker_deleted", camera_id=camera_id)


# ---------------------------------------------------------------------------
# Test-connect (does not persist anything)
# ---------------------------------------------------------------------------


@router.post("/test-connect")
async def rtsp_test_connect(
    body: dict,
    _auth: AuthContext = Depends(require_permission("cts.cameras:write")),
    ingress: IngressAdminClient = Depends(get_ingress_admin_client),
) -> dict:
    cts_enabled()
    rtsp_url: str = body.get("rtsp_url", "")
    if not rtsp_url:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="rtsp_url is required",
        )
    try:
        return await ingress.test_connection(rtsp_url=rtsp_url)
    except (UpstreamError, UpstreamTimeout, UpstreamUnavailable) as exc:
        raise _upstream_to_http(exc) from exc


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


@router.get("/{camera_id}/snapshot")
async def get_snapshot(
    camera_id: str,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:read")),
    ingress: IngressAdminClient = Depends(get_ingress_admin_client),
) -> Response:
    cts_enabled()
    cam = db.get(CtsCamera, camera_id)
    if not cam:
        raise NotFoundError("Camera", camera_id)
    # Release the pooled DB connection before awaiting upstream I/O so concurrent
    # or slow snapshot fetches cannot exhaust SQLAlchemy's QueuePool.
    db.close()
    try:
        data = await ingress.snapshot(camera_id=camera_id)
        return Response(content=data, media_type="image/jpeg")
    except (UpstreamError, UpstreamTimeout, UpstreamUnavailable) as exc:
        raise _upstream_to_http(exc) from exc


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


@router.get("/{camera_id}/health")
async def get_health(
    camera_id: str,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:read")),
    ingress: IngressAdminClient = Depends(get_ingress_admin_client),
) -> dict:
    cts_enabled()
    cam = db.get(CtsCamera, camera_id)
    if not cam:
        raise NotFoundError("Camera", camera_id)
    cached_health = cam.health_json
    # Release the pooled DB connection before awaiting upstream health.
    db.close()
    try:
        raw_health = await ingress.stream_health(camera_id=camera_id)
        health = {
            "last_frame_age_s": None,
            "fetch_backoff_s": 0.0,
            **raw_health,
        }
        # Persist latest health snapshot for the UI to read without polling ingress.
        cam = db.get(CtsCamera, camera_id)
        if cam is not None:
            cam.health_json = health
            db.commit()
        return health
    except (UpstreamError, UpstreamTimeout, UpstreamUnavailable) as exc:
        # Return cached health if upstream is unavailable.
        if cached_health:
            return {**cached_health, "_cached": True}
        raise _upstream_to_http(exc) from exc


# ---------------------------------------------------------------------------
# Reload
# ---------------------------------------------------------------------------


@router.post("/{camera_id}/reload", status_code=status.HTTP_204_NO_CONTENT)
async def reload_camera(
    camera_id: str,
    db: Session = Depends(get_db),
    _auth: AuthContext = Depends(require_permission("cts.cameras:write")),
    ingress: IngressAdminClient = Depends(get_ingress_admin_client),
) -> None:
    cts_enabled()
    cam = db.get(CtsCamera, camera_id)
    if not cam:
        raise NotFoundError("Camera", camera_id)
    # Release the pooled DB connection before awaiting upstream reload.
    db.close()
    try:
        await ingress.reload_camera(camera_id=camera_id)
    except (UpstreamError, UpstreamTimeout, UpstreamUnavailable) as exc:
        raise _upstream_to_http(exc) from exc
