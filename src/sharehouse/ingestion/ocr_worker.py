"""Serialized Semaphore(1) pypdfium2 + Tesseract 5 (OMP_THREAD_LIMIT=1) & opt-in RapidOCR."""

from __future__ import annotations

import asyncio
import io
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from sharehouse.config import RuntimeOptions

if TYPE_CHECKING:
    from PIL import Image

DEFAULT_INITIAL_PAGE_CAP = 3
DEFAULT_OCR_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True)
class OcrResult:
    text: str
    mean_confidence: float
    low_confidence: bool
    pages_processed: int
    total_pages: int
    engine_used: Literal["none", "tesseract", "rapidocr"]
    dpi_used: int


def _preprocess_image_for_ocr(img: Image.Image) -> Image.Image:
    from PIL import ImageOps

    if img.mode == "L":
        return ImageOps.autocontrast(img)
    gray = ImageOps.grayscale(img)
    try:
        return ImageOps.autocontrast(gray)
    finally:
        gray.close()


def _run_tesseract_on_image(
    img: Image.Image,
    *,
    lang: str = "eng",
    preprocessed: bool = False,
) -> tuple[str, float]:
    import pytesseract

    os.environ["OMP_THREAD_LIMIT"] = "1"
    prepared = img if preprocessed else _preprocess_image_for_ocr(img)
    try:
        data: dict[str, Any] = pytesseract.image_to_data(
            prepared,
            lang=lang,
            output_type=pytesseract.Output.DICT,
            config="--psm 6",
        )
        words: list[str] = []
        confs: list[float] = []
        texts = data.get("text") or []
        raw_confs = data.get("conf") or []
        for txt, conf in zip(texts, raw_confs, strict=False):
            cleaned = str(txt).strip()
            if cleaned:
                words.append(cleaned)
            try:
                c_val = float(conf)
            except (TypeError, ValueError):
                c_val = -1.0
            if c_val >= 0.0:
                confs.append(c_val / 100.0)

        if not words:
            fallback_txt = str(
                pytesseract.image_to_string(prepared, lang=lang, config="--psm 6") or ""
            ).strip()
            return fallback_txt, (sum(confs) / len(confs)) if confs else 0.0

        # Reconstruct line-friendly text from Tesseract output
        full_txt = str(
            pytesseract.image_to_string(prepared, lang=lang, config="--psm 6") or ""
        ).strip()
        if not full_txt:
            full_txt = " ".join(words)
        mean_conf = (sum(confs) / len(confs)) if confs else 0.75
        return full_txt, mean_conf
    finally:
        if not preprocessed:
            prepared.close()


def _run_rapidocr_on_image(
    img: Image.Image,
    *,
    preprocessed: bool = False,
) -> tuple[str, float]:
    from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]

    engine = RapidOCR()
    prepared = img if preprocessed else _preprocess_image_for_ocr(img)
    try:
        result, _ = engine(prepared)
    finally:
        if not preprocessed:
            prepared.close()
    if not result:
        return "", 0.0
    lines: list[str] = []
    confs: list[float] = []
    for item in result:
        if len(item) >= 3:
            lines.append(str(item[1]))
            confs.append(float(item[2]))
    mean_conf = (sum(confs) / len(confs)) if confs else 0.0
    return "\n".join(lines), mean_conf


def _ocr_sync(
    raw_bytes: bytes,
    *,
    is_pdf: bool,
    engine_choice: Literal["disabled", "tesseract", "rapidocr"],
    dpi: int,
    start_page: int,
    max_pages: int | None,
    lang: str = "eng",
) -> OcrResult:
    if engine_choice == "disabled":
        return OcrResult(
            text="",
            mean_confidence=0.0,
            low_confidence=True,
            pages_processed=0,
            total_pages=0,
            engine_used="none",
            dpi_used=dpi,
        )

    def _tess_runner(img: Image.Image) -> tuple[str, float]:
        return _run_tesseract_on_image(img, lang=lang, preprocessed=True)

    def _rapid_runner(img: Image.Image) -> tuple[str, float]:
        return _run_rapidocr_on_image(img, preprocessed=True)

    runner = _rapid_runner if engine_choice == "rapidocr" else _tess_runner
    engine_label: Literal["tesseract", "rapidocr"] = (
        "rapidocr" if engine_choice == "rapidocr" else "tesseract"
    )

    page_texts: list[str] = []
    page_confs: list[float] = []

    if is_pdf:
        import pypdfium2

        pdf = pypdfium2.PdfDocument(raw_bytes)
        try:
            total_pages = len(pdf)
            end_page = (
                total_pages if max_pages is None else min(total_pages, start_page + max_pages)
            )
            scale = dpi / 72.0
            for idx in range(start_page, end_page):
                page = pdf[idx]
                try:
                    bitmap = page.render(scale=scale, grayscale=True)
                    try:
                        pil_img = bitmap.to_pil()
                        try:
                            prepared = _preprocess_image_for_ocr(pil_img)
                        finally:
                            pil_img.close()
                    finally:
                        bitmap.close()
                finally:
                    page.close()
                try:
                    txt, conf = runner(prepared)
                finally:
                    prepared.close()
                if txt:
                    page_texts.append(txt)
                page_confs.append(conf)
        finally:
            pdf.close()
        processed = max(0, end_page - start_page)
    else:
        from PIL import Image

        total_pages = 1
        if start_page == 0:
            with Image.open(io.BytesIO(raw_bytes)) as img:
                prepared = _preprocess_image_for_ocr(img)
            try:
                txt, conf = runner(prepared)
            finally:
                prepared.close()
            if txt:
                page_texts.append(txt)
            page_confs.append(conf)
            processed = 1
        else:
            processed = 0

    mean_conf = (sum(page_confs) / len(page_confs)) if page_confs else 0.0
    return OcrResult(
        text="\n\n".join(page_texts),
        mean_confidence=round(mean_conf, 4),
        low_confidence=mean_conf < 0.70,
        pages_processed=processed,
        total_pages=total_pages,
        engine_used=engine_label,
        dpi_used=dpi,
    )


async def run_serialized_ocr(
    raw_bytes: bytes,
    *,
    is_pdf: bool,
    semaphore: asyncio.Semaphore,
    options: RuntimeOptions,
    start_page: int = 0,
    max_pages: int | None = DEFAULT_INITIAL_PAGE_CAP,
    timeout_seconds: float = DEFAULT_OCR_TIMEOUT_SECONDS,
    host_ram_mb: int | None = None,
    lang: str | None = None,
) -> OcrResult:
    """Execute bounded single-threaded OCR serialized under shared Semaphore(1)."""
    engine_choice = options.effective_ocr_engine(host_ram_mb=host_ram_mb)
    dpi = options.effective_ocr_dpi(host_ram_mb=host_ram_mb)
    resolved_lang = lang or os.environ.get("SHAREHOUSE_TESSERACT_LANG", "eng")

    async with semaphore:
        return await asyncio.wait_for(
            asyncio.to_thread(
                _ocr_sync,
                raw_bytes,
                is_pdf=is_pdf,
                engine_choice=engine_choice,
                dpi=dpi,
                start_page=start_page,
                max_pages=max_pages,
                lang=resolved_lang,
            ),
            timeout=timeout_seconds,
        )
