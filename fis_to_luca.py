#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12,<3.14"
# dependencies = [
#     "paddleocr>=3.0",
#     "paddlepaddle-gpu==3.3.1",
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
fis_to_luca.py — Luca "Fiş Aktarım Şablon" Özet Masraf Beyanı Üretici (v1.8)

İki turlu (2-round) GPU-first triyaj mimarisi:
  Tur 1: pypdfium2 -> OCR (CUDA varsa PP-OCRv6, yoksa Ollama OCR/glm-ocr veya doğrudan Vision) ->
         VRAM serbest -> Ollama (kurulu modeller arasından otomatik seçim).
         Yavaş/düşük kaliteli belgeler kesilip atlanır (personel uyarı listesi).
  Tur 2: Kullanıcı onayıyla atlanan belgeler yüksek çözünürlüklü kırpım (OCR metni yoksa tüm fiş)
         ile kurulu en uygun Vision LLM'e verilir; başarısız/yavaş olursa manuel listeye ayrılır.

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
import math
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
import zlib
from collections import defaultdict, deque
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

os.environ.setdefault("PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK", "True")

import openpyxl
import pypdfium2 as pdfium
import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageOps

OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
ROUND1_MODEL = "gemma4:e4b"
ROUND2_VISION_MODEL = "qwen3.5-9b-uncensored:latest"
OLLAMA_OCR_DEFAULT_MODEL = "glm-ocr"
OLLAMA_OCR_PROMPT = "Text Recognition:"
DEFAULT_NUM_CTX = 8192
DEFAULT_KEEP_ALIVE = "10m"
MODEL_RANKING_PATH = Path.home() / ".config" / "fis2luca" / "model_ranking.json"
BENCHMARK_OCR_TEXT = (
    "YATIK DONER LTD\n"
    "TARIH: 04.12.2026 | FIS NO: 0025\n"
    "TAVUK DONER | %10 | *300,00\n"
    "AYRAN | %10 | *51,00\n"
    "TOPKDV | *31,91\n"
    "TOPLAM | *351,00\n"
    "EKU NO: 0003 | Z NO: 0120"
)
BENCHMARK_EXPECTED_GROSS = Decimal("351.00")
BENCHMARK_EXPECTED_KDV = Decimal("31.91")
OCR_ENGINE_CHOICES = ("auto", "paddle", "ollama-ocr", "vision")
SMALL_VRAM_CUTOFF_GB = 10.0
UNIFIED_RAM_OS_RESERVE_GB = 10.0
ROUND1_MODEL_PREFERENCES_LARGE = (
    "gemma4:12b",
    "qwen3:30b-a3b-instruct-ud-q3kxl",
    "qwen3:30b-a3b",
    "gemma4:26b",
    "qwen3.5:9b",
    "gemma4:e4b",
    "qwen2.5:7b",
    "gpt-oss:20b",
)
ROUND1_MODEL_PREFERENCES_SMALL = (
    "gemma4:e4b",
    "qwen2.5:7b",
    "qwen3.5:9b",
    "gemma4:12b",
)
ROUND2_VISION_PREFERENCES = (
    "gemma4:12b",
    "gemma4:26b",
    "qwen3.5:9b",
    "qwen3.5-9b-uncensored:latest",
    "gemma4:e4b",
    "qwen3-vl:8b",
)
OLLAMA_OCR_PREFERENCES = ("glm-ocr", "glm-ocr:latest")
_HTTP_SESSION: requests.Session | None = None


def _get_http_session() -> requests.Session:
    """Reuse a persistent requests.Session for HTTP keep-alive against local Ollama."""
    global _HTTP_SESSION
    if _HTTP_SESSION is None:
        _HTTP_SESSION = requests.Session()
    return _HTTP_SESSION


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
            "ipucu": (
                "İş makinesi bakım, yedek parça, onarım, tamir, anahtar, kilit, hırdavat, nalbur "
                "ve teknik malzeme giderleri (gıda dışı bakım/onarım)"
            ),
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
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_TOTAL_BYTES = 512 * 1024 * 1024
MAX_TOTAL_ZIPS = 100
SUMMARY_KEYWORDS = ("toplam", "topkd", "topkdv", "topknv", "genel top", "kdv tutar", "matrah")
TABLE_KEYWORDS = ("matrah", "kdv tutar", "kdv %")
OCR_RATE_MAP: dict[str, int] = {
    "01": 1,
    "1": 1,
    "10": 10,
    "20": 20,
    "801": 1,
    "901": 1,
    "201": 1,
    "x01": 1,
    "81": 1,
    "91": 1,
    "810": 10,
    "910": 10,
    "x10": 10,
    "210": 10,
    "820": 20,
    "920": 20,
    "220": 20,
    "x20": 20,
}


def dec(v: object) -> Decimal:
    """Round any finite numeric input to 2 decimal places using HALF_UP."""
    if isinstance(v, bool) or v is None:
        raise ValueError(f"Geçersiz parasal değer: {v!r}")
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Geçersiz parasal değer: {v!r}") from exc
    if not d.is_finite():
        raise ValueError(f"Sonlu olmayan parasal değer: {v!r}")
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _safe_dec(v: object) -> Decimal | None:
    """Parse finite numeric input into quantized Decimal, returning None if invalid."""
    if v is None or isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v))
        if not d.is_finite():
            return None
        return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return None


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


def detect_okc_text(ocr_text: str) -> bool:
    """Return True when OCR text contains classic ÖKC/POS register markers (EKÜ NO / Z NO)."""
    norm = normalize_ascii(ocr_text)
    return bool(re.search(r"\b(?:ek[uü]+|fku)\s*no\b|\bz\s*no\b", norm))


def _validate_config(cfg: dict) -> None:
    """Validate required company configuration keys and non-empty account tables."""
    karsi = cfg.get("karsi_hesap")
    if not isinstance(karsi, str) or not karsi.strip():
        raise SystemExit("Yapılandırma hatası: 'karsi_hesap' boş olamaz.")

    cats = cfg.get("kategoriler")
    if not isinstance(cats, dict) or not cats:
        raise SystemExit("Yapılandırma hatası: 'kategoriler' boş olmayan bir nesne olmalıdır.")
    for key, info in cats.items():
        if not isinstance(info, dict) or not str(info.get("hesap", "")).strip() or not info.get("aciklama"):
            raise SystemExit(f"Yapılandırma hatası: kategori '{key}' için 'hesap' ve 'aciklama' zorunludur.")

    kdv_cfg = cfg.get("kdv_hesaplari")
    if not isinstance(kdv_cfg, dict) or not kdv_cfg:
        raise SystemExit("Yapılandırma hatası: 'kdv_hesaplari' boş olmayan bir nesne olmalıdır.")
    for r_key, info in kdv_cfg.items():
        try:
            int(r_key)
        except ValueError as exc:
            raise SystemExit(f"Yapılandırma hatası: geçersiz KDV oranı anahtarı '{r_key}'.") from exc
        if not isinstance(info, dict) or not str(info.get("hesap", "")).strip() or not info.get("aciklama"):
            raise SystemExit(f"Yapılandırma hatası: KDV %{r_key} için 'hesap' ve 'aciklama' zorunludur.")


def load_config(config_path: str | None) -> dict:
    """Load company account configuration merged on top of DEFAULT_CONFIG."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not config_path:
        return cfg
    user_cfg = json.loads(Path(config_path).expanduser().read_text(encoding="utf-8"))
    if not isinstance(user_cfg, dict):
        raise SystemExit("Yapılandırma hatası: JSON kökü bir nesne olmalıdır.")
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
        if not isinstance(user_cfg["kdv_hesaplari"], dict):
            raise SystemExit("Yapılandırma hatası: 'kdv_hesaplari' bir nesne olmalıdır.")
        cfg["kdv_hesaplari"] = {str(k): v for k, v in user_cfg["kdv_hesaplari"].items()}
    _validate_config(cfg)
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
        "Satırlarda `|` sütun ayracıdır, `[?0.xx]` ise düşük OCR güven skorudur.\n"
        + common
        + "7. ÖKC fişlerinde OCR bazen '%' işaretini '8', '9', 'x' veya '2' okuyabilir "
        "(örn. 801/901/201 -> %01, 81/91 -> %1, 810/910/x10 -> %10, 820/920 -> %20).\n"
        "   KDV özet tablosu yoksa her ürün satırının tutarını ve oranını kdv_breakdown içine yaz "
        "(örn. 100 TL %1 ve 140 TL %10).\n"
        "\nOCR METNİ:\n"
    )

    vision_bottom_prompt = (
        "Aşağıdaki görsel fişin/faturanın alt bölümünün (KDV özet tablosu veya ürün satırları + "
        "TOPKDV/TOPLAM) yakın çekimidir.\n"
        "Üst bilgi (işletme, tarih, belge no, kategori, e-arşiv) Tur 1 OCR metninden aşağıda verilmiştir.\n\n"
        "Alt KDV özet tablosunu veya ürün satırlarındaki KDV oranlarını (%01, %10, %20) ve "
        "GENEL TOPLAM / TOPKDV / TOPKNV satırlarını dikkatle okuyarak geçerli JSON döndür:\n"
        "- KDV özet tablosu varsa sütunlar genellikle: KDV Oranı | MATRAH | KDV TUTAR | TUTAR şeklindedir.\n"
        "- KDV özet tablosu yoksa ürün satırlarındaki oranları (%01, %10, %20) ve tutarları kdv_breakdown'a yaz.\n"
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


def _find_summary_y_range(
    kdv_ys: list[tuple[float, float]],
    rate_ys: list[tuple[float, float]] | None = None,
    has_table: bool = False,
) -> list[float]:
    if not kdv_ys:
        return [0.40, 0.90]
    y_min = max(0.25, min(a for a, _ in kdv_ys) - 0.04)
    y_max = min(0.95, max(b for _, b in kdv_ys) + 0.05)
    if not has_table:
        y_min = min(y_min, max(0.25, min(a for a, _ in rate_ys) - 0.03)) if rate_ys else max(0.25, y_min - 0.25)
    if y_max - y_min < 0.14:
        y_min = max(0.25, y_min - 0.05)
        y_max = min(0.95, y_max + 0.05)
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
            "summary_y_range": [0.40, 0.90],
        }

    items = []
    low_count = 0
    kdv_ys: list[tuple[float, float]] = []
    rate_ys: list[tuple[float, float]] = []
    has_table = False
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
        if 0.25 <= y_rel <= 0.90:
            if any(kw in up for kw in TABLE_KEYWORDS) or re.search(r"kdv\s*%", up):
                has_table = True
                kdv_ys.append((y1 / h_ref, y2 / h_ref))
            elif any(kw in up for kw in SUMMARY_KEYWORDS):
                kdv_ys.append((y1 / h_ref, y2 / h_ref))
            elif re.match(r"^(?:%\s*0?(?:1|10|20)|[892x](?:01|10|20)|[89]1)\b", up):
                rate_ys.append((y1 / h_ref, y2 / h_ref))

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
        "summary_y_range": _find_summary_y_range(kdv_ys, rate_ys, has_table),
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
        err_lines: deque[str] = deque(maxlen=30)

        def read_out() -> None:
            assert self.proc and self.proc.stdout
            for ln in self.proc.stdout:
                self.line_queue.put(ln)
            self.line_queue.put(None)

        def read_err() -> None:
            assert self.proc and self.proc.stderr
            for ln in self.proc.stderr:
                err_lines.append(ln.rstrip())

        threading.Thread(target=read_out, daemon=True).start()
        threading.Thread(target=read_err, daemon=True).start()

        while True:
            try:
                msg = self.line_queue.get(timeout=90)
            except queue.Empty as exc:
                raise SystemExit("GPU PaddleOCR worker başlatılamadı (zaman aşımı).") from exc
            if msg is None:
                raise SystemExit("GPU PaddleOCR worker sonlandı:\n" + "\n".join(list(err_lines)[-10:]))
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


def _compute_pdf_scale(
    pw: float,
    ph: float,
    dpi: int,
    min_width: int | None = None,
    max_width: int | None = None,
    max_dpi: int | None = None,
    max_pixels: int = 25_000_000,
) -> float:
    """Compute safe PDF render scale respecting width targets and pixel ceiling."""
    scale = dpi / 72.0
    if min_width and pw > 0:
        scale = max(scale, min_width / pw)
    if max_dpi:
        scale = min(scale, max_dpi / 72.0)
    if max_width and pw > 0:
        scale = min(scale, max_width / pw)
    est_pixels = (pw * scale) * (ph * scale)
    if est_pixels > max_pixels and pw > 0 and ph > 0:
        scale = min(scale, math.sqrt(max_pixels / (pw * ph)))
    return max(scale, 0.1)


def render_pdf_to_pngs(
    pdf_path: Path,
    out_dir: Path,
    dpi: int,
    page_index: int | None = None,
    *,
    min_width: int | None = None,
    max_width: int | None = None,
    max_dpi: int | None = None,
    max_pixels: int = 25_000_000,
) -> list[Path]:
    """Render PDF pages sequentially to PNG via pypdfium2 (no Poppler needed)."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rendered: list[Path] = []
    doc = pdfium.PdfDocument(str(pdf_path))
    try:
        indices = [page_index] if page_index is not None else range(len(doc))
        for idx in indices:
            page = doc[idx]
            try:
                pw, ph = page.get_size()
                scale = _compute_pdf_scale(
                    pw, ph, dpi, min_width=min_width, max_width=max_width, max_dpi=max_dpi, max_pixels=max_pixels
                )
                pil_img = page.render(scale=scale).to_pil()
                out_path = out_dir / f"{pdf_path.stem}-{idx + 1}.png"
                pil_img.save(out_path, format="PNG")
                rendered.append(out_path)
            finally:
                page.close()
    finally:
        doc.close()
    return rendered


def _safe_extract_zip(target: Path, unzip_dir: Path) -> bool:
    """Safely extract zip contents with symlink rejection, path checks, and real-byte limits."""
    root = unzip_dir.resolve()
    total_bytes = 0
    count = 0
    try:
        with zipfile.ZipFile(target) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    continue
                rel = Path(info.filename)
                if rel.is_absolute() or ".." in rel.parts:
                    continue
                if "__MACOSX" in rel.parts or rel.name.startswith("._"):
                    continue
                if info.file_size < 0:
                    continue
                count += 1
                if count > MAX_ZIP_ENTRIES or info.file_size > MAX_ZIP_TOTAL_BYTES:
                    print(f"UYARI: Arşiv güvenlik sınırını aştı, atlandı: {target.name}", file=sys.stderr)
                    return False
                dest = (root / rel).resolve()
                if not dest.is_relative_to(root):
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, dest.open("wb") as out:
                    while chunk := src.read(65536):
                        total_bytes += len(chunk)
                        if total_bytes > MAX_ZIP_TOTAL_BYTES:
                            out.close()
                            with contextlib.suppress(OSError):
                                dest.unlink()
                            print(f"UYARI: Arşiv güvenlik sınırını aştı, atlandı: {target.name}", file=sys.stderr)
                            return False
                        out.write(chunk)
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, OSError) as exc:
        print(f"UYARI: Arşiv açılamadı ({target.name}: {type(exc).__name__}), atlandı.", file=sys.stderr)
        return False
    return True


def _is_junk_path(path: Path) -> bool:
    return "__MACOSX" in path.parts or path.name.startswith("._")


def _expand_input_files(inputs: list[Path], work_dir: Path, max_zip_depth: int = 1) -> list[Path]:
    """Collect files from directories, regular files, and nested zip archives up to max_zip_depth."""
    raw_files: list[Path] = []
    zip_counter = 0

    def walk_path(target: Path, zip_depth: int) -> None:
        nonlocal zip_counter
        if _is_junk_path(target):
            return
        if target.is_dir():
            for child in sorted(target.rglob("*")):
                if not child.is_file() or _is_junk_path(child):
                    continue
                if child.suffix.lower() == ".zip":
                    walk_path(child, zip_depth)
                else:
                    raw_files.append(child)
        elif target.suffix.lower() == ".zip":
            if zip_depth > max_zip_depth:
                return
            if zip_counter >= MAX_TOTAL_ZIPS:
                print(
                    f"UYARI: Maksimum arşiv sayısına ({MAX_TOTAL_ZIPS}) ulaşıldı, atlandı: {target.name}",
                    file=sys.stderr,
                )
                return
            zip_counter += 1
            unzip_dir = work_dir / f"unzip_{zip_counter}"
            unzip_dir.mkdir(parents=True, exist_ok=True)
            if _safe_extract_zip(target, unzip_dir):
                walk_path(unzip_dir, zip_depth + 1)
        elif target.is_file():
            raw_files.append(target)
        else:
            raise SystemExit(f"Girdi bulunamadı: {target}")

    for inp in inputs:
        walk_path(inp, 0)
    return raw_files


def collect_documents(inputs: list[Path], work_dir: Path, dpi: int) -> list[dict]:
    """Expand nested folders, 1-level nested zips, PDFs, and images into document descriptors."""
    raw_files = _expand_input_files(inputs, work_dir, max_zip_depth=1)

    rendered_dir = work_dir / f"rendered_{dpi}"
    docs: list[dict] = []
    for idx, f in enumerate(raw_files):
        ext = f.suffix.lower()
        if ext == ".pdf":
            sub_dir = rendered_dir / f"doc_{idx}"
            pages = render_pdf_to_pngs(f, sub_dir, dpi=dpi, min_width=1100, max_dpi=220)
            for pg_idx, pg in enumerate(pages):
                label = f.name if len(pages) == 1 else f"{f.name}#{pg_idx + 1}"
                docs.append({"label": label, "source_file": f, "page_index": pg_idx, "img_r1": pg})
        elif ext in IMAGE_EXTS:
            docs.append({"label": f.name, "source_file": f, "page_index": 0, "img_r1": f})

    if not docs:
        raise SystemExit("İşlenecek PDF veya görsel bulunamadı.")
    return docs


def render_hires_for_doc(doc: dict, work_dir: Path, dpi: int = 300) -> Path:
    """Render a single PDF page at capped high resolution for Round 2 Vision, or return image directly."""
    src: Path = doc["source_file"]
    if src.suffix.lower() != ".pdf":
        return src
    hires_dir = work_dir / f"hires_{dpi}_{doc.get('page_index', 0)}"
    pages = render_pdf_to_pngs(src, hires_dir, dpi=dpi, page_index=doc.get("page_index", 0), max_width=1600)
    return pages[0]


def crop_summary_b64(
    img_path: Path,
    y_range: list[float] | None = None,
    max_w: int = 1200,
    enhance: bool = False,
) -> str:
    """Crop KDV summary / item region and optionally enhance contrast for faded thermal print."""
    with Image.open(img_path) as im:
        im = im.convert("RGB")
        w, h = im.size
        if h > w * 1.8 and y_range and len(y_range) == 2:
            y0 = max(0, int(h * y_range[0]))
            y1 = min(h, int(h * y_range[1]))
            if y1 - y0 >= int(h * 0.12):
                im = im.crop((0, y0, w, y1))
        if enhance:
            im = ImageEnhance.Contrast(ImageOps.autocontrast(im, cutoff=1)).enhance(1.25)
        cw, ch = im.size
        if cw > max_w:
            im = im.resize((max_w, int(ch * max_w / cw)), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=92)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def _ollama_base_url(chat_url: str) -> str:
    """Derive Ollama server root URL from a chat endpoint URL."""
    base = chat_url.rstrip("/")
    idx = base.find("/api/")
    return base[:idx] if idx != -1 else base


def _match_installed_model(preferred: str, installed: list[str]) -> str | None:
    """Match a preferred model name against installed tags (allowing optional :latest)."""
    if preferred in installed:
        return preferred
    if ":" not in preferred:
        candidate = f"{preferred}:latest"
        if candidate in installed:
            return candidate
    elif preferred.endswith(":latest"):
        bare = preferred.removesuffix(":latest")
        if bare in installed:
            return bare
    return None


def _pick_from_preferences(preferences: tuple[str, ...], installed: list[str]) -> str | None:
    for pref in preferences:
        matched = _match_installed_model(pref, installed)
        if matched is not None:
            return matched
    return None


def _is_ocr_model_name(name: str) -> bool:
    return "ocr" in name.lower()


def _is_embed_model_name(name: str) -> bool:
    low = name.lower()
    return "embed" in low or "bge-" in low or "nomic" in low


def _read_ttm_gtt_limit_bytes(
    ttm_pages_limit_path: Path = Path("/sys/module/ttm/parameters/pages_limit"),
) -> int | None:
    """Return kernel TTM GTT limit in bytes when exposed on Linux."""
    if not ttm_pages_limit_path.is_file():
        return None
    with contextlib.suppress(OSError, ValueError):
        pages = int(ttm_pages_limit_path.read_text(encoding="utf-8").strip())
        if pages > 0:
            page_size = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
            return pages * int(page_size)
    return None


def _read_amd_sysfs_memory_gb(
    drm_root: Path = Path("/sys/class/drm"),
    ttm_pages_limit_path: Path = Path("/sys/module/ttm/parameters/pages_limit"),
) -> float | None:
    """Sum VRAM and effective GTT (capped by ttm.pages_limit) across AMD DRM devices."""
    if not drm_root.exists():
        return None
    ttm_limit = _read_ttm_gtt_limit_bytes(ttm_pages_limit_path)
    best = 0
    for card in drm_root.glob("card*/device"):
        vram = _read_sysfs_int(card / "mem_info_vram_total")
        gtt = _read_sysfs_int(card / "mem_info_gtt_total")
        if ttm_limit is not None and gtt > ttm_limit:
            gtt = ttm_limit
        if vram + gtt > best:
            best = vram + gtt
    return round(best / (1024**3), 2) if best > 0 else None


def _read_sysfs_int(path: Path) -> int:
    if not path.is_file():
        return 0
    with contextlib.suppress(OSError, ValueError):
        return max(0, int(path.read_text(encoding="utf-8").strip()))
    return 0


def _read_nvidia_memory_gb() -> float | None:
    with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError):
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            text=True,
            timeout=5,
            stderr=subprocess.DEVNULL,
        )
        vals = [int(ln.strip()) for ln in out.splitlines() if ln.strip().isdigit()]
        if vals:
            return round(max(vals) / 1024.0, 2)
    return None


def detect_system_ram_gb() -> float | None:
    """Read Linux MemTotal (GiB) from /proc/meminfo for unified-RAM safety headroom."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return None
    with contextlib.suppress(OSError, ValueError):
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                kb = int(line.split()[1])
                return round(kb / (1024 * 1024), 2)
    return None


def detect_safe_model_max_gb() -> float | None:
    """Return safe max model size (GiB) on unified-RAM/iGPU systems so OS/desktop never OOMs."""
    if _read_nvidia_memory_gb() is not None:
        return None
    sys_ram = detect_system_ram_gb()
    if sys_ram is None:
        return None
    return max(4.0, round(sys_ram - UNIFIED_RAM_OS_RESERVE_GB, 1))


def _filter_safe_models(models_meta: list[dict], max_gb: float | None) -> tuple[list[str], list[str]]:
    """Split models into (safe_names, skipped_oversized_names) according to max_gb."""
    all_names = [str(m["name"]) for m in models_meta]
    if max_gb is None:
        return all_names, []
    safe: list[str] = []
    skipped: list[str] = []
    for m in models_meta:
        name = str(m["name"])
        raw_size = m.get("size")
        size_gb = (float(raw_size) / (1024**3)) if isinstance(raw_size, (int, float)) and raw_size > 0 else 0.0
        if size_gb > max_gb:
            skipped.append(name)
        else:
            safe.append(name)
    return (safe, skipped) if safe else (all_names, [])


def detect_local_gpu_memory_gb() -> float | None:
    """Detect available GPU memory (GiB) via NVIDIA SMI or Linux AMDGPU sysfs."""
    nv = _read_nvidia_memory_gb()
    if nv is not None:
        return nv
    return _read_amd_sysfs_memory_gb()


def is_paddle_cuda_available() -> bool:
    """Return True only when paddlepaddle-gpu with at least one CUDA device is importable."""
    try:
        import paddle

        return bool(paddle.device.is_compiled_with_cuda() and paddle.device.cuda.device_count() > 0)
    except Exception:
        return False


def list_ollama_models(chat_url: str, timeout: float = 5.0) -> list[dict]:
    """Query Ollama /api/tags and return installed model descriptors."""
    url = f"{_ollama_base_url(chat_url)}/api/tags"
    try:
        resp = _get_http_session().get(url, timeout=timeout)
        resp.raise_for_status()
        models = resp.json().get("models") or []
        return [m for m in models if isinstance(m, dict) and m.get("name")]
    except Exception:
        return []


def list_loaded_ollama_models(chat_url: str, timeout: float = 5.0) -> list[str]:
    """Query Ollama /api/ps and return names of models currently resident in memory."""
    url = f"{_ollama_base_url(chat_url)}/api/ps"
    try:
        resp = _get_http_session().get(url, timeout=timeout)
        resp.raise_for_status()
        models = resp.json().get("models") or []
        return [str(m["name"]) for m in models if isinstance(m, dict) and m.get("name")]
    except Exception:
        return []


def get_ollama_model_capabilities(model: str, chat_url: str, timeout: float = 5.0) -> set[str]:
    """Query Ollama /api/show for a model's declared capabilities (e.g. vision, tools)."""
    url = f"{_ollama_base_url(chat_url)}/api/show"
    try:
        resp = _get_http_session().post(url, json={"model": model}, timeout=timeout)
        resp.raise_for_status()
        caps = resp.json().get("capabilities") or []
        return {str(c).lower() for c in caps}
    except Exception:
        return set()


def _model_supports_vision(name: str, chat_url: str, cap_cache: dict[str, set[str]]) -> bool:
    if name not in cap_cache:
        cap_cache[name] = get_ollama_model_capabilities(name, chat_url)
    caps = cap_cache[name]
    if caps:
        return "vision" in caps
    low = name.lower()
    return any(tok in low for tok in ("-vl", "vision", "gemma4", "qwen3.5"))


def _resolve_r1_model(
    requested: str,
    installed: list[str],
    gpu_mem_gb: float | None,
) -> str:
    if requested != "auto":
        return requested
    prefs = (
        ROUND1_MODEL_PREFERENCES_SMALL
        if (gpu_mem_gb is not None and gpu_mem_gb < SMALL_VRAM_CUTOFF_GB)
        else ROUND1_MODEL_PREFERENCES_LARGE
    )
    picked = _pick_from_preferences(prefs, installed)
    if picked is not None:
        return picked
    for name in installed:
        if not _is_ocr_model_name(name) and not _is_embed_model_name(name):
            return name
    return ROUND1_MODEL


def _resolve_r2_model(
    requested: str,
    installed: list[str],
    chat_url: str,
    cap_cache: dict[str, set[str]],
) -> str:
    if requested != "auto":
        return requested
    for pref in ROUND2_VISION_PREFERENCES:
        matched = _match_installed_model(pref, installed)
        if matched is not None and _model_supports_vision(matched, chat_url, cap_cache):
            return matched
    for name in installed:
        if _is_ocr_model_name(name) or _is_embed_model_name(name):
            continue
        if _model_supports_vision(name, chat_url, cap_cache):
            return name
    return ROUND2_VISION_MODEL


def _resolve_ocr_backend(
    requested_engine: str,
    requested_ocr_model: str,
    installed: list[str],
) -> tuple[str, str]:
    ocr_model = requested_ocr_model
    if ocr_model == "auto":
        matched = _pick_from_preferences(OLLAMA_OCR_PREFERENCES, installed)
        if matched is None:
            matched = next((n for n in installed if _is_ocr_model_name(n)), None)
        ocr_model = matched or OLLAMA_OCR_DEFAULT_MODEL

    if requested_engine != "auto":
        return requested_engine, ocr_model
    if is_paddle_cuda_available():
        return "paddle", ocr_model
    if _match_installed_model(ocr_model, installed) is not None:
        return "ollama-ocr", ocr_model
    return "vision", ocr_model


def load_model_ranking(path: Path) -> dict | None:
    """Load saved per-PC benchmark ranking JSON if present and valid."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def save_model_ranking(ranking: dict, path: Path) -> None:
    """Persist per-PC benchmark ranking JSON atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp", delete=False
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(json.dumps(ranking, ensure_ascii=False, indent=2) + "\n")
        tmp_path.replace(path)
    except Exception:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise


def _pick_from_ranking(
    ranking: dict | None,
    key: str,
    installed: list[str],
) -> str | None:
    if not ranking:
        return None
    sel = ranking.get("selected")
    if not isinstance(sel, dict):
        return None
    name = sel.get(key)
    if not isinstance(name, str) or not name:
        return None
    return _match_installed_model(name, installed)


def _rank_benchmark_entries(entries: list[dict]) -> list[dict]:
    """Sort benchmark entries with passing runs first, then fastest elapsed seconds."""
    return sorted(entries, key=lambda e: (not bool(e.get("passed")), float(e.get("sec", 9999.0))))


def _make_benchmark_receipt_b64() -> str:
    """Render a small synthetic Turkish receipt PNG for offline, zero-PII benchmarking."""
    im = Image.new("RGB", (600, 320), "white")
    draw = ImageDraw.Draw(im)
    y = 24
    for ln in BENCHMARK_OCR_TEXT.splitlines():
        draw.text((24, y), ln, fill="black")
        y += 40
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _score_benchmark_slip(data: dict, valid_rates: set[int]) -> tuple[bool, list[str]]:
    issues = finalize_slip(data, BENCHMARK_OCR_TEXT, valid_rates)
    gross = _safe_dec(data.get("gross_total"))
    kdv = _safe_dec(data.get("kdv_total"))
    if gross != BENCHMARK_EXPECTED_GROSS or kdv != BENCHMARK_EXPECTED_KDV:
        issues.append(f"tutar_uyusmaz:{gross}/{kdv}")
    return (not issues), issues


def _bench_single_r1(
    model: str,
    ocr_prompt: str,
    schema: dict,
    valid_rates: set[int],
    chat_url: str,
    timeout: float,
) -> dict:
    t0 = time.perf_counter()
    try:
        data = call_ollama(model, ocr_prompt + BENCHMARK_OCR_TEXT, False, chat_url, timeout, schema)
        dt = round(time.perf_counter() - t0, 2)
        passed, issues = _score_benchmark_slip(data, valid_rates)
        return {"model": model, "passed": passed, "sec": dt, "issues": issues}
    except Exception as exc:
        dt = round(time.perf_counter() - t0, 2)
        return {"model": model, "passed": False, "sec": dt, "issues": [type(exc).__name__]}
    finally:
        unload_ollama_model(model, chat_url)


def _bench_single_vision(
    model: str,
    img_b64: str,
    vision_prompt: str,
    schema: dict,
    valid_rates: set[int],
    chat_url: str,
    timeout: float,
) -> dict:
    full_prompt = (
        f"{vision_prompt}\n\n"
        "NOT: Tur 1 OCR metni yok; görselde tüm fiş görünmektedir. "
        "İşletme adı, tarih, fiş/belge no, kategori ve e-arşiv bilgisini de doğrudan görselden oku."
    )
    t0 = time.perf_counter()
    try:
        data = call_ollama(model, full_prompt, False, chat_url, timeout, schema, image_b64=img_b64)
        dt = round(time.perf_counter() - t0, 2)
        passed, issues = _score_benchmark_slip(data, valid_rates)
        return {"model": model, "passed": passed, "sec": dt, "issues": issues}
    except Exception as exc:
        dt = round(time.perf_counter() - t0, 2)
        return {"model": model, "passed": False, "sec": dt, "issues": [type(exc).__name__]}
    finally:
        unload_ollama_model(model, chat_url)


def _bench_single_ocr(model: str, img_b64: str, chat_url: str, timeout: float) -> dict:
    t0 = time.perf_counter()
    try:
        text = call_ollama_ocr(model, img_b64, chat_url, timeout)
        dt = round(time.perf_counter() - t0, 2)
        passed = ("351" in text) and ("31" in text)
        issues = [] if passed else ["beklenen_tutar_bulunamadi"]
        return {"model": model, "passed": passed, "sec": dt, "issues": issues}
    except Exception as exc:
        dt = round(time.perf_counter() - t0, 2)
        return {"model": model, "passed": False, "sec": dt, "issues": [type(exc).__name__]}
    finally:
        unload_ollama_model(model, chat_url)


def _choose_selected_from_benchmark(
    ocr_ranked: list[dict],
    r1_ranked: list[dict],
    vis_ranked: list[dict],
) -> dict[str, str]:
    best_ocr = ocr_ranked[0]["model"] if ocr_ranked else OLLAMA_OCR_DEFAULT_MODEL
    best_r1 = r1_ranked[0]["model"] if r1_ranked else ROUND1_MODEL
    best_vis = vis_ranked[0]["model"] if vis_ranked else ROUND2_VISION_MODEL
    ocr_ok = bool(ocr_ranked and ocr_ranked[0]["passed"])
    vis_ok = bool(vis_ranked and vis_ranked[0]["passed"])
    r1_ok = bool(r1_ranked and r1_ranked[0]["passed"])

    if is_paddle_cuda_available():
        engine = "paddle"
    elif vis_ok and (not ocr_ok or (r1_ok and vis_ranked[0]["sec"] < ocr_ranked[0]["sec"] + r1_ranked[0]["sec"])):
        engine = "vision"
    elif ocr_ok:
        engine = "ollama-ocr"
    else:
        engine = "vision"
    return {"ocr_engine": engine, "ocr_model": best_ocr, "r1_model": best_r1, "r2_model": best_vis}


def _print_benchmark_section(title: str, entries: list[dict]) -> None:
    if not entries:
        return
    print(f"\n  [{title}]")
    for idx, e in enumerate(entries, 1):
        status = "PASS" if e["passed"] else f"FAIL ({', '.join(e['issues'])})"
        print(f"    {idx}. {e['model']:28s} {e['sec']:6.2f}s  {status}")


def run_model_benchmark(
    chat_url: str,
    cfg: dict,
    ranking_path: Path,
    timeout: float = 90.0,
) -> dict:
    """Run a self-contained synthetic Turkish receipt benchmark and save winning model ranking."""
    ocr_prompt, vision_prompt, schema = build_prompt_and_schema(cfg)
    valid_rates = {int(r) for r in cfg["kdv_hesaplari"]}
    models_meta = list_ollama_models(chat_url)
    if not models_meta:
        raise SystemExit("HATA: Ollama sunucusuna ulaşılamadı veya kurulu model bulunamadı.")

    safe_max_gb = detect_safe_model_max_gb()
    safe_names, skipped_names = _filter_safe_models(models_meta, safe_max_gb)
    if skipped_names:
        print(
            f"Bellek güvenliği (limit={safe_max_gb:.1f} GiB): atlanan büyük modeller -> {', '.join(skipped_names)}",
            flush=True,
        )
    installed = [str(m["name"]) for m in models_meta]
    gpu_mem_gb = detect_local_gpu_memory_gb()
    cap_cache: dict[str, set[str]] = {}
    img_b64 = _make_benchmark_receipt_b64()
    print(f"Sentetik fiş testi başlıyor ({len(safe_names)} güvenli kurulu model)...", flush=True)

    ocr_models = [m for m in safe_names if _is_ocr_model_name(m)]
    llm_models = [m for m in safe_names if not _is_ocr_model_name(m) and not _is_embed_model_name(m)]
    vis_models = [m for m in llm_models if _model_supports_vision(m, chat_url, cap_cache)]

    ocr_ranked = _rank_benchmark_entries([_bench_single_ocr(m, img_b64, chat_url, timeout) for m in ocr_models])
    r1_ranked = _rank_benchmark_entries(
        [_bench_single_r1(m, ocr_prompt, schema, valid_rates, chat_url, timeout) for m in llm_models]
    )
    vis_ranked = _rank_benchmark_entries(
        [_bench_single_vision(m, img_b64, vision_prompt, schema, valid_rates, chat_url, timeout) for m in vis_models]
    )

    selected = _choose_selected_from_benchmark(ocr_ranked, r1_ranked, vis_ranked)
    ranking = {
        "version": 1,
        "updated_at": date.today().isoformat(),
        "gpu_mem_gb": gpu_mem_gb,
        "installed_models": installed,
        "ocr_results": ocr_ranked,
        "r1_results": r1_ranked,
        "vision_results": vis_ranked,
        "selected": selected,
    }
    save_model_ranking(ranking, ranking_path)

    _print_benchmark_section("OCR", ocr_ranked)
    _print_benchmark_section("Tur 1 (OCR -> JSON)", r1_ranked)
    _print_benchmark_section("Vision (Görsel -> JSON)", vis_ranked)
    print(
        f"\nKaydedildi: {ranking_path}\n"
        f"Önerilen: OCR={selected['ocr_engine']} ({selected['ocr_model']}) | "
        f"Tur 1={selected['r1_model']} | Tur 2={selected['r2_model']}",
        flush=True,
    )
    return ranking


def select_runtime_models(
    r1_requested: str,
    r2_requested: str,
    ocr_engine_requested: str,
    ocr_model_requested: str,
    chat_url: str,
    ranking: dict | None = None,
) -> dict[str, object]:
    """Select the best OCR engine and Ollama models available on the running machine."""
    models_meta = list_ollama_models(chat_url)
    installed = [str(m["name"]) for m in models_meta]
    safe_max_gb = detect_safe_model_max_gb()
    candidates, skipped_oversized = _filter_safe_models(models_meta, safe_max_gb)
    gpu_mem_gb = detect_local_gpu_memory_gb()
    cap_cache: dict[str, set[str]] = {}

    rank_r1 = _pick_from_ranking(ranking, "r1_model", candidates)
    rank_r2 = _pick_from_ranking(ranking, "r2_model", candidates)
    rank_ocr = _pick_from_ranking(ranking, "ocr_model", candidates)
    rank_engine = (
        str(ranking["selected"].get("ocr_engine", "")) if ranking and isinstance(ranking.get("selected"), dict) else ""
    )

    eff_r1 = r1_requested if r1_requested != "auto" else (rank_r1 or "auto")
    eff_r2 = r2_requested if r2_requested != "auto" else (rank_r2 or "auto")
    eff_ocr = ocr_model_requested if ocr_model_requested != "auto" else (rank_ocr or "auto")
    eff_eng = ocr_engine_requested
    if eff_eng == "auto" and rank_engine in OCR_ENGINE_CHOICES and rank_engine != "auto":
        if rank_engine == "paddle" and is_paddle_cuda_available():
            eff_eng = "paddle"
        elif rank_engine == "ollama-ocr" and rank_ocr is not None:
            eff_eng = "ollama-ocr"
        elif rank_engine == "vision":
            eff_eng = "vision"

    ocr_engine, ocr_model = _resolve_ocr_backend(eff_eng, eff_ocr, candidates)
    r1_model = _resolve_r1_model(eff_r1, candidates, gpu_mem_gb)
    r2_model = _resolve_r2_model(eff_r2, candidates, chat_url, cap_cache)
    new_models = (
        sorted(set(installed) - set(ranking.get("installed_models", [])))
        if ranking and isinstance(ranking.get("installed_models"), list)
        else []
    )
    return {
        "ocr_engine": ocr_engine,
        "ocr_model": ocr_model,
        "r1_model": r1_model,
        "r2_model": r2_model,
        "gpu_mem_gb": gpu_mem_gb,
        "safe_model_max_gb": safe_max_gb,
        "skipped_oversized": skipped_oversized,
        "installed_models": installed,
        "new_models": new_models,
        "ranking_used": ranking is not None,
    }


def _encode_image_b64(img_path: Path, max_w: int = 1600, enhance: bool = False) -> str:
    """Encode an image as base64 JPEG resized to max_w for Ollama multimodal requests."""
    with Image.open(img_path) as im:
        im = im.convert("RGB")
        if enhance:
            im = ImageEnhance.Contrast(ImageOps.autocontrast(im, cutoff=1)).enhance(1.25)
        cw, ch = im.size
        if cw > max_w:
            im = im.resize((max_w, int(ch * max_w / cw)), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=92)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def call_ollama_ocr(
    model: str,
    img_b64: str,
    url: str,
    timeout_sec: float,
    num_ctx: int = DEFAULT_NUM_CTX,
) -> str:
    """Run OCR on a single image via an Ollama OCR model (e.g. glm-ocr)."""
    payload: dict = {
        "model": model,
        "messages": [{"role": "user", "content": OLLAMA_OCR_PROMPT, "images": [img_b64]}],
        "stream": False,
        "keep_alive": DEFAULT_KEEP_ALIVE,
        "options": {"temperature": 0, "num_ctx": num_ctx},
    }
    resp = _get_http_session().post(url, json=payload, timeout=timeout_sec)
    resp.raise_for_status()
    return str(resp.json().get("message", {}).get("content", "")).strip()


def unload_ollama_model(model: str, url: str) -> None:
    """Release an Ollama model from VRAM before loading another model."""
    with contextlib.suppress(Exception):
        _get_http_session().post(url, json={"model": model, "messages": [], "keep_alive": 0}, timeout=10)


def call_ollama(
    model: str,
    prompt: str,
    think: bool,
    url: str,
    timeout_sec: float,
    schema: dict,
    image_b64: str | None = None,
    num_ctx: int = DEFAULT_NUM_CTX,
) -> dict:
    """Invoke Ollama chat API with a stable num_ctx to avoid model reloads and preserve KV prefix cache."""
    msg: dict = {"role": "user", "content": prompt}
    if image_b64 is not None:
        msg["images"] = [image_b64]
    payload: dict = {
        "model": model,
        "messages": [msg],
        "stream": False,
        "think": think,
        "keep_alive": DEFAULT_KEEP_ALIVE,
        "options": {"temperature": 0, "num_ctx": num_ctx},
    }
    if not think:
        payload["format"] = schema
    resp = _get_http_session().post(url, json=payload, timeout=timeout_sec)
    resp.raise_for_status()
    raw = re.sub(r"<think>.*?</think>", "", resp.json()["message"].get("content", ""), flags=re.DOTALL).strip()
    m = re.search(r"\{.*\}", raw, flags=re.DOTALL)
    if not m:
        raise ValueError(f"JSON bulunamadı: {raw[:160]}")
    return json.loads(m.group(0))


def _parse_breakdown_entries(bd: list) -> tuple[list[tuple[int, Decimal]], list[str]]:
    """Parse breakdown entries safely into (rate, kdv) pairs and return any format issues."""
    parsed: list[tuple[int, Decimal]] = []
    for entry in bd:
        if not isinstance(entry, dict):
            return [], ["gecersiz_dagilim"]
        try:
            r_int = int(entry["rate"])
        except (KeyError, TypeError, ValueError):
            return [], ["gecersiz_dagilim"]
        b_kdv = _safe_dec(entry.get("kdv"))
        if b_kdv is None:
            return [], ["gecersiz_dagilim"]
        parsed.append((r_int, b_kdv))
    return parsed, []


def _validate_breakdown_math(
    parsed_bd: list[tuple[int, Decimal]],
    target_gross: Decimal,
    kdv: Decimal,
    valid_rates: set[int],
) -> list[str]:
    issues: list[str] = []
    if len(parsed_bd) == 1 and parsed_bd[0][0] in valid_rates:
        r = Decimal(parsed_bd[0][0])
        expected = (target_gross * r / (Decimal(100) + r)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if abs(expected - kdv) > Decimal("1.50"):
            issues.append(f"kdv({kdv})!=beklenen({expected})")
        return issues

    implied_gross = Decimal("0.00")
    for r_int, b_kdv in parsed_bd:
        if r_int not in valid_rates:
            continue
        r = Decimal(r_int)
        if b_kdv <= 0:
            issues.append(f"oran%{r_int}:kdv<=0")
        implied_gross += b_kdv * (Decimal(100) + r) / r
    tol = max(Decimal("5.00"), target_gross * Decimal("0.005"))
    if abs(implied_gross - target_gross) > tol:
        issues.append(f"kdv_ima_toplami({implied_gross:.2f})!=brut({target_gross:.2f})")
    return issues


def validate_slip(it: dict, valid_rates: set[int]) -> list[str]:
    """Validate gross, KDV, KNV bounds, and implied-gross math invariants in Decimal."""
    gross = _safe_dec(it.get("gross_total"))
    kdv = _safe_dec(it.get("kdv_total"))
    knv = _safe_dec(it.get("konaklama_vergisi") or 0)
    if gross is None or kdv is None or knv is None:
        return ["gecersiz_tutar"]

    issues: list[str] = []
    if gross <= 0:
        issues.append("gross<=0")
    if kdv < 0 or kdv >= gross:
        issues.append("kdv_aralik_disi")
    if knv < 0 or kdv + knv >= gross:
        issues.append("knv_aralik_disi")

    bd = it.get("kdv_breakdown") or []
    if not bd:
        issues.append("kdv_dagilimi_bos")
        return issues

    parsed_bd, bd_errs = _parse_breakdown_entries(bd)
    if bd_errs:
        return issues + bd_errs

    rates = [r for r, _ in parsed_bd]
    if any(r not in valid_rates for r in rates):
        issues.append(f"gecersiz_oran:{rates}")
    bd_sum = sum((k for _, k in parsed_bd), Decimal("0.00"))
    if abs(bd_sum - kdv) > Decimal("0.05"):
        issues.append(f"kdv_dagilim_toplami({bd_sum})!=kdv_total({kdv})")
    issues.extend(_validate_breakdown_math(parsed_bd, gross - knv, kdv, valid_rates))
    return issues


def _parse_tr_amount(raw: str) -> Decimal | None:
    """Parse a Turkish or dot-decimal receipt amount token such as '*1.365,00' or '*3860.00'."""
    s = raw.strip().lstrip("*₺t€£")
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    if not re.fullmatch(r"\d+\.\d{2}", s):
        return None
    return Decimal(s)


def _extract_pos_line_items(ocr_text: str, valid_rates: set[int]) -> list[tuple[int, Decimal]]:
    """Extract (rate, gross_amount) pairs from POS item lines containing a KDV rate token."""
    items: list[tuple[int, Decimal]] = []
    for raw_line in ocr_text.splitlines():
        parts = [re.sub(r"\[\?\d+\.\d+\]", "", p).strip() for p in raw_line.split("|")]
        parts = [p for p in parts if p]
        if len(parts) < 2:
            continue
        amt = _parse_tr_amount(parts[-1])
        rate_tok = parts[-2].lower().lstrip("%").strip() if amt is not None else ""
        if amt is None:
            m = re.match(r"^([%82x]?\d+)\s+(\*?[\d.,]+)$", parts[-1].lower())
            if not m:
                continue
            rate_tok = m.group(1).lstrip("%").strip()
            amt = _parse_tr_amount(m.group(2))
        if amt is None or amt <= 0:
            continue
        rate = OCR_RATE_MAP.get(rate_tok)
        if rate is not None and rate in valid_rates:
            items.append((rate, amt))
    return items


def _group_breakdown_by_rate(pairs: list[tuple[int, Decimal]], kdv_total: Decimal) -> list[dict]:
    """Aggregate (rate, gross) pairs into kdv_breakdown entries with exact KDV sum reconciliation."""
    grouped: dict[int, Decimal] = defaultdict(lambda: Decimal("0.00"))
    for rate, bg in pairs:
        grouped[rate] += bg

    out: list[dict] = []
    running_kdv = Decimal("0.00")
    sorted_rates = sorted(grouped)
    for idx, r_int in enumerate(sorted_rates):
        bg = grouped[r_int]
        if idx == len(sorted_rates) - 1:
            bk = kdv_total - running_kdv
        else:
            bk = (bg * Decimal(r_int) / Decimal(100 + r_int)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        running_kdv += bk
        out.append({"rate": r_int, "kdv": float(bk), "gross": float(bg)})
    return out


def _implied_kdv_sum(pairs: list[tuple[int, Decimal]]) -> Decimal:
    """Compute rounded Decimal KDV sum for a list of (rate, gross_amount) pairs."""
    return sum(
        ((bg * Decimal(r) / Decimal(100 + r)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) for r, bg in pairs),
        Decimal("0.00"),
    )


def _parse_multirate_pairs(bd: list, valid_rates: set[int]) -> list[tuple[int, Decimal]] | None:
    if len(bd) < 2:
        return None
    pairs: list[tuple[int, Decimal]] = []
    for entry in bd:
        if not isinstance(entry, dict) or not str(entry.get("rate", "")).isdigit():
            return None
        r_int = int(entry["rate"])
        bg = _safe_dec(entry.get("gross") or 0)
        if r_int not in valid_rates or bg is None:
            return None
        pairs.append((r_int, bg))
    return pairs


def reconcile_slip(data: dict, ocr_text: str, valid_rates: set[int]) -> None:
    """Deterministically repair rate/KDV math mismatches when gross_total and kdv_total are verified."""
    gross = _safe_dec(data.get("gross_total") or 0)
    kdv = _safe_dec(data.get("kdv_total") or 0)
    knv = _safe_dec(data.get("konaklama_vergisi") or 0)
    if gross is None or kdv is None or knv is None:
        return
    if gross <= 0 or kdv <= 0 or knv < 0 or kdv + knv >= gross or not validate_slip(data, valid_rates):
        return

    target_gross = gross - knv
    # 1) Multi-rate LLM breakdown: trust extracted (rate, gross) groups and recompute KDV accurately
    parsed_pairs = _parse_multirate_pairs(data.get("kdv_breakdown") or [], valid_rates)
    if parsed_pairs is not None:
        bd_gross = sum((bg for _, bg in parsed_pairs), Decimal("0.00"))
        if abs(bd_gross - target_gross) <= max(Decimal("1.00"), target_gross * Decimal("0.01")) and abs(
            _implied_kdv_sum(parsed_pairs) - kdv
        ) <= max(Decimal("0.15"), Decimal("0.02") * len(parsed_pairs)):
            data["kdv_breakdown"] = _group_breakdown_by_rate(parsed_pairs, kdv)
            return

    # 2) POS line-item extraction: accept only if both gross sum and implied KDV sum match exactly
    if ocr_text:
        pos_pairs = _extract_pos_line_items(ocr_text, valid_rates)
        if pos_pairs:
            pos_gross = sum((bg for _, bg in pos_pairs), Decimal("0.00"))
            if abs(pos_gross - target_gross) <= Decimal("0.10") and abs(_implied_kdv_sum(pos_pairs) - kdv) <= max(
                Decimal("0.15"), Decimal("0.02") * len(pos_pairs)
            ):
                data["kdv_breakdown"] = _group_breakdown_by_rate(pos_pairs, kdv)
                return

    # 3) Single-rate unique match from (gross - knv, kdv)
    tol = max(Decimal("0.15"), gross * Decimal("0.001"))
    matches = []
    for r_int in sorted(valid_rates):
        exp = (target_gross * Decimal(r_int) / Decimal(100 + r_int)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if abs(exp - kdv) <= tol:
            matches.append(r_int)
    if len(matches) == 1:
        data["kdv_breakdown"] = [{"rate": matches[0], "kdv": float(kdv), "gross": float(target_gross)}]


def finalize_slip(data: dict, ocr_text: str, valid_rates: set[int]) -> list[str]:
    """Apply deterministic e-Arşiv/ÖKC detection, math reconciliation, and return validation issues."""
    if ocr_text:
        if detect_e_arsiv_text(ocr_text):
            data["is_e_arsiv"] = True
        elif detect_okc_text(ocr_text):
            data["is_e_arsiv"] = False
    reconcile_slip(data, ocr_text, valid_rates)
    return validate_slip(data, valid_rates)


def _duplicate_key(it: dict) -> tuple[str, str, str] | None:
    """Build normalized duplicate key from (fis_no, date, gross_total); skip empty fis_no."""
    fis_no = str(it.get("fis_no", "")).strip()
    if not fis_no:
        return None
    date_norm = re.sub(r"[/-]", ".", str(it.get("date", "")).strip())
    gross = _safe_dec(it.get("gross_total"))
    if gross is None:
        return None
    return (fis_no, date_norm, str(gross))


def check_duplicates(items: list[dict]) -> list[tuple[str, str]]:
    """Detect potential duplicate slips by normalized (fis_no, date, gross_total)."""
    seen: dict[tuple[str, str, str], str] = {}
    dups: list[tuple[str, str]] = []
    for it in items:
        key = _duplicate_key(it)
        if key is None:
            continue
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


def _aggregate_luca_totals(
    items: list[dict],
    cfg: dict,
) -> tuple[
    dict[tuple[str, str, bool], Decimal],
    dict[bool, Decimal],
    dict[tuple[str, bool], Decimal],
    Decimal,
]:
    cats = cfg["kategoriler"]
    kdv_cfg = cfg["kdv_hesaplari"]
    knv_cat = cfg.get("knv_kategori", "konaklama")
    exp_totals: dict[tuple[str, str, bool], Decimal] = defaultdict(lambda: Decimal("0.00"))
    knv_totals: dict[bool, Decimal] = defaultdict(lambda: Decimal("0.00"))
    kdv_totals: dict[tuple[str, bool], Decimal] = defaultdict(lambda: Decimal("0.00"))
    grand_gross = Decimal("0.00")

    for it in items:
        is_ea = bool(it.get("is_e_arsiv"))
        gross = dec(it["gross_total"])
        kdv_tot = dec(it["kdv_total"])
        knv = dec(it.get("konaklama_vergisi") or 0)
        if knv > 0 and knv_cat not in cats:
            raise SystemExit(
                f"Yapılandırma hatası: KNV tutarı var ({it.get('_file', '?')}) "
                f"ancak knv_kategori='{knv_cat}' kategoriler içinde tanımlı değil."
            )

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
            if r_key not in kdv_cfg:
                raise SystemExit(
                    f"Tanımsız KDV oranı %{r_key} ({it.get('_file', '?')}) — yapılandırmaya ekleyin veya çıkarın."
                )
            kdv_totals[(r_key, is_ea)] += val
    return exp_totals, knv_totals, kdv_totals, grand_gross


def build_luca_rows(items: list[dict], cfg: dict) -> list[tuple[str, Decimal | None, Decimal | None, str]]:
    """Aggregate exact Decimal debit/credit rows using company config; e-Arşiv rows get 'EA-' prefix."""
    cats = cfg["kategoriler"]
    kdv_cfg = cfg["kdv_hesaplari"]
    knv_cat = cfg.get("knv_kategori", "konaklama")
    exp_totals, knv_totals, kdv_totals, grand_gross = _aggregate_luca_totals(items, cfg)
    knv_acct = cats[knv_cat]["hesap"] if knv_cat in cats else ""

    def tag(desc: str, is_ea: bool) -> str:
        return f"EA-{desc}" if is_ea else desc

    rows: list[tuple[str, Decimal | None, Decimal | None, str]] = []
    for is_ea in (False, True):
        knv_emitted = False
        for cat_key, cat_info in cats.items():
            acct, desc = cat_info["hesap"], cat_info["aciklama"]
            amt = exp_totals.get((acct, desc, is_ea), Decimal("0.00"))
            if amt > 0:
                rows.append((acct, amt, None, tag(desc, is_ea)))
            if cat_key == knv_cat and knv_totals[is_ea] > 0:
                rows.append((knv_acct, knv_totals[is_ea], None, tag(cfg["knv_aciklama"], is_ea)))
                knv_emitted = True
        if not knv_emitted and knv_totals[is_ea] > 0:
            rows.append((knv_acct, knv_totals[is_ea], None, tag(cfg["knv_aciklama"], is_ea)))

        for r_key in sorted(kdv_cfg.keys(), key=int):
            if kdv_totals[(r_key, is_ea)] > 0:
                info = kdv_cfg[r_key]
                rows.append((info["hesap"], kdv_totals[(r_key, is_ea)], None, tag(info["aciklama"], is_ea)))

    rows.append((cfg["karsi_hesap"], None, grand_gross, cfg["karsi_hesap_aciklama"]))
    return rows


def build_df(
    rows: list[tuple[str, Decimal | None, Decimal | None, str]],
    fis_no: str,
    fis_date: str,
    cfg: dict,
) -> list[dict[str, object]]:
    """Build Luca 14-column record list and verify Borç == Alacak in exact Decimal."""
    data: list[dict[str, object]] = [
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
        }
        for hesap, borc, alacak, detay in rows
    ]
    borc_top = sum((dec(r["Borç"]) for r in data if r["Borç"] is not None), Decimal("0.00"))
    alacak_top = sum((dec(r["Alacak"]) for r in data if r["Alacak"] is not None), Decimal("0.00"))
    if borc_top != alacak_top:
        raise SystemExit(f"Denge yok: Borç={borc_top:.2f} Alacak={alacak_top:.2f}")
    return data


def _safe_xlsx_value(val: object) -> object:
    """Convert finite Decimal to float for openpyxl and guard formula-like strings."""
    if isinstance(val, Decimal):
        if not val.is_finite():
            raise ValueError(f"Sonlu olmayan Decimal Excel'e yazılamaz: {val!r}")
        return float(val)
    if isinstance(val, str) and val and val != "-" and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{val}"
    return val


def write_xlsx(rows: list[dict[str, object]], out: Path) -> None:
    """Write Luca 'Fiş Aktarım Şablon' sheet with literal string typing and pre-sized column widths."""
    if out.is_dir():
        raise IsADirectoryError(f"Çıktı yolu bir klasör olamaz: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Fiş Aktarım Şablon"
    ws.append(COLS)
    for r_idx, rec in enumerate(rows, start=2):
        for c_idx, col_name in enumerate(COLS, start=1):
            val = rec[col_name]
            if isinstance(val, Decimal):
                if not val.is_finite():
                    raise ValueError(f"Sonlu olmayan Decimal Excel'e yazılamaz: {val!r}")
                ws.cell(row=r_idx, column=c_idx, value=float(val))
            elif isinstance(val, str):
                cell = ws.cell(row=r_idx, column=c_idx, value=val)
                cell.data_type = "s"
            else:
                ws.cell(row=r_idx, column=c_idx, value=val)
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
    }
    for col, w in widths.items():
        ws.column_dimensions[col].width = w
    wb.save(out)


def format_slip_summary(tag_prefix: str, idx: int, total: int, dt: float, data: dict) -> str:
    ea_tag = " [EA]" if data.get("is_e_arsiv") else ""
    return (
        f"[{tag_prefix} {idx}/{total}] OK ({dt:.1f}s) | {data['date']} | "
        f"Brüt={data['gross_total']} KDV={data['kdv_total']} KNV={data['konaklama_vergisi']}{ea_tag} | "
        f"{data['merchant'][:24]}"
    )


class ProgressBar:
    """Zero-dependency tqdm-style progress bar with elapsed, ETA, and clean log printing."""

    def __init__(self, total: int, desc: str, unit: str = "belge") -> None:
        self.total = max(total, 1)
        self.desc = desc
        self.unit = unit
        self.done = 0
        self.t0 = time.monotonic()
        self.is_tty = sys.stderr.isatty()
        self._last_len = 0

    def _fmt_sec(self, sec: float) -> str:
        s = max(0, int(round(sec)))
        m, s = divmod(s, 60)
        return f"{m:02d}:{s:02d}"

    def _bar_str(self) -> str:
        elapsed = time.monotonic() - self.t0
        pct = int(100 * self.done / self.total)
        width = 20
        filled = int(width * self.done / self.total)
        bar = "█" * filled + "░" * (width - filled)
        rate = self.done / elapsed if elapsed > 0.05 and self.done > 0 else 0.0
        eta = self._fmt_sec((self.total - self.done) / rate) if rate > 0 else "--:--"
        spd = f"{1 / rate:.1f}s/{self.unit}" if rate > 0 else f"--s/{self.unit}"
        return f"{self.desc}: {pct:3d}%|{bar}| {self.done}/{self.total} [{self._fmt_sec(elapsed)}<{eta}, {spd}]"

    def log(self, msg: str) -> None:
        """Advance by 1 item and print status cleanly above the live progress bar."""
        self.done = min(self.done + 1, self.total)
        if self.is_tty:
            sys.stderr.write("\r" + " " * self._last_len + "\r")
            sys.stderr.flush()
            print(msg, flush=True)
            if self.done < self.total:
                line = self._bar_str()
                self._last_len = len(line)
                sys.stderr.write(line)
                sys.stderr.flush()
            else:
                self._last_len = 0
        else:
            elapsed = time.monotonic() - self.t0
            pct = int(100 * self.done / self.total)
            rate = self.done / elapsed if elapsed > 0.05 and self.done > 0 else 0.0
            eta = self._fmt_sec((self.total - self.done) / rate) if rate > 0 else "--:--"
            print(f"{msg}  ({pct}% | kalan ~{eta})", flush=True)


def run_round1_ollama_ocr_stage(
    docs: list[dict],
    work_dir: Path,
    ocr_model: str,
    chat_url: str,
    ocr_limit: int,
    ocr_timeout: float,
) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Run Round 1 OCR via a local Ollama OCR model (e.g. glm-ocr on Vulkan/ROCm/Metal)."""
    print(f"Ollama OCR hazır ({ocr_model}, zaman aşımı={ocr_timeout:.1f}s/belge).", flush=True)
    passed: list[dict] = []
    skipped: list[tuple[dict, str]] = []
    pbar = ProgressBar(len(docs), "Tur 1 OCR")
    try:
        for idx, doc in enumerate(docs, 1):
            img_r1 = doc.get("img_r1")
            img_path = (
                img_r1
                if (isinstance(img_r1, Path) and img_r1.is_file())
                else render_hires_for_doc(doc, work_dir, dpi=220)
            )
            b64 = _encode_image_b64(img_path, max_w=ocr_limit)
            t0 = time.perf_counter()
            try:
                text = call_ollama_ocr(ocr_model, b64, chat_url, ocr_timeout)
            except requests.exceptions.Timeout:
                reason = f"OCR zaman aşımı (>{ocr_timeout:.1f}s)"
                skipped.append((doc, reason))
                pbar.log(f"[OCR {idx}/{len(docs)}] ATLANDI: {doc['label']} -> {reason}")
                continue
            except Exception as exc:
                reason = f"Ollama OCR hatası ({type(exc).__name__})"
                skipped.append((doc, reason))
                pbar.log(f"[OCR {idx}/{len(docs)}] ATLANDI: {doc['label']} -> {reason}")
                continue

            dt = time.perf_counter() - t0
            lines = [ln for ln in text.splitlines() if ln.strip()]
            doc["ocr_text"] = text
            doc["ocr_metrics"] = {
                "boxes": len(lines),
                "avg_conf": 0.95 if lines else 0.0,
                "low_conf_ratio": 0.0 if lines else 1.0,
                "summary_y_range": None,
            }
            doc["summary_y_range"] = None
            if len(text) < 20 or not lines:
                reason = "OCR boş/yetersiz metin döndürdü"
                skipped.append((doc, reason))
                pbar.log(f"[OCR {idx}/{len(docs)}] ATLANDI ({dt:.1f}s): {doc['label']} -> {reason}")
                continue

            passed.append(doc)
            pbar.log(f"[OCR {idx}/{len(docs)}] OK ({dt:.1f}s) | {doc['label']} | satır={len(lines)}")
    finally:
        unload_ollama_model(ocr_model, chat_url)
    return passed, skipped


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
    pbar = ProgressBar(len(docs), "Tur 1 OCR")
    try:
        for idx, doc in enumerate(docs, 1):
            res = pool.ocr_image(doc["img_r1"], timeout_sec=ocr_timeout)
            if res is None:
                reason = f"OCR zaman aşımı (>{ocr_timeout:.1f}s) — aşırı yoğun/kirli tarama"
                skipped.append((doc, reason))
                pbar.log(f"[OCR {idx}/{len(docs)}] ATLANDI: {doc['label']} -> {reason}")
                continue

            m = res["metrics"]
            doc["ocr_text"] = res["text"]
            doc["ocr_metrics"] = m
            doc["summary_y_range"] = m.get("summary_y_range", [0.40, 0.90])
            if m["boxes"] == 0 or m["avg_conf"] < min_avg_conf or m["low_conf_ratio"] > max_low_conf_ratio:
                reason = (
                    f"Düşük görüntü kalitesi (ort.güven={m['avg_conf']:.2f}, "
                    f"zayıf_kutu={m['low_conf_ratio'] * 100:.0f}%)"
                )
                skipped.append((doc, reason))
                pbar.log(f"[OCR {idx}/{len(docs)}] ATLANDI ({res['sec']}s): {doc['label']} -> {reason}")
                continue

            passed.append(doc)
            pbar.log(
                f"[OCR {idx}/{len(docs)}] OK ({res['sec']}s) | {doc['label']} | "
                f"güven={m['avg_conf']:.2f}, zayıf={m['low_conf_ratio'] * 100:.0f}%"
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

    allow_retry = getattr(args, "r1_retry", False) or args.round2 == "skip"
    pbar = ProgressBar(len(ocr_docs), "Tur 1 LLM")
    for idx, doc in enumerate(ocr_docs, 1):
        ocr_text = doc["ocr_text"]
        t0 = time.perf_counter()
        data: dict = {}
        issues: list[str]
        try:
            data = call_ollama(
                args.r1_model, ocr_prompt + ocr_text, False, args.ollama_url, args.r1_llm_timeout, schema
            )
            issues = finalize_slip(data, ocr_text, valid_rates)
        except Exception as exc:
            issues = [f"llm_hata:{type(exc).__name__}"]

        if issues and data and allow_retry:
            with contextlib.suppress(Exception):
                retry = call_ollama(
                    args.r1_model,
                    ocr_prompt + ocr_text,
                    True,
                    args.ollama_url,
                    max(args.r1_llm_timeout, 35.0),
                    schema,
                )
                retry_issues = finalize_slip(retry, ocr_text, valid_rates)
                if len(retry_issues) <= len(issues):
                    data, issues = retry, retry_issues

        if issues:
            reason = f"KDV/Matematik doğrulama hatası ({', '.join(issues)})"
            skipped.append((doc, reason))
            pbar.log(f"[LLM {idx}/{len(ocr_docs)}] TUR-2'YE AKTARILDI: {doc['label']} -> {reason}")
            continue

        _tag_slip_metadata(data, doc["label"], 1, [], ocr_text)
        items.append(data)
        pbar.log(format_slip_summary("LLM", idx, len(ocr_docs), time.perf_counter() - t0, data))

    return items, skipped


def _safe_input(prompt: str) -> str:
    """Read interactive input safely, returning empty string on EOF."""
    try:
        return input(prompt)
    except EOFError:
        return ""


def should_run_round2(skipped_docs: list[tuple[dict, str]], args: argparse.Namespace) -> bool:
    if args.round2 == "auto":
        return True
    if args.round2 == "skip":
        return False
    if sys.stdin.isatty():
        ans = (
            _safe_input(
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
    if args.r1_model != args.r2_model:
        unload_ollama_model(args.r1_model, args.ollama_url)

    recovered: list[dict] = []
    manual_docs: list[dict] = []
    pbar = ProgressBar(len(skipped_docs), "Tur 2 Vision")
    for idx, (doc, _prev_reason) in enumerate(skipped_docs, 1):
        hires_img = render_hires_for_doc(doc, work_dir, dpi=300)
        ocr_m = doc.get("ocr_metrics") or {}
        enhance = ocr_m.get("avg_conf", 1.0) < 0.94 or ocr_m.get("low_conf_ratio", 0.0) > 0.08
        has_ocr = bool(doc.get("ocr_text", "").strip())
        y_range = doc.get("summary_y_range", [0.40, 0.90]) if has_ocr else None
        b64 = crop_summary_b64(hires_img, y_range=y_range, max_w=1200, enhance=enhance)
        header_lines = "\n".join(doc.get("ocr_text", "").splitlines()[:12]) if has_ocr else ""
        if header_lines:
            prompt = f"{vision_bottom_prompt}\n\nTUR 1 ÜST BİLGİ / FİŞ BAŞLIĞI:\n{header_lines}"
        else:
            prompt = (
                f"{vision_bottom_prompt}\n\n"
                "NOT: Tur 1 OCR metni yok; görselde tüm fiş görünmektedir. "
                "İşletme adı, tarih, fiş/belge no, kategori ve e-arşiv bilgisini de doğrudan görselden oku."
            )

        t0 = time.perf_counter()
        try:
            data = call_ollama(args.r2_model, prompt, False, args.ollama_url, args.r2_timeout, schema, image_b64=b64)
            issues = finalize_slip(data, doc.get("ocr_text", ""), valid_rates)
        except requests.exceptions.Timeout:
            msg = f"Tur 2 zaman aşımı (>{args.r2_timeout:.0f}s) — manuel işlenmeli"
            manual_docs.append({"file": doc["label"], "reason": msg})
            pbar.log(
                f"[TUR2 {idx}/{len(skipped_docs)}] ATLANDI (>{args.r2_timeout:.0f}s): {doc['label']} -> MANUEL İŞLEM"
            )
            continue
        except Exception as exc:
            msg = f"Tur 2 hata ({type(exc).__name__}) — manuel işlenmeli"
            manual_docs.append({"file": doc["label"], "reason": msg})
            pbar.log(f"[TUR2 {idx}/{len(skipped_docs)}] HATA ({type(exc).__name__}): {doc['label']} -> MANUEL İŞLEM")
            continue

        dt = time.perf_counter() - t0
        _tag_slip_metadata(data, doc["label"], 2, issues, doc.get("ocr_text", ""))

        if issues and not args.include_flagged:
            reason = f"Tur 2 KDV/tutar doğrulanamadı ({', '.join(issues)})"
            manual_docs.append({"file": doc["label"], "reason": reason, "partial": data})
            pbar.log(
                f"[TUR2 {idx}/{len(skipped_docs)}] MANUEL İŞLEME AYRILDI ({dt:.1f}s): "
                f"{doc['label']} -> {', '.join(issues)}"
            )
            continue

        recovered.append(data)
        pbar.log(format_slip_summary("TUR2", idx, len(skipped_docs), dt, data))

    return recovered, manual_docs


def deduplicate_items(items: list[dict]) -> tuple[list[dict], list[dict]]:
    """Keep first slip for each normalized (fis_no, date, gross_total) key and return (unique, dropped_manual)."""
    seen: dict[tuple[str, str, str], str] = {}
    unique: list[dict] = []
    dropped: list[dict] = []
    for it in items:
        key = _duplicate_key(it)
        fname = it.get("_file", "?")
        if key is None:
            unique.append(it)
            continue
        if key in seen:
            dropped.append({"file": fname, "reason": f"Mükerrer fiş çıkarıldı ({seen[key]} ile aynı)", "partial": it})
        else:
            seen[key] = fname
            unique.append(it)
    return unique, dropped


def _write_sidecar_json(json_out: Path, items: list[dict], manual_docs: list[dict]) -> None:
    payload_out = {"items": items, "manual_required": manual_docs}
    json_out.write_text(json.dumps(payload_out, ensure_ascii=False, indent=2), encoding="utf-8")


def _tag_slip_metadata(data: dict, label: str, round_num: int, issues: list[str], ocr_text: str) -> None:
    """Attach source filename, round, validation status, and compact item hint to an extracted slip."""
    data["_file"] = label
    data["_round"] = round_num
    data["_issues"] = issues
    if hint := build_item_hint(ocr_text):
        data["_items_hint"] = hint


def export_outputs(items: list[dict], manual_docs: list[dict], cfg: dict, args: argparse.Namespace) -> None:
    """Validate duplicates, save sidecar JSON, build balanced rows, and write Luca .xlsx."""
    if manual_docs:
        print("\n=== MANUEL İŞLEM GEREKLİ (Excel'e dahil edilmedi) ===")
        for md in manual_docs:
            print(f"  * {md['file']}: {md['reason']}")

    if not items:
        raise SystemExit("Excel'e yazılacak doğrulanmış belge bulunamadı.")

    out = Path(args.output).expanduser().resolve()
    json_out = Path(args.save_json).expanduser().resolve() if args.save_json else out.with_suffix(".json")

    dups = check_duplicates(items)
    if dups:
        print("\nUYARI - Olası mükerrer fişler:")
        for a, b in dups:
            print(f"  * {a} <-> {b}")
        dedupe = getattr(args, "dedupe", False)
        if not dedupe and not args.allow_duplicates:
            choice = (
                _safe_input("\nMükerrerler çıkarılıp devam edilsin mi? [c=çıkar / d=tümünü dahil et / I=iptal]: ")
                .strip()
                .lower()
                if sys.stdin.isatty()
                else ""
            )
            if choice in {"c", "ç", "cikar", "çıkar"}:
                dedupe = True
            elif choice in {"d", "dahil", "e", "evet"}:
                args.allow_duplicates = True
            else:
                _write_sidecar_json(json_out, items, manual_docs)
                raise SystemExit(
                    f"Mükerrer şüphesi nedeniyle durduruldu. JSON kaydedildi: {json_out}\n"
                    f"Devam: fis2luca --from-json {json_out} --dedupe (veya --allow-duplicates)"
                )
        if dedupe:
            unique_items, dropped = deduplicate_items(items)
            items[:] = unique_items
            manual_docs.extend(dropped)
            print(f"Mükerrer temizlendi: {len(dropped)} yinelenen fiş çıkarıldı, {len(items)} benzersiz fiş kaldı.")

    _write_sidecar_json(json_out, items, manual_docs)
    fis_no, fis_date = resolve_period_dates(items, args.fis_no, args.date)
    records = build_df(build_luca_rows(items, cfg), fis_no, fis_date, cfg)
    write_xlsx(records, out)

    borc = sum((dec(r["Borç"]) for r in records if r["Borç"] is not None), Decimal("0.00"))
    alacak = sum((dec(r["Alacak"]) for r in records if r["Alacak"] is not None), Decimal("0.00"))
    print(f"\nOK   {out}")
    print(f"JSON {json_out}")
    print(
        f"Firma={cfg['firma_adi']}  Fiş No={fis_no}  Tarih={fis_date}  Dahil={len(items)}  "
        f"Manuel={len(manual_docs)}  Borç={borc:,.2f}  Alacak={alacak:,.2f}  Denge=EVET"
    )


def build_item_hint(ocr_text: str) -> str:
    """Build a short line-item snippet from OCR text for end-of-batch advisory review."""
    lines = [ln.strip() for ln in ocr_text.splitlines() if re.search(r"%\s*\d|\*\d|toplam|kdv", ln, re.I)]
    return " ; ".join(lines[:6])[:180]


def _format_batch_rows(
    items: list[dict],
    hints_by_file: dict[str, str],
    notes: list[dict] | None = None,
    *,
    include_dates: bool = True,
) -> str:
    """Format compact numbered receipt summaries for end-of-batch advisory and NL correction prompts."""
    note_by_idx = {int(n["index"]): n.get("reason", "") for n in (notes or []) if "index" in n}
    lines: list[str] = []
    for idx, it in enumerate(items, 1):
        fname = it.get("_file", f"#{idx}")
        hint = (hints_by_file.get(fname) or it.get("_items_hint", "") or note_by_idx.get(idx, ""))[:140]
        merchant = str(it.get("merchant", ""))[:30]
        if include_dates:
            rates = sorted({int(b["rate"]) for b in it.get("kdv_breakdown", [])})
            lines.append(
                f"[{idx}] {fname} | {merchant} | {it.get('date', '')} | "
                f"Brut={it.get('gross_total')} KDV={it.get('kdv_total')} ({rates}) | "
                f"Atanan={it.get('category')} | Satirlar: {hint}"
            )
        else:
            lines.append(
                f"[{idx}] {fname} | {merchant} | Brut={it.get('gross_total')} | Atanan={it.get('category')} | {hint}"
            )
    return "\n".join(lines)


def advise_unusual_expenses(
    items: list[dict],
    hints_by_file: dict[str, str],
    cfg: dict,
    args: argparse.Namespace,
) -> list[dict]:
    """Ask the local GPU LLM to flag unusual or ambiguous receipts and suggest alternatives."""
    if not items:
        return []
    cats = cfg["kategoriler"]
    cats_desc = "\n".join(f"- {k} ({v['hesap']}): {v['aciklama']} [{v.get('ipucu', '')}]" for k, v in cats.items())
    rows_summary = _format_batch_rows(items, hints_by_file, include_dates=True)

    adv_schema = {
        "type": "object",
        "properties": {
            "notes": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "index": {"type": "integer"},
                        "booked_as": {"type": "string"},
                        "reason": {"type": "string"},
                        "consider": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["index", "booked_as", "reason", "consider"],
                },
            }
        },
        "required": ["notes"],
    }
    prompt = (
        "Aşağıda aynı masraf beyanı paketindeki tüm fişlerin özeti var. Çoğu fiş standart yemek/kafe gideridir.\n"
        "Görevin: SADECE olağandışı, belirsiz, şüpheli veya farklı hesap/kategori düşündüren fişleri işaretlemek "
        "(örn. gıda dışı kalemler, oyuncak/hediye/hırdavat/anahtar, akaryakıt istasyonundan %20 KDV'li ürünler, "
        "işletme adı ile içeriği uyumsuz görünenler). En fazla 6 fiş seç.\n"
        "Not: OCR metnindeki '€', 't' veya '6' simgeleri TL (₺) işareti olabilir; para birimi sorunu sanma.\n"
        "Her işaretlenen fiş için:\n"
        "- index: fiş sıra numarası [1..N]\n"
        "- booked_as: şu an atanan kategori anahtarı\n"
        "- reason: neden dikkat çektiği (kısa Türkçe açıklama, ürün/tutar belirterek)\n"
        "- consider: değerlendirilebilecek alternatif kategori/hesaplar "
        "(örn. mevcut kategori adları veya KKEG/özel gider)\n\n"
        f"KATEGORİLER:\n{cats_desc}\n\n"
        "FİŞLER:\n" + rows_summary
    )
    try:
        res = call_ollama(args.r1_model, prompt, False, args.ollama_url, max(args.r1_llm_timeout, 30.0), adv_schema)
        notes = res.get("notes") or []
        return [n for n in notes if isinstance(n, dict) and 1 <= int(n.get("index", 0)) <= len(items)]
    except Exception as exc:
        print(f"\nUYARI: AI kategori danışma adımı atlandı ({type(exc).__name__}).", flush=True)
        return []


def print_advisory_notes(notes: list[dict], items: list[dict], cfg: dict) -> None:
    """Display AI advisory notes on unusual or ambiguous expenses."""
    if not notes:
        print("\n=== AI KATEGORİ DANIŞMA: Olağandışı kalem tespit edilmedi. ===", flush=True)
        return
    cats = cfg["kategoriler"]
    print("\n=== AI KATEGORİ DANIŞMA / OLAĞANDIŞI KALEMLER ===", flush=True)
    for n in notes:
        idx = int(n["index"])
        it = items[idx - 1]
        cat_key = resolve_category(it, cfg)
        cat_info = cats.get(cat_key, {})
        alts = ", ".join(str(c) for c in (n.get("consider") or []))
        print(
            f"  [{idx}] {it.get('_file', '?')} | {it.get('merchant', '')[:32]} | "
            f"{it.get('gross_total')} {cfg['para_birimi']} ({it.get('date', '')})",
            flush=True,
        )
        print(f"      Atanan : {cat_key} ({cat_info.get('hesap', '?')} - {cat_info.get('aciklama', '')})", flush=True)
        print(f"      Not    : {n.get('reason', '')}", flush=True)
        if alts:
            print(f"      Öneri  : {alts}", flush=True)


def parse_structured_corrections(reply: str, items: list[dict], cfg: dict) -> list[dict] | None:
    """Parse explicit '<idx>=<category|hesap|sil>' commands; return None for free-form text."""
    cats = cfg["kategoriler"]
    acct_to_cat = {v["hesap"]: k for k, v in cats.items()}
    tokens = [t.strip() for t in re.split(r"[,;]+", reply) if t.strip()]
    if not tokens:
        return []
    updates: list[dict] = []
    for tok in tokens:
        m = re.fullmatch(r"(\d+)\s*(?:=|:|->|\s+)\s*(\S+)", tok)
        if not m:
            return None
        idx = int(m.group(1))
        val = m.group(2).strip()
        if not (1 <= idx <= len(items)):
            return None
        if val.lower() in {"sil", "cikar", "çıkar", "exclude", "remove", "manuel"}:
            updates.append({"index": idx, "action": "exclude", "category": ""})
        elif val in cats:
            updates.append({"index": idx, "action": "reclassify", "category": val})
        elif val in acct_to_cat:
            updates.append({"index": idx, "action": "reclassify", "category": acct_to_cat[val]})
        else:
            return None
    return updates


def parse_nl_corrections(
    reply: str,
    items: list[dict],
    hints_by_file: dict[str, str],
    notes: list[dict],
    cfg: dict,
    args: argparse.Namespace,
) -> list[dict]:
    """Use local GPU LLM to translate natural-language user feedback into receipt updates."""
    cats = cfg["kategoriler"]
    cat_keys = list(cats.keys())
    cats_desc = "\n".join(f"- {k} ({v['hesap']}): {v['aciklama']}" for k, v in cats.items())
    rows_summary = _format_batch_rows(items, hints_by_file, notes, include_dates=False)
    corr_schema = {
        "type": "object",
        "properties": {
            "updates": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "index": {"type": "integer"},
                        "action": {"type": "string", "enum": ["reclassify", "exclude"]},
                        "category": {"type": "string", "enum": cat_keys + [""]},
                    },
                    "required": ["index", "action", "category"],
                },
            }
        },
        "required": ["updates"],
    }
    prompt = (
        "Kullanıcı aşağıdaki fiş listesi için düzeltme talimatı verdi. "
        "Sadece kullanıcının değiştirmek veya listeden çıkarmak istediği fişleri JSON olarak döndür.\n"
        f"GEÇERLİ KATEGORİLER:\n{cats_desc}\n\n"
        f"FİŞLER:\n{rows_summary}\n\n"
        f"KULLANICI TALİMATI:\n{reply}\n"
    )
    res = call_ollama(args.r1_model, prompt, False, args.ollama_url, max(args.r1_llm_timeout, 30.0), corr_schema)
    return res.get("updates") or []


def apply_corrections(
    updates: list[dict],
    items: list[dict],
    manual_docs: list[dict],
    cfg: dict,
) -> tuple[list[dict], list[dict], list[str]]:
    """Apply reclassify/exclude updates to items and return (new_items, new_manual, change_logs)."""
    cats = cfg["kategoriler"]
    to_exclude: set[int] = set()
    logs: list[str] = []
    for u in updates:
        idx = int(u.get("index", 0))
        if not (1 <= idx <= len(items)):
            continue
        it = items[idx - 1]
        action = u.get("action")
        if action == "exclude":
            if (idx - 1) in to_exclude:
                continue
            to_exclude.add(idx - 1)
            manual_docs.append(
                {"file": it.get("_file", f"#{idx}"), "reason": "Kullanıcı tarafından çıkarıldı", "partial": it}
            )
            logs.append(f"[{idx}] {it.get('_file', '?')} -> Excel'den çıkarıldı (manuel listeye alındı)")
        elif action == "reclassify":
            new_cat = u.get("category", "")
            if new_cat in cats:
                old_cat = it.get("category")
                it["category"] = new_cat
                logs.append(f"[{idx}] {it.get('_file', '?')}: {old_cat} -> {new_cat} ({cats[new_cat]['hesap']})")
    new_items = [it for i, it in enumerate(items) if i not in to_exclude]
    return new_items, manual_docs, logs


def _remap_notes_after_exclude(notes: list[dict], prev_files: list[str], curr_files: list[str]) -> list[dict]:
    """Remap 1-based advisory note indices after items are excluded."""
    new_pos = {fname: i + 1 for i, fname in enumerate(curr_files)}
    remapped: list[dict] = []
    for n in notes:
        old_idx = int(n.get("index", 0))
        if not (1 <= old_idx <= len(prev_files)):
            continue
        fname = prev_files[old_idx - 1]
        if fname in new_pos:
            updated = dict(n)
            updated["index"] = new_pos[fname]
            remapped.append(updated)
    return remapped


def interactive_review_loop(
    items: list[dict],
    manual_docs: list[dict],
    hints_by_file: dict[str, str],
    cfg: dict,
    args: argparse.Namespace,
) -> tuple[list[dict], list[dict]]:
    """Run AI advisory pass, print suggestions, and interactively apply user corrections."""
    notes = advise_unusual_expenses(items, hints_by_file, cfg, args)
    print_advisory_notes(notes, items, cfg)
    if not sys.stdin.isatty():
        return items, manual_docs

    out = Path(args.output).expanduser().resolve()
    json_out = Path(args.save_json).expanduser().resolve() if args.save_json else out.with_suffix(".json")
    cat_help = ", ".join(f"{k}={v['hesap']}" for k, v in cfg["kategoriler"].items())
    while items:
        reply = _safe_input(
            f"\nDüzeltme için yazın ({cat_help}; örn. '19=yemek_ikram', '22 sil' veya serbest metin) [Enter=tamam]: "
        ).strip()
        if not reply:
            break
        updates = parse_structured_corrections(reply, items, cfg)
        if updates is None:
            try:
                updates = parse_nl_corrections(reply, items, hints_by_file, notes, cfg, args)
            except Exception as exc:
                print(
                    f"UYARI: Talimat anlaşılamadı ({type(exc).__name__}). 'no=kategori' biçimini deneyin.",
                    flush=True,
                )
                continue
        if not updates:
            print("Eşleşen bir değişiklik bulunamadı.", flush=True)
            continue
        prev_files = [str(it.get("_file", f"#{i}")) for i, it in enumerate(items, 1)]
        items, manual_docs, logs = apply_corrections(updates, items, manual_docs, cfg)
        if not logs:
            print("Geçerli bir güncelleme uygulanmadı.", flush=True)
            continue
        curr_files = [str(it.get("_file", f"#{i}")) for i, it in enumerate(items, 1)]
        notes = _remap_notes_after_exclude(notes, prev_files, curr_files)
        for ln in logs:
            print(f"  * {ln}", flush=True)
        if items:
            export_outputs(items, manual_docs, cfg, args)
        else:
            _write_sidecar_json(json_out, [], manual_docs)
            print(f"\nTüm fişler çıkarıldı. Güncel JSON kaydedildi: {json_out}", flush=True)
    return items, manual_docs


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="İki turlu GPU-first POS/ÖKC -> Luca Masraf Beyanı (.xlsx) aracı (v1.8).")
    p.add_argument("inputs", nargs="*", help="PDF/görsel dosyaları, klasör veya .zip arşivi")
    p.add_argument("-o", "--output", default="fis_ozet_masraf_beyani.xlsx", help="Çıktı Excel yolu")
    p.add_argument("--config", help="Firma hesap planı JSON dosyası (çoklu şirket için)")
    p.add_argument("--init-config", metavar="PATH", help="Örnek firma hesap planı JSON dosyası oluştur ve çık")
    p.add_argument("--from-json", help="Kaydedilmiş JSON dosyasından doğrudan xlsx üret")
    p.add_argument("--save-json", help="Çıkarılan fiş detay JSON dosya yolu")
    p.add_argument(
        "--r1-model",
        default="auto",
        help=f"Tur 1 LLM ('auto' ile en uygun kurulu model; yedek: {ROUND1_MODEL})",
    )
    p.add_argument(
        "--r2-model",
        default="auto",
        help=f"Tur 2 Vision LLM ('auto' ile en uygun kurulu model; yedek: {ROUND2_VISION_MODEL})",
    )
    p.add_argument(
        "--ocr-engine",
        choices=OCR_ENGINE_CHOICES,
        default="auto",
        help="Tur 1 OCR motoru ('auto': CUDA varsa paddle, yoksa Ollama OCR veya vision)",
    )
    p.add_argument(
        "--ocr-model",
        default="auto",
        help=f"Ollama OCR modeli ('auto' ile kurulu OCR modeli; yedek: {OLLAMA_OCR_DEFAULT_MODEL})",
    )
    p.add_argument(
        "--list-models",
        action="store_true",
        help="Tespit edilen GPU belleğini, kurulu Ollama modellerini ve otomatik seçimi göster",
    )
    p.add_argument(
        "--benchmark",
        "--rebenchmark",
        dest="benchmark",
        action="store_true",
        help="Kurulu modelleri sentetik fişle test et ve en iyi sıralamayı JSON olarak kaydet",
    )
    p.add_argument(
        "--ranking-file",
        default=str(MODEL_RANKING_PATH),
        help=f"Model sıralama JSON yolu (varsayılan: {MODEL_RANKING_PATH})",
    )
    p.add_argument(
        "--no-benchmark",
        action="store_true",
        help="İlk çalıştırmadaki etkileşimli model testi önerisini atla",
    )
    p.add_argument("--ollama-url", default=OLLAMA_CHAT_URL, help="Ollama API adresi")
    p.add_argument("--ocr-limit", type=int, default=1600, help="Tur 1 OCR max kenar piksel (varsayılan: 1600)")
    p.add_argument(
        "--ocr-timeout",
        type=float,
        default=None,
        help="Tur 1 OCR belge zaman aşımı sn (varsayılan: paddle=6.0, ollama-ocr=45.0)",
    )
    p.add_argument("--r1-llm-timeout", type=float, default=30.0, help="Tur 1 LLM zaman aşımı sn (varsayılan: 30)")
    p.add_argument("--r2-timeout", type=float, default=45.0, help="Tur 2 Vision belge zaman aşımı sn (varsayılan: 45)")
    p.add_argument(
        "--max-low-conf-ratio",
        type=float,
        default=0.12,
        help="Düşük güven kutu oranı eşiği (varsayılan: 0.12)",
    )
    p.add_argument("--min-avg-conf", type=float, default=0.93, help="Minimum ortalama OCR güveni (varsayılan: 0.93)")
    p.add_argument("--round2", choices=["ask", "auto", "skip"], default="ask", help="Atlananlar için Tur 2 davranışı")
    p.add_argument(
        "--r1-retry",
        action="store_true",
        help="Tur 1'de doğrulama hatasında think=True yeniden denemesini zorla (--round2 skip iken otomatik açık)",
    )
    p.add_argument("--include-flagged", action="store_true", help="Tur 2'de doğrulama geçemeyenleri de Excel'e yaz")
    p.add_argument("--fis-no", help="Örn: 2026/12/0001")
    p.add_argument("--date", help="Fiş/Evrak tarihi GG.AA.YYYY")
    p.add_argument("--allow-duplicates", action="store_true", help="Mükerrer uyarısında durmadan devam et")
    p.add_argument("--dedupe", action="store_true", help="Mükerrer fişleri otomatik çıkarıp devam et")
    p.add_argument(
        "--vision-first",
        action="store_true",
        help="Önce doğrudan Vision çalıştır, yalnızca başarısız belgeleri OCR -> Tur 1 LLM ile yeniden dene",
    )
    p.add_argument("--no-advise", action="store_true", help="Sonunda AI olağandışı kalem danışma/düzeltme adımını atla")
    p.add_argument("--ocr-worker", action="store_true", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    if args.ocr_limit <= 0:
        p.error("--ocr-limit pozitif bir tamsayı olmalıdır.")
    if args.ocr_timeout is not None and args.ocr_timeout <= 0:
        p.error("--ocr-timeout pozitif olmalıdır.")
    if args.r1_llm_timeout <= 0:
        p.error("--r1-llm-timeout pozitif olmalıdır.")
    if args.r2_timeout <= 0:
        p.error("--r2-timeout pozitif olmalıdır.")
    if (
        not args.ocr_worker
        and not args.init_config
        and not args.list_models
        and not args.benchmark
        and not args.from_json
        and not args.inputs
    ):
        p.error("En az bir girdi (PDF, görsel, klasör veya .zip) ya da --from-json belirtin.")
    return args


def _print_detected_models(selected: dict[str, object], ranking_path: Path) -> None:
    mem = selected["gpu_mem_gb"]
    mem_str = f"{mem:.1f} GiB" if isinstance(mem, float) else "bilinmiyor"
    print(f"GPU bellek: {mem_str}")
    print(f"Kurulu Ollama modelleri ({len(selected['installed_models'])}): {', '.join(selected['installed_models'])}")
    print(f"Kayıtlı sıralama   : {ranking_path} ({'aktif' if selected.get('ranking_used') else 'yok'})")
    print(f"Seçilen OCR motoru : {selected['ocr_engine']} (model: {selected['ocr_model']})")
    print(f"Seçilen Tur 1 LLM  : {selected['r1_model']}")
    print(f"Seçilen Tur 2 Vis  : {selected['r2_model']}")
    new_models = selected.get("new_models") or []
    if new_models:
        print(f"Yeni model(ler) tespit edildi ({', '.join(new_models)}); yenilemek için: fis2luca --benchmark")


def _apply_runtime_selection(args: argparse.Namespace, ranking: dict | None) -> dict[str, object]:
    selected = select_runtime_models(
        args.r1_model,
        args.r2_model,
        args.ocr_engine,
        args.ocr_model,
        args.ollama_url,
        ranking=ranking,
    )
    args.ocr_engine = str(selected["ocr_engine"])
    args.ocr_model = str(selected["ocr_model"])
    args.r1_model = str(selected["r1_model"])
    args.r2_model = str(selected["r2_model"])
    if args.ocr_timeout is None:
        args.ocr_timeout = 45.0 if args.ocr_engine == "ollama-ocr" else 6.0
    return selected


def _maybe_run_intro_benchmark(args: argparse.Namespace, cfg: dict, ranking_path: Path) -> dict | None:
    ranking = load_model_ranking(ranking_path)
    if args.benchmark:
        return run_model_benchmark(args.ollama_url, cfg, ranking_path)
    if ranking is not None or args.no_benchmark or args.list_models or args.from_json:
        return ranking
    if sys.stdin.isatty() and (args.r1_model == "auto" or args.r2_model == "auto"):
        ans = (
            _safe_input(
                "\nBu PC'de kayıtlı model sıralaması yok. İlk kurulum testi "
                "(sentetik fiş ile hızlı doğruluk/hız testi) çalıştırılsın mı? [e/H]: "
            )
            .strip()
            .lower()
        )
        if ans in {"e", "evet", "y", "yes"}:
            return run_model_benchmark(args.ollama_url, cfg, ranking_path)
    return ranking


def _run_round1_for_engine(
    docs: list[dict],
    work_dir: Path,
    args: argparse.Namespace,
) -> tuple[list[dict], list[tuple[dict, str]]]:
    if args.ocr_engine == "paddle":
        return run_round1_ocr_stage(
            docs,
            Path(__file__).resolve(),
            args.ocr_limit,
            args.ocr_timeout,
            args.min_avg_conf,
            args.max_low_conf_ratio,
        )
    if args.ocr_engine == "ollama-ocr":
        return run_round1_ollama_ocr_stage(
            docs,
            work_dir,
            args.ocr_model,
            args.ollama_url,
            args.ocr_limit,
            args.ocr_timeout,
        )
    return [], [(doc, "OCR motoru yok — doğrudan Tur 2 Vision ile işleniyor") for doc in docs]


def _unload_unused_ollama_models(args: argparse.Namespace) -> None:
    keep_model = (
        args.r2_model
        if getattr(args, "vision_first", False)
        else (args.ocr_model if args.ocr_engine == "ollama-ocr" else "")
    )
    for loaded in list_loaded_ollama_models(args.ollama_url):
        if loaded != keep_model:
            unload_ollama_model(loaded, args.ollama_url)


def _merge_vision_first_manual(
    vision_manual: list[dict],
    recovered_labels: set[str],
    skip_reasons: dict[str, str],
) -> list[dict]:
    final_manual: list[dict] = []
    for entry in vision_manual:
        fname = entry.get("file")
        if fname in recovered_labels:
            continue
        if fname in skip_reasons:
            updated = dict(entry)
            updated["reason"] = f"{entry.get('reason', '')} | OCR/Tur1: {skip_reasons[fname]}".strip(" |")
            final_manual.append(updated)
        else:
            final_manual.append(entry)
    return final_manual


def _run_vision_first_pipeline(
    docs: list[dict],
    work_dir: Path,
    ocr_prompt: str,
    vision_bottom_prompt: str,
    schema: dict,
    valid_rates: set[int],
    args: argparse.Namespace,
) -> tuple[list[dict], list[dict], dict[str, str]]:
    """Run direct Vision first, falling back to OCR -> R1 LLM only for failed docs."""
    docs_by_label = {doc["label"]: doc for doc in docs}
    items, vision_manual = run_round2_vision_stage(
        [(doc, "vision-first") for doc in docs], work_dir, vision_bottom_prompt, schema, valid_rates, args
    )
    if args.r2_model != args.r1_model and args.r2_model != args.ocr_model:
        unload_ollama_model(args.r2_model, args.ollama_url)
    fallback_docs = [docs_by_label[m["file"]] for m in vision_manual if m.get("file") in docs_by_label]
    if not fallback_docs:
        return items, vision_manual, {}

    print(
        f"\n[GERİ DÜŞÜŞ: {len(fallback_docs)} belge OCR -> Tur 1 LLM ile yeniden deneniyor]",
        flush=True,
    )
    ocr_passed, skipped_ocr = _run_round1_for_engine(fallback_docs, work_dir, args)
    hints_by_file = {
        doc["label"]: build_item_hint(doc.get("ocr_text", "")) for doc in ocr_passed if doc.get("ocr_text")
    }
    recovered_llm, skipped_llm = run_round1_llm_stage(ocr_passed, ocr_prompt, schema, valid_rates, args)
    items.extend(recovered_llm)
    recovered_labels = {str(it.get("_file")) for it in recovered_llm}
    skip_reasons = {doc["label"]: reason for doc, reason in skipped_ocr + skipped_llm}
    final_manual = _merge_vision_first_manual(vision_manual, recovered_labels, skip_reasons)
    unload_ollama_model(args.r1_model, args.ollama_url)
    return items, final_manual, hints_by_file


def _run_standard_pipeline(
    docs: list[dict],
    work_dir: Path,
    ocr_prompt: str,
    vision_bottom_prompt: str,
    schema: dict,
    valid_rates: set[int],
    args: argparse.Namespace,
) -> tuple[list[dict], list[dict], dict[str, str]]:
    t_r1 = time.perf_counter()
    ocr_passed, skipped_ocr = _run_round1_for_engine(docs, work_dir, args)
    hints_by_file = {doc["label"]: build_item_hint(doc.get("ocr_text", "")) for doc in docs if doc.get("ocr_text")}
    items, skipped_llm = run_round1_llm_stage(ocr_passed, ocr_prompt, schema, valid_rates, args)
    skipped_docs = skipped_ocr + skipped_llm
    print(
        f"\nTur 1 tamamlandı: {len(items)}/{len(docs)} belge OK ({time.perf_counter() - t_r1:.1f}s).",
        flush=True,
    )

    if not skipped_docs:
        return items, [], hints_by_file
    print("\n=== DÜŞÜK KALİTE / ATLANAN BELGELER (Personel Uyarı Listesi) ===")
    for doc, reason in skipped_docs:
        print(f"  ! {doc['label']}: {reason}")
    if args.ocr_engine == "vision" or should_run_round2(skipped_docs, args):
        recovered, manual_docs = run_round2_vision_stage(
            skipped_docs, work_dir, vision_bottom_prompt, schema, valid_rates, args
        )
        items.extend(recovered)
        unload_ollama_model(args.r2_model, args.ollama_url)
        return items, manual_docs, hints_by_file
    return items, [{"file": doc["label"], "reason": reason} for doc, reason in skipped_docs], hints_by_file


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    if args.ocr_worker:
        return run_ocr_worker(args.ocr_limit)

    if args.init_config:
        target = Path(args.init_config).expanduser().resolve()
        if target.is_dir():
            raise SystemExit(f"Yapılandırma yolu bir klasör olamaz: {target}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"OK  Örnek şirket yapılandırması oluşturuldu: {target}")
        return 0

    try:
        cfg = load_config(args.config)
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Yapılandırma okunamadı ({args.config}): {exc}") from exc
    ranking_path = Path(args.ranking_file).expanduser().resolve()
    ranking = _maybe_run_intro_benchmark(args, cfg, ranking_path)
    if args.benchmark:
        return 0

    selected = _apply_runtime_selection(args, ranking)
    if args.list_models:
        _print_detected_models(selected, ranking_path)
        return 0
    if selected.get("new_models"):
        print(
            f"İpucu: Yeni model(ler) tespit edildi ({', '.join(selected['new_models'])}); "
            "sıralamayı güncellemek için: fis2luca --benchmark",
            flush=True,
        )

    ocr_prompt, vision_bottom_prompt, schema = build_prompt_and_schema(cfg)
    valid_rates = {int(r) for r in cfg["kdv_hesaplari"]}
    manual_docs: list[dict] = []

    if args.from_json:
        from_path = Path(args.from_json).expanduser()
        try:
            loaded = json.loads(from_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise SystemExit(f"JSON dosyası okunamadı ({from_path}): {exc}") from exc
        items = loaded["items"] if isinstance(loaded, dict) and "items" in loaded else loaded
        if not isinstance(items, list) or not all(isinstance(it, dict) for it in items):
            raise SystemExit(f"Geçersiz JSON biçimi ({from_path}): fiş listesi bekleniyordu.")
        hints_by_file: dict[str, str] = {}
    else:
        input_paths = [Path(x).expanduser().resolve() for x in args.inputs]
        with tempfile.TemporaryDirectory(prefix="fis_luca_") as tmp:
            work_dir = Path(tmp)
            docs = collect_documents(input_paths, work_dir, dpi=80)
            ocr_label = f"ollama:{args.ocr_model}" if args.ocr_engine == "ollama-ocr" else args.ocr_engine
            mode_label = (
                f"Vision:{args.r2_model} -> Yedek OCR:{ocr_label} -> {args.r1_model}"
                if args.vision_first and args.ocr_engine != "vision"
                else f"OCR: {ocr_label} -> Tur 1: {args.r1_model} -> Tur 2: {args.r2_model}"
            )
            print(f"Firma: {cfg['firma_adi']} | {len(docs)} belge | [{mode_label}]", flush=True)

            _unload_unused_ollama_models(args)
            if args.vision_first and args.ocr_engine != "vision":
                items, manual_docs, hints_by_file = _run_vision_first_pipeline(
                    docs, work_dir, ocr_prompt, vision_bottom_prompt, schema, valid_rates, args
                )
            else:
                items, manual_docs, hints_by_file = _run_standard_pipeline(
                    docs, work_dir, ocr_prompt, vision_bottom_prompt, schema, valid_rates, args
                )

    export_outputs(items, manual_docs, cfg, args)
    if not args.no_advise and items:
        interactive_review_loop(items, manual_docs, hints_by_file, cfg, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
