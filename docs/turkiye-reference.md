# Türkiye reference data

Install the port references after running the project migrations. Use the UUID of the tenant that will resolve the terminal aliases.

```powershell
python -m database.turkiye_reference --tenant-id $tenantId --ports
```

The command reuses existing port rows, adds missing ports and registers aliases for this tenant. The default demo seed is independent. The seven location codes come from the UNECE Türkiye list. [UN/LOCODE locations in Türkiye](https://service.unece.org/trade/locode/tr.htm)

| Code | Location | Examples accepted by the resolver |
| --- | --- | --- |
| TRAMR | Ambarlı port complex, İstanbul | Ambarlı Limanı, Ambarli Port |
| TRMPT | Marport terminal | Marport Terminal, Marport Ambarlı |
| TRMER | Mersin | Mersin International Port, Mersin Limanı |
| TRTEK | Tekirdağ | Asyaport, Asyaport Barbaros |
| TRALI | Aliağa | Aliaga, Aliağa Limanı |
| TRIZM | İzmir | Izmir, İzmir Limanı |
| TRGEM | Gemlik | Gemlik Port, Gemlik Limanı |

Marport has its own UN/LOCODE within the Ambarlı complex. Asyaport operates in Tekirdağ’s Barbaros district. The Mersin aliases identify the port operator’s facility. [Marport](https://www.marport.com.tr/) · [Asyaport](https://www.asyaport.com/en-US/aboutus/1255865) · [Mersin International Port](https://www.mersinport.com.tr/)

## GTİP on spot requests

The spot intake displays a separate GTİP field when the text explicitly labels a single twelve-digit identifier. It accepts an unbroken value or the dotted grouping `0000.00.00.00.00` and preserves leading zeroes. A separately supplied HS code keeps its own field. Validation checks the written format. Commodity descriptions, duty rates and tariff classifications require a separate determination. [Ministry of Trade tariff guidance](https://ticaret.gov.tr/gumruk-islemleri/sikca-sorulan-sorular/ticari/tarife)

## Turkish tariff workbooks

The workbook reader recognizes loading and discharge port headings such as “Yükleme Limanı” and “Varış Limanı”, “Döviz” and “Para Birimi”. It reads Turkish-formatted amounts as written and recognizes TL and ₺ as TRY. Charge headers include origin and destination THC, documentation, delivery order and export customs clearance. For a local charge, specify its basis in the header, for example “Çıkış THC / konteyner” or “Ordino ücreti / sevkiyat”. A bare fee name needs basis review. Storage (ardiye) and weighing (DBA) can appear as unmapped rows for review. The importer derives no terminal fees from a public tariff. [CMA CGM Türkiye terminal handling terminology](https://www.cma-cgm.com/local/turkey-agencies/share-news/1101) · [MIP list of port services](https://mersinport.com.tr/tr/Images/pdf/Mersin_Uluslarasi_Limaninda_Sunulacak_Liman_Tarife_Hizmet_Kalemleri_Listesi.pdf)

## Dated TRY, USD and EUR rates

Download the XML for a specific business day from the TCMB archive and pass the local file to the command. The historical bulletin for 4 October 2024 contains USD 34.1398 and EUR 37.6516 TRY per unit in its ForexBuying fields. [TCMB historical bulletin](https://www.tcmb.gov.tr/kurlar/202410/04102024.xml) · [TCMB indicative rates by date](https://www.tcmb.gov.tr/kurlar/kurlar_en.html)

```powershell
python -m database.turkiye_reference --tenant-id $tenantId --tcmb-xml .\04102024.xml
```

The importer stores six directed conversion factors for the bulletin date. It divides the published buying value by its unit and calculates each conversion as the source currency’s TRY value divided by the target currency’s TRY value. It saves eight decimal places, the date and the file’s SHA-256 digest. Reciprocals and EUR/USD cross factors are derived values. Reimporting the same file is idempotent. An overlapping tenant rate aborts the entire import. Use the project's existing FX repository when commercial rates apply. [TCMB methodology](https://www.tcmb.gov.tr/wps/wcm/connect/EN/TCMB%2BEN/Main%2BMenu/Core%2BFunctions/Exchange%2BRate%2BPolicy/Foreign%2BExchange%2Band%2BBanknotes%2BMarkets/Indicative%2BExchange%2BRates)

## Mixed Turkish and English correspondence

```powershell
python -m evaluation.evaluate_carrier_reply --dataset turkiye_replies
```

The four synthetic cases cover multi-currency freight and local charges, a Turkish thousands/decimal format, an ambiguous amount and a no-space decline. The default evaluation compares human-authored reference outputs to the independent expected annotations through the deterministic parser and validator. To score extractor outputs, add `--outputs PATH` pointing to one output JSON per case.
