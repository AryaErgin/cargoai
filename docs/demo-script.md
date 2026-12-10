# Üç dakikada CargoAI satış demosu

Mersin’den Şanghay’a gidecek iki 40HC konteyner için üç taşıyıcının teklifini karşılaştırın. En düşük toplam alış **2.480,00 USD**, önceden seçilmiş teklifin müşteriye satış toplamı **2.777,60 USD**. Tüm şirketler, yazışmalar ve fiyatlar bu gösterim için üretilmiştir.

## Başlatma

Proje kök dizininde PowerShell açıp aşağıdaki komutu çalıştırın. İlk kurulum için Python 3.11 veya üzeri, Node.js 20.9 veya üzeri ve paketleri indirmek için internet gerekir. Bağımlılıklar kurulduktan sonra gösterim yerel olarak çalışır.

```powershell
.\start-sales-demo.ps1
```

Terminalde hazır mesajı göründüğünde [operatör ekranını açın](http://localhost:3000/internal/sourcing). Üstte **Demo verisi** yazar. Arayüz 3000, API 8100 numaralı yerel bağlantı noktasını kullanır. Aynı pencerede Ctrl+C iki sunucuyu da kapatır.

Kurulum her ay için ayrı bir `.sales-demo/YYYY-MM-v1/` klasörü oluşturur. Aynı ay içinde tekrar başlatmak yaptığınız seçimleri korur. Hazır e-posta, Excel, WhatsApp metni ve Türkçe müşteri teklifini bu klasörün `inputs` alt dizininde bulursunuz. Fiyatlandırma ve kaynak görüntüleme çalışır. Metinden çıkarılan örnekler kayıtlı sentetik sonuçlardan hazırlanır ve gösterim için OpenAI hesabı gerekmez.

## Gösterim

| Süre | Ekrandaki işlem | Anlatım |
| --- | --- | --- |
| 0:00–0:35 | **RFQ drafts** sekmesinde **Mersin → Shanghai** satırını açın. Ardından **Reply inbox → Match status → All replies** seçin. | “İki konteyner için aynı talep birkaç taşıyıcıya hazırlanmış. Geri dönüşleri e-posta, ekli tarife veya sohbet biçiminde alabiliyoruz. Yükleme haftasıyla ilgili referanssız soru da elle eşleştirme kuyruğunda.” |
| 0:35–1:15 | **Quote review → Demo Pusula Lojistik** teklifini açın. Navlun satırında **Line source** düğmesini seçin. | “Bu navlun Mersin tarifesinin C2 hücresindeki 1.150 USD. Yanındaki 90 USD varış terminal masrafı. Ningbo satırı bu sefere dahil edilmedi.” |
| 1:15–2:05 | **Offer comparison → Mersin → Shanghai** seçin. Satırların toplamlarına ve onay durumlarına bakın. | “İki konteyner için toplamlar 2.480, 2.560 ve 2.620 dolar. Taşıyıcı seçimini operatör yapar. Bugünkü örnekte Excel teklifi önceden onaylanıp seçilmiş.” |
| 2:05–3:00 | Aynı sayfada **Draft language → Türkçe → Create customer draft** düğmesini seçin. **Download customer .eml** ile taslağı indirip inceleyin. | “Alış tutarına yüzde 12 eklenince müşteriye satış 2.777,60 dolar. Müşterinin taslağında taşıyıcı adı ve alış fiyatları bulunmaz. Gönderim kararı kullanıcıda.” |

**Ambarli → Shanghai** ikinci rotasında henüz açık RFQ taslakları vardır. Hazır **excel-teklifi.eml** dosyasını yeniden içe aktarırsanız sistem mevcut yanıtı döndürür. Aynı teklif iki kez oluşmaz.

## Sunumdan önce kontrol

Servisleri başlatıp hazır veriyle API ve operatör ekranını kontrol etmek ve ardından kapatmak için aşağıdaki komutu kullanın.

```powershell
.\start-sales-demo.ps1 -Check
```

Yalnızca sentetik dosyalar ve veritabanı gerekiyorsa `.\start-sales-demo.ps1 -PrepareOnly` yeterlidir. Normal satış gösterimi sırasında dışarıya e-posta gönderilmez ve ücretli model çağrısı yapılmaz.
