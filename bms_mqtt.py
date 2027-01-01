#!/usr/bin/env python3
"""Tianpower BMS -> MQTT con discovery Home Assistant.
Uso: bms_mqtt.py <config.ini>   (richiede bms.py nella stessa cartella e paho-mqtt)"""
import configparser, json, os, queue, re, signal, socket, subprocess, sys, time
import paho.mqtt.client as mqtt
import bms

cfg = configparser.ConfigParser()
cfg.read(sys.argv[1] if len(sys.argv) > 1 else "/etc/tianpower-bms.ini")
M, B = cfg["mqtt"], cfg["bms"]
NAME, ADR, DEV = B["name"], int(B["adr"]), B["device"]
INTERVAL = int(B.get("interval", "15"))
# sicurezza riscaldatori (forzati da E3, non seguono le soglie del BMS)
OFF_T = int(B.get("heater_off_temp", "20"))        # spegni quando la cella piu' fredda >= soglia
MAX_MIN = int(B.get("heater_max_minutes", "120"))  # durata massima
MOS_MAX = int(B.get("mos_max_temp", "60"))         # spegni subito se il MOSFET >= soglia
PAD = int(B.get("pad_sensor", "0"))                # 1-4 = sensore cella vicino ai pad, 0 = nessuno
PAD_MAX = int(B.get("pad_max_temp", "45"))         # spegni se il sensore vicino ai pad >= soglia
# limiti di sicurezza per i parametri di carica completa (oltre ai limiti del BMS)
LIM = {"const_v": (float(B.get("const_v_min", "52.0")), float(B.get("const_v_max", "57.0"))),
       "const_i": (int(B.get("const_i_min", "200")), int(B.get("const_i_max", "8000"))),
       "alarm_ov": (float(B.get("alarm_ov_min", "54.0")), float(B.get("alarm_ov_max", "57.0")))}
OC_MAX = float(B.get("alarm_oc_max", "150"))          # A, massimo per gli allarmi di corrente
DELAY_MAX = int(B.get("alarm_delay_max", "10000"))    # ms, massimo ritardo allarmi di corrente
# tabella allarmi (CMD 43/9B): chiave -> (indice, rate, etichetta, unita', device_class, step, icona, limiti)
ALARMS = {"alarm_ov": (6, 100, "Allarme sovratensione pack (CVL)", "V", "voltage", 0.1, "mdi:battery-alert", LIM["alarm_ov"])}
for _k, _i, _n, _t in (("chg", 12, "carica", "PROT_CHG"), ("disc", 15, "scarica", "PROT_DISC")):
    ALARMS["alarm_%s_oc_start" % _k] = (_i, 100, "Allarme corrente %s avvio" % _n, "A", "current", 1, "mdi:current-ac", (5, OC_MAX))
    ALARMS["alarm_%s_oc_delay" % _k] = (_i + 1, 1, "Allarme corrente %s ritardo" % _n, "ms", "duration", 50, "mdi:timer-outline", (50, DELAY_MAX))
    ALARMS["alarm_%s_oc_stop" % _k] = (_i + 2, 100, "Allarme corrente %s stop" % _n, "A", "current", 1, "mdi:current-ac", (1, OC_MAX))
for _k, _v in ALARMS.items():
    LIM[_k] = _v[7]
# protezioni di sovracorrente OC1/OC2 (tabella protezioni): chiave -> (RD, rate, etichetta, unita', device_class, step, icona, limiti, WR)
PROT_OC_MAX = float(B.get("prot_oc_max", "250"))         # A
PROT_DELAY_MAX = int(B.get("prot_delay_max", "30000"))   # ms
PROTS = {}
for _k, _n, _b in (("chg", "carica", 0x0E), ("disc", "scarica", 0x12)):
    for _o, _d in ((1, 0), (2, 2)):
        _r = _b + _d
        PROTS["prot_%s_oc%d_start" % (_k, _o)] = (_r, 100, "Protezione corrente %s OC%d avvio" % (_n, _o), "A", "current", 1, "mdi:shield-alert", (5, PROT_OC_MAX), _r + 0x5F)
        PROTS["prot_%s_oc%d_delay" % (_k, _o)] = (_r + 1, 1, "Protezione corrente %s OC%d ritardo" % (_n, _o), "ms", "duration", 50, "mdi:timer-outline", (50, PROT_DELAY_MAX), _r + 0x60)
for _k, _v in PROTS.items():
    LIM[_k] = _v[7]
OC_PROT = {"chg": 0x0E, "disc": 0x12}   # ID lettura CHG_OC1_Start / DISC_OC1_Start della protezione (A x 100)
# l'allarme PACK_OV_Start (base del CVL) e' esposto su tutte le batterie per tenere i valori uguali;
# con cvl_master = 0 nel .ini si puo' nascondere
MASTER = B.get("cvl_master", "1").strip().lower() in ("1", "true", "yes")
PARAM_EVERY = int(B.get("param_interval", "300"))   # secondi tra una lettura dei parametri e l'altra
SLUG = re.sub(r"[^a-z0-9]+", "_", NAME.lower()).strip("_")
BASE = "tianpower/" + SLUG
AVAIL, SVC, STATE = BASE + "/availability", BASE + "/service", BASE + "/state"
CMD = BASE + "/heater/set"
POLLCMD, POLLSTATE = BASE + "/polling/set", BASE + "/polling"
UPDCMD, UPDSTATE = BASE + "/update/set", BASE + "/update"
IPSTATE = BASE + "/ip"
PARSTATE = BASE + "/params"
PARCMD = {k: BASE + "/%s/set" % k for k in list(bms.PARAMS) + list(ALARMS) + list(PROTS)}
REPO = os.path.dirname(os.path.abspath(__file__))
FR = bms.FRAMES[ADR]
POLL = bytes.fromhex(FR["poll"])
DEVICE = {"identifiers": ["tianpower_" + SLUG], "name": NAME,
          "manufacturer": "Tianpower", "model": "HY-CW007-B200LT55"}

cmds = queue.Queue()
avail = {"v": None}      # ultimo stato BMS pubblicato (None = da ripubblicare)
st = {"paused": False, "last": None, "params": None}   # paused: seriale rilasciata; last: ultimo stato letto
upd = {"msg": None}     # ultimo esito aggiornamento
heat = {"t0": None}      # istante in cui i riscaldatori sono stati visti accesi
stop = []


def split_temps(s):
    """(temperature celle senza il sensore dei pad, temp sensore pad o None, MOSFET, ambiente)"""
    t = s["temps"]
    cells, pad = t[:4], None
    if 1 <= PAD <= 4:
        pad = cells[PAD - 1]
        cells = cells[:PAD - 1] + cells[PAD:]
    return cells, pad, t[4], t[5]


def discovery(client):
    # le entita' sono disponibili solo se il servizio e' vivo (SVC) e il BMS risponde (AVAIL)
    common = {"availability": [{"topic": AVAIL}, {"topic": SVC}],
              "availability_mode": "all", "device": DEVICE}
    sw = dict(common, name="Riscaldatori", unique_id="tianpower_%s_heater" % SLUG,
              command_topic=CMD, state_topic=STATE,
              value_template="{{ value_json.heater }}",
              payload_on="ON", payload_off="OFF", icon="mdi:radiator")
    client.publish("homeassistant/switch/tianpower_%s/heater/config" % SLUG,
                   json.dumps(sw), retain=True)
    pl = {"availability_topic": SVC, "device": DEVICE, "name": "Lettura BMS",
          "unique_id": "tianpower_%s_polling" % SLUG, "command_topic": POLLCMD,
          "state_topic": POLLSTATE, "payload_on": "ON", "payload_off": "OFF",
          "icon": "mdi:serial-port"}
    client.publish("homeassistant/switch/tianpower_%s/polling/config" % SLUG,
                   json.dumps(pl), retain=True)
    btn = {"availability_topic": SVC, "device": DEVICE, "name": "Aggiorna software",
           "unique_id": "tianpower_%s_update" % SLUG, "command_topic": UPDCMD,
           "payload_press": "PRESS", "icon": "mdi:cloud-download", "entity_category": "config"}
    client.publish("homeassistant/button/tianpower_%s/update/config" % SLUG,
                   json.dumps(btn), retain=True)
    upd = {"availability_topic": SVC, "device": DEVICE, "name": "Versione software",
           "unique_id": "tianpower_%s_version" % SLUG, "state_topic": UPDSTATE,
           "icon": "mdi:source-branch", "entity_category": "diagnostic"}
    client.publish("homeassistant/sensor/tianpower_%s/version/config" % SLUG,
                   json.dumps(upd), retain=True)
    for key, label, unit, dclass, step, icon in (
            ("const_v", "Tensione costante (100%)", "V", "voltage", 0.1, "mdi:battery-charging-100"),
            ("const_i", "Corrente costante (100%)", "mA", "current", 50, "mdi:current-dc")) + tuple(
            (k, v[2], v[3], v[4], v[5], v[6]) for k, v in list(ALARMS.items()) + list(PROTS.items())):
        if key == "alarm_ov" and not MASTER:
            client.publish("homeassistant/number/tianpower_%s/%s/config" % (SLUG, key), "", retain=True)
            continue
        n = dict(common, name=label, unique_id="tianpower_%s_%s" % (SLUG, key),
                 command_topic=PARCMD[key], state_topic=PARSTATE,
                 value_template="{{ value_json.%s }}" % key, min=LIM[key][0], max=LIM[key][1],
                 step=step, mode="box", unit_of_measurement=unit, device_class=dclass, icon=icon,
                 entity_category="config")
        client.publish("homeassistant/number/tianpower_%s/%s/config" % (SLUG, key),
                       json.dumps(n), retain=True)
    ip = {"availability_topic": SVC, "device": DEVICE, "name": "Indirizzo IP",
          "unique_id": "tianpower_%s_ip" % SLUG, "state_topic": IPSTATE,
          "icon": "mdi:ip-network", "entity_category": "diagnostic"}
    client.publish("homeassistant/sensor/tianpower_%s/ip/config" % SLUG, json.dumps(ip), retain=True)
    sensors = [("pack_v", "Tensione pack", "V", "voltage"),
               ("cell_min_mv", "Cella min", "mV", "voltage"),
               ("cell_max_mv", "Cella max", "mV", "voltage"),
               ("cell_delta_mv", "Delta celle", "mV", "voltage"),
               ("t_cell_min", "Temp celle min", "°C", "temperature"),
               ("t_cell_max", "Temp celle max", "°C", "temperature"),
               ("t_mos", "Temp MOSFET", "°C", "temperature"),
               ("t_amb", "Temp ambiente", "°C", "temperature")]
    if PAD:
        sensors.append(("t_pad", "Temp pad (T%d)" % PAD, "°C", "temperature"))
    for key, label, icon in (("prot", "Protezioni attive", "mdi:shield-alert"),
                             ("alarm", "Allarmi attivi", "mdi:alarm-light")):
        s = dict(common, name=label, unique_id="tianpower_%s_%s" % (SLUG, key),
                 state_topic=STATE, value_template="{{ value_json.%s }}" % key, icon=icon)
        client.publish("homeassistant/sensor/tianpower_%s/%s/config" % (SLUG, key),
                       json.dumps(s), retain=True)
    for key, label, icon in (("heater", "Pad riscaldanti", "mdi:radiator"),
                             ("chg_ut_prot", "Sotto-temperatura carica (protezione)", "mdi:snowflake-alert"),
                             ("chg_open_low", "Carica bloccata: temperatura bassa", "mdi:snowflake-thermometer")):
        s = dict(common, name=label, unique_id="tianpower_%s_bin_%s" % (SLUG, key),
                 state_topic=STATE, value_template="{{ value_json.%s }}" % key,
                 payload_on="ON", payload_off="OFF", icon=icon)
        client.publish("homeassistant/binary_sensor/tianpower_%s/%s/config" % (SLUG, key),
                       json.dumps(s), retain=True)
    # rimuove entita' di versioni precedenti
    client.publish("homeassistant/sensor/tianpower_%s/t_t4/config" % SLUG, "", retain=True)
    for key, label, unit, dclass in sensors:
        s = dict(common, name=label, unique_id="tianpower_%s_%s" % (SLUG, key),
                 state_topic=STATE, value_template="{{ value_json.%s }}" % key,
                 unit_of_measurement=unit, device_class=dclass, state_class="measurement")
        client.publish("homeassistant/sensor/tianpower_%s/%s/config" % (SLUG, key),
                       json.dumps(s), retain=True)


def on_connect(client, userdata, flags, rc, properties=None):
    ok = (rc == 0) if isinstance(rc, int) else not rc.is_failure
    if not ok:
        print("connessione MQTT fallita:", rc, flush=True)
        return
    discovery(client)
    client.subscribe([(CMD, 0), (POLLCMD, 0), (UPDCMD, 0)] + [(t, 0) for t in PARCMD.values()])
    client.publish(SVC, "online", retain=True)
    client.publish(POLLSTATE, "OFF" if st["paused"] else "ON", retain=True)
    if not upd["msg"]:
        client.publish(UPDSTATE, "versione " + git("rev-parse", "--short", "HEAD")[1], retain=True)
    client.publish(IPSTATE, local_ip(), retain=True)
    avail["v"] = None


def local_ip():
    """Indirizzo IP locale usato per raggiungere il broker MQTT."""
    try:
        so = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        so.connect((M["host"], int(M.get("port", "1883"))))
        ip = so.getsockname()[0]
        so.close()
        return ip
    except OSError:
        return "sconosciuto"


def on_message(client, userdata, msg):
    p = msg.payload.decode(errors="ignore").strip().upper()
    if msg.topic == UPDCMD:
        if p == "PRESS":
            cmds.put(("update", True))
        return
    for key, topic in PARCMD.items():
        if msg.topic == topic:
            try:
                cmds.put(("param", (key, float(p))))
            except ValueError:
                pass
            return
    if p not in ("ON", "OFF"):
        return
    if msg.topic == CMD:
        cmds.put(("heater", p == "ON"))
    elif msg.topic == POLLCMD:
        cmds.put(("poll", p == "ON"))


def git(*a):
    try:
        r = subprocess.run(["git", "-C", REPO] + list(a), capture_output=True,
                           text=True, timeout=90)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def do_update(client):
    """git pull; se il codice cambia e compila, esce e systemd riavvia il servizio."""
    def say(t):
        upd["msg"] = t
        print(t, flush=True)
        client.publish(UPDSTATE, t[:250], retain=True)
    if heat["t0"] is not None:
        say("aggiornamento rimandato: riscaldatori accesi")
        return False
    _, old = git("rev-parse", "--short", "HEAD")
    rc, out = git("pull", "--ff-only")
    if rc:
        say("errore git: " + (out.splitlines() or ["?"])[-1])
        return False
    _, new = git("rev-parse", "--short", "HEAD")
    if new == old:
        say("gia' aggiornato (%s)" % new)
        return False
    files = [os.path.join(REPO, f) for f in ("bms.py", "bms_mqtt.py", "flags.py")]
    r = subprocess.run([sys.executable, "-m", "py_compile"] + files,
                       capture_output=True, text=True)
    if r.returncode:
        git("reset", "--hard", old)
        say("errore nel codice nuovo, ripristinato " + old)
        return False
    say("aggiornato %s -> %s, riavvio" % (old, new))
    return True


def apply_heater(fd, on):
    cmd = bytes.fromhex(FR["on" if on else "off"])
    for _ in range(3):
        bms.txrx(fd, cmd, 0.5)
        for _ in range(4):
            time.sleep(1)
            s = bms.status(fd, POLL)
            if s and s["heater"] == on:
                return s
    return bms.status(fd, POLL)


def safety(fd, s):
    """Con i riscaldatori accesi: spegne per temperatura raggiunta, MOSFET caldo o durata massima."""
    if not s["heater"]:
        heat["t0"] = None
        return s
    if heat["t0"] is None:
        heat["t0"] = time.time()
    cells, pad, mos, _ = split_temps(s)
    reason = None
    if mos >= MOS_MAX:
        reason = "MOSFET a %d C (max %d)" % (mos, MOS_MAX)
    elif pad is not None and pad >= PAD_MAX:
        reason = "sensore pad T%d a %d C (max %d)" % (PAD, pad, PAD_MAX)
    elif min(cells) >= OFF_T:
        reason = "celle a %d C (soglia %d)" % (min(cells), OFF_T)
    elif time.time() - heat["t0"] > MAX_MIN * 60:
        reason = "durata massima %d min" % MAX_MIN
    if reason:
        print("spegnimento automatico riscaldatori:", reason, flush=True)
        heat["t0"] = None
        return apply_heater(fd, False) or s
    return s


def read_params(fd, client):
    """Legge Const_Pack_V e Const_Current dal BMS e li pubblica. Ritorna True se riuscito."""
    out = {}
    for key, (rid, _, rate, _, _) in bms.PARAMS.items():
        raw = bms.read_param(fd, ADR, rid)
        if raw is None:
            return False
        out[key] = round(raw / rate, 2) if rate > 1 else raw
    al = bms.read_alarms(fd, ADR)
    if al is None:
        return False
    for key, (idx, rate, *_r) in ALARMS.items():
        out[key] = round(al[idx] / rate, 2) if rate > 1 else al[idx]
    for key, (rid, rate, *_r) in PROTS.items():
        raw = bms.read_param(fd, ADR, rid)
        if raw is None:
            return False
        out[key] = round(raw / rate, 2) if rate > 1 else raw
    st["params"] = out
    client.publish(PARSTATE, json.dumps(out), retain=True)
    return True


def write_param(fd, client, key, value):
    """Scrive un parametro con controlli di limite e rilettura di verifica."""
    lo, hi = LIM[key]
    if key == "alarm_ov" and not MASTER:
        print("alarm_ov ignorato: batteria non master (cvl_master)", flush=True)
        return
    if not lo <= value <= hi:
        print("%s=%s rifiutato: fuori dai limiti %s..%s" % (key, value, lo, hi), flush=True)
        read_params(fd, client)      # riporta HA al valore reale
        return
    if key in ALARMS:
        idx, rate = ALARMS[key][0], ALARMS[key][1]
        raw = int(round(value * rate))
        al = bms.read_alarms(fd, ADR)
        why = None
        if al is None:
            why = "tabella allarmi non leggibile"
        elif key == "alarm_ov":
            ov = bms.read_param(fd, ADR, bms.PACK_OV_START)   # protezione (non l'allarme)
            if ov is None or raw > ov - 50:
                why = "PACK_OV_Start protezione=%s" % ov
        elif key.endswith("_oc_start"):
            kind = key.split("_")[1]
            prot = bms.read_param(fd, ADR, OC_PROT[kind])      # allarme sempre sotto la protezione
            if prot is None or raw > prot:
                why = "soglia protezione=%s" % prot
            elif raw < al[idx + 2]:
                why = "sotto lo stop (%s)" % al[idx + 2]
        elif key.endswith("_oc_stop") and raw > al[idx - 2]:
            why = "sopra l'avvio (%s)" % al[idx - 2]
        if why:
            print("%s rifiutato: %s" % (key, why), flush=True)
            read_params(fd, client)
            return
        ack = bms.write_alarm(fd, ADR, idx, raw)
        time.sleep(0.3)
        back = (bms.read_alarms(fd, ADR) or {}).get(idx)
        print("scrittura %s=%s (raw %d) ack=%s rilettura=%s"
              % (key, value, raw, ack.hex() if ack else None, back), flush=True)
        read_params(fd, client)
        return
    if key in PROTS:
        rid, rate, wid = PROTS[key][0], PROTS[key][1], PROTS[key][8]
        raw = int(round(value * rate))
        why = None
        if key.endswith("_oc1_start"):      # la protezione non scende sotto l'allarme di corrente
            al = bms.read_alarms(fd, ADR)
            if al is None:
                why = "tabella allarmi non leggibile"
            elif raw < al[12 if "_chg_" in key else 15]:
                why = "sotto l'allarme avvio (%s)" % al[12 if "_chg_" in key else 15]
        if why:
            print("%s rifiutato: %s" % (key, why), flush=True)
            read_params(fd, client)
            return
        ack = bms.write_param(fd, ADR, wid, raw)
        time.sleep(0.3)
        back = bms.read_param(fd, ADR, rid)
        print("scrittura %s=%s (raw %d) ack=%s rilettura=%s"
              % (key, value, raw, ack.hex() if ack else None, back), flush=True)
        read_params(fd, client)
        return
    rid, wid, rate, _, _ = bms.PARAMS[key]
    raw = int(round(value * rate))
    if key == "const_v":             # deve restare sotto la protezione di sovratensione pack
        ov = bms.read_param(fd, ADR, bms.PACK_OV_START)
        if ov is None or raw > ov - 100:
            print("const_v rifiutato: PACK_OV_Start=%s" % ov, flush=True)
            read_params(fd, client)
            return
    ack = bms.write_param(fd, ADR, wid, raw)
    time.sleep(0.3)
    back = bms.read_param(fd, ADR, rid)
    print("scrittura %s=%s (raw %d) ack=%s rilettura=%s"
          % (key, value, raw, ack.hex() if ack else None, back), flush=True)
    read_params(fd, client)


def set_avail(client, value):
    if avail["v"] != value:
        client.publish(AVAIL, value, retain=True)
        avail["v"] = value


def publish_state(client, s):
    cells, pad, mos, amb = split_temps(s)
    payload = {"pack_v": s["pack_v"], "cell_min_mv": s["cell_min_mv"],
               "cell_max_mv": s["cell_max_mv"],
               "cell_delta_mv": s["cell_max_mv"] - s["cell_min_mv"],
               "t_cell_min": min(cells), "t_cell_max": max(cells),
               "t_mos": mos, "t_amb": amb,
               "heater": "ON" if s["heater"] else "OFF"}
    names = [n for n, _ in s["active"]]
    payload["prot"] = ", ".join(n for n, t in s["active"] if t == "protezione/guasto")[:250] or "Nessuna"
    payload["alarm"] = ", ".join(n for n, t in s["active"] if t == "allarme")[:250] or "Nessuno"
    payload["chg_ut_prot"] = "ON" if "CHG_UN_TEMP_Protection" in names else "OFF"
    payload["chg_open_low"] = "ON" if "CHG_Open_TEMP_Too_Low" in names else "OFF"
    if pad is not None:
        payload["t_pad"] = pad
    client.publish(STATE, json.dumps(payload), retain=True)
    set_avail(client, "online")


def close_port(fd):
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    return None


def main():
    cid = "tianpower-" + SLUG
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid)
    except AttributeError:
        client = mqtt.Client(client_id=cid)
    client.username_pw_set(M["user"], M.get("password"))
    client.will_set(SVC, "offline", retain=True)
    client.on_connect, client.on_message = on_connect, on_message
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    client.connect_async(M["host"], int(M.get("port", "1883")), 60)
    client.loop_start()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *a: stop.append(1))

    fd, fails, nxt, nxt_par = None, 0, 0.0, 0.0
    while not stop:
        try:
            try:
                kind, val = cmds.get_nowait()
            except queue.Empty:
                kind = val = None
            if kind == "update":
                if do_update(client):
                    stop.append(1)
                continue
            if kind == "poll":
                st["paused"] = not val
                client.publish(POLLSTATE, "OFF" if st["paused"] else "ON", retain=True)
                if st["paused"]:
                    fd = close_port(fd)
                    set_avail(client, "offline")
                else:
                    nxt = 0.0
                continue
            if st["paused"]:
                if kind == "heater":
                    print("comando riscaldatori ignorato: lettura BMS in pausa", flush=True)
                time.sleep(0.2)
                continue
            if fd is None:
                fd = bms.open_port(DEV)
            if kind == "param":
                write_param(fd, client, *val)
                nxt_par = time.time() + PARAM_EVERY
                continue
            if kind == "heater":
                cur = bms.status(fd, POLL) or st["last"]   # temperature fresche
                if val and cur and min(split_temps(cur)[0]) >= OFF_T:
                    print("ON ignorato: celle gia' a %d C (soglia %d)"
                          % (min(split_temps(cur)[0]), OFF_T), flush=True)
                    s = cur
                else:
                    s = apply_heater(fd, val)
            elif time.time() >= nxt_par:
                read_params(fd, client)
                nxt_par = time.time() + PARAM_EVERY
                continue
            elif time.time() >= nxt:
                s = bms.status(fd, POLL)
            else:
                time.sleep(0.2)
                continue
            nxt = time.time() + INTERVAL
            if s:
                fails = 0
                s = safety(fd, s)
                st["last"] = s
                publish_state(client, s)
            else:
                fails += 1
                print("nessuna risposta dal BMS (%d)" % fails, flush=True)
                if fails >= 3:
                    set_avail(client, "offline")
        except OSError as e:
            print("errore seriale:", e, flush=True)
            fd = close_port(fd)
            set_avail(client, "offline")
            time.sleep(5)
    fd = close_port(fd)
    client.publish(SVC, "offline", retain=True).wait_for_publish(2)
    client.loop_stop()
    client.disconnect()


if __name__ == "__main__":
    main()
