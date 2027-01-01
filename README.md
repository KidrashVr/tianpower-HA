# tianpower-bms

Lettura stato e controllo di BMS Tianpower (HY-CW007) via RS485, con pubblicazione MQTT per Home Assistant (discovery automatica).

- `bms.py`: protocollo (9600 8N1), checksum e generazione dei frame per qualsiasi ADR, uso da riga di comando
- `bms_mqtt.py`: servizio MQTT (switch riscaldatori e lettura BMS, sensori tensione, celle, temperature, pad riscaldanti, protezioni e allarmi attivi, sotto-temperatura in carica) con limiti di sicurezza
- `flags.py`: mappa dei bit di stato della risposta, vedi `docs/mappa_bit_stato.md`
- `tianpower-bms.service`: unit systemd
- `tianpower-bms.ini.example`: configurazione di esempio (il vero `.ini` non va nel repo)
- `docs/protocollo-bms.md`: appunti sul protocollo
- `tools/`: `comandi_exe.csv` (catalogo dei comandi del software Windows), `extract_frames.py` (estrazione dall'exe), `find_chk.py` (oracolo checksum, ormai solo di verifica)

## Checksum

`CHK = (XOR di tutti i byte ^ SOMMA di tutti i byte) & 0xFF`, su tutti i byte da `7E` incluso fino alla fine dei DATA (CHK e `0D` esclusi). Frame: `7E ADR CMD LEN DATA.. CHK 0D`.

## Riga di comando

    python3 bms.py <dev> <adr> status|on|off
    python3 bms.py <dev> <adr> chg_on|chg_off|dis_on|dis_off   # MOSFET: NON ancora verificati su BMS reale

`on` forza il riscaldamento e i pad restano accesi finche' non si invia `off`: il servizio MQTT spegne in automatico (vedi sicurezza).

## Sicurezza riscaldatori (servizio MQTT)

Spegne se: cella piu' fredda (escluso il sensore vicino ai pad) >= `heater_off_temp`, sensore pad >= `pad_max_temp`, MOSFET >= `mos_max_temp`, durata > `heater_max_minutes`. L'accensione e' rifiutata se le celle sono gia' sopra soglia.

## Installazione (su ogni server, come root)

    apt install -y git python3-paho-mqtt
    git clone https://github.com/KidrashVr/tianpower-HA /opt/tianpower
    cp /opt/tianpower/tianpower-bms.ini.example /etc/tianpower-bms.ini
    chmod 600 /etc/tianpower-bms.ini
    nano /etc/tianpower-bms.ini        # password MQTT, name, adr, device, pad_sensor
    cp /opt/tianpower/tianpower-bms.service /etc/systemd/system/
    systemctl daemon-reload && systemctl enable --now tianpower-bms

## Aggiornamento

    cd /opt/tianpower && git pull && systemctl restart tianpower-bms

## Config per batteria

| name | adr | pad_sensor |
|---|---|---|
| Carlotta | 0 | 4 |
| Barbotta | 1 | 0 |
| Oscar | 2 | 0 |

Usare per `device` un percorso stabile in `/dev/serial/by-id/` (o by-path).

## Parametri della carica completa (Const_Pack_V / Const_Current)

Il servizio espone due entita' `number` per batteria ("Tensione costante (100%)" in V e
"Corrente costante (100%)" in mA). Frame: lettura `7E ADR ID 00 CHK 0D` (ID 0x35 e 0x2D, risposta a 4 byte),
scrittura `7E ADR WR 02 hi lo CHK 0D` (WR 0x91 e 0x8B, valore V x 100 / mA). Dopo ogni scrittura il valore
viene riletto dal BMS. Gli ID arrivano dalla tabella dell'exe (non dal `protect.xml`, che per questo firmware
ha ID diversi e non supportati). Limiti configurabili nel `.ini`.

L'allarme PACK_OV_Start (tabella allarmi, CMD `43`, indice 6) e' gestito come terza entita' `number`
("Allarme sovratensione pack (CVL)"). Scrittura: `7E ADR 9B 04 06 02 hi lo CHK 0D` (V x 100), lettura dalla tabella
allarmi (43 voci `[indice][02][hi][lo]`). Limiti nel `.ini` (`alarm_ov_min/max`).

Gli allarmi di corrente (tabella allarmi, indici 12-17: CHG_OC e DISC_OC avvio/ritardo/stop) sono gestiti
come sei entita' `number` per batteria. Avvio e stop in A (x 100), ritardo in ms. Controlli: avvio <= soglia di
protezione OC1 e >= stop; stop <= avvio. Per cambiare avvio e stop insieme scrivere avvio, stop, avvio.

Le protezioni di sovracorrente (CHG/DISC OC1 e OC2, avvio e ritardo, ID 0x0E-0x15 in lettura, 0x6D-0x74 in
scrittura) sono otto entita' `number` per batteria. Sono l'ultima difesa del BMS: i limiti di default sono
5-250 A e 50-30000 ms (modificabili nel .ini); ogni scrittura viene riletta e registrata nel log.
