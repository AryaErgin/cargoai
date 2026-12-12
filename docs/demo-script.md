# Üç dakikada CargoAI satış demosu

Mersin’den Şanghay’a gidecek iki 40HC konteyner için üç taşıyıcının teklifini karşılaştırın. En düşük toplam alış **2.480,00 USD**, önceden seçilmiş teklifin müşteriye satış toplamı **2.777,60 USD**. Tüm şirketler, yazışmalar ve fiyatlar bu gösterim için üretilmiştir.

## Başlatma

Proje kök dizininde PowerShell açıp aşağıdaki komutu çalıştırın. İlk kurulum için Python 3.11 veya üzeri, Node.js 20.9 veya üzeri ve paketleri indirmek için internet gerekir. Bağımlılıklar kurulduktan sonra gösterim yerel olarak çalışır.

```powershell
.\start-sales-demo.ps1
```

Terminalde hazır mesajı göründüğünde [operatör ekranını açın](http://localhost:3000/internal/sourcing). Üstte **Demo verisi** yazar. Arayüz 3000, API 8100 numaralı yerel bağlantı noktasını kullanır. Aynı pencerede Ctrl+C iki sunucuyu da kapatır.

Kurulum her ay için ayrı bir `.sales-demo/YYYY-MM-v2/` klasörü oluşturur. Aynı ay içinde tekrar başlatmak yaptığınız seçimleri korur. Hazır e-posta, Excel, WhatsApp metni ve Türkçe müşteri teklifini bu klasörün `inputs` alt dizininde bulursunuz. Fiyatlandırma ve kaynak görüntüleme çalışır. Metinden çıkarılan örnekler kayıtlı sentetik sonuçlardan hazırlanır ve gösterim için OpenAI hesabı gerekmez.

## Gösterim

| Süre | Ekrandaki işlem | Anlatım |
| --- | --- | --- |
| 0:00–0:35 | **RFQ drafts** sekmesinde **Mersin → Shanghai** satırını açın. Ardından **Reply inbox → Match status → All replies** seçin. | “İki konteyner için aynı talep birkaç taşıyıcıya hazırlanmış. Geri dönüşleri e-posta, ekli tarife veya sohbet biçiminde alabiliyoruz. Yükleme haftasıyla ilgili referanssız soru da elle eşleştirme kuyruğunda.” |
| 0:35–1:15 | **Quote review → Demo Pusula Lojistik** teklifini açın. Navlun satırında **Line source** düğmesini seçin. | “Bu navlun Mersin tarifesinin C2 hücresindeki 1.150 USD. Yanındaki 90 USD varış terminal masrafı. Ningbo satırı bu sefere dahil edilmedi.” |
| 1:15–2:05 | **Offer comparison** sekmesinde tarihi önce gelen **Mersin → Shanghai** satırını seçin. Satırların toplamlarına ve onay durumlarına bakın. | “İki konteyner için toplamlar 2.480, 2.560 ve 2.620 dolar. Taşıyıcı seçimini operatör yapar. Bugünkü örnekte Excel teklifi önceden onaylanıp seçilmiş.” |
| 2:05–3:00 | Aynı sayfada **Draft language → Türkçe → Create customer draft** düğmesini seçin. **Download customer .eml** ile taslağı indirip inceleyin. | “Alış tutarına yüzde 12 eklenince müşteriye satış 2.777,60 dolar. Müşterinin taslağında taşıyıcı adı ve alış fiyatları bulunmaz. Gönderim kararı kullanıcıda.” |

**Ambarli → Shanghai** ikinci rotasında henüz açık RFQ taslakları vardır. Hazır **excel-teklifi.eml** dosyasını yeniden içe aktarırsanız sistem mevcut yanıtı döndürür. Aynı teklif iki kez oluşmaz.

## Kapıdan kapıya teklif: Gebze → Mersin → Shanghai (yaklaşık 3 dakika)

Gebze’deki bir ihracatçı iki 40HC konteyneri CFR Shanghai satıyor. Kamyonla Mersin limanına taşıma, çıkış masrafları ve navlun bizim faturamızda. Aşağıdakiler demo verisinde hazır gelir:

- Gebze ve Dilovası için Mersin’e kamyon fiyatı veren iki kamyoncu tarifesi: **Demo Körfez Nakliyat** konteyner başı 42.000 TL, **Demo Marmara Kara** 40.500 TL.
- Mersin için ihracat gümrükleme ücreti: gönderi başı 3.500 TL.
- Taşıyıcının onaylı ve seçili navlun teklifi: konteyner başı 1.150 USD navlun ve 165 USD çıkış THC.
- Sentetik kur: 1 TL = 0,025 USD. Gerçek piyasa verisi değildir.

Bu talebin yükleme tarihi, birinci senaryodakinden yaklaşık bir ay sonradır. O tarihte kayıtlı Mersin tarifesinin süresi dolmuş olduğu için navlun taşıyıcı teklifinden gelir.

| Süre | Ekrandaki işlem | Anlatım |
| --- | --- | --- |
| 0:00–0:30 | Üst menüden **Inland tariffs** sayfasını açın. İki kamyoncu ailesini ve aktif sürümlerini gösterin. Alttaki **Export customs clearance fee** bölümünde 3.500 TL ücreti gösterin. | “Kamyoncunun Excel tarifesini olduğu gibi yüklüyoruz. Sistem il, ilçe ve liman sütunlarını okuyor. Yeni sürüm gelince eskisiyle farkı gösteriyor ve onaydan sonra devreye alıyor. Gümrükleme ücretimiz de burada.” |
| 0:30–1:10 | **Operatör ekranı → Offer comparison** sekmesinde tarihi sonra gelen **Mersin → Shanghai** satırını seçin. Aşağıda **Door-to-door quote** paneline inin. | “Müşteri satıcı ve CFR sattığı için ön taşıma, çıkış ve navlun bizde. Varış tarafı ‘Out of scope’, çünkü onu alıcı ödüyor. Navlun ve THC taşıyıcı teklifinden geldi. Gümrükleme ücretimiz çıkış masraflarına otomatik eklendi.” |
| 1:10–1:50 | **Pickup** satırında iki kamyoncu adayı görünür. **Cheapest** rozetli **Demo Marmara Kara** satırında **Pick tariff row** düğmesine basın. | “Gebze’ye iki kamyoncu fiyat veriyor. Sistem adayları bu sevkiyatın toplam maliyetine göre sıralıyor ve en ucuzu işaretliyor. Seçimi operatör yapıyor, çünkü belki daha güvendiği firmayla çalışmak istiyor.” |
| 1:50–2:20 | Tabloda alış ve satış sütunlarına bakın: ön taşıma 2.025 USD, çıkış 417,50 USD (THC + gümrükleme), navlun 2.300 USD. **Assemble quote** düğmesine basın. | “Alış toplamı 4.742,50 dolar. Yüzde 12 kârla müşteriye satış 5.311,60 dolar. TL fiyatlar o günkü kurla dolara çevrildi.” |
| 2:20–3:00 | **Door-to-door quote** panelinin içinde, **Assemble quote** sonrası çıkan **Draft language → Türkçe → Create customer draft** düğmelerini kullanın ve konu ile gövdeyi gösterin. Panelin üstündeki aynı adlı **Customer quotation draft** bölümü yalnız limandan limana teklif içindir, onu kullanmayın. | “Müşteri yalnızca kalem bazında satış fiyatlarını görüyor: ön taşıma, gümrükleme dahil çıkış masrafları ve navlun. Kamyoncu adı, taşıyıcı adı ve alış fiyatları yok. ‘Hariç: Gümrük vergi ve harçları’ ile ‘KDV hariç’ notları otomatik ekleniyor. Gönderim kararı kullanıcıda.” |

Müşteri taslağının özeti şöyle görünür:

```text
Kapıdan kapıya teklif | Mersin → Shanghai
Toplam: 5311.60 USD
Ön taşıma: 2268.00 USD
Çıkış masrafları (gümrükleme dahil): 467.60 USD
Navlun: 2576.00 USD
Hariç: Gümrük vergi ve harçları
İç nakliye ve gümrükleme hizmet ücretlerine KDV dahil değildir (KDV hariç).
```

Sorulursa, iki kamyoncu tarifesi ve navlun e-postası `inputs` klasöründe durur: `korfez-nakliyat.xlsx`, `marmara-kara.xlsx`, `kapidan-kapiya-navlun.eml`. Teklif oluşturulduktan sonra aynı seçimle **Assemble quote** düğmesine tekrar basmak yeni teklif oluşturmaz, mevcut teklifi döndürür.

## Sunumdan önce kontrol

Servisleri başlatıp hazır veriyle API ve operatör ekranını kontrol etmek ve ardından kapatmak için aşağıdaki komutu kullanın.

```powershell
.\start-sales-demo.ps1 -Check
```

Yalnızca sentetik dosyalar ve veritabanı gerekiyorsa `.\start-sales-demo.ps1 -PrepareOnly` yeterlidir. Normal satış gösterimi sırasında dışarıya e-posta gönderilmez ve ücretli model çağrısı yapılmaz.
