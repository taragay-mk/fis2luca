"""Unit tests for fis_to_luca accounting, KNV, EA- tagging, PDFium rendering, and config rules."""

from __future__ import annotations

import json
import sys
import zipfile
from decimal import Decimal
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fis_to_luca as fl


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
    records = fl.build_df(rows, "2026/12/0001", "15.12.2026", cfg)
    assert list(records[0].keys()) == fl.COLS
    assert len(records[0]) == 14
    assert "TC/Vergi No" not in records[0]

    assert {r["Evrak No"] for r in records} == {1}
    assert {r["Belge Türü"] for r in records} == {"MF"}

    hotel_rows = [r for r in records if r["Hesap Kodu"] == "770.02.0019"]
    assert [r["Borç"] for r in hotel_rows] == [Decimal("5405.41"), Decimal("54.05")]
    assert [r["Detay Açıklama"] for r in hotel_rows] == [
        "Seyahat ve konaklama giderleri",
        "Konaklama vergisi giderleri",
    ]

    ea_rows = [r for r in records if str(r["Detay Açıklama"]).startswith("EA-")]
    assert len(ea_rows) == 3
    assert {r["Hesap Kodu"] for r in ea_rows} == {"740.01.0103", "191.108.01", "191.108.20"}

    borc = sum(Decimal(str(r["Borç"])) for r in records if r["Borç"] is not None)
    alacak = sum(Decimal(str(r["Alacak"])) for r in records if r["Alacak"] is not None)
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
    records = fl.build_df(rows, "2026/12/0001", "15.12.2026", cfg)
    assert list(records[0].keys()) == fl.COLS
    assert len(records[0]) == 14
    assert "TC/Vergi No" not in records[0]
    assert [r["Hesap Kodu"] for r in records] == ["770.02.0007", "191.01.20", "335.01.0002"]

    import openpyxl

    out_xlsx = tmp_path / "luca_out.xlsx"
    fl.write_xlsx(records, out_xlsx)
    wb = openpyxl.load_workbook(out_xlsx)
    assert wb.sheetnames == ["Fiş Aktarım Şablon"]
    ws = wb["Fiş Aktarım Şablon"]
    assert ws.max_column == 14
    assert [ws.cell(1, c).value for c in range(1, 15)] == fl.COLS
    assert [ws.cell(r, 4).value for r in range(2, ws.max_row + 1)] == [
        "770.02.0007",
        "191.01.20",
        "335.01.0002",
    ]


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


def test_reconcile_slip_single_multirate_and_pos_lines() -> None:
    valid_rates = {1, 10, 20}

    # 1) Single-rate misread (%01 -> 201 misread as 10%)
    single_bad_rate = {
        "gross_total": 230.0,
        "kdv_total": 2.28,
        "konaklama_vergisi": 0.0,
        "kdv_breakdown": [{"rate": 10, "kdv": 2.28, "gross": 230.0}],
    }
    assert fl.finalize_slip(single_bad_rate, "ET | 201 *230,00\nKDV | *2,28\nTOP | *230,00", valid_rates) == []
    assert single_bad_rate["kdv_breakdown"] == [{"rate": 1, "kdv": 2.28, "gross": 230.0}]

    # 2) Multi-rate LLM breakdown with right gross split but wrong mental KDV math
    multi_bad_kdv = {
        "gross_total": 240.0,
        "kdv_total": 13.72,
        "konaklama_vergisi": 0.0,
        "kdv_breakdown": [
            {"rate": 10, "kdv": 14.0, "gross": 140.0},
            {"rate": 1, "kdv": 0.0, "gross": 100.0},
        ],
    }
    assert fl.finalize_slip(multi_bad_kdv, "", valid_rates) == []
    assert multi_bad_kdv["kdv_breakdown"] == [
        {"rate": 1, "kdv": 0.99, "gross": 100.0},
        {"rate": 10, "kdv": 12.73, "gross": 140.0},
    ]

    # 3) POS line-item extraction with OCR '%' misreads (801/901 -> %01, 810 -> %10)
    pos_ocr = (
        "SAKA SU 0,5 LT | %01 | *50,00\n"
        "KARPUZ AROMALI | 901[?0.77] | *70,00\n"
        "REDBULL 250 ML | 810[?0.77] | *100,00\n"
        "OYUNCAK ARABA | %20 | *500,00\n"
        "TOPKDV | *93,61\n"
        "TOPLAM | *720,00\n"
        "EKÜ NO:0003 | Z NO:5070\n"
    )
    pos_slip = {
        "gross_total": 720.0,
        "kdv_total": 93.61,
        "konaklama_vergisi": 0.0,
        "is_e_arsiv": True,
        "kdv_breakdown": [{"rate": 1, "kdv": 50.0, "gross": 50.0}],
    }
    assert fl.finalize_slip(pos_slip, pos_ocr, valid_rates) == []
    assert pos_slip["is_e_arsiv"] is False
    assert pos_slip["kdv_breakdown"] == [
        {"rate": 1, "kdv": 1.19, "gross": 120.0},
        {"rate": 10, "kdv": 9.09, "gross": 100.0},
        {"rate": 20, "kdv": 83.33, "gross": 500.0},
    ]


def test_pdf_scale_caps_huge_whatsapp_scans_and_summary_range() -> None:
    # 1382x4196 pts at 300 DPI would be ~100.7 MP; _compute_pdf_scale must cap width <= 1600
    scale = fl._compute_pdf_scale(1382.0, 4196.0, dpi=300, max_width=1600)
    assert int(1382.0 * scale) <= 1600

    # Without KDV table, summary range must expand up to include rate lines
    yr_no_table = fl._find_summary_y_range([(0.70, 0.78)], rate_ys=[(0.50, 0.55)], has_table=False)
    assert yr_no_table[0] <= 0.48 and yr_no_table[1] >= 0.80


def test_nine_prefixed_ocr_rates_detected_and_parsed() -> None:
    # Line 362: rows_from_paddle_result must detect 901/91/910/920 rate lines for summary_y_range.
    for tok in ("901", "91", "910", "920"):
        res = {
            "rec_texts": [tok, "TOPKDV *10,00"],
            "rec_scores": [0.95, 0.95],
            "rec_boxes": [[10, 480, 50, 500], [10, 720, 180, 740]],
        }
        _, metrics = fl.rows_from_paddle_result(res, img_height=1000)
        assert metrics["summary_y_range"] is not None, f"{tok} not detected as rate line"
        assert metrics["summary_y_range"][0] <= 0.46

    # Line 782: merged single-token lines with 9-prefixed OCR misreads must parse cleanly.
    merged_ocr = "A | 901 *70,00\nB | 91 *10,00\nC | 910 *100,00\nD | 920 *500,00\n"
    pairs = fl._extract_pos_line_items(merged_ocr, {1, 10, 20})
    assert pairs == [
        (1, Decimal("70.00")),
        (1, Decimal("10.00")),
        (10, Decimal("100.00")),
        (20, Decimal("500.00")),
    ]

    # With KDV table, keep tight crop around table
    yr_table = fl._find_summary_y_range([(0.81, 0.90)], rate_ys=[(0.26, 0.28)], has_table=True)
    assert yr_table[0] >= 0.75


def test_structured_corrections_and_rebalance() -> None:
    cfg = fl.load_config(None)
    items = [
        {
            "_file": "a.pdf",
            "category": "yemek_ikram",
            "gross_total": 600.0,
            "kdv_total": 100.0,
            "konaklama_vergisi": 0.0,
            "kdv_breakdown": [{"rate": 20, "kdv": 100.0, "gross": 600.0}],
        },
        {
            "_file": "b.pdf",
            "category": "yemek_ikram",
            "gross_total": 220.0,
            "kdv_total": 20.0,
            "konaklama_vergisi": 0.0,
            "kdv_breakdown": [{"rate": 10, "kdv": 20.0, "gross": 220.0}],
        },
    ]
    updates = fl.parse_structured_corrections("1=740.02.0015, 2 sil", items, cfg)
    assert updates == [
        {"index": 1, "action": "reclassify", "category": "is_makinesi"},
        {"index": 2, "action": "exclude", "category": ""},
    ]
    new_items, manual_docs, logs = fl.apply_corrections(updates, items, [], cfg)
    assert len(new_items) == 1
    assert new_items[0]["category"] == "is_makinesi"
    assert len(manual_docs) == 1 and manual_docs[0]["file"] == "b.pdf"
    assert len(logs) == 2

    records = fl.build_df(fl.build_luca_rows(new_items, cfg), "2026/11/0001", "30.11.2026", cfg)
    assert [r["Hesap Kodu"] for r in records] == ["740.02.0015", "191.108.20", "336.01.0019"]


def test_recursive_folder_and_one_level_zip_in_zip(tmp_path: Path) -> None:
    img_a = tmp_path / "a.png"
    img_b = tmp_path / "b.png"
    img_too_deep = tmp_path / "too_deep.png"
    for p in (img_a, img_b, img_too_deep):
        Image.new("RGB", (40, 40), color="white").save(p)

    # Depth 2 zip (inside depth 1 zip) must NOT be extracted
    deep_zip = tmp_path / "deep.zip"
    with zipfile.ZipFile(deep_zip, "w") as zf:
        zf.write(img_too_deep, arcname="too_deep.png")

    # Depth 1 zip inside outer zip, containing a nested folder
    inner_zip = tmp_path / "inner.zip"
    with zipfile.ZipFile(inner_zip, "w") as zf:
        zf.write(img_b, arcname="sub/b.png")
        zf.write(deep_zip, arcname="deep.zip")

    # Depth 0 outer zip inside a subfolder
    folder = tmp_path / "batch10"
    (folder / "nested").mkdir(parents=True)
    outer_zip = folder / "nested" / "outer.zip"
    with zipfile.ZipFile(outer_zip, "w") as zf:
        zf.write(img_a, arcname="top/a.png")
        zf.write(inner_zip, arcname="zips/inner.zip")

    docs = fl.collect_documents([folder], tmp_path / "work", dpi=80)
    labels = sorted(d["label"] for d in docs)
    assert labels == ["a.png", "b.png"]


def test_deduplicate_items_and_progress_bar() -> None:
    items = [
        {"_file": "scan.pdf#1", "fis_no": "0001", "date": "12.10.2026", "gross_total": 230.0},
        {"_file": "scan.pdf#2", "fis_no": "0001", "date": "12.10.2026", "gross_total": 230.0},
        {"_file": "other.pdf", "fis_no": "0002", "date": "12.10.2026", "gross_total": 450.0},
    ]
    unique, dropped = fl.deduplicate_items(items)
    assert [u["_file"] for u in unique] == ["scan.pdf#1", "other.pdf"]
    assert len(dropped) == 1 and dropped[0]["file"] == "scan.pdf#2"

    pbar = fl.ProgressBar(2, "Test")
    pbar.log("[TEST 1/2] OK")
    assert pbar.done == 1


def test_select_runtime_models_large_vulkan_pc(monkeypatch) -> None:
    installed = [
        {"name": "qwen2.5:7b"},
        {"name": "gemma4:12b"},
        {"name": "gemma4:26b"},
        {"name": "qwen3:30b-a3b"},
        {"name": "qwen3.5:9b"},
        {"name": "qwen3-vl:8b"},
        {"name": "glm-ocr:latest"},
        {"name": "gpt-oss:20b"},
    ]
    caps = {
        "gemma4:26b": {"completion", "vision"},
        "qwen3-vl:8b": {"completion", "vision"},
        "qwen3.5:9b": {"completion", "vision", "thinking"},
        "gemma4:12b": {"completion", "vision"},
        "glm-ocr:latest": {"completion", "vision"},
        "qwen2.5:7b": {"completion"},
    }
    monkeypatch.setattr(fl, "list_ollama_models", lambda _url: installed)
    monkeypatch.setattr(fl, "get_ollama_model_capabilities", lambda m, _url: caps.get(m, set()))
    monkeypatch.setattr(fl, "detect_local_gpu_memory_gb", lambda: 26.0)
    monkeypatch.setattr(fl, "is_paddle_cuda_available", lambda: False)

    sel = fl.select_runtime_models("auto", "auto", "auto", "auto", fl.OLLAMA_CHAT_URL)
    assert sel["ocr_engine"] == "ollama-ocr"
    assert sel["ocr_model"] == "glm-ocr:latest"
    assert sel["r1_model"] == "gemma4:12b"
    assert sel["r2_model"] == "gemma4:12b"

    # Without gemma4:12b, lighter/faster UD-Q3_K_XL is preferred ahead of full 18 GB qwen3:30b-a3b
    installed_no_g12 = [
        {"name": "qwen3:30b-a3b"},
        {"name": "qwen3:30b-a3b-instruct-ud-q3kxl"},
        {"name": "gemma4:26b"},
        {"name": "glm-ocr:latest"},
    ]
    monkeypatch.setattr(fl, "list_ollama_models", lambda _url: installed_no_g12)
    sel2 = fl.select_runtime_models("auto", "auto", "auto", "auto", fl.OLLAMA_CHAT_URL)
    assert sel2["r1_model"] == "qwen3:30b-a3b-instruct-ud-q3kxl"
    assert sel2["r2_model"] == "gemma4:26b"


def test_call_ollama_uses_stable_num_ctx_and_keep_alive(monkeypatch) -> None:
    captured_payloads: list[dict] = []

    class FakeResp:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"message": {"content": '{"gross_total": 100.0}'}}

    class FakeSession:
        def post(self, _url: str, json: dict, timeout: float) -> FakeResp:
            captured_payloads.append(json)
            return FakeResp()

    monkeypatch.setattr(fl, "_get_http_session", lambda: FakeSession())
    fl.call_ollama("qwen3:30b-a3b", "short", False, fl.OLLAMA_CHAT_URL, 30.0, {})
    fl.call_ollama("qwen3:30b-a3b", "x" * 3000, False, fl.OLLAMA_CHAT_URL, 30.0, {})
    assert [p["options"]["num_ctx"] for p in captured_payloads] == [fl.DEFAULT_NUM_CTX, fl.DEFAULT_NUM_CTX]
    assert [p["keep_alive"] for p in captured_payloads] == [fl.DEFAULT_KEEP_ALIVE, fl.DEFAULT_KEEP_ALIVE]


def test_ollama_ocr_reuses_img_r1(tmp_path: Path, monkeypatch) -> None:
    img = tmp_path / "already_rendered.png"
    Image.new("RGB", (100, 120), color="white").save(img)
    doc = {"label": "doc.pdf", "source_file": tmp_path / "doc.pdf", "page_index": 0, "img_r1": img}

    def fail_render(*_args, **_kwargs):
        raise AssertionError("render_hires_for_doc should not be called when img_r1 exists")

    monkeypatch.setattr(fl, "render_hires_for_doc", fail_render)
    monkeypatch.setattr(fl, "call_ollama_ocr", lambda *_args: "YATIK DONER\nTOPKDV *31,91\nTOPLAM *351,00")
    monkeypatch.setattr(fl, "unload_ollama_model", lambda *_args: None)

    passed, skipped = fl.run_round1_ollama_ocr_stage([doc], tmp_path, "glm-ocr:latest", fl.OLLAMA_CHAT_URL, 1600, 30.0)
    assert [d["label"] for d in passed] == ["doc.pdf"]
    assert skipped == []


def test_select_runtime_models_small_cuda_pc(monkeypatch) -> None:
    installed = [
        {"name": "gemma4:e4b"},
        {"name": "qwen3.5-9b-uncensored:latest"},
    ]
    caps = {
        "gemma4:e4b": {"completion", "vision"},
        "qwen3.5-9b-uncensored:latest": {"completion", "vision"},
    }
    monkeypatch.setattr(fl, "list_ollama_models", lambda _url: installed)
    monkeypatch.setattr(fl, "get_ollama_model_capabilities", lambda m, _url: caps.get(m, set()))
    monkeypatch.setattr(fl, "detect_local_gpu_memory_gb", lambda: 6.0)
    monkeypatch.setattr(fl, "is_paddle_cuda_available", lambda: True)

    sel = fl.select_runtime_models("auto", "auto", "auto", "auto", fl.OLLAMA_CHAT_URL)
    assert sel["ocr_engine"] == "paddle"
    assert sel["r1_model"] == "gemma4:e4b"
    assert sel["r2_model"] == "qwen3.5-9b-uncensored:latest"


def test_select_runtime_models_vision_fallback_and_overrides(monkeypatch) -> None:
    installed = [{"name": "custom-vl:latest"}, {"name": "qwen2.5:7b"}]
    caps = {"custom-vl:latest": {"completion", "vision"}, "qwen2.5:7b": {"completion"}}
    monkeypatch.setattr(fl, "list_ollama_models", lambda _url: installed)
    monkeypatch.setattr(fl, "get_ollama_model_capabilities", lambda m, _url: caps.get(m, set()))
    monkeypatch.setattr(fl, "detect_local_gpu_memory_gb", lambda: 16.0)
    monkeypatch.setattr(fl, "is_paddle_cuda_available", lambda: False)

    sel = fl.select_runtime_models("auto", "auto", "auto", "auto", fl.OLLAMA_CHAT_URL)
    assert sel["ocr_engine"] == "vision"
    assert sel["r1_model"] == "qwen2.5:7b"
    assert sel["r2_model"] == "custom-vl:latest"

    ovr = fl.select_runtime_models("my-r1", "my-r2", "paddle", "my-ocr", fl.OLLAMA_CHAT_URL)
    assert (ovr["ocr_engine"], ovr["ocr_model"], ovr["r1_model"], ovr["r2_model"]) == (
        "paddle",
        "my-ocr",
        "my-r1",
        "my-r2",
    )


def test_select_runtime_models_ollama_unreachable(monkeypatch) -> None:
    monkeypatch.setattr(fl, "list_ollama_models", lambda _url: [])
    monkeypatch.setattr(fl, "detect_local_gpu_memory_gb", lambda: None)
    monkeypatch.setattr(fl, "is_paddle_cuda_available", lambda: False)

    sel = fl.select_runtime_models("auto", "auto", "auto", "auto", fl.OLLAMA_CHAT_URL)
    assert sel["ocr_engine"] == "vision"
    assert sel["r1_model"] == fl.ROUND1_MODEL
    assert sel["r2_model"] == fl.ROUND2_VISION_MODEL


def test_ollama_ocr_stage_passes_and_skips(tmp_path: Path, monkeypatch) -> None:
    img_ok = tmp_path / "ok.png"
    img_bad = tmp_path / "bad.png"
    Image.new("RGB", (100, 120), color="white").save(img_ok)
    Image.new("RGB", (100, 120), color="white").save(img_bad)

    docs = [
        {"label": "ok.png", "source_file": img_ok, "page_index": 0, "img_r1": img_ok},
        {"label": "bad.png", "source_file": img_bad, "page_index": 0, "img_r1": img_bad},
    ]

    def fake_ocr(_model: str, _b64: str, _url: str, _timeout: float) -> str:
        fake_ocr.calls += 1
        if fake_ocr.calls == 1:
            return "YATIK DONER\nTOPKDV *31,91\nTOPLAM *351,00"
        return ""

    fake_ocr.calls = 0
    unloaded: list[str] = []
    monkeypatch.setattr(fl, "call_ollama_ocr", fake_ocr)
    monkeypatch.setattr(fl, "unload_ollama_model", lambda m, _u: unloaded.append(m))

    passed, skipped = fl.run_round1_ollama_ocr_stage(docs, tmp_path, "glm-ocr:latest", fl.OLLAMA_CHAT_URL, 1600, 30.0)
    assert [d["label"] for d in passed] == ["ok.png"]
    assert [d["label"] for d, _ in skipped] == ["bad.png"]
    assert unloaded == ["glm-ocr:latest"]


def test_ollama_base_url_and_match_helpers() -> None:
    assert fl._ollama_base_url("http://127.0.0.1:11434/api/chat") == "http://127.0.0.1:11434"
    assert fl._ollama_base_url("http://localhost:11434/") == "http://localhost:11434"
    assert fl._match_installed_model("glm-ocr", ["glm-ocr:latest"]) == "glm-ocr:latest"
    assert fl._match_installed_model("glm-ocr:latest", ["glm-ocr"]) == "glm-ocr"
    assert fl._match_installed_model("missing", ["glm-ocr:latest"]) is None


def test_round2_vision_full_image_and_prompt_without_ocr(tmp_path: Path, monkeypatch) -> None:
    import argparse

    img = tmp_path / "tall.png"
    Image.new("RGB", (200, 600), color="white").save(img)
    doc = {"label": "tall.png", "source_file": img, "page_index": 0, "img_r1": img}

    captured: dict[str, object] = {}

    def fake_crop(_path: Path, y_range=None, max_w: int = 1200, enhance: bool = False) -> str:
        captured["y_range"] = y_range
        return "ZmFrZQ=="

    def fake_ollama(_model, prompt, _think, _url, _timeout, _schema, image_b64=None) -> dict:
        captured["prompt"] = prompt
        return {
            "merchant": "TEST KAFE",
            "date": "01.01.2027",
            "fis_no": "0001",
            "is_e_arsiv": False,
            "category": "yemek_ikram",
            "gross_total": 110.0,
            "kdv_total": 10.0,
            "konaklama_vergisi": 0.0,
            "kdv_breakdown": [{"rate": 10, "kdv": 10.0, "gross": 110.0}],
        }

    monkeypatch.setattr(fl, "crop_summary_b64", fake_crop)
    monkeypatch.setattr(fl, "call_ollama", fake_ollama)
    monkeypatch.setattr(fl, "unload_ollama_model", lambda _m, _u: None)

    args = argparse.Namespace(
        r1_model="gemma4:12b",
        r2_model="qwen3-vl:8b",
        ollama_url=fl.OLLAMA_CHAT_URL,
        r2_timeout=45.0,
        include_flagged=False,
    )
    recovered, manual = fl.run_round2_vision_stage([(doc, "no ocr")], tmp_path, "BASE", {}, {1, 10, 20}, args)
    assert len(recovered) == 1 and not manual
    assert captured["y_range"] is None
    assert "Tur 1 OCR metni yok" in str(captured["prompt"])


def test_validate_slip_rejects_bad_knv_and_malformed_numbers() -> None:
    valid_rates = {1, 10, 20}
    neg_knv = {
        "gross_total": 100.0,
        "kdv_total": 10.0,
        "konaklama_vergisi": -5.0,
        "kdv_breakdown": [{"rate": 10, "kdv": 10.0, "gross": 105.0}],
    }
    assert "knv_aralik_disi" in fl.validate_slip(neg_knv, valid_rates)

    huge_knv = {
        "gross_total": 100.0,
        "kdv_total": 20.0,
        "konaklama_vergisi": 85.0,
        "kdv_breakdown": [{"rate": 20, "kdv": 20.0, "gross": 15.0}],
    }
    assert "knv_aralik_disi" in fl.validate_slip(huge_knv, valid_rates)

    nan_gross = {
        "gross_total": "NaN",
        "kdv_total": 10.0,
        "konaklama_vergisi": 0.0,
        "kdv_breakdown": [{"rate": 10, "kdv": 10.0, "gross": 100.0}],
    }
    assert fl.validate_slip(nan_gross, valid_rates) == ["gecersiz_tutar"]

    bad_bd = {
        "gross_total": 110.0,
        "kdv_total": 10.0,
        "konaklama_vergisi": 0.0,
        "kdv_breakdown": [{"rate": "abc", "kdv": 10.0}],
    }
    assert "gecersiz_dagilim" in fl.validate_slip(bad_bd, valid_rates)


def test_resolve_period_dates_rules() -> None:
    assert fl.resolve_period_dates([{"date": "04.12.2026"}], None, None) == ("2026/12/0001", "15.12.2026")
    assert fl.resolve_period_dates([{"date": "10.02.2028"}], None, None) == ("2028/02/0001", "29.02.2028")
    assert fl.resolve_period_dates([{"date": "15/01/2027"}], None, None) == ("2027/01/0001", "31.01.2027")


def test_duplicate_keys_skip_empty_fis_no_and_normalize_dates() -> None:
    items = [
        {"_file": "empty1.pdf", "fis_no": "", "date": "12.10.2026", "gross_total": 100.0},
        {"_file": "empty2.pdf", "fis_no": "", "date": "12.10.2026", "gross_total": 100.0},
        {"_file": "dup1.pdf", "fis_no": "0010", "date": "04/12/2026", "gross_total": 250.0},
        {"_file": "dup2.pdf", "fis_no": "0010", "date": "04.12.2026", "gross_total": 250.0},
    ]
    assert fl.check_duplicates(items) == [("dup2.pdf", "dup1.pdf")]
    unique, dropped = fl.deduplicate_items(items)
    assert [u["_file"] for u in unique] == ["empty1.pdf", "empty2.pdf", "dup1.pdf"]
    assert [d["file"] for d in dropped] == ["dup2.pdf"]


def test_build_luca_rows_rejects_undefined_kdv_and_missing_knv_category() -> None:
    import pytest

    cfg = fl.load_config(None)
    bad_kdv_item = [
        {
            "_file": "weird.pdf",
            "category": "yemek_ikram",
            "gross_total": 108.0,
            "kdv_total": 8.0,
            "konaklama_vergisi": 0.0,
            "kdv_breakdown": [{"rate": 8, "kdv": 8.0, "gross": 108.0}],
        }
    ]
    with pytest.raises(SystemExit, match="Tanımsız KDV oranı"):
        fl.build_luca_rows(bad_kdv_item, cfg)

    cfg_no_knv = fl.load_config(None)
    cfg_no_knv["kategoriler"].pop("konaklama")
    knv_item = [
        {
            "_file": "hotel.pdf",
            "category": "yemek_ikram",
            "gross_total": 111.0,
            "kdv_total": 10.0,
            "konaklama_vergisi": 1.0,
            "kdv_breakdown": [{"rate": 10, "kdv": 10.0, "gross": 110.0}],
        }
    ]
    with pytest.raises(SystemExit, match="knv_kategori"):
        fl.build_luca_rows(knv_item, cfg_no_knv)


def test_apply_corrections_dedupes_excludes_and_remaps_notes() -> None:
    cfg = fl.load_config(None)
    items = [
        {"_file": "a.pdf", "category": "yemek_ikram"},
        {"_file": "b.pdf", "category": "yemek_ikram"},
        {"_file": "c.pdf", "category": "yemek_ikram"},
    ]
    updates = [
        {"index": 2, "action": "exclude", "category": ""},
        {"index": 2, "action": "exclude", "category": ""},
    ]
    new_items, manual, logs = fl.apply_corrections(updates, items, [], cfg)
    assert [i["_file"] for i in new_items] == ["a.pdf", "c.pdf"]
    assert len(manual) == 1
    assert len(logs) == 1

    notes = [{"index": 2, "reason": "drop"}, {"index": 3, "reason": "check c"}]
    remapped = fl._remap_notes_after_exclude(notes, ["a.pdf", "b.pdf", "c.pdf"], ["a.pdf", "c.pdf"])
    assert remapped == [{"index": 2, "reason": "check c"}]


def test_load_config_validation_and_safe_xlsx_and_zip(tmp_path: Path) -> None:
    import pytest

    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text(json.dumps({"kategoriler": {}}), encoding="utf-8")
    with pytest.raises(SystemExit, match="kategoriler"):
        fl.load_config(str(bad_cfg))

    assert fl._safe_xlsx_value(Decimal("12.34")) == 12.34
    assert fl._safe_xlsx_value("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert fl._safe_xlsx_value("Normal") == "Normal"

    sidecar = tmp_path / "sidecar.json"
    fl._write_sidecar_json(sidecar, [{"_file": "a.pdf"}], [])
    assert json.loads(sidecar.read_text(encoding="utf-8")) == {"items": [{"_file": "a.pdf"}], "manual_required": []}

    corrupt = tmp_path / "bad.zip"
    corrupt.write_bytes(b"not a zip")
    assert fl._expand_input_files([corrupt], tmp_path / "work") == []


def test_model_benchmark_save_load_and_ranking_override(tmp_path: Path, monkeypatch) -> None:
    installed = [
        {"name": "qwen3:30b-a3b"},
        {"name": "gemma4:26b"},
        {"name": "glm-ocr:latest"},
    ]
    caps = {"gemma4:26b": {"completion", "vision"}, "glm-ocr:latest": {"completion", "vision"}}
    monkeypatch.setattr(fl, "list_ollama_models", lambda _url: installed)
    monkeypatch.setattr(fl, "get_ollama_model_capabilities", lambda m, _url: caps.get(m, set()))
    monkeypatch.setattr(fl, "detect_local_gpu_memory_gb", lambda: 26.0)
    monkeypatch.setattr(fl, "is_paddle_cuda_available", lambda: False)
    monkeypatch.setattr(fl, "unload_ollama_model", lambda *_args: None)

    monkeypatch.setattr(
        fl,
        "call_ollama_ocr",
        lambda *_args: "YATIK DONER\nTOPKDV *31,91\nTOPLAM *351,00",
    )

    def fake_ollama(model, _prompt, _think, _url, _timeout, _schema, image_b64=None):
        if model == "qwen3:30b-a3b":
            return {
                "merchant": "YATIK DONER",
                "date": "04.12.2026",
                "fis_no": "0025",
                "is_e_arsiv": False,
                "category": "yemek_ikram",
                "gross_total": 351.0,
                "kdv_total": 31.91,
                "konaklama_vergisi": 0.0,
                "kdv_breakdown": [{"rate": 10, "kdv": 31.91, "gross": 351.0}],
            }
        return {
            "merchant": "YATIK DONER",
            "date": "04.12.2026",
            "fis_no": "0025",
            "is_e_arsiv": False,
            "category": "yemek_ikram",
            "gross_total": 351.0,
            "kdv_total": 31.91,
            "konaklama_vergisi": 0.0,
            "kdv_breakdown": [{"rate": 10, "kdv": 31.91, "gross": 351.0}],
        }

    monkeypatch.setattr(fl, "call_ollama", fake_ollama)

    ranking_path = tmp_path / "model_ranking.json"
    ranking = fl.run_model_benchmark(fl.OLLAMA_CHAT_URL, fl.load_config(None), ranking_path)
    loaded = fl.load_model_ranking(ranking_path)
    assert loaded is not None and loaded["selected"] == ranking["selected"]
    assert loaded["selected"]["r1_model"] in {"qwen3:30b-a3b", "gemma4:26b"}
    assert loaded["selected"]["r2_model"] == "gemma4:26b"

    # Saved ranking is applied on auto selection, and detects newly pulled models
    installed.append({"name": "new-model:7b"})
    sel = fl.select_runtime_models("auto", "auto", "auto", "auto", fl.OLLAMA_CHAT_URL, ranking=loaded)
    assert sel["ranking_used"] is True
    assert sel["new_models"] == ["new-model:7b"]

    # Explicit CLI override always wins over saved ranking
    ovr = fl.select_runtime_models("custom:1b", "auto", "ollama-ocr", "auto", fl.OLLAMA_CHAT_URL, ranking=loaded)
    assert ovr["r1_model"] == "custom:1b"
    assert ovr["ocr_engine"] == "ollama-ocr"


def test_unified_ram_safety_skips_oversized_models(monkeypatch) -> None:
    gib = 1024**3
    installed = [
        {"name": "gemma4:26b", "size": int(18.0 * gib)},
        {"name": "qwen3:30b-a3b", "size": int(18.0 * gib)},
        {"name": "gemma4:12b", "size": int(8.0 * gib)},
        {"name": "glm-ocr:latest", "size": int(2.7 * gib)},
    ]
    caps = {
        "gemma4:26b": {"completion", "vision"},
        "gemma4:12b": {"completion", "vision"},
        "glm-ocr:latest": {"completion", "vision"},
    }
    monkeypatch.setattr(fl, "list_ollama_models", lambda _url: installed)
    monkeypatch.setattr(fl, "get_ollama_model_capabilities", lambda m, _url: caps.get(m, set()))
    monkeypatch.setattr(fl, "detect_local_gpu_memory_gb", lambda: 26.0)
    monkeypatch.setattr(fl, "detect_safe_model_max_gb", lambda: 15.2)
    monkeypatch.setattr(fl, "is_paddle_cuda_available", lambda: False)

    sel = fl.select_runtime_models("auto", "auto", "auto", "auto", fl.OLLAMA_CHAT_URL)
    assert sel["r1_model"] == "gemma4:12b"
    assert sel["r2_model"] == "gemma4:12b"
    assert sel["ocr_model"] == "glm-ocr:latest"
    assert sel["skipped_oversized"] == ["gemma4:26b", "qwen3:30b-a3b"]


def test_read_amd_sysfs_memory_caps_gtt_with_ttm_pages_limit(tmp_path: Path, monkeypatch) -> None:
    card_dev = tmp_path / "drm" / "card1" / "device"
    card_dev.mkdir(parents=True)
    gib = 1024**3
    (card_dev / "mem_info_vram_total").write_text(str(6 * gib), encoding="utf-8")
    (card_dev / "mem_info_gtt_total").write_text(str(20 * gib), encoding="utf-8")
    ttm = tmp_path / "pages_limit"
    ttm.write_text(str(3670016), encoding="utf-8")  # 14 GiB at 4096 B page size

    monkeypatch.setattr(fl.os, "sysconf", lambda _name: 4096)
    assert fl._read_amd_sysfs_memory_gb(tmp_path / "drm", ttm) == 20.0

    # Without TTM limit file, falls back to raw VRAM + GTT sum
    assert fl._read_amd_sysfs_memory_gb(tmp_path / "drm", tmp_path / "missing") == 26.0


def test_vision_first_pipeline_falls_back_only_for_misses(tmp_path: Path, monkeypatch) -> None:
    import argparse

    docs = [
        {"label": "ok.pdf", "source_file": tmp_path / "ok.pdf", "page_index": 0},
        {"label": "miss.pdf", "source_file": tmp_path / "miss.pdf", "page_index": 0},
        {"label": "bad.pdf", "source_file": tmp_path / "bad.pdf", "page_index": 0},
    ]

    def fake_vision(skipped_docs, *_args):
        assert [d["label"] for d, _ in skipped_docs] == ["ok.pdf", "miss.pdf", "bad.pdf"]
        return (
            [{"_file": "ok.pdf", "gross_total": 100.0}],
            [
                {"file": "miss.pdf", "reason": "vision failed"},
                {"file": "bad.pdf", "reason": "vision failed"},
            ],
        )

    def fake_ocr(fallback_docs, *_args):
        assert [d["label"] for d in fallback_docs] == ["miss.pdf", "bad.pdf"]
        return (
            [{"label": "miss.pdf", "ocr_text": "TOPLAM 200"}],
            [({"label": "bad.pdf"}, "empty ocr")],
        )

    def fake_r1(ocr_passed, *_args):
        assert [d["label"] for d in ocr_passed] == ["miss.pdf"]
        return ([{"_file": "miss.pdf", "gross_total": 200.0}], [])

    monkeypatch.setattr(fl, "run_round2_vision_stage", fake_vision)
    monkeypatch.setattr(fl, "_run_round1_for_engine", fake_ocr)
    monkeypatch.setattr(fl, "run_round1_llm_stage", fake_r1)
    monkeypatch.setattr(fl, "unload_ollama_model", lambda *_args: None)

    args = argparse.Namespace(
        ocr_engine="ollama-ocr",
        ocr_model="glm-ocr:latest",
        r1_model="gemma4:12b",
        r2_model="gemma4:12b",
        ollama_url=fl.OLLAMA_CHAT_URL,
        vision_first=True,
    )
    items, manual, hints = fl._run_vision_first_pipeline(docs, tmp_path, "OCR", "VIS", {}, {1, 10, 20}, args)
    assert [it["_file"] for it in items] == ["ok.pdf", "miss.pdf"]
    assert len(manual) == 1 and manual[0]["file"] == "bad.pdf"
    assert "empty ocr" in manual[0]["reason"]
    assert "miss.pdf" in hints


def test_dec_rejects_non_finite_and_bool() -> None:
    import pytest

    for bad in ("NaN", "Infinity", "-Inf", float("nan"), float("inf"), True, False, None, "abc"):
        with pytest.raises(ValueError, match="parasal değer"):
            fl.dec(bad)


def test_write_xlsx_uses_string_datatype_without_visible_quote(tmp_path: Path) -> None:
    import openpyxl

    out_xlsx = tmp_path / "safe.xlsx"
    row = {c: "-" for c in fl.COLS}
    row["Fiş Açıklama"] = "=SUM(A1:A2)"
    row["Detay Açıklama"] = "@cmd"
    row["Borç"] = Decimal("100.00")
    row["Alacak"] = Decimal("100.00")
    row["Evrak No"] = 1
    row["Miktar"] = None
    row["Kur"] = None
    row["Döviz Tutar"] = None
    fl.write_xlsx([row], out_xlsx)

    wb = openpyxl.load_workbook(out_xlsx, data_only=False)
    try:
        ws = wb["Fiş Aktarım Şablon"]
        assert ws["C2"].value == "=SUM(A1:A2)"
        assert ws["C2"].data_type == "s"
        assert ws["G2"].value == "@cmd"
        assert ws["G2"].data_type == "s"
        assert ws["A2"].value == "-"
        assert ws["A2"].data_type == "s"
        assert ws["H2"].value == 100.0
    finally:
        wb.close()

    assert fl._safe_xlsx_value("-") == "-"


def test_safe_extract_zip_blocks_forged_size_bomb_and_traversal(tmp_path: Path, monkeypatch) -> None:
    bomb = tmp_path / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big.txt", b"A" * 4096)
    monkeypatch.setattr(fl, "MAX_ZIP_TOTAL_BYTES", 512)
    out_dir = tmp_path / "unzip_bomb"
    out_dir.mkdir()
    assert fl._safe_extract_zip(bomb, out_dir) is False
    assert not (out_dir / "big.txt").exists()

    monkeypatch.undo()
    trav = tmp_path / "trav.zip"
    with zipfile.ZipFile(trav, "w") as zf:
        zf.writestr("../escape.txt", b"bad")
        zf.writestr("/abs.txt", b"bad")
        zf.writestr("ok.txt", b"good")
    out_trav = tmp_path / "unzip_trav"
    out_trav.mkdir()
    assert fl._safe_extract_zip(trav, out_trav) is True
    assert not (tmp_path / "escape.txt").exists()
    assert (out_trav / "ok.txt").read_bytes() == b"good"


def test_cli_validation_and_eof_input(tmp_path: Path, monkeypatch) -> None:
    import pytest

    with pytest.raises(SystemExit) as exc_info:
        fl.parse_args(["--ocr-limit", "0", "dummy.pdf"])
    assert exc_info.value.code == 2

    with pytest.raises(SystemExit) as exc_info2:
        fl.parse_args(["--r1-llm-timeout", "-1", "dummy.pdf"])
    assert exc_info2.value.code == 2

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    with pytest.raises(SystemExit, match="JSON dosyası okunamadı"):
        fl.main(["--from-json", str(bad_json), "--no-advise", "--no-benchmark"])

    def raise_eof(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", raise_eof)
    assert fl._safe_input("prompt: ") == ""
