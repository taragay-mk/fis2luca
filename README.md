# Luca Fiş Aktarım – Devir Dosyası
**Skill / Araç:** `fis-to-luca-masraf-beyani` v1.8
**Son güncelleme:** 2027-01-01
**Durum:** Aktif, donanıma uyumlu (CUDA / Vulkan / Ollama) iki turlu triyaj, deterministik KDV uzlaştırma & AI kategori danışmanı doğrulandı

## 1. Amaç
PDF/görsel POS ve ÖKC fişleri ile e-Arşiv faturalarından GPU hızlandırmalı yerel OCR + LLM triyajıyla Luca "Fiş Aktarım Şablon" formatında **özet masraf beyanı xlsx** üretmek.

## 2. Altın Kural
**Evrak No her zaman 1.** Fişte tek evrak no bulunması esastır; tüm satırlarda aynı evrak no (1) kullanılır.

## 3. Sabit Kurallar
- **Belge Türü:** MF (varsayılan, `--config` ile değiştirilebilir)
- **Fiş Açıklama:** `"Masraf Beyanı"` (varsayılan, `--config` ile değiştirilebilir)
- **Detay Açıklama:** hesap bazlı genel metin; **E-Arşiv (`E-ARŞİV FATURA` / `ETTN` / `GMU-507`) başlığı taşıyan belgelerin gider ve KDV satırları `"EA-"` ön ekiyle ayrı gruplanır** (belge no yazılmaz)
- **Evrak No:** 1 (tüm satırlarda)
- **Fiş No:** `2026/12/0001` (aylık güncellenir; örn. gelecek ay `2027/01/0001`)
- **Fiş Tarihi:** ilgili ayın son günü (örn. Kasım → `30.11.2026`, Ocak → `31.01.2027`)
  - **İstisna:** Aralık 2026 fişleri için tarih **`15.12.2026`**
- **Evrak Tarihi:** şimdilik fiş tarihiyle aynı
- **Para Birimi:** TRY
- **Miktar / Kur / Döviz Tutar:** boş (zorunlu değil)
- **Borç = Alacak** (script `Decimal` denge kontrolü yapar; denge yoksa durur)

## 4. Varsayılan Hesap Eşleştirme
*(Farklı şirketler ve hesap planları için aşağıdaki 6. Bölümdeki `--config` JSON dosyasını kullanın.)*

| Fiş İçeriği | Hesap Kodu |
|---|---|
| Yemek / kafe / ikram / şekerleme / market gıda | `740.01.0103` – Yemek Kartı ve Yemekhane Giderleri |
| İş makinesi bakım/onarım (hırdavat, anahtar, tamir, yedek parça) | `740.02.0015` – İş Makinesi Bakım Onarım Giderleri |
| Otel / konaklama faturası | `770.02.0019` – Seyahat ve Konaklama Giderleri |
| Konaklama vergisi (KNV / TOPKNV) | `770.02.0019` – Seyahat ve Konaklama Giderleri (**KDV'siz ayrı satır**) |

**KDV Hesapları:**
| Oran | Hesap Kodu |
|---|---|
| %1 | `191.108.01` – %1 İndirilecek KDV (Yurtiçi Tevkifatsız) |
| %10 | `191.108.10` – %10 İndirilecek KDV (Yurtiçi Tevkifatsız) |
| %20 | `191.108.20` – %20 İndirilecek KDV (Yurtiçi Tevkifatsız) |

**Karşı Hesap (Alacak):** `336.01.0019` – Masraf beyanı karşılığı cari hesap

## 5. Detay Açıklama Eşleştirmesi
*(Belgede E-Arşiv başlığı varsa ilgili satırın açıklaması `"EA-"` ile başlar.)*

| Hesap Kodu | Standart ÖKC/POS Detay Açıklama | E-Arşiv (`EA-`) Detay Açıklama |
|---|---|---|
| `740.01.0103` | Yemek, kafe ve ikram fişleri | EA-Yemek, kafe ve ikram fişleri |
| `740.02.0015` | İş makinesi bakım onarım giderleri | EA-İş makinesi bakım onarım giderleri |
| `770.02.0019` (Matrah) | Seyahat ve konaklama giderleri | EA-Seyahat ve konaklama giderleri |
| `770.02.0019` (KNV) | Konaklama vergisi giderleri | EA-Konaklama vergisi giderleri |
| `191.108.01` | %1 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV | EA-%1 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV |
| `191.108.10` | %10 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV | EA-%10 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV |
| `191.108.20` | %20 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV | EA-%20 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV |
| `336.01.0019` | Masraf beyanı karşılığı cari hesap | *(tek cari satır olarak sabit)* |

## 6. Çoklu Şirket & Özel Hesap Planı (`--config firma.json`)
Farklı şirketler, alt hesap kodları, yeni gider türleri (ör. akaryakıt, kargo, kırtasiye) veya farklı cari/kasa karşı hesapları için JSON dosyası tanımlayıp `--config` ile verebilirsiniz (müşteri bilgilerini gizli tutmak için `*_config.json` dosyalarını `.gitignore` içinde tutmanız önerilir).

Örnek şablon oluşturmak için:
```bash
./fis_to_luca.py --init-config firma_b.json
```

Örnek JSON yapısı (`firma_b.json`):
```json
{
  "firma_adi": "Örnek Ticaret A.Ş.",
  "fis_aciklama": "Masraf Beyanı",
  "evrak_no": 1,
  "belge_turu": "MF",
  "para_birimi": "TRY",
  "karsi_hesap": "335.01.0002",
  "karsi_hesap_aciklama": "Personel masraf avansı / cari hesap",
  "knv_kategori": "konaklama",
  "knv_aciklama": "Konaklama vergisi giderleri",
  "kategoriler": {
    "yemek_ikram": {
      "hesap": "770.01.0005",
      "aciklama": "Yemek, kafe ve ikram fişleri",
      "ipucu": "Restoran, kafe, kahve, tatlı, market gıda, su, ikram"
    },
    "konaklama": {
      "hesap": "770.02.0019",
      "aciklama": "Seyahat ve konaklama giderleri",
      "ipucu": "Otel, konaklama faturası veya konaklama vergisi (KNV) içeren fişler"
    },
    "akaryakit": {
      "hesap": "770.02.0007",
      "aciklama": "Binek araç yakıt giderleri",
      "ipucu": "Akaryakıt istasyonu, benzin, motorin fişleri"
    }
  },
  "kdv_hesaplari": {
    "1":  {"hesap": "191.01.01", "aciklama": "%1 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV"},
    "10": {"hesap": "191.01.10", "aciklama": "%10 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV"},
    "20": {"hesap": "191.01.20", "aciklama": "%20 oranlı yurtiçi tevkifatsız alımlara ait indirilecek KDV"}
  }
}
```
* **Dinamik LLM yönlendirmesi:** Script `kategoriler` altındaki her anahtarı ve `"ipucu"` metnini otomatik olarak Tur 1 ve Tur 2 istemlerine (prompt) ve JSON şemasına enjekte eder; kod değişikliği gerekmez.
* **KNV kuralı:** Fişte `TOPKNV` / konaklama vergisi varsa otomatik olarak `knv_kategori` hesabına (varsayılan `770.02.0019`) KDV'siz ayrı satır olarak yazılır.

## 7. İşleme ve İki Turlu GPU Triyaj Kuralları
- **İç içe klasör ve zip desteği:** Klasörler, alt klasörler ve en fazla 1 düzey iç içe `.zip` arşivleri (`zip` içinde `zip`, daha derine inmeden; `__MACOSX` ve `._*` dosyaları atlanarak) otomatik açılır.
- **Donanıma uyumlu GPU mimarisi:** Tur 1 öncesinde Ollama modelleri VRAM'den indirilir; `--ocr-engine auto` CUDA varsa `paddlepaddle-gpu` (`PP-OCRv6`), yoksa kurulu Ollama OCR modelini (ör. `glm-ocr`), o da yoksa doğrudan Vision LLM'i seçer. `--r1-model auto` ve `--r2-model auto` kurulu Ollama modellerini ve GPU belleğini (`/sys/class/drm` veya `nvidia-smi`) tespit edip en uygun modelleri otomatik seçer. Tüm aşamalarda yerleşik `tqdm`-stili ilerleme çubuğu (`%`, geçen/kalan süre, hız) gösterilir.
- **Tur 1 (Hızlı Geçiş):**
  - CUDA varsa genişlik normalize PDF render (`min_width=1100`, `max_dpi=220`) + `PP-OCRv6` (`--ocr-limit 1600`, `--ocr-timeout 6.0s`); Vulkan/non-CUDA sistemlerde Ollama OCR (`glm-ocr`, varsayılan `--ocr-timeout 45.0s`) çalışır.
  - Seçilen Tur 1 LLM (6 GB gibi küçük GPU'larda `gemma4:e4b`, daha yüksek bellekte `gemma4:12b` → `qwen3.5:9b` → `qwen2.5:7b` öncelikli) JSON şemalı olarak fişi ayrıştırır.
  - **Deterministik KDV uzlaştırma (`reconcile_slip`) & ÖKC tespiti:** `gross_total` ve `kdv_total` doğrulandığında LLM'in zihinsel KDV hesaplama hataları, POS satırlarındaki `%` OCR kaymaları (`801/901/201 -> %01`, `810/910/x10 -> %10`, `820/920 -> %20`) ve tek oranlı KDV oranı sapmaları anında düzeltilir. `EKÜ NO` / `Z NO` içeren klasik ÖKC fişlerinin yanlışlıkla `EA-` işaretlenmesi engellenir.
  - `--round2 skip` (veya `--r1-retry`) kullanılmadıkça yavaş `think=True` tekrar denemesi atlanıp doğrudan Tur 2 Vision'a aktarılır.
- **Tur 2 (Vision Yedek Aşaması):**
  - Tur 1'de düşük kaliteli/hatalı kalan belgeler için kullanıcıya sorulur (`--round2 ask|auto|skip`).
  - Onaylanırsa Tur 1 modeli VRAM'den indirilir; PDF'ler `max_width=1600` (25 MP üst sınır, 100 MP uyarısı yok) ile render edilir. Tur 1 OCR metni varsa yalnızca KDV özet/ürün bölgesi kırpılır (düşük güvenli taramalarda kontrast artırmalı); OCR metni yoksa **tüm fiş** gönderilip üst bilgiler de görselden okunur (`--r2-model auto`, öncelik: `qwen3-vl:8b` → `qwen3.5:9b` → `qwen3.5-9b-uncensored:latest` → `gemma4:12b` → `gemma4:e4b`, `--r2-timeout 45s`).
- **Mükerrer kontrolü & JSON koruması:** Yan `.json` dosyası mükerrer kontrolünden önce kaydedilir. `Fiş No + Tarih + Tutar` eşleşmesinde etkileşimli olarak çıkarılabilir (`c`), dahil edilebilir (`d`) veya `--dedupe` / `--allow-duplicates` ile doğrudan işlenebilir.
- **AI Olağandışı Kalem Danışmanı & Etkileşimli Düzeltme:** Excel/JSON üretildikten sonra yerel AI olağandışı/belirsiz giderleri (örn. akaryakıt istasyonundan gıda dışı ürün, eczane/hediyelik vb.) not ve alternatif önerileriyle listeler. Etkileşimli terminalde `19=yemek_ikram`, `22 sil` veya serbest Türkçe/İngilizce talimatla anında kategori güncelleyip `.xlsx`/`.json` yeniden üretilebilir (`--no-advise` ile atlanabilir).

## 8. Kurulum (Linux & Windows 11)

> **Donanım Gereksinimi:** Yerel Ollama çalışabilen herhangi bir GPU/APU:
> - **NVIDIA CUDA (6 GB+ VRAM):** `paddlepaddle-gpu` (`PP-OCRv6`) + Ollama modelleri otomatik seçilir.
> - **AMD Vulkan / iGPU (ör. Radeon 780M, 16–26 GB paylaşımlı bellek):** `glm-ocr` (Ollama OCR) + büyük Ollama modelleri (`gemma4:12b`, `qwen3-vl:8b`, `qwen3.5:9b`) otomatik seçilir; Paddle/CUDA gerekmez.

### 1) Sistem Araçları (`git`, `uv`, `Ollama`)

> PDF render işlemi `pypdfium2` (Google PDFium wheel) ile otomatik yapılır; harici Poppler kurulumu gerekmez.

#### Linux (CachyOS / Arch)
```bash
sudo pacman -S git uv ollama
```

#### Linux (Ubuntu / Debian)
```bash
sudo apt update && sudo apt install -y git curl
curl -LsSf https://astral.sh/uv/install.sh | sh
curl -fsSL https://ollama.com/install.sh | sh
```

#### Windows 11 (PowerShell)
```powershell
winget install --id=Git.Git -e
winget install --id=astral-sh.uv -e
winget install --id=Ollama.Ollama -e
```
*(Windows'ta kurulumdan sonra PowerShell'i yeniden başlatıp `uv --version` komutunun çalıştığını doğrulayın.)*

---

### 2) Repoyu İndirin
```bash
git clone https://github.com/taragay-mk/fis2luca.git
cd fis2luca
```

---

### 3) Yerel Ollama Modellerini İndirin
Ollama'nın çalıştığından emin olun (Linux'ta `ollama serve`, Windows'ta Ollama masaüstü uygulaması açık olmalı). Araç kurulu modelleri otomatik seçer:

```bash
# Yüksek bellekli AMD/Vulkan veya GPU sistemler (önerilen):
ollama pull glm-ocr        # OCR motoru (CUDA/Paddle gerektirmez)
ollama pull gemma4:12b     # Tur 1 ayrıştırma
ollama pull qwen3-vl:8b    # Tur 2 Vision (alternatif: qwen3.5:9b)

# 6 GB VRAM (ör. RTX 3050) sistemler:
ollama pull gemma4:e4b     # Tur 1 ayrıştırma
ollama pull qwen3.5:9b     # Tur 2 Vision (veya --r2-model ile özel etiket)
```

Kurulu modellerin nasıl eşleştiğini görmek için:
```bash
uv run python fis_to_luca.py --list-models
```

---

### 4) OCR (`PP-OCRv6` — yalnızca CUDA sistemler) ve Python Bağımlılıkları
* **Python paketleri (non-CUDA / genel kullanım):** `uv sync --frozen` ile proje `.venv`'ini kurun ve `uv run python fis_to_luca.py` ile çalıştırın.
* **Python paketleri (CUDA + `PP-OCRv6`):** `./fis_to_luca.py` (PEP 723) ilk çalıştırmada Python 3.12, `paddlepaddle-gpu` (`cu130`) ve `paddleocr` paketlerini otomatik indirir.
* **OCR modelleri (yalnızca PaddleOCR kullanan CUDA sistemler):** Türkçe (`ç, ğ, ı, İ, ö, ş, ü, ₺`) fişlerde en yüksek hız/kalite için `PP-OCRv6_medium` modellerini önceden indirebilirsiniz:

**Linux / macOS:**
```bash
uv tool run --from huggingface-hub hf download PaddlePaddle/PP-OCRv6_medium_det --local-dir ~/.paddlex/official_models/PP-OCRv6_medium_det
uv tool run --from huggingface-hub hf download PaddlePaddle/PP-OCRv6_medium_rec --local-dir ~/.paddlex/official_models/PP-OCRv6_medium_rec
```

**Windows 11 (PowerShell):**
```powershell
uv tool run --from huggingface-hub hf download PaddlePaddle/PP-OCRv6_medium_det --local-dir "$env:USERPROFILE\.paddlex\official_models\PP-OCRv6_medium_det"
uv tool run --from huggingface-hub hf download PaddlePaddle/PP-OCRv6_medium_rec --local-dir "$env:USERPROFILE\.paddlex\official_models\PP-OCRv6_medium_rec"
```

---

## 9. Kullanım (`fis_to_luca.py`)

CUDA GPU'lu Linux sistemlerde doğrudan `./fis_to_luca.py`, AMD/Vulkan/CPU/Windows sistemlerde ise `uv run python fis_to_luca.py` (PEP 723 `paddlepaddle-gpu` bağımlılığını atlayarak senkronize `.venv` kullanır) şeklinde çalıştırabilirsiniz:

```bash
# Kurulu GPU belleğini, Ollama modellerini ve otomatik seçimi kontrol etme:
uv run python fis_to_luca.py --list-models

# Standart etkileşimli çalıştırma (modeller ve OCR motoru otomatik seçilir):
uv run python fis_to_luca.py ~/Downloads/fisler.zip -o fis_ozet_masraf_beyani.xlsx

# Belirli motor ve modellerle çalıştırma (ör. Vulkan üzerinde glm-ocr + gemma4:12b + qwen3-vl:8b):
uv run python fis_to_luca.py ~/Downloads/fisler.zip --ocr-engine ollama-ocr --ocr-model glm-ocr --r1-model gemma4:12b --r2-model qwen3-vl:8b -o fis_ozet_masraf_beyani.xlsx

# Özel şirket hesap planı, otomatik Tur 2 ve otomatik mükerrer temizliği ile çalıştırma:
uv run python fis_to_luca.py ~/Downloads/fisler.zip --config ./firma_b.json --round2 auto --dedupe -o firma_b_masraf.xlsx

# Etkileşimli olmayan / betik çalıştırma (AI danışma adımını atlar):
uv run python fis_to_luca.py ~/Downloads/klasor --round2 auto --dedupe --no-advise -o fis_ozet_masraf_beyani.xlsx

# Yeni şirket için örnek JSON yapılandırması oluşturma:
uv run python fis_to_luca.py --init-config firma_b.json

# Manuel düzeltme sonrası JSON'dan anında Excel üretme:
uv run python fis_to_luca.py --from-json fis_ozet_masraf_beyani.json --config ./firma_b.json -o fis_ozet_masraf_beyani.xlsx
```

## 10. Geliştirme Testleri

```bash
uv sync --frozen --extra dev
uv run ruff check fis_to_luca.py tests
uv run ruff format --check fis_to_luca.py tests
uv run pytest -v tests
```

## 11. Lisans
MIT
