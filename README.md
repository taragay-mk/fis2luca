# Luca Fiş Aktarım – Devir Dosyası
**Skill / Araç:** `fis-to-luca-masraf-beyani` v1.8
**Son güncelleme:** 2026-12-17
**Durum:** Aktif, GPU-only iki turlu triyaj, deterministik KDV uzlaştırma & AI kategori danışmanı doğrulandı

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
- **GPU-only mimari (RTX 3050 6 GB):** Tur 1 öncesinde Ollama modelleri VRAM'den indirilir; `paddlepaddle-gpu` (`PP-OCRv6`) alt süreçte çalışır ve çıkarken VRAM'i %100 boşaltır. Tüm aşamalarda yerleşik `tqdm`-stili ilerleme çubuğu (`%`, geçen/kalan süre, hız) gösterilir.
- **Tur 1 (Hızlı Geçiş):**
  - Genişlik normalize PDF render (`min_width=1100`, `max_dpi=220`) + `PP-OCRv6` (`--ocr-limit 1600`, `--ocr-timeout 6.0s`) + `gemma4:e4b` (GPU metin modu, `--r1-llm-timeout 30s`, uzun fişler için dinamik `num_ctx=8192`).
  - **Deterministik KDV uzlaştırma (`reconcile_slip`) & ÖKC tespiti:** `gross_total` ve `kdv_total` doğrulandığında LLM'in zihinsel KDV hesaplama hataları, POS satırlarındaki `%` OCR kaymaları (`801/901/201 -> %01`, `810/910/x10 -> %10`, `820/920 -> %20`) ve tek oranlı KDV oranı sapmaları anında düzeltilir. `EKÜ NO` / `Z NO` içeren klasik ÖKC fişlerinin yanlışlıkla `EA-` işaretlenmesi engellenir.
  - `--round2 skip` (veya `--r1-retry`) kullanılmadıkça yavaş `think=True` tekrar denemesi atlanıp doğrudan Tur 2 Vision'a aktarılır.
- **Tur 2 (Vision Yedek Aşaması):**
  - Tur 1'de düşük kaliteli/hatalı kalan belgeler için kullanıcıya sorulur (`--round2 ask|auto|skip`).
  - Onaylanırsa `gemma4:e4b` VRAM'den indirilir; PDF'ler `max_width=1600` (25 MP üst sınır, 100 MP uyarısı yok) ile render edilir, yalnızca KDV özet veya ürün satırları bölgesi kırpılıp (düşük güvenli taramalarda kontrast artırmalı) `qwen3.5-9b-uncensored` Vision (`--r2-timeout 45s`) modeline verilir.
- **Mükerrer kontrolü & JSON koruması:** Yan `.json` dosyası mükerrer kontrolünden önce kaydedilir. `Fiş No + Tarih + Tutar` eşleşmesinde etkileşimli olarak çıkarılabilir (`c`), dahil edilebilir (`d`) veya `--dedupe` / `--allow-duplicates` ile doğrudan işlenebilir.
- **AI Olağandışı Kalem Danışmanı & Etkileşimli Düzeltme:** Excel/JSON üretildikten sonra yerel AI olağandışı/belirsiz giderleri (örn. akaryakıt istasyonundan gıda dışı ürün, eczane/hediyelik vb.) not ve alternatif önerileriyle listeler. Etkileşimli terminalde `19=yemek_ikram`, `22 sil` veya serbest Türkçe/İngilizce talimatla anında kategori güncelleyip `.xlsx`/`.json` yeniden üretilebilir (`--no-advise` ile atlanabilir).

## 8. Kurulum (Linux & Windows 11)

> **Donanım Gereksinimi:** NVIDIA GPU (en az 6 GB VRAM, CUDA 13 uyumlu güncel sürücü). Script GPU-only `paddlepaddle-gpu` ve yerel Ollama kullanır.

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
Ollama'nın çalıştığından emin olun (Linux'ta `ollama serve`, Windows'ta Ollama masaüstü uygulaması açık olmalı):

```bash
# Tur 1 (Hızlı ayrıştırma — zorunlu):
ollama pull gemma4:e4b

# Tur 2 (Düşük kaliteli belgeler için Vision — önerilen):
ollama pull qwen3.5:9b
```
*(Not: Varsayılan Tur 2 etiketi `qwen3.5-9b-uncensored:latest` yerine resmi `qwen3.5:9b` kullanmak için komut satırında `--r2-model qwen3.5:9b` verin; ya da Hugging Face GGUF kullanıyorsanız `ollama cp` ile `qwen3.5-9b-uncensored:latest` etiketi oluşturun.)*

---

### 4) OCR (`PP-OCRv6`) ve Python Bağımlılıkları
* **Python paketleri:** `fis_to_luca.py` içinde `uv` (PEP 723) bağımlılıkları tanımlıdır; `pip install` gerekmez. İlk çalıştırmada `uv` otomatik olarak Python 3.12 ortamını, `paddlepaddle-gpu` (`cu130`) ve `paddleocr` paketlerini indirip kurar.
* **OCR modelleri:** İlk çalıştırmada PaddleOCR modelleri otomatik indirilir. Türkçe (`ç, ğ, ı, İ, ö, ş, ü, ₺`) fişlerde en yüksek hız/kalite için `PP-OCRv6_medium` modellerini önceden indirebilirsiniz:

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
