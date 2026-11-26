"""Securities account identity verification: API entry point.

入口保持为 ``app.main:app``。路由只依赖 ``Storage`` 协议，不直接使用
sqlite3；具体实现由 ``app.storage.get_storage`` 注入。

启动、播种、后台任务和导出交付的失败都会记录日志，并尽量保持进程存活；
``/api/ready`` 在数据库不可用时返回 503，而不是让整个 API 崩溃。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from .export_service import (
    ExportFileMissing,
    ExportNotFound,
    ExportService,
    NoApprovedCases,
)
from .processing import processor
from .seed import seed_sample_if_configured
from .settings import get_export_dir, get_onboarding_settings
from .state_machine import STATUSES, InvalidTransition
from .storage import (
    BatchNotFound,
    CaseNotFound,
    ExportConflict,
    OcrRetryNotAllowed,
    ReviewConflict,
    Storage,
    get_storage,
)
from .validation import CsvImportError, parse_csv

logger = logging.getLogger(__name__)


def _initialize_storage(storage: Storage, attempts: int) -> bool:
    """初始化数据库、回收 processing 并播种；失败只记录，不抛到进程外。"""

    initialized = False
    for attempt in range(1, attempts + 1):
        try:
            storage.init()
            initialized = True
            break
        except Exception:
            logger.exception(
                "database initialization failed (attempt %d/%d)",
                attempt,
                attempts,
            )
            if attempt < attempts:
                time.sleep(0.5)

    if not initialized:
        return False

    try:
        storage.reset_processing(None)
    except Exception:
        logger.exception("failed to reset orphaned processing cases")

    try:
        seed_sample_if_configured(storage)
    except Exception:  # seed 内部已兜底，这里防止未来改动漏掉
        logger.exception("unexpected error while seeding sample data")

    return True


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """初始化数据库、回收 processing、播种，并保证失败不阻止进程启动。"""

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    app.state.startup_ready = False
    app.state.startup_lock = threading.Lock()

    storage = get_storage()
    app.state.startup_ready = _initialize_storage(storage, attempts=3)
    if app.state.startup_ready:
        logger.info("API startup complete; readiness is available")
    else:
        logger.error(
            "API started without database initialization; /api/ready will return 503"
        )

    try:
        yield
    finally:
        try:
            await processor.shutdown()
        except Exception:
            logger.exception("failed to shut down batch processor")


app = FastAPI(
    title="Securities Account Identity Verification",
    lifespan=lifespan,
)
app.state.startup_ready = False


@app.exception_handler(Exception)
async def unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    """兜底未捕获异常：记录 traceback，返回 JSON 500，不让错误冒到进程外。"""

    logger.error(
        "unhandled exception while handling %s %s",
        request.method,
        request.url.path,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return JSONResponse(
        status_code=500, content={"detail": "internal server error"}
    )


class ReviewRequest(BaseModel):
    """审核请求体；stage/decision 的非法取值由 FastAPI 返回 422。"""

    stage: Literal[1, 2]
    decision: Literal["approve", "reject"]


@app.get("/api/health")
def health() -> dict:
    """存活检查，不依赖数据库。"""

    return {"status": "ok"}


@app.get("/api/ready")
def readiness(
    request: Request,
    storage: Storage = Depends(get_storage),
) -> dict:
    """就绪检查：启动初始化成功且数据库可达才返回 200。

    如果启动时 DB 初始化失败，这里会尝试一次自愈；成功则恢复 ready，
    失败仍返回 503，不抛出到进程外。
    """

    if not getattr(request.app.state, "startup_ready", False):
        lock = getattr(request.app.state, "startup_lock", None)
        if lock is None:
            raise HTTPException(
                status_code=503, detail="database is not initialized"
            )
        with lock:
            if not request.app.state.startup_ready:
                request.app.state.startup_ready = _initialize_storage(
                    storage, attempts=1
                )
                if request.app.state.startup_ready:
                    logger.info("readiness self-healed: database initialized")
                else:
                    raise HTTPException(
                        status_code=503,
                        detail="database is not initialized",
                    )

    try:
        storage.ping()
    except Exception as exc:
        logger.error(
            "readiness check failed",
            exc_info=(type(exc), exc, exc.__traceback__),
        )
        raise HTTPException(
            status_code=503, detail="database unavailable"
        ) from exc
    return {"status": "ready"}


@app.post("/api/batches", status_code=201)
async def create_batch(
    file: UploadFile = File(...),
    storage: Storage = Depends(get_storage),
) -> dict:
    """上传 CSV 并创建批次。

    采用 multipart 上传；合法行创建 case，非法行进入 rejected 明细。
    """

    raw = await file.read()
    try:
        parsed = parse_csv(raw)
    except CsvImportError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    source_filename = Path(file.filename or "upload.csv").name
    return storage.create_batch(source_filename, parsed)


@app.get("/api/batches/{batch_id}")
def get_batch(
    batch_id: str,
    storage: Storage = Depends(get_storage),
) -> dict:
    """返回批次详情、导入摘要与各状态 case 数量。"""

    batch = storage.get_batch(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="batch not found")
    return batch


@app.get("/api/batches/{batch_id}/cases")
def list_cases(
    batch_id: str,
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    storage: Storage = Depends(get_storage),
) -> dict:
    """分页列出批次内 case，可按状态过滤。"""

    if status and status not in STATUSES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"unknown status {status!r}; expected one of: "
                + ", ".join(STATUSES)
            ),
        )

    result = storage.list_cases(batch_id, status or None, page, page_size)
    if result is None:
        raise HTTPException(status_code=404, detail="batch not found")

    total, items = result
    return {
        "batch_id": batch_id,
        "status": status or None,
        "page": page,
        "page_size": page_size,
        "total": total,
        "items": items,
    }


@app.post("/api/batches/{batch_id}/process", status_code=202)
async def process_batch(
    batch_id: str,
    storage: Storage = Depends(get_storage),
) -> dict:
    """领取 pending case 并在后台执行 OCR，立即返回批次状态。"""

    if storage.get_batch(batch_id) is None:
        raise HTTPException(status_code=404, detail="batch not found")

    try:
        started = processor.start_batch(batch_id, storage)
    except BatchNotFound as exc:
        raise HTTPException(status_code=404, detail="batch not found") from exc

    batch = storage.get_batch(batch_id)
    return {"started": started, "batch": batch}


@app.get("/api/cases/{case_id}")
def get_case(
    case_id: str,
    storage: Storage = Depends(get_storage),
) -> dict:
    """返回 case 详情及完整审核历史，便于后续系统整合。"""

    case = storage.get_case_with_reviews(case_id)
    if case is None:
        raise HTTPException(status_code=404, detail="case not found")
    return case


@app.post("/api/cases/{case_id}/review")
def review_case(
    case_id: str,
    payload: ReviewRequest,
    storage: Storage = Depends(get_storage),
) -> dict:
    """执行 stage 1/2 审核；非法转移返回 409。"""

    try:
        case, review = storage.apply_review(
            case_id, payload.stage, payload.decision
        )
    except CaseNotFound as exc:
        raise HTTPException(status_code=404, detail="case not found") from exc
    except InvalidTransition as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ReviewConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {"case": case, "review": review}


@app.post("/api/cases/{case_id}/retry-ocr")
def retry_ocr(
    case_id: str,
    storage: Storage = Depends(get_storage),
) -> dict:
    """把可重试的 ocr_failed case 放回 pending，等待批次再次处理。"""

    try:
        return storage.retry_ocr(case_id)
    except CaseNotFound as exc:
        raise HTTPException(status_code=404, detail="case not found") from exc
    except OcrRetryNotAllowed as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/batches/{batch_id}/export", status_code=201)
async def export_batch(
    batch_id: str,
    storage: Storage = Depends(get_storage),
) -> dict:
    """导出 stage2_approved case，并尝试交付到开户服务。"""

    service = ExportService(
        storage, get_export_dir(), get_onboarding_settings()
    )
    try:
        return await service.create_export(batch_id)
    except BatchNotFound as exc:
        raise HTTPException(status_code=404, detail="batch not found") from exc
    except NoApprovedCases as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ExportConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/api/exports/{export_id}")
def get_export(
    export_id: str,
    storage: Storage = Depends(get_storage),
) -> dict:
    """返回导出元数据与交付状态。"""

    export = storage.get_export(export_id)
    if export is None:
        raise HTTPException(status_code=404, detail="export not found")
    return export


@app.get("/api/exports/{export_id}/file")
def get_export_file(
    export_id: str,
    storage: Storage = Depends(get_storage),
) -> FileResponse:
    """下载导出 CSV。"""

    export = storage.get_export(export_id)
    if export is None:
        raise HTTPException(status_code=404, detail="export not found")

    base = get_export_dir().resolve()
    path = (base / export["file_name"]).resolve()
    if base not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="export file not found")
    return FileResponse(
        path,
        media_type="text/csv",
        filename=export["file_name"],
    )


@app.post("/api/exports/{export_id}/deliver")
async def deliver_export(
    export_id: str,
    storage: Storage = Depends(get_storage),
) -> dict:
    """手动重试开户交付，始终复用原幂等 key。"""

    service = ExportService(
        storage, get_export_dir(), get_onboarding_settings()
    )
    try:
        return await service.deliver(export_id)
    except ExportNotFound as exc:
        raise HTTPException(status_code=404, detail="export not found") from exc
    except ExportFileMissing as exc:
        raise HTTPException(
            status_code=500, detail="export file is missing"
        ) from exc
