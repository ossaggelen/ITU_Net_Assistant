# ITU Net Assistant

İTÜ Gölet Yurtları için geliştirilen bu Windows masaüstü aracı, Ethernet bağlantısını izler ve kesintilerde bağlantıyı geri getirmeye çalışır. Ethernet hazır olduğunda Windows Mobil Etkin Noktası'nı açar ve internet paylaşımını denetler.

## Nasıl Çalışır?

1. **Kablo kontrolü.** Kablo takılı değilse Ethernet onarımı ve hotspot yönetimi bekler.
2. **Bağlantı testi.** Önce Ethernet IP'sine bağlı TCP bağlantıları denenir. VPN ve tünel uyumluluğu için yedek kontroller Windows'un varsayılan rotasını kullanabilir.
3. **Otomatik Ethernet onarımı.** Art arda başarısız kontrollerden sonra, kablo takılıysa ve aktif trafik yoksa bağlantı tekrar sınanır. DHCP kullanan kartta IPv4 adresi veya ağ geçidi eksikse ya da son iki dakikada aynı kart için DHCP reddi veya yenileme hatası kaydedildiyse uygulama önce o kartın IP kirasını yenilemeyi dener. Erişim düzelmezse kartı kapatıp açabilir. Elle sıfırlama doğrudan kartı kapatıp açar.
4. **Hotspot ve internet paylaşımı.** Ethernet hazır olduğunda mobil hotspot'u açar. Wi-Fi Direct adaptörünün IP adresini, paylaşım servislerini, DHCP dinleyicisini (UDP 67) ve DNS yanıtını denetler. Bu kontroller telefondan internete erişimi tek başına kanıtlamaz. Bir cihaz ayrıldığında veya paylaşım hatası oluştuğunda fiziksel Wi-Fi kartını sıfırlamaz.
5. **Sistem tepsisi ve sessiz başlangıç.** Pencere kapatıldığında uygulama sistem tepsisine küçülür. İstenirse oturum açıldığında arka planda başlayabilir.

## Kullanım

Ağ kartını resetleyebilmek için uygulamanın yönetici yetkisiyle çalışması gerekir.
Uygulamayı her seferinde aynı klasördeki `ITUNetAssistant.exe` dosyasından çalıştırın. Ayarlar ve günlük bu dosyanın yanındadır. Otomatik başlangıç görevi de çalıştırdığınız kopyayı kullanır.

Dashboard üzerinden izlemeyi durdurabilir, elle onarım başlatabilir ve günlüğü açabilirsiniz. Adaptör adı (varsayılan `Ethernet`), kontrol aralığı ve başlangıç tercihi `settings.json` dosyasında saklanır.

### Hotspot açıkken telefon IP alamıyorsa

Otomatik hotspot yönetimi etkinse uygulama, sanal kartın geçerli IP'sinin veya DHCP ve DNS dinleyicilerinin iki ardışık kontrolde eksik olduğunu görünce Windows HomeNet paylaşım kayıtlarını denetler.

- Tek iç paylaşım rolü (`IsIcsPrivate`) artık mevcut olmayan bir Wi-Fi Direct aygıtına ait olmalıdır. Aygıt kimliği hem takılı cihazlar hem de gizli ağ adaptörleriyle karşılaştırılır.
- İnternet kaynağı izlenen kart olmalıdır. Uygulama, bağlı istemci veya geri gelen bir IPv4 DHCP/DNS dinleyicisi görürse eski kayıt temizliğini erteler. Başka bir paylaşım, etkin port yönlendirmesi veya belirsiz bir durum saptarsa temizliği durdurur.
- Denetimler geçerse hotspot'u kapatıp rolleri yeniden kontrol eder. Eski aygıta bağlı bir dış paylaşım hâlâ aynı Ethernet kartında etkinse onu kapatır ve eski iç rolü kaldırır. Hotspot'u yeniden açıp sonraki turda DHCP dinleyicisini ve DNS yanıtını doğrular. Sonuçlar `ITU_Net_Assistant.log` dosyasına yazılır.

Eski rol yoksa olağan kurtarma adımları hotspot'u ve gerekirse Windows paylaşım servislerini yeniden başlatmayı içerir. Başarısız denemeler sınırlıdır. Otomatik onarım duraklatılırsa 30 dakika sonra yeniden denenir. Program DNS sunucusu, Ethernet güç seçenekleri veya hotspot bandı seçimini değiştirmez.

## Kaynak Koddan Çalıştırma ve Derleme

### Geliştirme Ortamı
```bash
git clone https://github.com/ossaggelen/ITU_Net_Assistant.git
cd ITU_Net_Assistant
pip install -r requirements.txt
python ITU_Net_Assistant.pyw
```

### .exe Derleme (Build)
Uygulamayı bağımsız tek bir `.exe` haline getirmek için:

```bash
pyinstaller ITUNetAssistant.spec
```

Çıktı `dist/ITUNetAssistant.exe` konumunda oluşturulur. Windows PowerShell 5.1 için yazılan `network_recovery.ps1` dosyası EXE'ye dahil edilir. Kaynaktan çalıştırırken bu dosyayı Python dosyasının yanında tutun. Güncellerken uygulamayı tepsiden kapatın ve yeni EXE'yi otomatik başlangıçta kullanılan kopyanın yerine koyun.

Windows üzerinde ağ ayarlarını değiştirmeden testleri çalıştırmak için `python -m unittest discover -s tests -v` komutunu kullanın.
