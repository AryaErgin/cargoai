# CargoAI — Ajan devir dosyası (Codex + Claude Code)

> Bu dosya, projede çalışan her yapay zeka ajanının (OpenAI Codex, Claude Code) ve insanın **ilk okuyacağı** dosyadır.
> Kullanıcıya her zaman **Türkçe** cevap ver. Kod, yorumlar, commit mesajları ve teknik dokümanlar İngilizce kalır.
> Son güncelleme: 12 Aralık 2026 (İstanbul).

---

## 1. Proje ne?

**CargoAI**, freight forwarding (lojistik aracılığı) işini otomatikleştiren bir yazılım.
Forwarder'ın en çok vakit harcadığı akış: müşteri talebini okumak → taşıyıcılardan fiyat toplamak → fiyatları karşılaştırmak → müşteriye teklif hazırlamak.

**İş modeli**
- **Model B (şimdi):** Forwarder'lara SaaS. Konumlandırma: **"fiyatlama uzmanının asistanı"** — personel azaltmak değil, aynı ekibin daha hızlı ve daha çok teklif çıkarması.
- **Model A (uzun vade, sadece not):** Yük sahibi ↔ taşıyıcı aracısız platform. Satış dilinde, UI metinlerinde, sunumlarda **kullanılmaz**.

**Farklılaşma (her teknik kararda bunu koru)**
1. Her kanaldan taşıyıcı fiyatı: mail, Excel/PDF tarife, yapıştırılan WhatsApp metni / ekran görüntüsü → tek tablo.
2. Kaynağı görünen rakam: her fiyat satırı tek tıkla kaynağına (mail metni, Excel hücresi, PDF sayfası, görsel bölgesi) bağlanır.
3. Türkiye'ye özgü: Türk limanları/terminalleri, yerel masraf kalemleri, GTİP, TRY/EUR/USD, Türkçe/İngilizce karışık yazışma, Türk sayı biçimi (`1.250,00`).
4. Üç kural: **LLM fiyat hesaplamaz · onaysız hiçbir şey gönderilmez · forwarder'ın yerine geçilmez.**

Rakipler (Avrupa): Nexcade, 5U AI, Freightmate. Türkiye'de yerleşik rakip yok; pencere ~12-18 ay.

---

## 2. Değişmez teknik kurallar

- `pricing/`, `rate_management/`, `sourcing/` içinde **hiçbir LLM/OpenAI çağrısı yok.** Bunu doğrulayan otomatik test var; kırma.
- Para hep `Decimal`. Float yok. Belirsiz sayı biçimi → operatöre sorulur.
- Çok kiracılı (multi-tenant) DB: her iş sorgusu `tenant_id` ile sınırlı, repository'ler üzerinden. Kiracılar arası referans yok.
- Şema değişikliği = yeni Alembic migration (`migrations/versions/`). Eski migration düzenlenmez.
- `app/` altındaki mevcut parser prompt'ları, `schemas/`, mevcut `evaluation/` ve `data/` dosyalarına görev açıkça söylemedikçe dokunulmaz. Dokunulursa önce ve sonra benchmark çalıştırılır, fark raporlanır.
- Testlerde gerçek OpenAI, mail veya taşıyıcı çağrısı yok — hepsi mock.
- Sırlar (`OPENAI_API_KEY`, `DATABASE_URL`) sadece backend'de; asla commit edilmez, frontend'e gitmez. `.env` git'e girmez.
- Tarayıcıya / müşteriye açık API'ye **alış fiyatı, taşıyıcı adı/e-postası** sızmaz. Taşıyıcıya giden maile **müşteri adı, satış fiyatı, hedef fiyat** sızmaz.
- Mail gönderimi yok: sadece taslak + `.eml` dışa aktarma + "elle gönderildi" işareti.
- Kimlik doğrulama: pilot için e-posta + parola girişi var, `CARGOAI_PASSWORD_LOGIN=1` ile açılır; oturum kiracıyı belirler (`/internal/*`, `/parse/*`), demo bayraklarıyla birlikte açılamaz, `CARGOAI_PILOT_RLS=1` ile birlikte çalışır (auth tablolarında da RLS). Bayrak yoksa API yalnız loopback + `CARGOAI_LOCAL_DEMO=1` demo modunda çalışır; yerel operatör ekranı `CARGOAI_LOCAL_INTERNAL_OPERATOR=1` + demo tenant.
- LLM kullanımı kiracı bazında, varsayılan **KAPALI**. Yalnız host CLI (`python -m auth.cli llm-enable / llm-disable`) ile, kiracı yöneticisinin kayıtlı açık onayıyla açılır; tarayıcı ve API girişi açamaz. Her sağlayıcı çağrısından önce merkezi kapı (`sourcing.llm_budget.charge_llm_call`) onayı denetler; kapıyı gevşetme.
- Bir test kalırsa testi geçsin diye değiştirme: önce istenen davranış değişikliği mi, gerçek hata mı, onu kanıtla. Gerçek hataysa **kodu** düzelt.

---

## 3. Repo ve komutlar (Windows PowerShell)

```
app/          LLM ayrıştırıcılar (spot, tender), email intake
api/          FastAPI
frontend/     Next.js (App Router, TS, plain CSS, Vitest)
pricing/      Deterministik deniz FCL fiyat motoru
rate_management/  Sürümlü navlun tabloları
sourcing/     Tedarik ajanı (taşıyıcı seçimi, RFQ şablonu, CLI) — LLM yok
database/     Modeller, repository'ler, seed
migrations/   Alembic
docs/         vision.md, plans/
tests/        Backend testleri
```

İlk kurulum (yeni bilgisayarda):
```powershell
git clone https://github.com/AryaErgin/cargoai.git
cd cargoai
git checkout tedarik-ajani
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
# .env dosyasını KENDİN oluştur: OPENAI_API_KEY=..., DATABASE_URL=sqlite:///./cargoai.db
```

Testler:
```powershell
$env:OPENAI_API_KEY = "offline-test-placeholder"   # testler LLM'i mock'lar
python -m pytest tests -q
cd frontend; npm install; npm test -- --run; npx tsc --noEmit
```

Demo: `.\start-backend.ps1` ve `.\start-frontend.ps1` (ayrı terminallerde), sonra http://localhost:3000.
CLI: `python -m sourcing.cli --help` (list, show, approve, export-eml, sender, defaults, ...).

---

## 4. Okunması gereken belgeler (öncelik sırasıyla)

1. **Bu dosya.**
2. `docs/vision.md` — vizyon, roller (FORWARDER/SHIPPER/CARRIER), yol haritası.
3. `docs/plans/2026-11-09-carrier-sourcing-agent.md` — ana plan:
   - Bölüm 17: kullanıcının 1. aşama kararları
   - Bölüm 18 (18.1–18.19): **Aşama 2a** planı (taşıyıcı cevaplarını okuma)
   - Bölüm 18.20: 2a için kullanıcı kararları
   - Bölüm 19: **Aşama 2b** planı (farklılaşma)
4. `CLAUDE.md` — Claude Code'un proje kuralları (aynı kurallar burada da geçerli).
5. `.claude/agents/*.md` — rol tanımları (architect, backend-developer, frontend-developer, test-engineer, code-reviewer). Codex alt ajan kullanmasa da bunları **kontrol listesi** olarak kullan.

---

## 5. Şu anki durum (10 Aralık 2026)

- Dal **`tedarik-ajani`**. Son uygulama commit’i `591b93b`, önceki devir `e107612`. Bu kaydın commit’i için `git log -1 --oneline -- AGENTS.md` çalıştır.
- Grup sonu testlerinde **1.430 backend testi ve 5 alt test** (WSL, gerçek PostgreSQL 18.3 izolasyon testleri dahil) ve **251 frontend testi** geçti. TypeScript kontrolü ve Next.js üretim derlemesi geçti. Backend’de FastAPI / OpenTelemetry bağımlılığından bir kullanımdan kaldırma uyarısı var.
- Bitti:
  - Talep ayrıştırma, fiyat motoru, çok kiracılı DB, e-posta intake.
  - Aşama 1 (tedarik ajanı): taşıyıcı seçimi (en fazla 5), İngilizce RFQ şablonu v4, `.eml` dışa aktarma, 48 saat cevap süresi, demo verisi, CLI, "Request carrier rates" paneli.
  - Brüt ağırlık "total (approx. per container)", geçmiş tarih uyarısı, gönderen imzası (tenant ayarı, migration 0006).
  - `customer_role` (BUYER/SELLER/UNKNOWN), incoterm × rol masraf kapsamı (`charge_scope`, migration 0007), `tenants.tenant_type`.
  - `docs/vision.md`, 2a planı (bölüm 18), 2b planı (bölüm 19).
  - Şema sapması testindeki yinelenen kısıt adı düzeltildi (`41edb41`). 6.C kararları planın 18.20, 18.21 ve 19.13 bölümlerinde kayıtlı.
  - P2-B0 ve P2-B1/F1 tamamlandı. Pickup adresi, DDP gümrükleme hizmet ücreti ve iptal edilen RFQ'ların ayrı sayımı devrede.
  - P2-B2/B3 tamamlandı (`2421cf6`). Migration 0009 taşıyıcı yanıt tablolarını ve RFQ'da istenen masraf kalemlerinin kaydını ekledi.
  - P2-B3a/B4/B5 tamamlandı. RFQ v6 satıcının ön taşımasını adres varsa ister. E-posta ve yapıştırılan metin okunur. Eşleştirme aynı kiracıdaki referans kodlarını ve ileti kimliklerini kullanır. Çelişkili eşleşmeler elle incelenmek üzere adaylarla döner.
  - P2-B6 ile e-posta ve yapıştırılan yanıtların kaydı, elle atama, yeniden atama ve yok sayma işlemleri backend'e eklendi. Aynı iletiyi yeniden yüklemek ikinci teklif üretmez. Müşteri ve operatör sayaçları, eşleşmiş yanıtı olan her RFQ'yu bir kez sayar.
  - 2a ve 2b görev listeleri tamamlandı (18.16, 19.10). Operatör yanıtları inceler, kaynakları açar, fiyatı onaylar, teklifleri karşılaştırır ve seçilen tekliften TR/EN müşteri taslağı oluşturur. Excel, metin katmanlı PDF, sohbet ve onaylı ekran görüntüsü desteklenir. Migration 0010–0011, düzeltme kaydı, hatırlatıcılar ve dosyalar için saklama/silme devrede.
  - Türkiye paketi yedi liman/terminal referansı, GTİP biçim kontrolü, tarihli TCMB dosyasından TRY/EUR/USD ve dört TR/EN örnek içeriyor. Altı sentetik taşıyıcılı satış demosu Windows’ta `./start-sales-demo.ps1` ile açılıyor.
  - Pilot için PostgreSQL satır izolasyonu, kişisel veri içermeyen istek günlükleri, yedekleme ve ayrı veritabanına geri yükleme doğrulandı. Veri haritası ve aydınlatma taslağı `docs/` altında. `/internal/road` Türkiye–Avrupa FTL/LTL taleplerini taşıyıcı taslağına dönüştürüyor.
  - Pilot e-posta + parola girişi, kiracı bazında LLM onayı (Q1, varsayılan KAPALI, migration `0015_llm`) ve auth tablolarında RLS (Q8) tamamlandı. Plan: `docs/plans/2026-12-12-tenant-llm-consent-and-auth-rls.md`.
- **Sıradaki görev:** Faz A (`docs/plans/2026-12-10-tender-lot-rfq-and-door-to-door.md`) babanın geri bildirimini bekliyor. Gerçek PostgreSQL auth izolasyon testleri (`tests/test_pilot_rls.py`, `tests/test_pilot_rls_auth.py`, `CARGOAI_TEST_PG_BIN`) bu Windows makinesinde koşulmadı; parola girişi pilot RLS ile gerçek pilotta açılmadan önce WSL/Linux'ta koşulmalı ve geçmeli. Canlı pilot için veri sorumlusunun bilgileri ve gerçek hizmet yapılandırması gerekiyor; açık güvenlik soruları 6.F'de.

---

## 6. Kullanıcının verdiği kararlar (hepsi bağlayıcı)

**A. Aşama 1 (bölüm 17'de kayıtlı):** butonla tetikleme; en fazla 5 taşıyıcı (rotada tanımlı olmayan ama geçmişte fiyat vermiş olanlar daha düşük öncelikle); sadece İngilizce şablon; 48 saat cevap süresi, geciken işaretlenir; saklama süresi ayarlanabilir, varsayılan 24 ay; farklı liman için gelen fiyat kaydedilmez, operatöre uyarı; taşıyıcıyla paylaşılan: POL/POD, ekipman tipi/adedi, genel yük tanımı, brüt ağırlık, cargo ready date, incoterm, DG durumu.

**B. customer_role (Incoterms 2020):**
- BUYER: EXW → pickup + origin + navlun + varış; FCA/FOB → navlun + varış; CFR/CIF/CPT/CIP → sadece varış ("navlun satıcıda" notu); DAP/DPU/DDP → RFQ gerekmez, uyarı.
- SELLER: EXW → RFQ gerekmez, uyarı; FCA/FOB → sadece origin; CFR/CIF/CPT/CIP → origin + navlun; DAP/DPU → origin + navlun + varış (vergi hariç); DDP → hepsi.
- UNKNOWN / belirsiz incoterm → her iki taraf.

**C. 2a kararları (18.20) + son ürün kararları:**
1. Navlunsuz kapsamlar (ör. BUYER + CIF): fiyata çevrilmez, onayda engellenir.
2. Eksik kapsamlı fiyatlar: otomatik kabul yok; daha geniş kapsamlı talepte kullanılırsa ACK uyarısı + teklifte "Hariç:" satırı.
3. İletişim verisi: pasif ve süresi dolmuş kayıtlar anonimleştirilir; tek kişinin kaydı talep üzerine silinebilir (`erase-contact`).
4. Operatör modu: şimdilik sadece demo tenant; gerçek tenant giriş/güvenlik işi bitince.
5. İstenmeyen ekipman ve süresi geçmiş geçerlilik: onayı engeller.
6. Sayı biçimi: `1.250,00` ve `1,250.00` kabul; `1.250` / `1,250` gibi belirsizler → `AMBIGUOUS_NUMBER_FORMAT` (ACK, operatör onaylar ya da yeniden yazar).
7. **Pickup:** SELLER + FCA/FOB/CFR/CIF/CPT/CIP/DAP/DPU/DDP için yalnızca talepte pickup adresi varsa ayrı ön taşıma satırı ve adres eklenir. BUYER + EXW için adres olmasa da satır eklenir. Diğer BUYER terimlerinde pickup istenmez.
8. **DDP:** taşıyıcıdan sadece gümrükleme hizmet ücreti istenir; vergi ve harçlar "hariç" işaretlenir.
9. (2b) Ek dosyalar ve görseller şimdilik **veritabanında** saklanır (boyut sınırlarıyla).
10. (2b) Görseller LLM'e gönderilmeden önce operatör "kişisel veri yok / kırpıldı" onayını işaretler; işaretlenmezse gönderim engellenir.
11. (2b) Müşteri teklifinde gösterim tenant ayarıdır; varsayılan **gruplu döküm** (navlun, çıkış, varış, hariç kalemler). Taşıyıcı adı ve alış fiyatı asla görünmez.

**E. Pilot kararları (10 Aralık 2026):**
1. Pilot girişi **e-posta + parola** ile olacak. Şirket OIDC/SSO sonraya kaldı.
2. Parsiyel karayolu (LTL) şimdilik **yalnızca taşıyıcıdan teklif toplama**. Kademeli tarife (ağırlık/palet/yükleme metresi) pilot verisine göre sonra.
3. İhale/lot RFQ'larında **hedef navlun varsayılan olarak taşıyıcıyla paylaşılmaz**. Operatör hat bazında açıkça seçerse paylaşılır ve bu seçim kayıt altına alınır.
4. Kapıdan kapıya teklifte **gümrük vergisi şimdilik hariç** ("Hariç" satırı). İç nakliye Excel tarifesinin yeni sürümü yüklendiğinde eski sürümle fark gösterilir.
5. Sıra onaylandı: **önce kapıdan kapıya (b), sonra ihale/lot (a)**. İhale/lot aşamasına ayrı onayla geçilir.
6. Plan bölüm 4.1 kararları: hedef navlun hat × taşıyıcı × tur bazında seçilir, "tüm taşıyıcılara uygula" kısayolu var, tam rakam paylaşılır ve kayda geçer; ihale kazanılınca sözleşme fiyatı **taslak** oluşur, operatör onaylar; kazandınız/kaybettiniz taslakları sonra; varış teslimat satırı önerilen kurala göre; yakıt için elle yüzde ayarı, %15 üzeri değişimde ACK, EPDK endeksi sonra; iç nakliye ve gümrükleme ücreti müşteriye **"KDV hariç"** notuyla gösterilir (tenant ayarı).

**F. Güvenlik kararları (12 Aralık 2026):**
1. **Q1 – gerçek veride LLM:** kiracı bazında LLM ayarı, varsayılan **KAPALI**. Kapalıyken hiçbir LLM çağrısı yapılmaz; operatör değerleri elle girer. Açmak kiracı yöneticisinin açık onayını ve kaydını ister (host CLI `llm-enable`: yönetici adı, onay metni sürümü, `ENABLE <slug>` yazılı onay; salt-ekleme `tenant_llm_consents`). Kapatma anında geçerli.
2. **Q7 / Q9 – kilit ve oturum süreleri (onaylandı, uygulandığı gibi):** 15 dk kilit penceresi, e-posta başına 5 / IP başına 30 hatalı deneme (IP yalnız bellekte); oturum boşta 2 sa, mutlak 12 sa.
3. **Q8 – en sıkı seçenek:** auth tablolarında da RLS (ayara bağlı politikalar; çalışma rolü ayarsız sıfır satır görür). RLS altında kiracılar arası temizlik bakım rolüyle `python -m auth.cli purge` (günlük). Kalan risk: çalışma rolüyle keyfi SQL çalıştırabilen biri bilinen bir e-postanın hash'ini tek tek okuyabilir.
4. **Açık (karar yok, yapılmadı):** Q4 dağıtım topolojisi / proxy başlıkları ve Q2, Q3, Q5, Q6, Q10, Q11, Q12, Q13 (`docs/plans/2026-12-12-pilot-password-login.md` bölüm 12).

**D. Öncelik sırası:** 2a → 2b → Türkiye verisi → satış demosu → giriş/güvenlik/KVKK → karayolu (TIR). Kontrol kulesi, 5PL, rezervasyon ve Model A **en sona**.

---

## 7. Sıradaki adımlar (sırayla)

Ara adımlarda yalnızca ilgili testleri çalıştır. Grup sonunda tam backend ve frontend test paketlerini birer kez, sırayla çalıştır ve tip kontrolünü yap. Paralel çalışan ajanlar ikinci bir tam test çalışması başlatmasın. Öz-incelemeden sonra devir satırını ekle, commit'le, `git push origin tedarik-ajani` ile gönder ve sonucu Türkçe özetle.

1. **Durum kontrolü:** `git pull --ff-only`, `git log -5` ve Devir günlüğünden son durumu doğrula.
2. **Aşama 2a tamamlandı** (18.16). Pickup adresi migration 0008'de, yanıt tabloları 0009'da.
3. **Aşama 2b tamamlandı** (19.10). Belge ve kaynak bağlantıları 0010’da, teklif seçimi ve düzeltmeler 0011’de.
4. Güncel görev durumu:
5. **Türkiye verisi tamamlandı.** Kurulum ve veri kaynakları `docs/turkiye-reference.md` içinde.
6. **Satış demosu tamamlandı.** `start-sales-demo.ps1` ve üç dakikalık `docs/demo-script.md` hazır.
7. **Giriş, güvenlik, KVKK:** satır izolasyonu, yedek geri yükleme, redakte günlükler ve veri haritası hazır. Açık iş, **e-posta + parola** ile kullanıcı girişi ve rol denetimlerinin bağlanması (karar 6.E; OIDC sonra). Pilot işletme aydınlatma taslağındaki kuruma özel alanları tamamlar.
8. **Karayolu (TIR):** FTL/LTL TR–Avrupa talebi ve TR/EN taşıyıcı taslağı hazır. Karar 6.E: parsiyel şimdilik yalnızca taşıyıcıdan teklif toplama; kademeli tarife pilot verisine göre sonra.

**Onay kuralı:** Yeni bir aşamanın (2b, 5, 6, 7, 8) koduna kullanıcı onayı olmadan başlama; önce kısa Türkçe plan özeti ver.

---

## 8. Grup sonu öz-inceleme kontrol listesi

- Testler: `python -m pytest tests -q`, `npm test -- --run`, `npx tsc --noEmit` hepsi yeşil mi?
- Yeni kod için: mutlu yol, eksik/belirsiz girdi, kiracı izolasyonu (A, B'yi göremez), LLM hatası/zaman aşımı (mock), para/yuvarlama kenar durumları test edildi mi?
- `pricing/`, `rate_management/`, `sourcing/` içine LLM girdi mi? (Girmemeli.)
- Alış fiyatı / taşıyıcı bilgisi tarayıcıya, müşteri bilgisi taşıyıcıya sızıyor mu?
- Kullanıcı/mail kaynaklı her girdide boyut sınırı var mı? Mail içeriği LLM'e giderken prompt injection riski ele alındı mı?
- Şema değiştiyse migration var mı, ileri ve geri çalışıyor mu?
- Gereksiz karmaşıklık, tekrar eden kod var mı?

---

## 9. İki ajanla çalışma protokolü (Claude Code ↔ Codex)

- Aynı anda **tek ajan** çalışır. Başlarken `git pull`, bitirirken **commit + push** (yarım iş bile olsa, net bir WIP commit mesajıyla).
- Bitirirken bu dosyanın sonundaki **Devir günlüğü**ne bir satır ekle: tarih, ajan, ne yapıldı, testler, sıradaki adım, açık sorular.
- Kullanım limiti yaklaşırsa: o anki küçük görevi bitir, commit + push, günlüğe "nerede kaldım" yaz.
- Kararlar sadece kullanıcıdan gelir. Belirsizse sor; tahmin edip büyük değişiklik yapma.

---

## 10. İş tarafı bağlam (kod dışı)

- Kurucular: Kaan ve proje ortağı (repo sahibi). Kullanıcılar yazılımcı değil; açıklamaları sade Türkçe yap.
- Paralel iş: Kaan'ın babası (PSA BDP Türkiye) ve 10 forwarder ile görüşmeler, ardından 2-3 forwarder'da 4 haftalık ücretsiz pilot. Görüşmelerden gelen geri bildirimler önceliği değiştirebilir.
- Hedef (13-20 hafta): ölçülmüş zaman tasarrufu olan 2-3 pilot ve ilk ücretli sözleşme.
- Gerçek şirket/müşteri verisi **izinsiz ve anonimleştirilmeden** sisteme girmez.

**Sektör geri bildirimi (PSA BDP Türkiye, cargo.one kullanıcısı, 10 Aralık 2026):**
- cargo.one limandan limana güçlü. Navlun, masraflar, sefer ve transit süreleri armatörlerden API/EDI ile geliyor.
- Boşluklar:
  - Kapıdan kapıya zayıf. İç nakliye tarifeleri Excel ile geliyor ve yakıt fiyatı değişince elle güncelleniyor.
  - API'si olmayan armatörlerde masraflar elle ya da ekran görüntüsünden giriliyor.
  - İhale/lot bazlı özel ve hedef navlun, armatör satışçılarıyla tamamen mail üzerinden pazarlık ediliyor.
  - cargo.one kullanmayan forwarder'larda her şey WhatsApp ve mail ile yürüyor.
- **Konum:** büyük forwarder için cargo.one'ın **tamamlayıcısı**, küçük ve orta forwarder için **ana araç**. Limandan limana API fiyatında yarışılmaz; mail, Excel, PDF, ekran görüntüsü ve WhatsApp'ta kalan iş kazanılır. Ayrıntı `docs/vision.md` bölüm 5'te.

---

## Devir günlüğü

| Tarih | Ajan | Yapılan | Testler | Sıradaki adım / açık sorular |
| --- | --- | --- | --- | --- |
| 2026-12-10 | Claude Code | customer_role + incoterm × rol kapsamı, vision.md, tenant_type, 2a ve 2b planları; push `1be8d3a` | 770 BE / 212 FE geçti | Bölüm 7 adım 1-3. 6.C'nin 7-11. maddeleri plana işlendi mi kontrol et. |
| 2026-12-10 | Codex | `60064a6` · P2-B3a/B4/B5. RFQ v6 pickup kapsamı, e-posta ve metin okuma, alıntıları ayıklama, kiracıya göre RFQ eşleştirme ve elle inceleme önerileri tamamlandı. | 1.152 backend + 5 alt test, 230 frontend ve TypeScript geçti. | P2-B6 ile yanıt kaydı ve atama komutlarına geç. Açık pickup sorusu kalmadı. |
| 2026-12-10 | Codex | `732c8bf` · P2-B6. Gelen yanıtları kaydetme, yinelenen yüklemeleri tanıma, elle atama, yeniden atama ve yok sayma tamamlandı. Sayaçlar eşleşmiş yanıtları kullanıyor. | 1.169 backend + 5 alt test, 230 frontend ve TypeScript geçti. | P2-B7 teklif şeması, tutar ayrıştırıcı ve masraf kalemlerinin eşlenmesi. |
| 2026-12-10 | Codex | `c16c2ee` · 2a/2b taşıyıcı incelemesi, belge kanalları, karşılaştırma, taslak, hatırlatma ve saklama tamamlandı. | Tam backend 1.354 geçti, 9 hata düzeltildi ve 106 hedefli test geçti; 5 alt test, frontend 249/249, tip ve build geçti. | Türkiye referans verisi ve sentetik satış demosu. Pilot kimlik sağlayıcısı ve karayolu tarife temeli açık. |
| 2026-12-10 | Codex | `591b93b` · Türkiye verisi, satış demosu, pilot PostgreSQL izolasyonu/kurtarma, KVKK taslakları ve FTL/LTL talep ekranı. | 1.430 backend + 5 alt test, 251 frontend, tip kontrolü ve üretim derlemesi geçti. Gerçek PostgreSQL 18.3 geri yükleme ve izolasyon testleri geçti. Tek sentetik OpenAI testi 659 token ile doğru tutar/kanıt döndürdü. | Pilot giriş sağlayıcısı ve karayolu tarife seçimi bekleniyor. |
| 2026-12-10 | Claude Code | Bağımsız inceleme (`c16c2ee`, `591b93b`). MUST FIX düzeltildi: PDF açma bombası (`sourcing/pdf_limits.py`, belge başına 64 MB), LLM sütun eşleyicisinin fiyatı başka ekipmana yönlendirmesi (başlık kontrolü + `TARIFF_MAPPING_INFERRED` ACK), büyük e-posta başlıklarıyla saatlerce süren ayrıştırma (16 KB/başlık, 256 KB toplam, References ham okunur). Müşteri taslağı koruyucusuna satır alış tutarı eklendi, `turkiye_reference` CLI kiracılı oturum açıyor. npm audit: next 16.5.1, ws 8.23.2; vitest açıkları yalnızca 3→5 büyük sürümle kapanıyor, bekletildi. Karar 6.E ve sektör geri bildirimi eklendi; plan `docs/plans/2026-12-10-tender-lot-rfq-and-door-to-door.md`. | 1.440 backend + 3 atlanan + 5 alt test; 251 frontend, tip kontrolü ve build geçti. | Kullanıcı onayı ve planın bölüm 4 soruları bekleniyor. Açık SHOULD FIX: pilot RLS FORCE yedek/yönetici rolünü engelliyor, PDF/XLSX başına çok sayıda LLM çağrısı, yeniden çıkarımın koşulları silmesi, serbest süre metninde iletişim bilgisi kontrolü. |
| 2026-12-11 | Claude Code | SHOULD FIX grubu. LLM sınırları: belge başına 10 çağrı (`CARGOAI_LLM_MAX_CALLS_PER_DOCUMENT`), kiracı başına günlük 500 çağrı (`CARGOAI_LLM_DAILY_CALLS_PER_TENANT`, `sourcing_events` LLM_BUDGET kaydıyla sayılır). Sınıra takılan sayfa/sayfalar `LLM_CALL_LIMIT_REACHED` ACK alır; günlük bütçe bitince 409 `LLM_DAILY_BUDGET_EXHAUSTED` döner ve belge beklemede kalır. Yeniden çıkarım operatör koşullarını korur, değişen koşullarda `EXTRACTED_TERMS_DIFFER` ACK verir. Serbest süre metninde e-posta/telefon/web adresi varsa müşteri taslağı `CUSTOMER_DRAFT_CONTACT_DETAILS` ile engellenir. Pilot RLS için BYPASSRLS bakım rolü (`--maintenance-role`, `CARGOAI_DB_MAINTENANCE=1`); API bu modda başlamaz; migration `row_security=off`. Code-reviewer MUST FIX (kilit sırası) düzeltildi. Kararlar 6.E ve plan 4.1. | 1.468 backend + 4 atlanan + 5 alt test; 251 frontend, tip kontrolü geçti. Gerçek PostgreSQL bakım rolü testi bu Windows makinede atlandı, WSL/Linux üzerinde `CARGOAI_TEST_PG_BIN` ile doğrulanmalı. | Kapıdan kapıya grup B1 (0012 iç nakliye tarifeleri, Excel okuyucu, fark). Bilinen açıklar: `app/` spot/tender/mail ayrıştırıcıları günlük bütçeye dahil değil; `calls_today` için created_at indeksi yok. |
| 2026-12-11 | Claude Code | Kapıdan kapıya B1 (T-B1, T-B2, T-B4). Migration `0012_inland`: `inland_tariff_families/versions/rows`, `service_fees`, `tenants.inland_fees_vat_display` (varsayılan EXCLUDED_WITH_NOTE). Deterministik iç nakliye Excel okuyucu (`sourcing/inland_tariff_xlsx.py`: TR başlık eşanlamlıları, liman çözümleme, para birimi çelişkisi BLOCKING, TONAJ kg varsayılanı, makul ağırlık 100–60.000 kg, satır sınırı 20.000) ve sürüm farkı (`sourcing/inland_tariff_diff.py`: %15 üzeri `TARIFF_LARGE_CHANGE` ACK, silinen satır ve para birimi değişimi ACK). Code-reviewer 2 MUST FIX + 6 SHOULD FIX düzeltildi. | 1.508 backend + 4 atlanan + 5 alt test geçti. Frontend değişmedi. | B2: servis (yükle/etkinleştir/reddet/% ayar), hizmet ücretleri, eşleme yeniden kullanımı, operatör API. Not: etkinleştirme, tutarı onaylanmamış (NULL) satır varken reddedilmeli; parent sürüm aynı aileden olmalı (servis kontrolü). |
| 2026-12-11 | Claude Code | Kapıdan kapıya B2 (T-B3, T-B5, T-B6, T-B7). `sourcing/inland_tariffs.py`: tarife yükleme (dosya özeti ile tekrar yüklemede aynı sürüm döner; reddedilmiş/eski dosya 409), sayfa bazında sütun eşleme kaynağı, önceki sürüm eşlemesinin yeniden kullanımı, isteğe bağlı LLM sütun eşleyici (`app/haulage_column_mapper.py`, bütçeye tabi, `MAPPING_BY_LLM_CONFIRM` ACK), belirsiz tutar onayı, etkinleştirme (fark aktif sürüme göre yeniden hesaplanır, ACK/BLOCKING/NULL tutar kontrolü, tek ACTIVE), reddetme, yakıt yüzde ayarı (ana sürüm değiştiyse `ADJUSTMENT_BASE_CHANGED`). `sourcing/service_fees.py` (çakışma ve kapatma geçmişi). `api/operator_inland.py` operatör rotaları (ham gövde, 5 MB sınırı). Code-reviewer 2 MUST FIX + 5 SHOULD FIX düzeltildi. | 1.555 backend + 4 atlanan + 5 alt test; 251 frontend ve tip kontrolü geçti. | B3: 0013, DELIVERY kapsamı, RFQ v7, teslim adresi. Açık: tarife dosyası içeriğinin saklama/silme akışına bağlanması. |
| 2026-12-11 | Claude Code | Kapıdan kapıya B3 (T-B8). Migration `0013_d2d`: `DELIVERY` bileşeni (CHECK değişimi), `quote_requests.delivery_address`, `quotes.quote_kind`, `customer_quotation_drafts.draft_kind` + boş bırakılabilir `carrier_quote_id` (CHECK ile korunur); geri alma, D2D verisi varken reddeder. `charge_scope` içinde `has_delivery_address` (varsayılan False): DELIVERY yalnız teslim adresi varsa ve varış masrafını müşteri ödüyorsa (BUYER EXW/FCA/FOB/C, SELLER DAP/DPU/DDP, belirsiz). RFQ şablonu v7: adres yoksa v6 ile bayt bayt aynı (altın dosya testi). `INLAND_HAULAGE` artık PICKUP veya DELIVERY olabilir (varsayılan PICKUP). Code-reviewer: MUST FIX yok. | 1.756 backend geçti; 11 eski test varsayımı düzeltildi (ilgili 3 dosya 165 geçti); 254 frontend ve tip kontrolü geçti. | B3b (küçük): taşıyıcı cevabındaki iç nakliye satırını kapsama göre DELIVERY yap, iki taraf da istenmişse `INLAND_SIDE_UNCONFIRMED` ACK; operatör ekranına teslim adresi alanı; 0013 geri almada adres kaybı notu. Sonra B4: `pricing/door_to_door.py`. |
| 2026-12-11 | Claude Code | Kapıdan kapıya B3b (inceleme düzeltmeleri). İç nakliye satırının tarafı RFQ kapsamına göre: yalnız DELIVERY istenmişse operatörün açıkça seçmediği satır DELIVERY olur; PICKUP ve DELIVERY birlikte istenmişse PICKUP kalır ve `INLAND_SIDE_UNCONFIRMED` ACK (parametre yalnız `charge_code`) verilir; operatörün PICKUP/DELIVERY düzenlemesi (bileşen düzeltme kaydı) uyarıyı kaldırır. v1–v6 RFQ'lar değişmedi. Düzeltme kayıtları artık doğrulamadan önce yazılıyor (doğrulama varsayılanları operatör düzeltmesi sayılmıyor). Operatör inceleme ekranına "Teslim adresi (kapı)" alanı (yalnız `/sourcing/requests`'e gider, `/quote/spot`'a gitmez). 0013 geri alma, teslim adresi varken reddeder (0013 henüz kurulmadığı için yalnız bu koruma eklendi). `charge_scope` yorumu: varsayılan dal da DELIVERY ekler. | Hedefli backend dosyaları (B3, B3b, teklif inceleme/kontrol, yanıt, belge, veritabanı, LLM izolasyonu vb.) geçti; tam paket çalıştırılmadı. 257 frontend ve tip kontrolü geçti. | B4: `pricing/door_to_door.py`. Tam backend paketi bir sonraki grupta koşulmalı. |
| 2026-12-11 | Claude Code | **DURAK (gün sonu, kullanıcı isteği).** B3b commit edildi; tam suite 1.807 backend + 4 atlanan geçti, frontend 257 + tsc temiz; code-reviewer MUST FIX yok. | — | **Yarın ilk iş (B3c, küçük):** (1) `extraction_validation.py:121` geçersiz onaylı bileşen (ör. ORIGIN) gidip gelmesin: yalnız `component in INLAND_SIDES` ise onaylı say, test ekle; (2) çift taraflı kapsamda operatör değişmeyen PICKUP gönderirse onay satırı yaz (ACK temizlensin); (3) düzeltme metriklerinde sistemin reddettiği girdiyi not et; NIT: ReviewShipment etiketi İngilizce ("Delivery address (door, optional)"), liman fiyatı varsa teslim adresinin teklife yansımadığı uyarısı. **Sonra B4:** `pricing/door_to_door.py` + sourcing çözümleme/önizleme/birleştirme (plan T-B9/T-B10). Ardından B5, B6, en son vitest 5. İhale/lot için kullanıcı onayı gerekir. |
| 2026-12-12 | Claude Code | B3c. Geçersiz operatör bileşeni (ör. iç nakliyeye ORIGIN) artık onaylı sayılmıyor, doğrulamalar arasında taraf değişmiyor; çift taraflı kapsamda değişmeyen PICKUP gönderimi onay kaydı yazıyor ve `INLAND_SIDE_UNCONFIRMED` kalkıyor; çıkarım metrikleri onayları (`confirmed_fields`) ve reddedilen girdileri (`rejected_inputs`) düzeltme saymıyor. Teslim adresi etiketi İngilizce, liman fiyatına yansımadığı notu eklendi. | B3b dosyası 43 geçti (yeni testler düzeltme olmadan kırılıyor); 257 frontend + tsc geçti. Tam backend paketi arka planda koşuyor. | B4: `pricing/door_to_door.py` (T-B9), sonra `sourcing/door_to_door.py` (T-B10). |
| 2026-12-12 | Claude Code | B4/T-B9. `pricing/door_to_door.py` (saf): bileşen başına kaynak tutarları FXService ile çevrilir (eksik kur BLOCKING `FX_MISSING`), PER_CONTAINER/PER_TRIP × konteyner (PER_TRIP için INFO), mevcut fiyat kuralları toplam alışa bir kez uygulanır (`pricing_engine.apply_rules` ayrıldı), satış grup maliyetine oranla kümülatif yuvarlamayla dağıtılır, gümrük vergileri her zaman Hariç. | D2D fiyatlama 19 + fiyatlama/LLM izolasyon toplam 186 geçti. | T-B10: `sourcing/door_to_door.py` (çözümleme, önizleme, birleştirme). |
| 2026-12-12 | Claude Code | B4/T-B10. `sourcing/door_to_door.py`: kapsam içindeki her bileşen için kaynak sırası operatör seçimi → seçili onaylı taşıyıcı teklifi → kayıtlı kaynak (PICKUP/DELIVERY için aktif iç nakliye satırı: Türkçe katlanmış yer eşleşmesi, liman, ekipman, konteyner başı ağırlık bandı; FREIGHT/ORIGIN/DESTINATION için kayıtlı navlun; ORIGIN'e ihracat gümrükleme hizmet ücreti) → EKSİK. Belirsiz yer/birden çok tarife ve bilinmeyen ağırlık asla tahmin edilmez (adaylar listelenir, ACK). Kapsam dışı bileşen fiyatlanmaz/hariç tutulamaz. `preview` salt okunur, tüm kaynak id/sürüm/tutar/kur özetini taşıyan token döner; `assemble` eski token için 409 `STALE_PREVIEW`, BLOCKING/ACK kontrolleri, DOOR_TO_DOOR DRAFT teklif + satırlar + olay kaydı. | D2D kaynak 20 + LLM izolasyonu geçti (98). | B4 kod incelemesi, sonra B5 (T-B11 müşteri taslağı, T-B12 rotalar). |
| 2026-12-12 | Claude Code | B5/T-B11. D2D müşteri taslağı (`create_d2d_customer_draft`): gruplar Ön taşıma / Çıkış masrafları (gümrükleme dahil) / Navlun / Varış masrafları / Teslimat, Hariç satırları + her zaman "Gümrük vergi ve harçları", KDV hariç notu (kiracı ayarı INCLUDED ise henüz desteklenmiyor, reddedilir), GROUPED/ITEMIZED/TOTAL_ONLY. Sızıntı kümesi: taşıyıcı/kamyoncu adları, tarife aile adları, tüm alış tutarları ve aday satır tutarları. Taslak `draft_kind=DOOR_TO_DOOR`, `carrier_quote_id` boş. B4 code-reviewer: 1 MUST FIX (sıfır tutarlı kayıtlı navlun satırı 500) + 7 SHOULD FIX, sıradaki commitlerde. | D2D taslak 9 + taslakla ilgili dosyalar 340 geçti. Tam backend 1.811 + 4 atlanan (B3c anı) geçti. | B4 inceleme düzeltmeleri, sonra T-B12 rotalar. |
| 2026-12-12 | Claude Code | B4 MUST FIX: kayıtlı navlundaki sıfır tutarlı zorunlu masraf (ör. THC 0) D2D önizlemesini 500 ile çökertiyordu; artık atlanıyor. | D2D kaynak 21 geçti. | B4 SHOULD FIX'ler (yabancı RATE 404, kural hatası BLOCKING, teklif geçerliliği, navlun geçerlilik sonu, DG/ekipman, yüzde masraflar, tekrar birleştirme). |
| 2026-12-12 | Claude Code | B4 SHOULD FIX (hata eşleme): başka kiracının navlunu RATE seçimi olarak verilirse 404; geçersiz fiyat kuralı yapılandırması 500 yerine BLOCKING `PRICING_RULE_INVALID`; tehlikeli madde gibi kayıtlı navlunla fiyatlanamayan taleplerde otomatik yol INFO `STORED_RATE_NOT_APPLICABLE` verip bileşeni EKSİK bırakıyor (açık RATE seçimi 400). | D2D fiyatlama + kaynak 44 geçti. | Kalan SHOULD FIX: teklif geçerliliği, navlun geçerlilik sonu, yüzde masraflar, tekrar birleştirme. |
| 2026-12-12 | Claude Code | B4 SHOULD FIX (geçerlilik): seçili teklif sevkiyat tarihinde geçerli değilse otomatik yolda atlanır (INFO `SELECTED_OFFER_NOT_VALID`), açık seçimde 400; teklif geçerlilik sonu artık navlunun, sayfasının ve kullanılan masrafların en erken bitişi. | D2D kaynak 24 geçti. | Kalan SHOULD FIX: yüzde masraflar, tekrar birleştirme. |
| 2026-12-12 | Claude Code | B4 SHOULD FIX: kayıtlı navlundaki yüzde masraflar (BAF % vb.) tabanı tüm navlundan hesaplandığı için ACK `STORED_PERCENTAGE_CHARGE` istiyor; aynı uyarı birden çok bileşende tekrarlanmıyor. | D2D kaynak 25 geçti. | Tekrar birleştirmenin idempotent olması, QuoteLine adedi. |
| 2026-12-12 | Claude Code | B4 SHOULD FIX + NIT: aynı önizleme token'ıyla tekrar `assemble` mevcut DRAFT D2D teklifi döndürüyor (`existing: true`, çift teklif yok); kayıtlı navlun satırları QuoteLine'da navlunun kendi adedini taşıyor. İnceleme MUST/SHOULD FIX listesi kapandı; bilinçli bırakılan NIT'ler: iç içe yer anahtarında en uzun eşleşmeyi seçmeme (güvenli, operatör seçer), farklı kodla gelen gümrükleme satırında çift ücret riski, talep yaşam döngüsü kontrolü. | D2D kaynak + taslak 35 geçti. | T-B12: D2D API rotaları. |
| 2026-12-12 | Claude Code | B5/T-B12. Operatör rotaları `POST /internal/sourcing/quote-requests/{id}/door-to-door/{preview,assemble,customer-draft}` (yalnız yerel operatör modu, demo kiracı; dışarıda 403). Müşteri rotalarına hiçbir D2D/tarife yolu eklenmedi (testle korunuyor). Taslak ve tekrar birleştirme yanıtlarında satış toplamı 2 haneye sabitlendi. | D2D API 6 + rota taramaları 160 geçti. | B6: frontend (T-B13 tarife sayfası, T-B14 D2D paneli). Sonra tam paket + öz inceleme. |
| 2026-12-12 | Claude Code | B6/T-B14. Operatör "Offer comparison" görünümüne kapıdan kapıya paneli (`DoorToDoor.tsx`): bileşen tablosu ve kaynak rozetleri (Tariff, Carrier offer, Stored rate, Missing, Excluded, Out of scope), belirsiz satırlarda "Pick tariff row", "Mark excluded", engelleyici sorunlar, ACK onay kutuları, Assemble, müşteri taslağı (TR/EN), yenile. Arayüz dili mevcut operatör ekranıyla aynı (İngilizce). | 259 frontend + tsc geçti. | T-B13: tarife sayfası (`/internal/tariffs`). |
| 2026-12-12 | Claude Code | B6/T-B13. Operatör sayfası `/internal/tariffs`: aile listesi (aktif sürüm, taslaklar), Excel yükleme (yeni/mevcut aile), sürüm görünümü (sorunlar, satırlar, sayfalama, belirsiz tutar onayı, satır yoksa AI sütun eşleme önerisi), aktif sürüme göre fark tablosu (değişen/eklenen/silinen, min/medyan/maks %), uyarı başına ACK onay kutusu ile Etkinleştir, gerekçeli Reddet, % ayar taslağı (yakıt), ihracat gümrükleme ücreti ekle/kapat. Sourcing menüsüne "Inland tariffs" bağlantısı. Elle sütun eşleme düzenleme arayüzü yok (API var). | 263 frontend + tsc geçti. | Grup sonu: tam backend + frontend build, öz inceleme. |
| 2026-12-12 | Claude Code | B5/B6 inceleme MUST FIX: D2D müşteri taslağı "gümrükleme dahil" ifadesini yalnız gümrükleme satırı fiyatlandıysa kullanıyor, yoksa "Hariç: İhracat gümrüklemesi" yazıyor; KDV dahil yüklenmiş tarife satırı kullanılan teklifte taslak reddediliyor ("KDV hariç" notu yanlış olmasın); KDV notu taşıyıcı teklifindeki gümrükleme satırında da çıkıyor. | D2D taslak + API 17 geçti. | Frontend SHOULD FIX'ler (ACK yenileme, önizleme hatasında sıfırlama, fark yüklenmezse etkinleştir/reddet). |
| 2026-12-12 | Claude Code | B5/B6 inceleme SHOULD FIX (frontend): D2D paneli yalnız hâlâ gereken ACK'ları gönderiyor ve yenilemede ACK'ları sıfırlıyor; seçimle gelen önizleme hatasında "Reset choices"; tarife sayfasında fark yüklenemese de Reddet/Etkinleştir görünüyor; aday satır butonlarının erişilebilir adları ayrıştı. Bilinçli açık kalanlar: elle sütun eşleme arayüzü (API var), sızıntı taramasının küçük tutarlarda tarih/telefon rakamlarına takılabilmesi (güvenli yönde başarısız), taslak oluşturmada tekrar kontrolü yok. | Tam backend 1.879 + 4 atlanan (`b0f4c2b` anı), 265 frontend + tsc + build geçti. | B fazı tamamlandı. Faz A (ihale/lot) kullanıcı onayı bekliyor. |
| 2026-12-12 | Claude Code | Kullanıcı kararı: birden çok kamyoncu tarifesi eşleşince otomatik seçim yok; adaylar sevkiyat maliyetine (teklif dövizinde, konteyner sayısıyla) göre ucuzdan pahalıya sıralanıyor, en ucuzu `cheapest` / "Cheapest" rozetiyle işaretleniyor, kur yoksa aday sona gidiyor ve işaretlenmiyor. Faz A babasının geri bildirimine kadar bekliyor. | D2D sourcing 27, frontend 265 + tsc geçti. | Satış demosuna kapıdan kapıya senaryosu. |
| 2026-12-12 | Claude Code | Satış demosu sahne v2: "Gebze → Mersin → Shanghai" kapıdan kapıya senaryosu (CFR satıcı, Gebze OSB adresi, ~1 ay sonraki yükleme). İki kamyoncu tarifesi gerçek Excel yükleme + etkinleştirme yoluyla (Demo Körfez 42.000 TL, Demo Marmara 40.500 TL), Mersin ihracat gümrükleme ücreti 3.500 TL, sentetik TRY→USD 0,025, onaylı + seçili taşıyıcı teklifi (1.150 USD navlun, 165 USD çıkış THC). Teklif operatöre bırakılıyor (seçim → Assemble → taslak: alış 4.742,50, satış 5.311,60 USD). `docs/demo-script.md` Türkçe adımlar, başlatıcı çıktısına D2D satırı. | test_sales_demo 3 geçti (yeni D2D uçtan uca testi dahil). | Tam backend paketi sonucu. |
| 2026-12-12 | Claude Code | İnceleme (MUST FIX yok) SHOULD FIX: ağırlık bilinmeyen bant adaylarında "Cheapest" işareti verilmiyor (hafif bant yanlış yönlendirmesin); demo metni D2D taslağının **Door-to-door quote** paneli içinden oluşturulacağını açıkça söylüyor. NIT: gereksiz MissingFX yakalaması, "mevcut teklifi döndürür" ifadesi, taslak satırları demo testine eklendi. | D2D sourcing + sales demo 30 geçti. | Tam backend paketi sonucu. |
| 2026-12-12 | Claude Code | Tam backend paketi `2b20c95` üzerinde: 1.881 geçti, 4 atlandı, hata yok. Sonraki üç commit (`57bf786`, demo v2, `df3d661`) hedefli testlerle doğrulandı (D2D sourcing + sales demo 30, frontend 265 + tsc). | 1.881 + 4 atlanan. | Faz A babanın geri bildirimini bekliyor; sunumdan önce `.\start-sales-demo.ps1 -Check`. |
| 2026-12-12 | Claude Code | Frontend vitest 3 → 5.1.2 (`npm install -D vitest@^5.1.2`, --force yok): `npm audit` 3 açık (tinypool kritik ×2, @vitest/mocker orta) kapandı, 0 açık. Yapılandırma `vitest.config.mts` (ESM) oldu, JSX ayarı `esbuild` yerine `oxc` (Vite 8). Node 24 gerekli sürümü karşılıyor. | 265 frontend + tsc geçti. | Müşteri taslağı tekrar kontrolü. |
| 2026-12-12 | Claude Code | Müşteri taslağı tekrar kontrolü: limandan limana ve kapıdan kapıya taslakta aynı talep + teklif + dil + şablon + konu + gövde + ACK için kayıtlı taslak varsa yeni kayıt oluşmuyor, mevcut taslak `existing: true` ile dönüyor. Limandan limana tarafta fiyat önce kaydetmeden hesaplanıyor, yalnız yeni taslakta Quote kaydediliyor (`pricing_engine.persist_result`), yetim Quote birikmiyor. Marj/kur değişince gövde değişir → yeni taslak. | Taslak testleri 29 + ilgili 4 dosya geçti. | Elle sütun eşleme ekranı. |
| 2026-12-12 | Claude Code | Tarife sayfasına elle sütun eşleme: taslak sürümde (dosya silinmemişse) "Edit column mapping" bölümü; sayfa seçimi, başlık satırı, yer/il/ilçe/liman/döviz/ağırlık sütunları, ağırlık birimi, 20GP/40GP/40HC fiyat sütunu + döviz. Kayıtlı/algılanan eşleme önceden dolu; istemci kontrolü sunucu sözleşmesini (HaulageMapping) izliyor, kayıt `POST /versions/{id}/mapping` ile dosyayı yeniden okuyor. LLM yok. | 267 frontend + tsc geçti. | Tam backend + frontend + build. |
| 2026-12-12 | Claude Code | İnceleme (MUST FIX yok) takibi: AI kaynaklı (onaylanmamış) eşleme sayfasında kayıt için "AI önerisini dosyayla kontrol ettim" onay kutusu (yoksa tek tıkla MANUAL olup etkinleştirme ACK’i kayboluyordu); kayıt sonrası "N satır okundu" mesajı; ağırlık birimi boşsa kg ipucu; taslak ekranları `existing` için "taslak zaten var, yeni kayıt yok" bilgisi; `persist_result` istek/sonuç uyuşmazlığında reddediyor (+test); tsconfig `.mts` dahil. Bilinçli açık: aynı metinli eski taslağın bağlı Quote’u eski kural/kur kaydını taşıyabilir (şimdilik draft.quote_id okunmuyor). | 268 frontend + tsc, pricing persist testleri geçti. | Tam backend sonucu. |
| 2026-12-12 | Claude Code | Gece işi sonu (`12dec44`): tam backend 1.886 geçti + 4 atlandı; frontend 268 + tsc + `next build` temiz; npm audit 0 açık. Atlanan adım yok. `frontend/AGENTS.md` Next.js tarafından (next dev sırasında) üretildi, commit edilmedi. | 1.886 + 4 atlanan, 268 frontend. | Faz A babanın geri bildirimini bekliyor. |
| 2026-12-12 | Claude Code | Operatör ekranlarına TR/EN: tek sözlük `frontend/lib/operatorMessages.ts` (İngilizce metin anahtarın kendisi, `TR` Türkçe karşılık; `Message = keyof typeof TR` sayesinde Türkçesi olmayan metin tsc’den geçmez) + kodlar için `TR_CODES`; `lib/i18n.tsx` (LanguageProvider, useT → t/h, başlıkta EN/TR seçici, localStorage try/catch, varsayılan EN, SSR uyumu için mount sonrası okuma). /internal/sourcing (tüm sekmeler), kapıdan kapıya paneli, /internal/tariffs + sütun eşleme, /internal/road çevrildi. Kısaltmalar (RFQ, FTL/LTL, POL/POD, 40HC…) aynen. Müşteri taslağı dil seçimi ayrı kaldı. Road önceden yalnız Türkçeydi: varsayılan artık EN, eski Türkçe testler TR seçerek koşuyor + EN testi; 403 testinde dil seçici butonları hariç tutuldu. API hata mesajları İngilizce kalıyor. | 276 frontend + tsc + build geçti. | Pilot giriş planı (architect). |
| 2026-12-12 | Claude Code | Pilot e-posta+şifre girişi planı (architect): `docs/plans/2026-12-12-pilot-password-login.md`. Kapsam kısıtları: T3 (auth tablolarını RLS dışına alma, Q8) yapılmıyor — `CARGOAI_PASSWORD_LOGIN=1` + `CARGOAI_PILOT_RLS=1` birlikte açılmaz; IP verisi saklanmıyor (Q5), IP sınırı yalnız bellekte. Açık sorular Q1–Q13 planın 12. bölümünde. | — | T1–T2 (şifre modülü, modeller/migration). |
| 2026-12-12 | Claude Code | Pilot giriş T1: `auth/config.py` (`CARGOAI_PASSWORD_LOGIN` 0/1, başka değer hata), `auth/passwords.py` (NFKC, 12–128 karakter, e-posta adı ve yerel yasaklı liste kontrolü, argon2id RFC 9106 düşük bellek, aynı parametreli sahte hash, argon2 tembel içe aktarılıyor), `auth/common_passwords.txt` (~1.450 adet, 12+ karakter). `argon2-cffi>=25.1,<26` eklendi. Plandaki `profiles.CHEAP` bu sürümde `CHEAPEST`; testler onu enjekte ediyor. | test_auth_passwords 17 geçti. | T2: modeller + migration 0014. |
| 2026-12-12 | Claude Code | Pilot giriş T2: `database/models/auth.py` (`auth_users` küresel benzersiz normalize e-posta, rol yalnız OPERATOR; `auth_sessions` yalnız token SHA-256, `(tenant_id,user_id)` bileşik FK, iptal nedeni CHECK; `auth_login_attempts` yalnız EMAIL anahtarı, IP sütunu yok) + migration `0014_auth` (`checked_batch` içinde; başarısız geri almada tablolar geri gelir). T3 yapılmadığı için auth_users/auth_sessions kiracı RLS kategorisine, deneme tablosu global kategoriye otomatik düşüyor. İstenen davranış değişikliği: yeni migration başı nedeniyle 5 testte `0013_d2d` → `0014_auth` ve `test_database.TABLES` güncellendi. | test_auth_migration 10 + veritabanı/migration testleri (database, carrier_reply_models/gaps, d2d b3/b3b, inland b1, pilot_rls, postgres_backup) geçti. | T4: giriş servisi ve deneme sınırı. |
| 2026-12-12 | Claude Code | Pilot giriş T4: `auth/service.py` `login()` (önce sınırlar, sonra her durumda tek argon2 doğrulaması; bilinmeyen e-posta sahte hash ile; yanlış şifre/bilinmeyen e-posta/pasif kullanıcı/pasif kiracı aynı hata, neden yalnız sunucuda), e-posta başına 15 dk'da 5 hata (SHA-256 anahtar, DB), IP başına 30 hata yalnız bellekte (`auth/ip_limit.py`, iş parçacığı güvenli, işçi başına, yeniden başlatmada sıfırlanır, IP hiç saklanmaz/günlüğe yazılmaz), başarıda o e-postanın hataları silinir, 24 saatten eski denemeler ve 7 günden eski oturumlar girişte temizlenir. `database/repositories/auth_repository.py` (kiracısız yalnız iki ön arama: e-posta ve token hash). | test_auth_service 13 + test_auth_passwords geçti. | T5: oturum çözümleme, çıkış, rotasyon. |
| 2026-12-12 | Claude Code | Pilot giriş T5: `resolve_session` (boşta 2 sa, mutlak 12 sa, `last_seen_at` en çok 60 sn'de bir yazılır, boşta süresi mutlak süreyle sınırlı; iptal/pasif kullanıcı REVOKED, bilinmeyen/uzun token UNKNOWN; pasif kiracı `tenant_active=False` ile çağırana bildirilir), idempotent `logout`, girişte gönderilen eski çerezin `LOGIN_ROTATION` ile iptali (yalnız başarılı girişte), kiracı kapsamlı `revoke_user_sessions`. | test_auth_service 30 geçti. | T6: kullanıcı CLI. |
| 2026-12-12 | Claude Code | Pilot giriş T6: `python -m auth.cli` (`create-user --tenant-slug --email`, `list-users`, `disable-user`, `enable-user`, `reset-password`, `revoke-sessions`, `unlock`). Şifre yalnız getpass ile iki kez; bayrak/ortam değişkeni/stdin yok. Uyuşmazlık, politika hatası, yinelenen e-posta (başka kiracıda da) hiçbir satır yazmadan durur; devre dışı bırakma ve şifre sıfırlama tüm oturumları iptal eder. Pilot RLS açıkken `CARGOAI_DB_MAINTENANCE=1` ister. `unlock` yalnız DB'deki e-posta hatalarını siler (IP penceresi API sürecinin belleğinde). | test_auth_cli 15 + test_auth_service 30 geçti. | T7: `/auth` rotaları ve main kabloları. |
| 2026-12-12 | Claude Code | Pilot giriş T7: `api/auth_routes.py` (`POST /auth/login` 200 `{user,expires_at}` + `__Host-cargoai_session` HttpOnly/Secure/SameSite=Strict/Path=/ çerezi, genel 401/429, gövde elle ayrıştırılıyor ve 422 hep `Invalid login request` (şifre yansımaz, 4 KB sınırı); `POST /auth/logout` 204 idempotent; `GET /auth/session` password/local/401 `LOGIN_REQUIRED`, son görülmeyi uzatmaz). `api/main.py`: başlangıç korumaları (`CARGOAI_PASSWORD_LOGIN=1` demo bayraklarıyla veya `CARGOAI_PILOT_RLS=1` ile açılmaz, hata Q8'i anıyor; `*`/çoklu/bozuk köken reddi, pilotta https zorunlu, yerel 3000 hariç), CORS `allow_credentials=True` her modda, pilot modda `/internal`+`/auth` POST'larında tam Origin kontrolü (403 `ORIGIN_REJECTED`), `/auth/` no-store. Sözleşme görevdeki gibi, değişiklik yok. | test_auth_api 42 + frontend sözleşmesi, istek günlüğü, operatör, sourcing API, road, sales demo 160 geçti. | T8: `/internal/*` oturumla erişim. |
| 2026-12-12 | Claude Code | Pilot giriş T8: `internal_operator_access` pilot modda yalnız oturum çerezini kullanıyor (çerezsiz/geçersiz/süresi dolmuş 401 `LOGIN_REQUIRED`, pasif kiracı 403, ortam kiracısına asla düşmüyor; demo bayrağı da açıksa 403), `request.state.cargoai_user_id` ayarlanıyor; `execute()` kuralı `tenant.is_active and (password_login_enabled() or slug == "demo-forwarder")`. `AuthStatusError` `api/access.py`'ye taşındı. Testler: 5 yönlendiricinin her birinde 401/200, A/B kiracı izolasyonu ve 404, istek başına tek oturum çözümlemesi, tüm `/internal` rotalarının bu bağımlılığa sahip olduğu taraması (FastAPI 0.143 iç içe yönlendiricileri yürütülerek), GET rotalarında yazma fiili yok. Demo testleri değiştirilmedi. | test_auth_operator_access 14 + operatör/demo/D2D/tarife/road/hatırlatma/belge/teklif/sözleşme/auth API 256 geçti. | T9: denetim olayları. |
| 2026-12-12 | Claude Code | Pilot giriş T9: `auth/audit.py` (`uvicorn.error.cargoai.auth`, satır başına tek JSON; alanlar yalnız event/user_id/tenant_id/reason/session_id, olay ve neden izin listesi, kimlikler UUID olmak zorunda). Olaylar: login_succeeded, login_failed (BAD_CREDENTIALS/USER_INACTIVE/TENANT_INACTIVE yalnız günlükte), login_throttled (EMAIL/IP), logout, session_rejected (çerez hiç yoksa olay yok), CLI user_created/disabled/enabled, password_reset, sessions_revoked, user_unlocked (işlem commit'inden sonra). HTTP + CLI akışında günlükte şifre, token, token hash'i, ham e-posta, e-posta anahtarı ve IP yok (testle). | Tüm auth testleri (7 dosya) + istek günlüğü 137 geçti. | Tam backend paketi. |
| 2026-12-12 | Claude Code | Pilot giriş inceleme (code-reviewer: APPROVED, MUST FIX yok). SHOULD FIX uygulandı: pilot modunda `/internal`+`/auth` yazma isteklerinde gövde okunmadan önce sınır (Content-Length > eml sınırı+64 KiB → 413, uzunluksuz chunked → 411, çerezsiz `/internal` yazma → 401); çıkış sunucu onayı olmadan "çıkıldı" demiyor; giriş 403 nedenleri ayrıldı; büyük harfli `CARGOAI_FRONTEND_ORIGIN` başlangıçta reddediliyor. Bilerek açık bırakılan NIT: ilk bilinmeyen-e-posta girişinde sahte hash hesaplama gecikmesi, IPv6 /64 ile IP sınırını aşma (Q4/Q5), oturum iptali ile last_seen yazımı arasındaki küçük yarış. | test_auth_api + operator_access 60 geçti | Tam paket + build. |
| 2026-12-12 | Claude Code | Pilot giriş backend sonu: tam backend paketi `6b9f8b1` üzerinde 2.020 geçti + 4 atlandı + 5 alt test. Öz inceleme düzeltmesi: girişte gönderilen eski çerezin iptali artık yeni kullanıcının kiracı işleminde değil, çıkış gibi kiracı öncesi ayrı adımda (başka kiracının oturumu da iptal ediliyor, kiracılar arası yazma yok) + test. Dokümanlar (README, pilot-postgres-rls, pilot-data-map, AGENTS bölüm 2 "kimlik doğrulama yok" kuralı) T12 kapsamında bu ajan tarafından güncellenmedi. | Düzeltme sonrası auth service/API/audit/operatör 96 geçti. | Code-reviewer incelemesi; doküman güncellemesi; Q5/Q7/Q8/Q9 sahibin kararı. |
| 2026-12-12 | Claude Code | Pilot giriş T12 dokümanları: README "Pilot login" bölümü (bayraklar, CLI, kurallar, aynı hostname şartı) ve `docs/pilot-data-map.md` auth verileri. `docs/pilot-postgres-rls.md` değişmedi: parola girişi RLS ile birlikte açılamıyor (Q8). | — | Tam paket sonucu. |
| 2026-12-12 | Claude Code | Son kontrol: tam backend 2023 geçti / 4 atlandı; frontend 286 geçti, tsc temiz, `next build` temiz (/login dahil); `start-sales-demo.ps1 -Check` OK. Sahibe açık sorular: plan §12 Q1–Q13 (özellikle Q1 gerçek veride LLM, Q4 dağıtım/proxy, Q5 IP verisi, Q7 kilit süresi, Q8 auth tabloları için RLS — çözülene kadar parola girişi pilot RLS ile açılamaz, Q9 oturum süreleri). | tam paket | Sahibin Q kararları; Faz A bekliyor. |
| 2026-12-12 | Claude Code | Sahip kararları: Q1 kiracı bazında LLM ayarı (varsayılan KAPALI, açma yalnız host CLI + yönetici onayı + kayıt), Q7/Q9 mevcut değerler onaylandı, Q8 auth tablolarında da RLS; Q2–Q6, Q10–Q13 açık. TR/EN operatör dili zaten yapılmıştı (giriş ekranı dahil), yeniden yapılmadı. Faz A babanın geri bildirimine kadar bekliyor. Plan: `docs/plans/2026-12-12-tenant-llm-consent-and-auth-rls.md` (architect). Bulgu: `/parse/spot` ve `/parse/tender` kiracı/giriş denetimsizdi; Grup 1 kapatacak. | — | Grup 1: Q1 backend. |
| 2026-12-12 | Claude Code | Q1 Grup 1 (backend, `b3db1b1`..`19a3f51`): `tenants.llm_usage_enabled` + salt-ekleme `tenant_llm_consents` (migration `0015_llm`), merkezi kapı `charge_llm_call` → 409 `LLM_DISABLED` (bilinmeyen/eksik = KAPALI), rota kapıları (`api/llm_access.py`), `GET /internal/sourcing/settings/llm`, `/parse/*` artık oturum veya yerel demo kiracısı ister + LLM kapısı + günlük bütçe, `auth.cli llm-status/llm-enable/llm-disable` (yönetici adı + `ENABLE <slug>` yazılı onay, denetim satırı), demo kiracısı seed ile kayıtlı onayla AÇIK, çağrı noktası tarama testi (mutasyonla doğrulandı). Açık: pilot RLS izinleri T3.1. | İlgili dosyalar geçti (ör. gate+isolation+sweep 120, consent+cli+audit 72). | Grup 2 (frontend) + Grup 3 (Q8). |
| 2026-12-12 | Claude Code | Q1 Grup 2 (frontend, `4f24816`, `9b32275`): `useLlm`/`LlmStateProvider` (`/internal/sourcing/settings/llm`; hata, 403, bozuk yanıt = KAPALI), KAPALI bandı (EN/TR, tek sözlük), Extract/Re-extract, PDF/görsel Parse ve AI sütun önerisi KAPALI veya yüklenirken devre dışı + açıklama; XLSX ayrıştırma, elle satır ekleme ve sütun eşleme düzenleyicisi açık; 409 `LLM_DISABLED` durumu yeniler; `/parse` çerez gönderir ve LLM kapalı mesajı gösterir. | 312 frontend + tsc geçti. | Grup 3 (Q8) sürüyor, sonra dokümanlar + tam paket + inceleme. |
| 2026-12-12 | Claude Code | Q8 Grup 3 (`72d6640`..`358e6e1`): auth tabloları ayrı `AUTH_TABLES` RLS kategorisi (kullanıcı yalnız giriş e-postası ya da kiracı+kullanıcı ile, oturum yalnız token hash ya da kiracı+kullanıcı ile, denemeler yalnız e-posta anahtarıyla görünür; iş işlemleri sıfır auth satırı görür), `auth_session_scope` (`set_config(...,true)`), servis adımları kapsamlı, RLS altında kiracılar arası temizlik yalnız `python -m auth.cli purge` (bakım rolü). `tenant_llm_consents` runtime SELECT, `llm_usage_enabled` runtime UPDATE dışı. Parola girişi + pilot RLS birlikte başlatma reddi kaldırıldı. **Gerçek PostgreSQL testleri (yeni 16 + mevcut 4) bu makinede WSL/PostgreSQL olmadığı için ÇALIŞMADI, yalnız atlandı.** | İlgili 14 dosya 350 geçti, 20 PG atlandı. | Grup 4 dokümanlar; PG testlerini WSL/Linux’ta koş: `python -m pytest tests/test_pilot_rls.py tests/test_pilot_rls_auth.py -q` (`CARGOAI_TEST_PG_BIN`). |
| 2026-12-12 | Claude Code | Q1/Q8 sonu. Grup 4 dokümanlar (`3da25d2`, `1ce5d29`: README, pilot-data-map, pilot-postgres-rls, giriş planı §12’de Q1/Q7/Q8/Q9 karara bağlandı, AGENTS bölüm 2/5/6.F). code-reviewer: APPROVED, MUST FIX yok; SHOULD/NIT düzeltmeleri `eb8db6c`: demo onay sürümü yalnız demo kiracısında + SEED kanalında geçerli, seed CLI kararını (açık/kapalı) asla ezmez, ayar okunamazsa 503 (LLM yine çağrılmaz), runtime rolü onay tablosunda yalnız durum sütunlarını okur (yönetici adı okunamaz), eski provision durumunda hata mesajı yeniden provision komutunu söylüyor. Bilerek açık: API başlangıcında DB kontrolü yok, değerlendirme betikleri yalnız sentetik veri içindir. | Tam backend 2.162 geçti / 21 atlandı (PG) + 5 alt test; frontend 312 + tsc temiz (düzeltmelerden önce). **PG testleri bu makinede hiç koşmadı.** | Gerçek pilotta parola girişi + RLS açılmadan önce WSL/Linux’ta `tests/test_pilot_rls.py tests/test_pilot_rls_auth.py` koşulmalı. Faz A babanın geri bildirimini bekliyor. Q2–Q6, Q10–Q13 açık. |
