# trlcd – Bilder auf ein Thermalright-LCD (USB `0416:5302`) streamen

Eine einzige Python-Datei ([trlcd.py](trlcd.py)), die nur eins kann: Bilder an das Display schicken.
Kein GUI, kein Daemon, keine Sensoren, keine Themes. Gedacht für Linux; Windows und macOS sollten
mit den Hinweisen unten ebenfalls laufen.

**Auf echter Hardware getestet** mit einem Trofeo Vision 1280×480 (PM 128, SUB 1, Firmware 4.07):

- Linux, `--backend usb` (Standard): Handshake, Testbild, MJPEG-Stream vom Testserver – sowohl
  unverändert durchgereicht (baseline-JPEG mit 4:2:0) als auch umgerechnet (`-r 180`).
- Windows 11, `--backend hid`: Handshake, Testbild, Animation und Bildraten-Messung (siehe „Bildrate“).

Noch nicht auf Hardware getestet: macOS, `--backend hid` unter Linux, `--backend usb` unter Windows.

Abhängigkeiten: Python ≥ 3.8, [pyusb](https://pypi.org/project/pyusb/) (+ libusb-1.0), [Pillow](https://pypi.org/project/Pillow/).

Das Protokollwissen stammt aus [thermalright-trcc-linux](https://github.com/Lexonight1/thermalright-trcc-linux) (GPL-3.0),
v. a. `doc/PROTOCOL_USBLCDNEW.md`, `src/trcc/adapters/device/hid_lcd.py` und `src/trcc/core/protocol.py`.

## Installation (Linux)

```sh
sudo apt install python3-venv libusb-1.0-0      # Debian/Ubuntu; Fedora: libusb1, Arch: libusb
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

# Zugriff ohne root:
sudo cp 70-thermalright-lcd.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger
# danach das USB-Kabel des Kühlers einmal ab- und wieder anstecken
```

## Benutzung

```sh
.venv/bin/python trlcd.py info                 # Handshake: PM/SUB-Byte, Auflösung, Kodierung
.venv/bin/python trlcd.py test                 # Testbild (Pfeil + "TOP" muss oben sein)
.venv/bin/python trlcd.py show bild.png        # Standbild, bleibt bis Ctrl+C
.venv/bin/python trlcd.py show anim.gif        # animiertes GIF in Schleife
.venv/bin/python trlcd.py show ordner/ -i 10   # Diashow, 10 s pro Bild
.venv/bin/python trlcd.py show live.png --watch   # neu senden, sobald sich die Datei ändert
.venv/bin/python trlcd.py stream http://host:8080/stream.mjpg   # MJPEG-Stream anzeigen
ffmpeg -re -i video.mp4 -f mjpeg - | .venv/bin/python trlcd.py stream -   # JPEGs über stdin
```

Optionen für alle Befehle:

| Option | Bedeutung |
|---|---|
| `-r/--rotate 0\|90\|180\|270` | Ausrichtung. Standard 0 (90 bei hochkant verbauten Panels, laut SUB-Byte). Steht das Bild schief/kopf: hier drehen. Thermalright baut dasselbe Panel je nach Kühler unterschiedlich herum ein – das hier getestete Trofeo Vision (1280×480, PM 128, SUB 1) braucht `-r 180`. |
| `--fit cover\|contain\|stretch` | Skalierung: füllen + beschneiden (Standard), mit Rand einpassen, verzerren |
| `-q/--quality 1-100` | JPEG-Qualität (nur JPEG-Panels), Standard 95. Unter 90 auch halbe Farbauflösung (4:2:0): viel kleinere Frames, farbige Kanten können leicht ausfransen. Siehe „Bildrate“ |
| `-b/--backend usb\|hid` | `usb` = pyusb/libusb (Standard, bewährt). `hid` = hidapi (siehe unten) |
| `-v` / `-vv` | Fortschritt / Debug-Ausgabe |

`info` zeigt auch, auf welche Größe die Bilder skaliert werden (z. B. `1280x480`) –
Bilder in genau dieser Größe werden 1:1 dargestellt.

`--watch` ist die einfachste Schnittstelle für andere Programme: irgendein Skript schreibt
regelmäßig `live.png` (am besten atomar: in `live.tmp.png` schreiben, dann umbenennen),
`trlcd` schickt jede neue Version sofort aufs Display.

### MJPEG-Stream

`trlcd.py stream URL` liest einen HTTP-MJPEG-Stream (`multipart/x-mixed-replace`, wie ihn Webcams,
OctoPrint, motion, ffmpeg, … liefern) oder mit `-` aneinandergehängte JPEGs von stdin.

- **Immer das neueste Bild:** Ist der Stream schneller als das Panel (~55 fps), werden Bilder
  übersprungen statt aufgestaut – keine wachsende Verzögerung.
- **Pause:** Stockt der Stream, bleibt das letzte Bild stehen (Keepalive). Bricht die Verbindung
  ab, wird alle 2 s neu verbunden. Kommt beim Start gar kein Bild an, beendet sich `trlcd`.
- **Durchreichen ohne Umrechnung:** Passt ein Frame schon genau (Panel nimmt JPEG, Größe =
  Panelgröße z. B. 1280×480, keine Drehung nötig, baseline-JPEG in Farbe, ≤ 450 KB), geht er
  Byte für Byte ans Display – praktisch null CPU. Sonst wird er dekodiert, skaliert (`--fit`),
  gedreht und neu kodiert (`-q`); bei 1280×480 ca. 5 ms, bei 1920×1080 ca. 23 ms pro Frame.
  Welcher Weg genommen wird, steht beim Start in der Ausgabe (`passed through unchanged` bzw.
  `re-encoded: <Grund>`). `--reencode` erzwingt immer die Umrechnung.
- **Für das Trofeo Vision mit `-r 180`:** Durchgereicht werden kann nur, wenn der Stream das Bild
  schon auf dem Kopf liefert – dann `trlcd.py stream URL -r 0`. Liefert er es aufrecht (z. B. weil
  ihn auch ein Browser anzeigt), `-r 180` nehmen; dann wird umgerechnet.

Zum Ausprobieren ohne eigenes Projekt liefert [demo_mjpeg_server.py](demo_mjpeg_server.py) den Zähler
als Stream (nur Standardbibliothek + Pillow); gleichzeitig eine Vorlage, wie der Stream aussehen muss:

```sh
.venv/bin/python demo_mjpeg_server.py --rotate 180          # Terminal 1
.venv/bin/python trlcd.py stream http://127.0.0.1:8080/ -r 0   # Terminal 2: unverändert durchgereicht
```

### Als Python-Bibliothek

```python
from PIL import Image
from trlcd import ThermalrightLCD

with ThermalrightLCD(orientation=0, fit="cover", quality=95) as lcd:
    print(lcd.info, lcd.size)              # z. B. "1280x480 JPEG, PM=128 SUB=1 ...", (1280, 480)
    lcd.send(Image.open("bild.png"))
    lcd.hold(10)                           # 10 s anzeigen (sendet jede Sekunde neu)

    for frame in meine_frames():           # eigener Stream
        lcd.send(frame)                    # ~ so schnell, wie USB + Kodierung erlauben
```

Wichtig: Das Panel fällt nach einigen Sekunden ohne neuen Frame auf sein Logo zurück.
Wer ein Standbild zeigt, muss es also wiederholen – `hold()` oder `keepalive()` (in der eigenen
Schleife aufrufen) erledigen das (1×/s).

### Bildrate

Gemessen am Trofeo Vision 1280×480 (Windows, `--backend hid`), Frames direkt hintereinander:

| Bildinhalt | Qualität | Frame | fps |
|---|---|---|---|
| Farbverlauf / Text / flache Grafik | 95 | 44 KB | ~55 |
| detailreich (Fraktal) | 95 | 132 KB | ~28 |
| detailreich (Fraktal) | 80 | 48 KB | ~55 |
| Rauschen (schlimmster Fall) | 80 | 397 KB | ~9,5 |

Zwei Grenzen: Mehr als ~55 fps gehen nie, auch mit winzigen Frames (vermutlich dekodiert bzw.
zeigt das Panel nicht schneller an). Bei großen Frames begrenzt die Übertragung mit ~3,7 MB/s.
Wer fotoähnliche Inhalte schnell animieren will, senkt also `-q` (z. B. 80).
`demo_counter.py` zeigt eine laufende Zahl samt erreichter Bildrate:
`python demo_counter.py -b hid -r 180 --fps 60 --count 60`.

### Standby (Display wird dunkel)

Kommen keine Bilder mehr, zeigt das Display nach kurzer Zeit das Thermalright-Logo. Erlaubt Linux
dem USB-Gerät Energiesparen („autosuspend“), legt der Kernel es danach schlafen und das Display
wird **dunkel**. Das Tückische: Verbindet man sich danach einfach neu, antwortet es normal und nimmt
Bilder an – zeigt aber nichts. Nur Ab- und Anstecken oder ein USB-Reset (`sudo usbreset 0416:5302`,
Paket `usbutils`) holt es zurück; 2–3 s später erscheint das Logo.

Deshalb verbietet [70-thermalright-lcd.rules](70-thermalright-lcd.rules) dem Kernel den USB-Schlaf
für das Display (`power/control="on"`): Im Leerlauf bleibt dann das Logo stehen. Solange `trlcd`
läuft, kann das Display ohnehin nicht einschlafen – auch nicht, wenn ein Stream stockt.

Eine später geladene Regel kann den Schlaf wieder erlauben. So geschehen mit der Regel von
trcc-linux (`70-trcc-lcd.rules`, Schlaf nach 10 s) – ohne sie bleibt das Logo stehen:

- liegt sie in `/etc/udev/rules.d/` (von `trcc system setup`): löschen, oder dort in der
  `power/control`-Zeile für `5302` `"auto"` durch `"on"` ersetzen;
- liegt sie nur in `/usr/lib/udev/rules.d/` (Paket): eine leere Datei gleichen Namens in `/etc`
  schaltet sie ab, ohne das Paket anzufassen: `sudo touch /etc/udev/rules.d/70-trcc-lcd.rules`.

Danach `sudo udevadm control --reload-rules` und das Kabel einmal ab- und anstecken.

### Autostart (systemd)

Ein systemd-Dienst startet `trlcd` beim Booten und startet es neu, falls es sich beendet.

**1. Dateien an einen festen Ort legen:**

```sh
sudo mkdir -p /opt/trlcd
sudo cp trlcd.py requirements.txt /opt/trlcd/
sudo python3 -m venv /opt/trlcd/.venv
sudo /opt/trlcd/.venv/bin/pip install -r /opt/trlcd/requirements.txt
```

**2. Dienst anlegen**, `/etc/systemd/system/trlcd.service`:

```ini
[Unit]
Description=Thermalright LCD
Wants=network-online.target
After=network-online.target

[Service]
ExecStart=/opt/trlcd/.venv/bin/python -u /opt/trlcd/trlcd.py stream http://127.0.0.1:8080/ -r 180
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

- URL und `-r` an das eigene Projekt und Panel anpassen. Statt eines Streams geht auch z. B.
  `show /opt/trlcd/bilder -i 15`.
- Läuft das Projekt, das den Stream liefert, selbst als systemd-Dienst, dessen Namen bei `Wants=`
  und `After=` ergänzen (z. B. `meinprojekt.service`), dann startet `trlcd` erst danach.
- `-u` schaltet die Pufferung der Ausgabe ab, sonst tauchen Meldungen wie `passed through
  unchanged` erst verspätet im Journal auf.

**3. Aktivieren und starten:**

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now trlcd
journalctl -u trlcd -f          # Ausgabe ansehen
```

Was passiert, wenn etwas fehlt:

- **Beim Start fehlt der Stream oder das Display** (Projekt läuft noch nicht, Display noch nicht
  erkannt): `trlcd` beendet sich, systemd startet es 3 s später neu, bis beides da ist.
- **Der Stream bricht im Betrieb ab:** `trlcd` verbindet sich alle 2 s neu und zeigt so lange das
  letzte Bild weiter an.
- **Die USB-Verbindung geht im Betrieb verloren** (z. B. Abstecken): `trlcd` verbindet sich alle
  2 s neu.

Der Dienst läuft so als root und darf deshalb ohne Weiteres aufs Display zugreifen. Die
udev-Regel braucht es trotzdem, damit Linux das Display nicht schlafen legt (siehe „Standby“).

Soll der Dienst als normaler Benutzer laufen, unter `[Service]` die Zeile `User=deinname`
ergänzen. Dann in der udev-Regel `TAG+="uaccess"` durch `GROUP="plugdev"` ersetzen und den
Benutzer in diese Gruppe aufnehmen (`sudo usermod -aG plugdev deinname`). `uaccess` gibt nur
dem angemeldeten Desktop-Benutzer Zugriff, und beim Booten ist noch niemand angemeldet.

## Windows / macOS

`pip install -r requirements.txt` installiert zusätzlich `libusb-package` (bringt libusb mit).

- **Windows, `--backend usb`**: Das Display ist als HID-Gerät angemeldet; libusb braucht dafür den
  **WinUSB**-Treiber. Mit [Zadig](https://zadig.akeo.ie/) für `0416:5302` WinUSB installieren.
- **`--backend hid`** (`pip install hidapi`): spricht das Display über HID-Output-Reports an, ohne
  Treibertausch. Unter Windows 11 mit einem Trofeo Vision (Firmware 4.07) getestet und
  funktionierend – das ist unter Windows der einfachere Weg. Unter Linux nur als
  Ausweichlösung gedacht; dort funktioniert der Standardweg `--backend usb`.

## Fehlersuche

| Meldung / Symptom | Ursache |
|---|---|
| `permission denied` | udev-Regel fehlt oder Kabel nach dem Installieren nicht neu gesteckt |
| `device busy` | Anderes Programm (trcc, TRCC unter Wine, …) hält das Gerät |
| `no USB device 0416:5302 found` | Nicht angeschlossen – `lsusb \| grep 0416` prüfen |
| `handshake failed` | Mit `-vv` starten und die Ausgabe ansehen (siehe Firmware 4.07 unten) |
| `NOT in catalog - resolution guessed` | Unbekanntes PM-Byte, Auflösung geraten (320x320). PM/SUB notieren und Tabelle `_FBL`/`_PM_TO_FBL` ergänzen |
| Bild gedreht / gespiegelt / Kopf | `trlcd.py test -r 90` (bzw. 180/270) bis „TOP“ oben steht |
| Display zeigt nach kurzer Zeit wieder das Logo | Es kommen keine Frames mehr – Prozess beendet? (`--once` beendet sich absichtlich) |
| Display ist dunkel, `trlcd` läuft ohne Fehler, aber kein Bild | Es war im USB-Standby: Kabel ab- und anstecken oder `sudo usbreset 0416:5302`. Damit es nicht wieder passiert, siehe „Standby“ |

**Firmware 4.07** (USB `bcdDevice`, steht in der `info`-Ausgabe): Unter dieser Firmware-Nummer
liefert Thermalright mehrere verschiedene Panels aus. Laut trcc-linux beantworten die meisten
(z. B. Trofeo Vision 1280×480) den normalen Handshake – das ist der Weg, den `trlcd` geht.
Eine Variante (Frozen Warframe SE, trcc-Issue #228) startet beim Handshake-Paket dagegen neu und
will einen Sondermodus (kein Init-Paket, kurze 8-Byte-Antwort, HID-Reports, 240×320 hochkant ohne
Drehung). Den implementiert `trlcd` bewusst **nicht**, weil er auch in trcc nicht sicher auf
echter Hardware bestätigt ist. Falls `info` scheitert: Ausgabe mit `-vv` aufheben, dann lässt
sich gezielt nachrüsten.

## Protokoll in Kürze

- USB: Interface 0, OUT-Endpoint `0x02`, IN-Endpoint `0x81` (Linux: `usbhid` wird abgehängt).
- **Handshake**: 512 Bytes `DA DB DC DD` + 8×`00` + `01` + Nullen senden, 512 Bytes lesen.
  Antwort gültig, wenn sie mit `DA DB DC DD` beginnt und Byte 12 = `01` ist.
  Byte 5 = **PM** (Panel-Typ), Byte 4 = **SUB** (Variante/Einbaulage), ab Byte 20 die Seriennummer.
- PM → FBL → Auflösung + Kodierung (Tabellen in `trlcd.py`), z. B. PM 58 → 320×240 RGB565,
  PM 128 → 1280×480 JPEG, PM 36 → 240×240 RGB565.
- **Frame**: 20-Byte-Header `DA DB DC DD | 02 00 | Modus | B H | 02 00 00 00 | Länge (LE32)`
  (`Modus` = `00 00` + Breite/Höhe für JPEG, `01 00` + fest `240×320` für RGB565), danach die
  Nutzdaten, mit Nullen auf ein Vielfaches von 512 aufgefüllt und **in 512-Byte-Häppchen**
  geschrieben (ein einziger großer Transfer wird von der Firmware ignoriert).
- RGB565 little-endian (big-endian bei FBL 49/100–102); JPEG höchstens 450 000 Bytes.
- Nicht-quadratische Panels bekommen den Frame vor dem Kodieren gedreht
  (z. B. 320×240 → 90° im Uhrzeigersinn → 240×320), Tabelle `_ROTATION`.

## Lizenz

GPL-3.0-or-later ([LICENSE](LICENSE)), wie thermalright-trcc-linux, aus dem das Protokollwissen
und die Panel-Tabellen stammen.
