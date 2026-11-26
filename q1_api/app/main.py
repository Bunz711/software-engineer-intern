"""Securities account identity verification: API entry point.

入口保持为 ``app.main:app``。路由只依赖 ``Storage`` 协议，不直接使用
sqlite3；具体实现由 ``app.storage.get_storage`` 注入。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from .export_service import (
    ExportFileMissing,
    ExportNotFound,
    ExportService,
    NoApprovedCases,
)
from .processing import processor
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


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """启动时迁移并回收上次异常退出的 processing case。"""

    storage = get_storage()
    storage.init()
    storage.reset_processing(None)
    try:
        yield
    finally:
        await processor.shutdown()


app = FastAPI(
    title="Securities Account Identity Verification",
    lifespan=lifespan,
)


class ReviewRequest(BaseModel):
    """审核请求体；stage/decision 的非法取值由 FastAPI 返回 422。"""

    stage: Literal[1, 2]
    decision: Literal["approve", "reject"]


@app.get("/api/health")
def health() -> dict:
    """存活检查，不依赖数据库。"""

    return {"status": "ok"}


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
