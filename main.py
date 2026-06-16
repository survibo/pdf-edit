import os
import shutil
import tempfile
import uuid
from pathlib import Path

import fitz
import uvicorn
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field


PORT = int(os.environ.get("PORT", 8000))
SESSION_DIR = Path(os.environ.get("SESSION_DIR", "/tmp/pdf_sessions"))
SESSION_DIR.mkdir(parents=True, exist_ok=True)

RENDER_DPI = 150

app = FastAPI(title="PDF Editor")


class DeleteRegionRequest(BaseModel):
    session_id: str
    page_number: int = Field(ge=1)
    x: float
    y: float
    width: float = Field(gt=0)
    height: float = Field(gt=0)


class DeletePageRequest(BaseModel):
    session_id: str
    page_number: int = Field(ge=1)


def session_path(session_id: str) -> Path:
    try:
        uuid.UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid session_id") from exc

    path = SESSION_DIR / f"{session_id}.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Session not found")
    return path


def save_document(doc: fitz.Document, path: Path) -> None:
    with tempfile.NamedTemporaryFile(
        suffix=".pdf", dir=SESSION_DIR, delete=False
    ) as tmp_file:
        tmp_path = Path(tmp_file.name)

    try:
        doc.save(tmp_path, garbage=4, deflate=True, clean=True)
        doc.close()
        tmp_path.replace(path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def open_pdf(path: Path) -> fitz.Document:
    try:
        return fitz.open(path)
    except fitz.FileDataError as exc:
        raise HTTPException(status_code=400, detail="Invalid PDF file") from exc


def apply_page_redactions(page: fitz.Page) -> None:
    apply_redactions = getattr(page, "apply_redacts", None) or getattr(
        page, "apply_redactions"
    )
    apply_redactions(images=fitz.PDF_REDACT_IMAGE_REMOVE)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/upload")
async def upload_pdf(file: UploadFile = File(...)) -> dict[str, int | str]:
    filename = file.filename or ""
    if (
        file.content_type
        and file.content_type not in {"application/pdf", "application/octet-stream"}
        and not filename.lower().endswith(".pdf")
    ):
        raise HTTPException(status_code=400, detail="Only PDF files are supported")

    session_id = str(uuid.uuid4())
    path = SESSION_DIR / f"{session_id}.pdf"

    try:
        with path.open("wb") as target:
            shutil.copyfileobj(file.file, target)

        with open_pdf(path) as doc:
            total_pages = doc.page_count
            if total_pages == 0:
                raise HTTPException(status_code=400, detail="PDF has no pages")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    return {"session_id": session_id, "total_pages": total_pages}


@app.get("/render/{session_id}/{page_number}")
def render_page(session_id: str, page_number: int) -> Response:
    if page_number < 1:
        raise HTTPException(status_code=400, detail="page_number must be 1 or greater")

    path = session_path(session_id)
    with open_pdf(path) as doc:
        if page_number > doc.page_count:
            raise HTTPException(status_code=404, detail="Page not found")

        page = doc.load_page(page_number - 1)
        pix = page.get_pixmap(dpi=RENDER_DPI, alpha=False)

    return Response(content=pix.tobytes("png"), media_type="image/png")


@app.post("/delete-region")
def delete_region(payload: DeleteRegionRequest) -> dict[str, bool]:
    path = session_path(payload.session_id)
    doc = open_pdf(path)

    try:
        if payload.page_number > doc.page_count:
            raise HTTPException(status_code=404, detail="Page not found")

        page = doc.load_page(payload.page_number - 1)
        rect = fitz.Rect(
            payload.x,
            payload.y,
            payload.x + payload.width,
            payload.y + payload.height,
        )
        rect = rect & page.rect
        if rect.is_empty:
            raise HTTPException(status_code=400, detail="Selection is outside the page")

        page.add_redact_annot(rect, fill=(1, 1, 1))
        apply_page_redactions(page)
        save_document(doc, path)
    except Exception:
        if not doc.is_closed:
            doc.close()
        raise

    return {"success": True}


@app.post("/delete-page")
def delete_page(payload: DeletePageRequest) -> dict[str, int | bool]:
    path = session_path(payload.session_id)
    doc = open_pdf(path)

    try:
        if payload.page_number > doc.page_count:
            raise HTTPException(status_code=404, detail="Page not found")
        if doc.page_count == 1:
            raise HTTPException(status_code=400, detail="Cannot delete the only page")

        doc.delete_page(payload.page_number - 1)
        total_pages = doc.page_count
        save_document(doc, path)
    except Exception:
        if not doc.is_closed:
            doc.close()
        raise

    return {"success": True, "total_pages": total_pages}


@app.get("/download/{session_id}")
def download_pdf(session_id: str) -> FileResponse:
    path = session_path(session_id)
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=f"edited-{session_id}.pdf",
    )


# Railway's filesystem is ephemeral. Sessions are lost on redeploy unless a
# Volume is mounted and SESSION_DIR is set to a persistent path such as /data.
app.mount("/", StaticFiles(directory="static", html=True), name="static")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=PORT)
