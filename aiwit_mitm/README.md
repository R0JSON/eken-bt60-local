# AIWIT / EKEN BT60 Plus - MITM i analiza ruchu

Skrypt do przechwytywania i analizy ruchu kamery **EKEN BT60 Plus / `EKEN-DB-BT60PLUS`**
(AIWIT / Kemo Pro, chmura `api.v2.gdxp.com`). Nie dotyczy drugiej kamery w `kamera2`.

## Co robi

- Uruchamia dwa lokalne proxy `mitmproxy`:
  - `8443/tcp` - HTTPS (przezroczysty MITM),
  - `8080/tcp` - HTTP (m.in. push i OSS),
- przekierowuje ruch kamery/XR806 przez `iptables`,
- zapisuje:
  - `flows.jsonl` - czytelne żądania/odpowiedzi HTTP(S),
  - `flows_https.mitm` / `flows_http.mitm` - strumienie do `mitmproxy`,
  - `capture.pcap` - cały ruch (także surowe TCP/UDP P2P, STUN, command),
- w trybie ARP podszywa się pod bramę i XR806, żeby przechwycić ruch kamery
  siedzącej za mostkiem Wi-Fi XR806.

## Najważniejsze ustalenie: certyfikatu NIE trzeba instalować

W tym firmware **nie ma magazynu CA** i `ciapp` **nie weryfikuje certyfikatu
serwera** przy połączeniach HTTPS do chmury:

- w rootfs nie ma `/etc/ssl/certs` ani żadnego pliku CA,
- w `ciapp` nie ma wkompilowanego bundla CA (jedyne `-----BEGIN CERTIFICATE-----`
  to stała używana przez parser PEM),
- funkcja `httpclient_ssl_conn` (`0x66598`) ustawia
  `mbedtls_ssl_conf_authmode` na `0` (`MBEDTLS_SSL_VERIFY_NONE`), bo wskaźnik CA
  w strukturze klienta jest `NULL` w obu miejscach tworzenia klienta
  (`BlockHttp_getContent` i `http_upload_cloud_withssl`).

Dlatego MITM działa z **dowolnym** certyfikatem wygenerowanym przez mitmproxy.
Nie ma polecenia na kamerze, które "doda certyfikat do zaufanych", bo nie ma
czego takiego czytać. Jeśli wgrasz plik do `/mnt/UDISK`, nic go nie użyje.

Gdybyś trafił na inny build, który jednak weryfikuje certyfikaty, trzeba by
patchować `/system/bin/ciapp` (albo podmienić go bind-mountem) - nie da się tego
zrobić poprawnie samym plikiem CA.

## Adresy

W firmware są dwa różne światy:

- `usr/bin/config_network.sh` ustawia fabrycznie `eonet` na
  `192.168.201.142/24`, brama `192.168.201.1` i MAC `f0:c8:14:2b:de:79`
  - to tryb bezpośredni/testowy, nie jest wołany przez `rcS`.
- W normalnym boocie `ciapp` przestawia `eonet` na `10.28.255.240/24`,
  MAC `1c:6f:d1:82:0d:05`, brama i DNS `10.28.255.195` - to sieć wewnętrzna
  mostka XR806. XR806 robi NAT do Twojej sieci Wi-Fi.

Dlatego:

- jeśli podłączasz się **bezpośrednio** do `eonet` - użyj trybu `direct`
  i adresu `192.168.201.142`,
- jeśli kamera łączy się przez Wi-Fi - użyj trybu `arp`, a jako `--target-ip`
  podaj adres **XR806 w Twojej sieci LAN** (nie `10.28.255.240`).

Adres XR806 znajdziesz w routerze, przez `nmap` albo:

```bash
sudo ./aiwit_mitm.py discover --iface wlan0
```

Szukaj MAC `1c:6f:d1:82:0d:05` (może być inny - wtedy podaj `--mac`).

## Przygotowanie kamery i laptopa do analizy

### 1. Laptop

Na laptopie z Linuxem (użyty host: Arch) potrzebne są:

```bash
sudo pacman -S mitmproxy tcpdump python-pyserial nmap jq wireshark-cli
```

Laptop musi być w **tej samej sieci Wi-Fi/LAN co XR806** (mostek kamery),
najlepiej na paśmie **2.4 GHz**. Sprawdź:

```bash
ip -brief addr
ip route
ping -c 3 <IP_XR806>
```

Jeśli masz VPN z domyślną trasą, podaj `--uplink wlan0` (albo interfejs
z internetem), inaczej forwarding pójdzie w VPN. Wyłącz też client isolation
na routerze/AP, jeśli jest włączone - inaczej ARP spoof nie zadziała.

### 2. Kamera

Połączenie UART:

- FTDI na **3.3 V**, `TX` kamery -> `RX` FTDI, `RX` kamery -> `TX` FTDI,
- `GND` wspólny,
- `VCC` tylko jeśli kamera nie jest zasilana z baterii/USB,
- `115200 8N1`, bez flow control.

Na laptopie:

```bash
picocom -b 115200 /dev/ttyUSB0
# lub:
python3 camera_serial.py status
```

Powinien być prompt `root@(none):/#`. Jeśli nie ma odpowiedzi, kamera śpi -
obudź ją PIR/buttonem i sprawdź TX/RX.

Kamera musi być połączona z **2.4 GHz Wi-Fi** przez aplikację AIWIT/Kemo Pro
(tryb QR). Po poprawnym połączeniu sprawdź na kamerze:

```sh
ifconfig eonet
route -n
ping -c 3 10.28.255.195
ping -c 3 1.1.1.1
```

Poprawny stan normalny:

```text
eonet: inet addr:10.28.255.240
default via 10.28.255.195
```

Jeśli `ifconfig` pokazuje **tylko `lo`**, kamera jest w trybie QR/distribution
i nie ma sieci - najpierw połącz ją aplikacją. W tym trybie po 180 s wchodzi
w sleep/restart (patrz sekcja Sleep).

### 3. Wyłączenie sleep przed analizą

Z laptopa, przez UART:

```bash
python3 camera_serial.py stay-awake --mode live
# równoważnie:
./run_on_camera.sh camera_stay_awake.sh live
```

To uruchomi na kamerze `camera_stay_awake.sh live`, który patchuje:
- `cmd_server_set_standby` (15 s standby),
- timeout trybu QR (180 s).

Patch jest w pamięci, więc po restarcie kamery trzeba go powtórzyć.
`camera_serial.py` nie wymaga ADB ani sieci - wysyła skrypt po UART.

### 4. Ustalenie adresu XR806

Na laptopie:

```bash
sudo ./aiwit_mitm.py discover --iface wlan0
```

Szukaj MAC `1c:6f:d1:82:0d:05` (XR806) w tablicy ARP. Jeśli nie ma go w tabeli,
sprawdź listę klientów routera albo użyj `nmap -sn 192.168.1.0/24`.

### 5. Start analizy

Dla kamery za XR806 (typowy przypadek):

```bash
sudo ./aiwit_mitm.py start \
  --mode arp \
  --iface wlan0 \
  --target-ip <IP_XR806> \
  --camera-ip 10.28.255.240
```

Następnie w aplikacji AIWIT/Kemo Pro otwórz podgląd, wywołaj PIR/doorbell,
odtwórz nagrania itd. Ruch HTTP(S) trafi do `flows.jsonl`, a całość do
`capture.pcap`.

Koniec:

```bash
sudo ./aiwit_mitm.py stop
```

### 6. Weryfikacja, że działa

```bash
ls -lh /tmp/aiwit_mitm/
jq -c 'select(.kind=="request") | {method,url}' /tmp/aiwit_mitm/flows.jsonl | tail
tshark -r /tmp/aiwit_mitm/capture.pcap -Y http.request -T fields -e http.host -e http.request.uri | head
```

Jeśli `flows.jsonl` jest pusty, najczęściej:
- kamera nie jest w normalnym trybie (tylko `lo`),
- `--target-ip` to nie XR806,
- laptop nie jest w tym samym L2 albo jest client isolation,
- kamera śpi (uruchom ponownie `stay-awake`).



Na hoście (Linux, root), z kablem/Ethernetem do `eonet`:

```bash
cd aiwit_mitm
sudo ./aiwit_mitm.py start \
  --mode direct \
  --iface eth0 \
  --camera-ip 192.168.201.142 \
  --host-ip 192.168.201.1
```

Na kamerze (UART, root):

```sh
ifconfig eonet 192.168.201.142 netmask 255.255.255.0 up
route del default
route add default gw 192.168.201.1
# Host nie jest serwerem DNS - użyj publicznego DNS albo DNS routera:
echo 'nameserver 1.1.1.1' > /etc/resolv.conf
ping -c 2 192.168.201.1
```

albo wgraj i uruchom `camera_setup.sh`:

```sh
sh camera_setup.sh 192.168.201.1 192.168.201.142 eonet
```

Jeśli `ciapp` nadpisuje sieć:

```sh
kill -STOP $(pidof ciapp)
# ... ustaw sieć ...
kill -CONT $(pidof ciapp)
```

## Szybki start - tryb ARP (kamera za XR806)

Na hoście:

```bash
cd aiwit_mitm
sudo ./aiwit_mitm.py start \
  --mode arp \
  --iface wlan0 \
  --target-ip 192.168.1.50 \
  --camera-ip 10.28.255.240
```

`--target-ip` to adres XR806 w Twojej sieci Wi-Fi. Skrypt sam znajdzie MAC
bramy i XR806, włączy forwarding, doda reguły `iptables` i uruchomi ARP poison.
Na kamerze nie musisz nic zmieniać.

## Zatrzymanie

```bash
sudo ./aiwit_mitm.py stop
```

Skrypt usuwa reguły `iptables`, przywraca `sysctl` i ARP.

## Analiza logów

```bash
# żądania/odpowiedzi JSONL
jq -c 'select(.kind=="request") | {method,url,headers}' /tmp/aiwit_mitm/flows.jsonl
jq -c 'select(.kind=="response") | {status_code,url,body}' /tmp/aiwit_mitm/flows.jsonl

# pcap w Wiresharku
wireshark /tmp/aiwit_mitm/capture.pcap

# strumień mitmproxy
mitmproxy -r /tmp/aiwit_mitm/flows_https.mitm
```

## Sleep / standby

To kamera bateryjna i `ciapp` ma **dwa niezależne mechanizmy usypiania**:

1. **Normalny standby po ok. 15 s** bez heartbeatu command-servera:
   - w pętli głównej (`FUN_00016a7c`) jest `thunk_FUN_0005caa4(15000)`,
   - po 15 s `cmd_server_check_standby` woła `cmd_server_set_standby(2)`,
   - pętla główna się kończy, `ciapp` robi cleanup i proces wychodzi,
   - MCU dostaje brak keepalive (komenda 7 z `FUN_0002a100`) i odcina zasilanie.
2. **Timeout trybu QR / distribution** po **180 s**:
   - gdy `eonet` nie ma adresu IP (np. `ifconfig` pokazuje tylko `lo`),
     `ciapp` wchodzi w `WAKEUP_TYPE_QRCODE`,
   - `qrcode_run()` (`0x2a91c`) ma limit `179999 ms`; po nim ustawia
     `DAT_00163530=0`, kończy pętlę i app wychodzi/restartuje SoC.

Na stole bez WiFi kamera właśnie wpadnie w tryb 2, więc "sleep po chwili"
to często 3 minuty, a nie 15 s. Sprawdź:

```sh
ifconfig
# jeśli jest tylko lo -> tryb QR, patrz punkt 2
```

Dodatkowo w logu `dump.txt` widać `WAKEUP_TYPE_BATTERY_LOW` i
`BATTERY_LEVEL_PIR_CLOSE` - przy słabym akumulatorze firmware wyłącza PIR i
może usypiać szybciej. Na stole z samym USB bez naładowanego akumulatora
zachowanie może być inne niż na baterii.

### Wyłączenie standby z shella roota

Najprościej zneutralizować **oba** mechanizmy w działającym procesie:

```sh
PID=$(pidof ciapp)

# 1) FUN_0005c9cc (cmd_server_set_standby) -> bx lr
printf '\036\377\057\341' | dd of=/proc/$PID/mem bs=4 count=1 \
  seek=$((0x5c9cc / 4)) conv=notrunc

# 2) qrcode_run: bhi po 180 s -> NOP
printf '\000\000\240\341' | dd of=/proc/$PID/mem bs=4 count=1 \
  seek=$((0x2aa08 / 4)) conv=notrunc

# wyzeruj flagę standby i bazę 15 s
printf '\000\000\000\000' | dd of=/proc/$PID/mem bs=4 count=1 \
  seek=$((0x1736b8 / 4)) conv=notrunc
printf '\000\000\000\000' | dd of=/proc/$PID/mem bs=4 count=1 \
  seek=$((0x1736bc / 4)) conv=notrunc
```

To jest patch **w pamięci** (znika po restarcie). Jeśli kernel nie pozwoli
pisać do `/proc/$PID/mem`, użyj gotowego skryptu:

```sh
sh camera_stay_awake.sh persistent
```

albo ręcznie podmienić plik przez bind-mount:

```sh
cp /system/bin/ciapp /mnt/UDISK/ciapp_patched
# standby setter
printf '\036\377\057\341' | dd of=/mnt/UDISK/ciapp_patched bs=1 \
  seek=$((0x4c9cc)) conv=notrunc
# QR timeout branch
printf '\000\000\240\341' | dd of=/mnt/UDISK/ciapp_patched bs=1 \
  seek=$((0x1aa08)) conv=notrunc
mount -o bind /mnt/UDISK/ciapp_patched /system/bin/ciapp
killall ciapp
/system/bin/ciapp &
```

`camera_stay_awake.sh live|persistent|verify|restore` robi to samo.

Uwaga: patch blokuje **logikę standby aplikacji**. Jeśli po nim kamera nadal
gaśnie, to znaczy że decyduje o tym MCU (np. ochrona niskiego napięcia
akumulatora) - wtedy trzeba naładować/sprawdzić baterię albo podać zasilanie
z zasilacza laboratoryjnego. Sama łatka w `ciapp` tego nie obejdzie.



- Kanały P2P/STUN/command (`cmd_server_ip:8888`, `udp_server_port:25050`,
  `p2p_server_port:17051`) nie są HTTP. Trafią do `capture.pcap`, ale ich
  protokół trzeba analizować osobno. P2P TLS używa PSK/certyfikatów i nie jest
  odszyfrowywany przez mitmproxy.
- Nagrania OSS mogą być pobierane po HTTP/HTTPS; HTTPS zobaczysz w
  `flows.jsonl`, HTTP również (przekierowanie 80 -> 8080).

## Troubleshooting

### `[Errno 98] address already in use` w `mitm_https.log`

To błąd ze **starej** próby startu, nie z bieżącej sesji. Na porcie 8443
został stary `mitmdump`. Sprawdź:

```bash
ss -ltnp | grep 8443
ps -ef | grep mitmdump | grep -v grep
```

Zatrzymaj sesję i ewentualny osierocony proces:

```bash
sudo ./aiwit_mitm.py stop
sudo fuser -k 8443/tcp 8080/tcp
# albo:
sudo pkill -f '/tmp/aiwit_mitm'
```

Potem uruchom od nowa. Nowa wersja skryptu czyści logi przy starcie i odmawia
startu, jeśli port jest już zajęty.

### `flows.jsonl` jest pusty, a w pcap są tylko ARP/ICMP

To znaczy, że kamera nie wysyła ruchu HTTP(S), a nie że MITM nie działa.
Sprawdź na kamerze:

```bash
python3 camera_serial.py status
```

- jeśli `ifconfig` pokazuje tylko `lo` albo log ma `fua_video_qrcode_run` —
  kamera jest w trybie QR, podłącz ją aplikacją AIWIT/Kemo Pro,
- jeśli `eonet` ma adres `10.39.14.240` — to jest **adres kamery**, nie
  `10.28.255.240`; użyj `--camera-ip 10.39.14.240` (choć w trybie ARP
  i tak liczy się `--target-ip`),
- jeśli kamera ma adres `10.28.255.240` za XR806 — wtedy `10.39.14.240`
  to XR806.

### Kamera śpi mimo patcha

Sprawdź `WAKEUP_TYPE_BATTERY_LOW` / `BATTERY_LEVEL_PIR_CLOSE` w logu UART.
Naładuj akumulator albo zasil z zasilacza laboratoryjnego; MCU może odciąć
zasilanie niezależnie od `ciapp`.

## Wymagania

- Linux z `mitmproxy`, `iptables`, `tcpdump`, `python3` (na hoście),
- root na hoście (iptables, surowy ARP),
- root na kamerze (UART) tylko do zmiany trasy w trybie direct.
