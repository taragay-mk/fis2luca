"""Unit tests for fis_to_luca accounting, KNV, EA- tagging, PDFium rendering, and config rules."""

from __future__ import annotations

import json
import sys
from decimal import Decimal
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fis_to_luca as fl  # noqa: E402


def test_detect_e_arsiv_variants() -> None:
    assert fl.detect_e_arsiv_text("E-ARŞİV FATURA")
    assert fl.detect_e_arsiv_text("E-ARŞÍV FATURA")
    assert fl.detect_e_arsiv_text("GMU-507 Tebligine uygundur")
    assert fl.detect_e_arsiv_text("ETTN 01a26f2a-37ea-7519-9d9f-f9f28590a821")
    assert not fl.detect_e_arsiv_text("YATIK DÖNER\nTOPKDV *319,09\nTOPLAM *3.510,00")


def test_validate_slip_single_and_multirate() -> None:
    valid_rates = {1, 10, 20}
    ok_single = {
        "gross_total": 3510.0,
        "kdv_total": 319.09,
        "konaklama_vergisi": 0.0,
        "kdv_breakdown": [{"rate": 10, "kdv": 319.09, "gross": 3510.0}],
    }
    assert fl.validate_slip(ok_single, valid_rates) == []

    # Multi-rate invariant check (even when unused right-hand gross column is noisy)
    ok_multi = {
        "gross_total": 4849.89,
        "kdv_total": 271.88,
        "konaklama_vergisi": 0.0,
        "kdv_breakdown": [
            {"rate": 1, "kdv": 33.88, "gross": 3342.89},
            {"rate": 20, "kdv": 238.00, "gross": 4280.00},
        ],
    }
    assert fl.validate_slip(ok_multi, valid_rates) == []

    bad_multi = {
        "gross_total": 4849.89,
        "kdv_total": 271.88,
        "konaklama_vergisi": 0.0,
        "kdv_breakdown": [
            {"rate": 1, "kdv": 13.88, "gross": 3421.89},
            {"rate": 20, "kdv": 258.00, "gross": 1428.00},
        ],
    }
    assert fl.validate_slip(bad_multi, valid_rates) != []


def test_build_luca_rows_knv_770_and_ea_tagging() -> None:
    cfg = fl.load_config(None)
    items = [
        {
            "merchant": "YATIK DONER",
            "date": "04.12.2026",
            "fis_no": "0025",
            "is_e_arsiv": False,
            "category": "yemek_ikram",
            "gross_total": 3510.00,
            "kdv_total": 319.09,
            "konaklama_vergisi": 0.0,
            "kdv_breakdown": [{"rate": 10, "kdv": 319.09, "gross": 3510.0}],
        },
        {
            "merchant": "PORTO OTELCILIK",
            "date": "28.11.2026",
            "fis_no": "0001",
            "is_e_arsiv": False,
            "category": "konaklama",
            "gross_total": 6000.00,
            "kdv_total": 540.54,
            "konaklama_vergisi": 54.05,
            "kdv_breakdown": [{"rate": 10, "kdv": 540.54, "gross": 5945.95}],
        },
        {
            "merchant": "CITLEKCI",
            "date": "07.12.2026",
            "fis_no": "1622026000068816",
            "is_e_arsiv": True,
            "category": "yemek_ikram",
            "gross_total": 4849.89,
            "kdv_total": 271.88,
            "konaklama_vergisi": 0.0,
            "kdv_breakdown": [
                {"rate": 1, "kdv": 33.88, "gross": 3421.89},
                {"rate": 20, "kdv": 238.00, "gross": 1428.00},
            ],
        },
    ]

    rows = fl.build_luca_rows(items, cfg)
    df = fl.build_df(rows, "2026/12/0001", "15.12.2026", cfg)

    assert set(df["Evrak No"]) == {1}
    assert set(df["Belge Türü"]) == {"MF"}

    hotel_rows = df[df["Hesap Kodu"] == "770.02.0019"]
    assert list(hotel_rows["Borç"]) == [5405.41, 54.05]
    assert list(hotel_rows["Detay Açıklama"]) == [
        "Seyahat ve konaklama giderleri",
        "Konaklama vergisi giderleri",
    ]

    ea_rows = df[df["Detay Açıklama"].str.startswith("EA-")]
    assert len(ea_rows) == 3
    assert set(ea_rows["Hesap Kodu"]) == {"740.01.0103", "191.108.01", "191.108.20"}

    borc = sum(Decimal(str(x)) for x in df["Borç"].dropna())
    alacak = sum(Decimal(str(x)) for x in df["Alacak"].dropna())
    assert borc == alacak == Decimal("14359.89")


def test_custom_company_config(tmp_path: Path) -> None:
    cfg_path = tmp_path / "firma.json"
    cfg_data = json.loads(
        (Path(__file__).resolve().parent.parent / "masraf_config.example.json").read_text(encoding="utf-8")
    )
    cfg_path.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding="utf-8")

    cfg = fl.load_config(str(cfg_path))
    ocr_prompt, _v, schema = fl.build_prompt_and_schema(cfg)
    assert "akaryakit" in schema["properties"]["category"]["enum"]
    assert "770.02.0007" not in ocr_prompt
    assert "Akaryakıt istasyonu" in ocr_prompt

    items = [
        {
            "merchant": "OPET",
            "date": "10.12.2026",
            "fis_no": "0012",
            "is_e_arsiv": False,
            "category": "akaryakit",
            "gross_total": 1200.0,
            "kdv_total": 200.0,
            "konaklama_vergisi": 0.0,
            "kdv_breakdown": [{"rate": 20, "kdv": 200.0, "gross": 1200.0}],
        }
    ]
    rows = fl.build_luca_rows(items, cfg)
    df = fl.build_df(rows, "2026/12/0001", "15.12.2026", cfg)
    assert list(df["Hesap Kodu"]) == ["770.02.0007", "191.01.20", "335.01.0002"]


def test_pypdfium2_render_and_collect(tmp_path: Path) -> None:
    pdf_path = tmp_path / "slip.pdf"
    Image.new("RGB", (200, 400), color="white").save(pdf_path, "PDF")

    docs = fl.collect_documents([pdf_path], tmp_path / "work", dpi=80)
    assert len(docs) == 1
    assert docs[0]["img_r1"].exists()

    hires = fl.render_hires_for_doc(docs[0], tmp_path / "work", dpi=200)
    assert hires.exists()
    with Image.open(hires) as im:
        assert im.width > 400
