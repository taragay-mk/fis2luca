#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.14"
# dependencies = [
#     "paddleocr>=3.0",
#     "paddlepaddle-gpu==3.3.1",
#     "pandas>=2.0",
#     "openpyxl>=3.1",
#     "pillow>=10.0",
#     "pypdfium2>=4.30",
#     "requests>=2.31",
# ]
# [tool.uv]
# index-strategy = "unsafe-best-match"
# extra-index-url = ["https://www.paddlepaddle.org.cn/packages/stable/cu130/"]
# ///
"""
fis_to_luca.py — Luca "Fiş Aktarım Şablon" Özet Masraf Beyanı Üretici (v1.7)

İki turlu (2-round) GPU-only triyaj mimarisi:
  Tur 1 (Hedef ≤ 60s): pypdfium2 -> PP-OCRv6 (GPU, 3.5s/belge zaman aşımı + kalite eşiği) ->
                       VRAM serbest -> Ollama gemma4:e4b (GPU metin, ~1.6s/belge).
                       Yavaş/düşük kaliteli belgeler kesilip atlanır (personel uyarı listesi).
  Tur 2 (Hedef ≤ 45s/belge): Kullanıcı onayıyla atlanan belgelerin alt KDV özet
                       bölgesi 200 DPI + kontrast artırma ile kırpılıp qwen3.5-9b
                       Vision (GPU) ile okunur; başarısız/yavaş olursa manuel listeye ayrılır.

Çoklu şirket & hesap planı desteği:
- `--config firma.json` ile farklı şirketler için gider hesapları, KDV hesapları,
  karşı hesap, belge türü, fiş açıklaması ve kategori ipuçları özelleştirilebilir.
- `--init-config firma.json` örnek şirket yapılandırma dosyası oluşturur.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import contextlib
import copy
import io
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import zipfile
from collections import defaultdict
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

import pandas as pd  # noqa: E402
import pypdfium2 as pdfium  # noqa: E402
import requests  # noqa: E402
from PIL import Image, ImageEnhance, ImageOps  # noqa: E402

OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
ROUND1_MODEL = "gemma4:e4b"
ROUND2_VISION_MODEL = "qwen3.5-9b-uncensored:latest"

COLS = [
    "Fiş No",
    "Fiş Tarihi",
    "Fiş Açıklama",
    "Hesap Kodu",
    "Evrak No",
    "Evrak Tarihi",
    "Detay Açıklama",
    "Borç",
    "Alacak",
    "Miktar",
    "Belge Türü",
    "Para Birimi",
    "Kur",
    "Döviz Tutar",
    "TC/Vergi No",
]

DEFAULT_CONFIG: dict = {
    "firma_adi": "Varsayılan Firma",
    "fis_aciklama": "Masraf Beyanı",
    "evrak_no": 1,
    "belge_turu": "MF",
    "para_birimi": "TRY",
    "karsi_hesap": "336.01.0019",
    "karsi_hesap_aciklama": "Masraf beyanı karşılığı cari hesap",
    "knv_kategori": "konaklama",
    "knv_aciklama": "Konaklama vergisi giderleri",
    "kategoriler": {
        "yemek_ikram": {
            "hesap": "740.01.0103",
            "aciklama": "Yemek, kafe ve ikram fişleri",
            "ipucu": "Restoran, kafe, kahve, tatlı, kuruyemiş, market gıda, su, ikram",
        },
        "konaklama": {
            "hesap": "770.02.0019",
            "aciklama": "Seyahat ve konaklama giderleri",
            "ipucu": "Otel, konaklama faturası veya konaklama vergisi (KNV) içeren fişler",
        },
        "is_makinesi": {
            "hesap": "740.02.0015",
            "aciklama": "İş makinesi bakım onarım giderleri",
            "ipucu": "İş makinesi bakım, yedek parça ve onarım giderleri",
        },
    },
    "kdv_hesaplari": {
        "1": {
            "hesap": "191.108.01",
            "aciklama": "%1 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV",
        },
        "10": {
            "hesap": "191.108.10",
            "aciklama": "%10 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV",
        },
        "20": {
            "hesap": "191.108.20",
            "aciklama": "%20 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV",
        },
    },
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
SUMMARY_KEYWORDS = ("toplam", "topkd", "topkdv", "topknv", "genel top", "kdv tutar", "matrah")


def dec(v: object) -> Decimal:
    """Round any numeric input to 2 decimal places using HALF_UP."""
    return Decimal(str(v)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def normalize_ascii(text: str) -> str:
    """Fold Unicode accents (including İ/Í/Ş) to lowercase ASCII for resilient matching."""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()


def detect_e_arsiv_text(ocr_text: str) -> bool:
    """Return True when OCR text contains e-Arşiv header or GİB/ETTN markers."""
    norm = normalize_ascii(ocr_text)
    return bool(
        re.search(r"e[\s\-_]*ar[s\$]iv", norm) or "gmu-507" in norm or "ettn" in norm or "earsivsorgula" in norm
    )


def load_config(config_path: str | None) -> dict:
    """Load company account configuration merged on top of DEFAULT_CONFIG."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not config_path:
        return cfg
    user_cfg = json.loads(Path(config_path).expanduser().read_text(encoding="utf-8"))
    for key in (
        "firma_adi",
        "fis_aciklama",
        "evrak_no",
        "belge_turu",
        "para_birimi",
        "karsi_hesap",
        "karsi_hesap_aciklama",
        "knv_kategori",
        "knv_aciklama",
    ):
        if key in user_cfg:
            cfg[key] = user_cfg[key]
    if "kategoriler" in user_cfg:
        cfg["kategoriler"] = user_cfg["kategoriler"]
    if "kdv_hesaplari" in user_cfg:
        cfg["kdv_hesaplari"] = {str(k): v for k, v in user_cfg["kdv_hesaplari"].items()}
    return cfg


def build_prompt_and_schema(cfg: dict) -> tuple[str, str, dict]:
    """Build dynamic Round 1 OCR prompt, Round 2 Vision prompt, and JSON Schema from config."""
    cats = cfg["kategoriler"]
    cat_keys = list(cats.keys())
    cat_enum = " | ".join(cat_keys)
    cat_hints = "\n".join(f'   - "{k}": {v.get("ipucu", v.get("aciklama", k))}' for k, v in cats.items())
    valid_rates = sorted(int(r) for r in cfg["kdv_hesaplari"])
    rates_str = ", ".join(str(r) for r in valid_rates)
    first_rate = valid_rates[0] if valid_rates else 10

    common = f"""Sadece geçerli JSON döndür:
{{
  "merchant": "işletme adı",
  "date": "DD.MM.YYYY",
  "fis_no": "fiş veya belge numarası",
  "is_e_arsiv": false,
  "category": "{cat_keys[0]}",
  "gross_total": 0.00,
  "kdv_total": 0.00,
  "konaklama_vergisi": 0.00,
  "kdv_breakdown": [
    {{"rate": {first_rate}, "kdv": 0.00, "gross": 0.00}}
  ]
}}

KURALLAR:
1. Türkiye sayı formatı: 3.510,00 -> 3510.00 (nokta binlik, virgül ondalık).
2. Tarih formatı: GG/AA/YYYY veya GG-AA-YYYY -> GG.AA.YYYY (örn. 04/12/2026 -> 04.12.2026).
3. is_e_arsiv: Belgede "E-ARŞİV FATURA", "E-Arşiv", "GMU-507" veya "ETTN" başlığı/ibaresi
   varsa true, standart ÖKC/yazar kasa fişi ise false.
4. konaklama_vergisi: "%1 KON VERGS" veya "TOPKNV" varsa tutarını buraya yaz; KDV'ye EKLEME! Yoksa 0.00.
5. kdv_breakdown: Yalnızca KDV oranlarını ({rates_str}) yaz; konaklama vergisini ekleme.
   Tek KDV oranı varsa sadece 1 eleman yaz ve kdv = kdv_total, gross = gross_total - konaklama_vergisi olsun.
   Çok oranlı özet tablosu varsa Matrah + KDV = Tutar ve toplam KDV = kdv_total olacak şekilde her oranı ayrı yaz.
6. category ({cat_enum}):
{cat_hints}
"""

    ocr_prompt = (
        "Aşağıda bir Türkiye yazar kasa / ÖKC / e-arşiv fişinden PaddleOCR ile çıkarılmış satır hizalı metin var.\n"
        "Satırlarda `|` sütun ayracıdır, `[?0.xx]` ise düşük OCR güven skorudur.\n" + common + "\nOCR METNİ:\n"
    )

    vision_bottom_prompt = (
        "Aşağıdaki görsel yalnızca fişin/faturanın ALT KDV ÖZET VE GENEL TOPLAM bölümünün "
        "kontrastı artırılmış yakın çekimidir.\n"
        "Üst bilgi (işletme, tarih, belge no, kategori, e-arşiv) Tur 1 OCR metninden aşağıda verilmiştir.\n\n"
        "Sadece alt KDV özet tablosunu ve GENEL TOPLAM / KDV TUTAR / TOPKNV satırlarını "
        "dikkatle okuyarak geçerli JSON döndür:\n"
        "- KDV tablosu sütunları genellikle: KDV Oranı | MATRAH | KDV TUTAR | TUTAR şeklindedir.\n"
        "- Her satırda MATRAH * oran = KDV TUTAR ve MATRAH + KDV TUTAR = TUTAR olmalıdır.\n"
        "- Tüm oranların KDV TUTAR toplamı = kdv_total olmalıdır.\n"
        "- ₺ veya t/L sembolünü rakam sanma!\n" + common
    )

    schema = {
        "type": "object",
        "properties": {
            "merchant": {"type": "string"},
            "date": {"type": "string"},
            "fis_no": {"type": "string"},
            "is_e_arsiv": {"type": "boolean"},
            "category": {"type": "string", "enum": cat_keys},
            "gross_total": {"type": "number"},
            "kdv_total": {"type": "number"},
            "konaklama_vergisi": {"type": "number"},
            "kdv_breakdown": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "rate": {"type": "integer"},
                        "kdv": {"type": "number"},
                        "gross": {"type": "number"},
                    },
                    "required": ["rate", "kdv", "gross"],
                },
            },
        },
        "required": [
            "merchant",
            "date",
            "fis_no",
            "is_e_arsiv",
            "category",
            "gross_total",
            "kdv_total",
            "konaklama_vergisi",
            "kdv_breakdown",
        ],
    }
    return ocr_prompt, vision_bottom_prompt, schema


def _find_summary_y_range(kdv_ys: list[tuple[float, float]]) -> list[float]:
    if not kdv_ys:
        return [0.45, 0.88]
    y_min = max(0.35, min(a for a, _ in kdv_ys) - 0.03)
    y_max = min(0.95, max(b for _, b in kdv_ys) + 0.05)
    if y_max - y_min < 0.12:
        y_min = max(0.35, y_min - 0.04)
        y_max = min(0.95, y_max + 0.04)
    return [round(y_min, 3), round(y_max, 3)]


def rows_from_paddle_result(res: dict, img_height: int) -> tuple[str, dict]:
    """Cluster PaddleOCR bounding boxes into 2D column-aligned lines and compute quality metrics."""
    texts = res.get("rec_texts", [])
    scores = res.get("rec_scores", [])
    boxes = res.get("rec_boxes", [])
    if not texts:
        return "", {
            "boxes": 0,
            "avg_conf": 0.0,
            "low_conf_ratio": 1.0,
            "summary_y_range": [0.45, 0.88],
        }

    items = []
    low_count = 0
    kdv_ys: list[tuple[float, float]] = []
    h_ref = max(float(img_height), 1.0)

    for txt, sc, box in zip(texts, scores, boxes, strict=True):
        x1, y1, x2, y2 = [float(v) for v in box]
        s = float(sc)
        t_str = str(txt)
        if s < 0.85:
            low_count += 1
        yc = (y1 + y2) / 2.0
        items.append((yc, x1, max(y2 - y1, 1.0), t_str, s))

        up = normalize_ascii(t_str)
        y_rel = yc / h_ref
        if 0.35 <= y_rel <= 0.90 and (any(kw in up for kw in SUMMARY_KEYWORDS) or re.search(r"kdv\s*%", up)):
            kdv_ys.append((y1 / h_ref, y2 / h_ref))

    items.sort(key=lambda t: (t[0], t[1]))
    rows: list[list[tuple[float, float, float, str, float]]] = []
    for it in items:
        if not rows:
            rows.append([it])
            continue
        prev = rows[-1]
        avg_y = sum(x[0] for x in prev) / len(prev)
        avg_h = sum(x[2] for x in prev) / len(prev)
        if abs(it[0] - avg_y) <= max(avg_h * 0.55, 8.0):
            prev.append(it)
        else:
            rows.append([it])

    lines = [
        " | ".join(t[3] if t[4] >= 0.85 else f"{t[3]}[?{t[4]:.2f}]" for t in sorted(row, key=lambda x: x[1]))
        for row in rows
    ]
    metrics = {
        "boxes": len(items),
        "rows": len(rows),
        "avg_conf": round(sum(x[4] for x in items) / len(items), 4),
        "low_conf_count": low_count,
        "low_conf_ratio": round(low_count / len(items), 4),
        "summary_y_range": _find_summary_y_range(kdv_ys),
    }
    return "\n".join(lines), metrics


def run_ocr_worker(limit_side_len: int) -> int:
    """GPU-only PaddleOCR worker; exits cleanly so 100% VRAM is released before Ollama."""
    import paddle
    from paddleocr import PaddleOCR

    if not paddle.device.is_compiled_with_cuda() or paddle.device.cuda.device_count() < 1:
        raise SystemExit("HATA: GPU Paddle (CUDA) bulunamadı. Yalnızca GPU Paddle desteklenmektedir.")

    det_dir = Path.home() / ".paddlex/official_models/PP-OCRv6_medium_det"
    rec_dir = Path.home() / ".paddlex/official_models/PP-OCRv6_medium_rec"
    kwargs: dict = {
        "use_doc_orientation_classify": False,
        "use_doc_unwarping": False,
        "use_textline_orientation": False,
        "text_det_limit_side_len": limit_side_len,
        "text_det_limit_type": "max",
        "device": "gpu:0",
    }
    if det_dir.exists() and rec_dir.exists():
        kwargs["text_detection_model_name"] = "PP-OCRv6_medium_det"
        kwargs["text_detection_model_dir"] = str(det_dir)
        kwargs["text_recognition_model_name"] = "PP-OCRv6_medium_rec"
        kwargs["text_recognition_model_dir"] = str(rec_dir)
    else:
        kwargs["lang"] = "tr"

    ocr = PaddleOCR(**kwargs)
    print(json.dumps({"ready": True, "gpu": paddle.device.cuda.get_device_name(0)}), flush=True)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        req = json.loads(line)
        with Image.open(req["img"]) as im:
            img_h = im.height
        t0 = time.perf_counter()
        res = list(ocr.predict(req["img"]))
        dt = time.perf_counter() - t0
        text, metrics = (
            rows_from_paddle_result(res[0], img_h)
            if res
            else ("", {"boxes": 0, "avg_conf": 0.0, "low_conf_ratio": 1.0, "summary_y_range": [0.45, 0.88]})
        )
        print(json.dumps({"text": text, "metrics": metrics, "sec": round(dt, 2)}, ensure_ascii=False), flush=True)
    return 0


class OcrProcessPool:
    """Manages GPU PaddleOCR worker subprocess with per-document hard timeout and full VRAM release."""

    def __init__(self, script_path: Path, limit_side_len: int) -> None:
        self.script_path = script_path
        self.limit_side_len = limit_side_len
        self.proc: subprocess.Popen[str] | None = None
        self.line_queue: queue.Queue[str | None] = queue.Queue()
        self.gpu_name = "unknown"

    def start(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, str(self.script_path), "--ocr-worker", "--ocr-limit", str(self.limit_side_len)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.line_queue = queue.Queue()
        err_lines: list[str] = []

        def read_out() -> None:
            assert self.proc and self.proc.stdout
            for ln in self.proc.stdout:
                self.line_queue.put(ln)
            self.line_queue.put(None)

        def read_err() -> None:
            assert self.proc and self.proc.stderr
            for ln in self.proc.stderr:
                if len(err_lines) < 30:
                    err_lines.append(ln.rstrip())

        threading.Thread(target=read_out, daemon=True).start()
        threading.Thread(target=read_err, daemon=True).start()

        while True:
            try:
                msg = self.line_queue.get(timeout=90)
            except queue.Empty as exc:
                raise SystemExit("GPU PaddleOCR worker başlatılamadı (zaman aşımı).") from exc
            if msg is None:
                raise SystemExit("GPU PaddleOCR worker sonlandı:\n" + "\n".join(err_lines[-10:]))
            if msg.startswith("{") and '"ready"' in msg:
                self.gpu_name = json.loads(msg).get("gpu", "GPU")
                break

    def ocr_image(self, img_path: Path, timeout_sec: float) -> dict | None:
        if self.proc is None or self.proc.poll() is not None:
            self.start()
        assert self.proc and self.proc.stdin
        self.proc.stdin.write(json.dumps({"img": str(img_path)}) + "\n")
        self.proc.stdin.flush()

        deadline = time.monotonic() + timeout_sec
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                self.close()
                return None
            try:
                msg = self.line_queue.get(timeout=rem)
            except queue.Empty:
                self.close()
                return None
            if msg is None:
                self.close()
                return None
            if msg.startswith("{") and '"metrics"' in msg:
                return json.loads(msg)

    def close(self) -> None:
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=5)
            self.proc = None


def render_pdf_to_pngs(
    pdf_path: Path,
    out_dir: Path,
    dpi: int,
    page_index: int | None = None,
) -> list[Path]:
    """Render PDF pages sequentially to PNG via pypdfium2 (no Poppler needed)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    scale = dpi / 72.0
    rendered: list[Path] = []
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        indices = [page_index] if page_index is not None else range(len(doc))
        for idx in indices:
            page = doc[idx]
            try:
                pil_img = page.render(scale=scale).to_pil()
                out_path = out_dir / f"{pdf_path.stem}-{idx + 1}.png"
                pil_img.save(out_path, format="PNG")
                rendered.append(out_path)
            finally:
                page.close()
    finally:
        doc.close()
    return rendered


def collect_documents(inputs: list[Path], work_dir: Path, dpi: int) -> list[dict]:
    """Expand zips, directories, PDFs, and images into document descriptors."""
    raw_files: list[Path] = []
    for inp in inputs:
        if inp.is_dir():
            raw_files.extend(sorted(p for p in inp.rglob("*") if p.is_file()))
        elif inp.suffix.lower() == ".zip":
            unzip_dir = work_dir / f"unzip_{inp.stem}"
            unzip_dir.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(inp) as zf:
                zf.extractall(unzip_dir)
            raw_files.extend(sorted(p for p in unzip_dir.rglob("*") if p.is_file()))
        elif inp.is_file():
            raw_files.append(inp)
        else:
            raise SystemExit(f"Girdi bulunamadı: {inp}")

    rendered_dir = work_dir / f"rendered_{dpi}"
    docs: list[dict] = []
    for idx, f in enumerate(raw_files):
        ext = f.suffix.lower()
        if ext == ".pdf":
            sub_dir = rendered_dir / f"doc_{idx}"
            pages = render_pdf_to_pngs(f, sub_dir, dpi=dpi)
            for pg_idx, pg in enumerate(pages):
                label = f.name if len(pages) == 1 else f"{f.name}#{pg_idx + 1}"
                docs.append({"label": label, "source_file": f, "page_index": pg_idx, "img_r1": pg})
        elif ext in IMAGE_EXTS:
            docs.append({"label": f.name, "source_file": f, "page_index": 0, "img_r1": f})

    if not docs:
        raise SystemExit("İşlenecek PDF veya görsel bulunamadı.")
    return docs


def render_hires_for_doc(doc: dict, work_dir: Path, dpi: int = 300) -> Path:
    """Render a single PDF page at high DPI for Round 2 Vision, or return image directly."""
    src: Path = doc["source_file"]
    if src.suffix.lower() != ".pdf":
        return src
    hires_dir = work_dir / f"hires_{dpi}_{doc.get('page_index', 0)}"
    pages = render_pdf_to_pngs(src, hires_dir, dpi=dpi, page_index=doc.get("page_index", 0))
    return pages[0]


def crop_summary_b64(img_path: Path, y_range: list[float] | None = None, max_w: int = 1200) -> str:
    """Crop bottom KDV summary + Genel Toplam region and enhance contrast for faded thermal print."""
    with Image.open(img_path) as im:
        im = im.convert("RGB")
        w, h = im.size
        if h > w * 2.0 and y_range and len(y_range) == 2:
            y0 = max(0, int(h * y_range[0]))
            y1 = min(h, int(h * y_range[1]))
            if y1 - y0 >= int(h * 0.12):
                im = im.crop((0, y0, w, y1))
        im = ImageEnhance.Contrast(ImageOps.autocontrast(im, cutoff=1)).enhance(1.4)
        cw, ch = im.size
        if cw > max_w:
            im = im.resize((max_w, int(ch * max_w / cw)), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=93)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def unload_ollama_model(model: str, url: str) -> None:
    """Release an Ollama model from VRAM before loading another model."""
    with contextlib.suppress(Exception):
        requests.post(url, json={"model": model, "messages": [], "keep_alive": 0}, timeout=10)


def call_ollama(
    model: str,
    prompt: str,
    think: bool,
    url: str,
    timeout_sec: float,
    schema: dict,
    image_b64: str | None = None,
) -> dict:
    """Invoke Ollama chat API and extract JSON payload."""
    msg: dict = {"role": "user", "content": prompt}
    if image_b64 is not None:
        msg["images"] = [image_b64]
    payload: dict = {
        "model": model,
        "messages": [msg],
        "stream": False,
        "think": think,
        "options": {"temperature": 0, "num_ctx": 8192 if think else 4096},
    }
    if not think:
        payload["format"] = schema
    resp = requests.post(url, json=payload, timeout=timeout_sec)
    resp.raise_for_status()
    raw = re.sub(r"<think>.*?</think>", "", resp.json()["message"].get("content", ""), flags=re.DOTALL).strip()
    m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not m:
        raise ValueError(f"JSON bulunamadı: {raw[:160]}")
    return json.loads(m.group(0))


def validate_slip(it: dict, valid_rates: set[int]) -> list[str]:
    """Validate gross, KDV sum, and implied-gross math invariants in Decimal."""
    issues: list[str] = []
    gross = dec(it["gross_total"])
    kdv = dec(it["kdv_total"])
    knv = dec(it.get("konaklama_vergisi") or 0)
    if gross <= 0:
        issues.append("gross<=0")
    if kdv < 0 or kdv >= gross:
        issues.append("kdv_aralik_disi")

    bd = it.get("kdv_breakdown") or []
    if not bd:
        issues.append("kdv_dagilimi_bos")
        return issues

    rates = [int(b["rate"]) for b in bd]
    if any(r not in valid_rates for r in rates):
        issues.append(f"gecersiz_oran:{rates}")

    bd_sum = sum(dec(b["kdv"]) for b in bd)
    if abs(bd_sum - kdv) > Decimal("0.05"):
        issues.append(f"kdv_dagilim_toplami({bd_sum})!=kdv_total({kdv})")

    if len(bd) == 1 and rates[0] in valid_rates:
        r = Decimal(rates[0])
        expected = ((gross - knv) * r / (Decimal(100) + r)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if abs(expected - kdv) > Decimal("1.50"):
            issues.append(f"kdv({kdv})!=beklenen({expected})")
    else:
        implied_gross = Decimal("0.00")
        for b in bd:
            r_int = int(b["rate"])
            if r_int not in valid_rates:
                continue
            r = Decimal(r_int)
            b_kdv = dec(b["kdv"])
            if b_kdv <= 0:
                issues.append(f"oran%{r_int}:kdv<=0")
            implied_gross += b_kdv * (Decimal(100) + r) / r
        target_gross = gross - knv
        tol = max(Decimal("5.00"), target_gross * Decimal("0.005"))
        if abs(implied_gross - target_gross) > tol:
            issues.append(f"kdv_ima_toplami({implied_gross:.2f})!=brut({target_gross:.2f})")
    return issues


def finalize_slip(data: dict, ocr_text: str, valid_rates: set[int]) -> list[str]:
    """Apply deterministic e-Arşiv detection and return validation issues."""
    if ocr_text and detect_e_arsiv_text(ocr_text):
        data["is_e_arsiv"] = True
    return validate_slip(data, valid_rates)


def check_duplicates(items: list[dict]) -> list[tuple[str, str]]:
    """Detect potential duplicate slips by (fis_no, date, gross_total)."""
    seen: dict[tuple[str, str, str], str] = {}
    dups: list[tuple[str, str]] = []
    for it in items:
        key = (
            str(it.get("fis_no", "")).strip(),
            str(it.get("date", "")).strip(),
            str(dec(it["gross_total"])),
        )
        if key in seen:
            dups.append((it.get("_file", "?"), seen[key]))
        else:
            seen[key] = it.get("_file", "?")
    return dups


def resolve_period_dates(items: list[dict], fis_no: str | None, fis_date: str | None) -> tuple[str, str]:
    """Infer dominant receipt month and derive Fiş No + month-end (or Dec-2026 exception) date."""
    if fis_date and fis_no:
        return fis_no, fis_date

    ym_counts: dict[tuple[int, int], int] = defaultdict(int)
    for it in items:
        m = re.match(r"^\s*(\d{2})[./-](\d{2})[./-](\d{4})\s*$", str(it.get("date", "")))
        if m:
            ym_counts[(int(m.group(3)), int(m.group(2)))] += 1
    if ym_counts:
        year, month = max(ym_counts.items(), key=lambda kv: kv[1])[0]
    else:
        today = date.today()
        year, month = today.year, today.month

    if not fis_no:
        fis_no = f"{year}/{month:02d}/0001"
    if not fis_date:
        if (year, month) == (2026, 12):
            fis_date = "15.12.2026"
        else:
            last_day = calendar.monthrange(year, month)[1]
            fis_date = f"{last_day:02d}.{month:02d}.{year}"
    return fis_no, fis_date


def resolve_category(it: dict, cfg: dict) -> str:
    """Resolve expense category key, routing KNV-bearing receipts to knv_kategori."""
    cats = cfg["kategoriler"]
    default_cat = next(iter(cats.keys()))
    knv = dec(it.get("konaklama_vergisi") or 0)
    knv_cat = cfg.get("knv_kategori", "konaklama")
    if knv > 0 and knv_cat in cats:
        return knv_cat
    cat = it.get("category", default_cat)
    return cat if cat in cats else default_cat


def build_luca_rows(items: list[dict], cfg: dict) -> list[tuple[str, float | None, float | None, str]]:
    """Aggregate debit/credit rows using company config; e-Arşiv rows get 'EA-' prefix."""
    cats = cfg["kategoriler"]
    kdv_cfg = cfg["kdv_hesaplari"]
    knv_cat = cfg.get("knv_kategori", "konaklama")
    knv_acct = cats[knv_cat]["hesap"] if knv_cat in cats else next(iter(cats.values()))["hesap"]

    exp_totals: dict[tuple[str, str, bool], Decimal] = defaultdict(lambda: Decimal("0.00"))
    knv_totals: dict[bool, Decimal] = defaultdict(lambda: Decimal("0.00"))
    kdv_totals: dict[tuple[str, bool], Decimal] = defaultdict(lambda: Decimal("0.00"))
    grand_gross = Decimal("0.00")

    for it in items:
        is_ea = bool(it.get("is_e_arsiv"))
        gross = dec(it["gross_total"])
        kdv_tot = dec(it["kdv_total"])
        knv = dec(it.get("konaklama_vergisi") or 0)

        cat_info = cats[resolve_category(it, cfg)]
        exp_totals[(cat_info["hesap"], cat_info["aciklama"], is_ea)] += gross - kdv_tot - knv
        knv_totals[is_ea] += knv
        grand_gross += gross

        bd = it.get("kdv_breakdown") or []
        running = Decimal("0.00")
        for idx, b in enumerate(bd):
            r_key = str(int(b["rate"]))
            val = (kdv_tot - running) if idx == len(bd) - 1 else dec(b["kdv"])
            running += val
            if r_key in kdv_cfg:
                kdv_totals[(r_key, is_ea)] += val
            else:
                print(f"UYARI: Tanımsız KDV oranı %{r_key} ({it.get('_file')}) — KDV atlandı.", file=sys.stderr)

    def tag(desc: str, is_ea: bool) -> str:
        return f"EA-{desc}" if is_ea else desc

    rows: list[tuple[str, float | None, float | None, str]] = []
    for is_ea in (False, True):
        knv_emitted = False
        for cat_key, cat_info in cats.items():
            acct, desc = cat_info["hesap"], cat_info["aciklama"]
            amt = exp_totals.get((acct, desc, is_ea), Decimal("0.00"))
            if amt > 0:
                rows.append((acct, float(amt), None, tag(desc, is_ea)))
            if cat_key == knv_cat and knv_totals[is_ea] > 0:
                rows.append((knv_acct, float(knv_totals[is_ea]), None, tag(cfg["knv_aciklama"], is_ea)))
                knv_emitted = True
        if not knv_emitted and knv_totals[is_ea] > 0:
            rows.append((knv_acct, float(knv_totals[is_ea]), None, tag(cfg["knv_aciklama"], is_ea)))

        for r_key in sorted(kdv_cfg.keys(), key=int):
            if kdv_totals[(r_key, is_ea)] > 0:
                info = kdv_cfg[r_key]
                rows.append((info["hesap"], float(kdv_totals[(r_key, is_ea)]), None, tag(info["aciklama"], is_ea)))

    rows.append((cfg["karsi_hesap"], None, float(grand_gross), cfg["karsi_hesap_aciklama"]))
    return rows


def build_df(
    rows: list[tuple[str, float | None, float | None, str]],
    fis_no: str,
    fis_date: str,
    cfg: dict,
) -> pd.DataFrame:
    """Build Luca 14/15-column DataFrame and verify Borç == Alacak in Decimal."""
    data = [
        {
            "Fiş No": fis_no,
            "Fiş Tarihi": fis_date,
            "Fiş Açıklama": cfg["fis_aciklama"],
            "Hesap Kodu": hesap,
            "Evrak No": int(cfg["evrak_no"]),
            "Evrak Tarihi": fis_date,
            "Detay Açıklama": detay,
            "Borç": borc,
            "Alacak": alacak,
            "Miktar": None,
            "Belge Türü": cfg["belge_turu"],
            "Para Birimi": cfg["para_birimi"],
            "Kur": None,
            "Döviz Tutar": None,
            "TC/Vergi No": None,
        }
        for hesap, borc, alacak, detay in rows
    ]
    df = pd.DataFrame(data, columns=COLS)
    borc_top = sum((dec(x) for x in df["Borç"].dropna()), Decimal("0.00"))
    alacak_top = sum((dec(x) for x in df["Alacak"].dropna()), Decimal("0.00"))
    if borc_top != alacak_top:
        raise SystemExit(f"Denge yok: Borç={borc_top:.2f} Alacak={alacak_top:.2f}")
    return df


def write_xlsx(df: pd.DataFrame, out: Path) -> None:
    """Write Luca 'Fiş Aktarım Şablon' sheet with pre-sized column widths."""
    out.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Fiş Aktarım Şablon")
        ws = writer.sheets["Fiş Aktarım Şablon"]
        widths = {
            "A": 16,
            "B": 12,
            "C": 16,
            "D": 14,
            "E": 10,
            "F": 12,
            "G": 52,
            "H": 14,
            "I": 14,
            "J": 8,
            "K": 10,
            "L": 10,
            "M": 6,
            "N": 14,
            "O": 14,
        }
        for col, w in widths.items():
            ws.column_dimensions[col].width = w


def format_slip_summary(tag_prefix: str, idx: int, total: int, dt: float, data: dict) -> str:
    ea_tag = " [EA]" if data.get("is_e_arsiv") else ""
    return (
        f"[{tag_prefix} {idx}/{total}] OK ({dt:.1f}s) | {data['date']} | "
        f"Brüt={data['gross_total']} KDV={data['kdv_total']} KNV={data['konaklama_vergisi']}{ea_tag} | "
        f"{data['merchant'][:24]}"
    )


def run_round1_ocr_stage(
    docs: list[dict],
    script_path: Path,
    ocr_limit: int,
    ocr_timeout: float,
    min_avg_conf: float,
    max_low_conf_ratio: float,
) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Run GPU PaddleOCR across all documents and gate slow/low-quality scans."""
    pool = OcrProcessPool(script_path, ocr_limit)
    pool.start()
    print(f"GPU PaddleOCR hazır ({pool.gpu_name}, zaman aşımı={ocr_timeout:.1f}s/belge).", flush=True)

    passed: list[dict] = []
    skipped: list[tuple[dict, str]] = []
    try:
        for idx, doc in enumerate(docs, 1):
            res = pool.ocr_image(doc["img_r1"], timeout_sec=ocr_timeout)
            if res is None:
                reason = f"OCR zaman aşımı (>{ocr_timeout:.1f}s) — aşırı yoğun/kirli tarama"
                skipped.append((doc, reason))
                print(f"[OCR {idx}/{len(docs)}] ATLANDI: {doc['label']} -> {reason}", flush=True)
                continue

            m = res["metrics"]
            doc["ocr_text"] = res["text"]
            doc["summary_y_range"] = m.get("summary_y_range", [0.45, 0.88])
            if m["boxes"] == 0 or m["avg_conf"] < min_avg_conf or m["low_conf_ratio"] > max_low_conf_ratio:
                reason = (
                    f"Düşük görüntü kalitesi (ort.güven={m['avg_conf']:.2f}, "
                    f"zayıf_kutu={m['low_conf_ratio'] * 100:.0f}%)"
                )
                skipped.append((doc, reason))
                print(f"[OCR {idx}/{len(docs)}] ATLANDI ({res['sec']}s): {doc['label']} -> {reason}", flush=True)
                continue

            passed.append(doc)
            print(
                f"[OCR {idx}/{len(docs)}] OK ({res['sec']}s) | {doc['label']} | "
                f"güven={m['avg_conf']:.2f}, zayıf={m['low_conf_ratio'] * 100:.0f}%",
                flush=True,
            )
    finally:
        pool.close()
    return passed, skipped


def run_round1_llm_stage(
    ocr_docs: list[dict],
    ocr_prompt: str,
    schema: dict,
    valid_rates: set[int],
    args: argparse.Namespace,
) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Parse clean OCR texts with fast GPU LLM (think=False + think=True retry on math mismatch)."""
    items: list[dict] = []
    skipped: list[tuple[dict, str]] = []
    if ocr_docs:
        print(f"\n[TUR 1 LLM: {args.r1_model} (GPU)] {len(ocr_docs)} temiz belge işleniyor...", flush=True)

    for idx, doc in enumerate(ocr_docs, 1):
        ocr_text = doc["ocr_text"]
        t0 = time.perf_counter()
        try:
            data = call_ollama(
                args.r1_model, ocr_prompt + ocr_text, False, args.ollama_url, args.r1_llm_timeout, schema
            )
            issues = finalize_slip(data, ocr_text, valid_rates)
            if issues:
                retry = call_ollama(
                    args.r1_model, ocr_prompt + ocr_text, True, args.ollama_url, args.r1_llm_timeout, schema
                )
                retry_issues = finalize_slip(retry, ocr_text, valid_rates)
                if len(retry_issues) <= len(issues):
                    data, issues = retry, retry_issues
        except Exception as exc:
            data, issues = {}, [f"llm_hata:{type(exc).__name__}"]

        if issues:
            reason = f"KDV/Matematik doğrulama hatası ({', '.join(issues)})"
            skipped.append((doc, reason))
            print(f"[LLM {idx}/{len(ocr_docs)}] TUR-2'YE AKTARILDI: {doc['label']} -> {reason}", flush=True)
            continue

        data["_file"] = doc["label"]
        data["_round"] = 1
        data["_issues"] = []
        items.append(data)
        print(format_slip_summary("LLM", idx, len(ocr_docs), time.perf_counter() - t0, data), flush=True)

    return items, skipped


def should_run_round2(skipped_docs: list[tuple[dict, str]], args: argparse.Namespace) -> bool:
    if args.round2 == "auto":
        return True
    if args.round2 == "skip":
        return False
    if sys.stdin.isatty():
        ans = (
            input(
                f"\n{len(skipped_docs)} atlanan belge Tur 2 ({args.r2_model} Vision, "
                f"max {args.r2_timeout:.0f}s/belge) ile yeniden işlensin mi? [e/H]: "
            )
            .strip()
            .lower()
        )
        return ans in {"e", "evet", "y", "yes"}
    print("\n(Etkileşimli terminal yok; Tur 2 için --round2 auto kullanabilirsiniz.)", flush=True)
    return False


def run_round2_vision_stage(
    skipped_docs: list[tuple[dict, str]],
    work_dir: Path,
    vision_bottom_prompt: str,
    schema: dict,
    valid_rates: set[int],
    args: argparse.Namespace,
) -> tuple[list[dict], list[dict]]:
    """Re-evaluate skipped slips using contrast-enhanced bottom KDV summary crops + Vision LLM."""
    print(
        f"\n[TUR 2: 300 DPI Alt-Toplam Kırpımı + {args.r2_model} Vision (GPU, max {args.r2_timeout:.0f}s/belge)]",
        flush=True,
    )
    unload_ollama_model(args.r1_model, args.ollama_url)

    recovered: list[dict] = []
    manual_docs: list[dict] = []
    for idx, (doc, _prev_reason) in enumerate(skipped_docs, 1):
        hires_img = render_hires_for_doc(doc, work_dir, dpi=300)
        b64 = crop_summary_b64(hires_img, y_range=doc.get("summary_y_range", [0.45, 0.88]), max_w=1200)
        header_lines = "\n".join(doc.get("ocr_text", "").splitlines()[:35])
        prompt = vision_bottom_prompt + (
            f"\n\nTUR 1 ÜST BİLGİ / ÜRÜN İPUÇLARI:\n{header_lines}" if header_lines else ""
        )

        t0 = time.perf_counter()
        try:
            data = call_ollama(args.r2_model, prompt, False, args.ollama_url, args.r2_timeout, schema, image_b64=b64)
            issues = finalize_slip(data, doc.get("ocr_text", ""), valid_rates)
        except requests.exceptions.Timeout:
            msg = f"Tur 2 zaman aşımı (>{args.r2_timeout:.0f}s) — manuel işlenmeli"
            manual_docs.append({"file": doc["label"], "reason": msg})
            print(
                f"[TUR2 {idx}/{len(skipped_docs)}] ATLANDI (>{args.r2_timeout:.0f}s): {doc['label']} -> MANUEL İŞLEM",
                flush=True,
            )
            continue
        except Exception as exc:
            msg = f"Tur 2 hata ({type(exc).__name__}) — manuel işlenmeli"
            manual_docs.append({"file": doc["label"], "reason": msg})
            print(
                f"[TUR2 {idx}/{len(skipped_docs)}] HATA ({type(exc).__name__}): {doc['label']} -> MANUEL İŞLEM",
                flush=True,
            )
            continue

        dt = time.perf_counter() - t0
        data["_file"] = doc["label"]
        data["_round"] = 2
        data["_issues"] = issues

        if issues and not args.include_flagged:
            reason = f"Tur 2 KDV/tutar doğrulanamadı ({', '.join(issues)})"
            manual_docs.append({"file": doc["label"], "reason": reason, "partial": data})
            print(
                f"[TUR2 {idx}/{len(skipped_docs)}] MANUEL İŞLEME AYRILDI ({dt:.1f}s): "
                f"{doc['label']} -> {', '.join(issues)}",
                flush=True,
            )
            continue

        recovered.append(data)
        print(format_slip_summary("TUR2", idx, len(skipped_docs), dt, data), flush=True)

    return recovered, manual_docs


def export_outputs(items: list[dict], manual_docs: list[dict], cfg: dict, args: argparse.Namespace) -> None:
    """Validate duplicates, save sidecar JSON, build balanced DataFrame, and write Luca .xlsx."""
    if manual_docs:
        print("\n=== MANUEL İŞLEM GEREKLİ (Excel'e dahil edilmedi) ===")
        for md in manual_docs:
            print(f"  * {md['file']}: {md['reason']}")

    if not items:
        raise SystemExit("Excel'e yazılacak doğrulanmış belge bulunamadı.")

    dups = check_duplicates(items)
    if dups:
        print("\nUYARI - Olası mükerrer fişler:")
        for a, b in dups:
            print(f"  * {a} <-> {b}")
        if not args.allow_duplicates:
            raise SystemExit("Mükerrer şüphesi nedeniyle durduruldu. Devam etmek için --allow-duplicates kullanın.")

    out = Path(args.output).expanduser().resolve()
    json_out = Path(args.save_json).expanduser().resolve() if args.save_json else out.with_suffix(".json")
    payload_out = {"items": items, "manual_required": manual_docs} if manual_docs else items
    json_out.write_text(json.dumps(payload_out, ensure_ascii=False, indent=2), encoding="utf-8")

    fis_no, fis_date = resolve_period_dates(items, args.fis_no, args.date)
    df = build_df(build_luca_rows(items, cfg), fis_no, fis_date, cfg)
    write_xlsx(df, out)

    borc = sum((dec(x) for x in df["Borç"].dropna()), Decimal("0.00"))
    alacak = sum((dec(x) for x in df["Alacak"].dropna()), Decimal("0.00"))
    print(f"\nOK   {out}")
    print(f"JSON {json_out}")
    print(
        f"Firma={cfg['firma_adi']}  Fiş No={fis_no}  Tarih={fis_date}  Dahil={len(items)}  "
        f"Manuel={len(manual_docs)}  Borç={borc:,.2f}  Alacak={alacak:,.2f}  Denge=EVET"
    )


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="İki turlu GPU-only POS/ÖKC -> Luca Masraf Beyanı (.xlsx) aracı (v1.7).")
    p.add_argument("inputs", nargs="*", help="PDF/görsel dosyaları, klasör veya .zip arşivi")
    p.add_argument("-o", "--output", default="fis_ozet_masraf_beyani.xlsx", help="Çıktı Excel yolu")
    p.add_argument("--config", help="Firma hesap planı JSON dosyası (çoklu şirket için)")
    p.add_argument("--init-config", metavar="PATH", help="Örnek firma hesap planı JSON dosyası oluştur ve çık")
    p.add_argument("--from-json", help="Kaydedilmiş JSON dosyasından doğrudan xlsx üret")
    p.add_argument("--save-json", help="Çıkarılan fiş detay JSON dosya yolu")
    p.add_argument("--r1-model", default=ROUND1_MODEL, help=f"Tur 1 GPU LLM (varsayılan: {ROUND1_MODEL})")
    p.add_argument(
        "--r2-model",
        default=ROUND2_VISION_MODEL,
        help=f"Tur 2 GPU Vision LLM (varsayılan: {ROUND2_VISION_MODEL})",
    )
    p.add_argument("--ollama-url", default=OLLAMA_CHAT_URL, help="Ollama API adresi")
    p.add_argument("--ocr-limit", type=int, default=1100, help="Tur 1 OCR max kenar piksel (varsayılan: 1100)")
    p.add_argument(
        "--ocr-timeout",
        type=float,
        default=3.5,
        help="Tur 1 GPU OCR belge zaman aşımı sn (varsayılan: 3.5)",
    )
    p.add_argument("--r1-llm-timeout", type=float, default=20.0, help="Tur 1 LLM zaman aşımı sn (varsayılan: 20)")
    p.add_argument("--r2-timeout", type=float, default=45.0, help="Tur 2 Vision belge zaman aşımı sn (varsayılan: 45)")
    p.add_argument(
        "--max-low-conf-ratio",
        type=float,
        default=0.12,
        help="Düşük güven kutu oranı eşiği (varsayılan: 0.12)",
    )
    p.add_argument("--min-avg-conf", type=float, default=0.93, help="Minimum ortalama OCR güveni (varsayılan: 0.93)")
    p.add_argument("--round2", choices=["ask", "auto", "skip"], default="ask", help="Atlananlar için Tur 2 davranışı")
    p.add_argument("--include-flagged", action="store_true", help="Tur 2'de doğrulama geçemeyenleri de Excel'e yaz")
    p.add_argument("--fis-no", help="Örn: 2026/12/0001")
    p.add_argument("--date", help="Fiş/Evrak tarihi GG.AA.YYYY")
    p.add_argument("--allow-duplicates", action="store_true", help="Mükerrer uyarısında durmadan devam et")
    p.add_argument("--ocr-worker", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if not args.ocr_worker and not args.init_config and not args.from_json and not args.inputs:
        p.error("En az bir girdi (PDF, görsel, klasör veya .zip) ya da --from-json belirtin.")
    return args


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if args.ocr_worker:
        return run_ocr_worker(args.ocr_limit)

    if args.init_config:
        target = Path(args.init_config).expanduser().resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"OK  Örnek şirket yapılandırması oluşturuldu: {target}")
        return 0

    cfg = load_config(args.config)
    ocr_prompt, vision_bottom_prompt, schema = build_prompt_and_schema(cfg)
    valid_rates = {int(r) for r in cfg["kdv_hesaplari"]}
    manual_docs: list[dict] = []

    if args.from_json:
        loaded = json.loads(Path(args.from_json).expanduser().read_text(encoding="utf-8"))
        items = loaded["items"] if isinstance(loaded, dict) and "items" in loaded else loaded
    else:
        input_paths = [Path(x).expanduser().resolve() for x in args.inputs]
        with tempfile.TemporaryDirectory(prefix="fis_luca_") as tmp:
            work_dir = Path(tmp)
            docs = collect_documents(input_paths, work_dir, dpi=80)
            t_r1 = time.perf_counter()
            print(
                f"Firma: {cfg['firma_adi']} | {len(docs)} belge | [TUR 1: GPU PP-OCRv6 -> {args.r1_model}]",
                flush=True,
            )

            ocr_passed, skipped_ocr = run_round1_ocr_stage(
                docs,
                Path(__file__).resolve(),
                args.ocr_limit,
                args.ocr_timeout,
                args.min_avg_conf,
                args.max_low_conf_ratio,
            )
            items, skipped_llm = run_round1_llm_stage(ocr_passed, ocr_prompt, schema, valid_rates, args)
            skipped_docs = skipped_ocr + skipped_llm
            print(
                f"\nTur 1 tamamlandı: {len(items)}/{len(docs)} belge OK ({time.perf_counter() - t_r1:.1f}s).",
                flush=True,
            )

            if skipped_docs:
                print("\n=== DÜŞÜK KALİTE / ATLANAN BELGELER (Personel Uyarı Listesi) ===")
                for doc, reason in skipped_docs:
                    print(f"  ! {doc['label']}: {reason}")
                if should_run_round2(skipped_docs, args):
                    recovered, manual_docs = run_round2_vision_stage(
                        skipped_docs, work_dir, vision_bottom_prompt, schema, valid_rates, args
                    )
                    items.extend(recovered)
                else:
                    manual_docs = [{"file": doc["label"], "reason": reason} for doc, reason in skipped_docs]

    export_outputs(items, manual_docs, cfg, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
