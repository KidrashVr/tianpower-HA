#!/usr/bin/env python3
# Sola lettura dei parametri Const_Pack_V / Const_Current (ipotesi dal protect.xml).
# Uso: sudo python3 tools/leggi_param.py <dispositivo> <adr> [id_hex ...]
# Senza id prova 57 e 58 (RD_ID XML). Fermare prima il servizio: systemctl stop tianpower-bms
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import bms

dev, adr = sys.argv[1], int(sys.argv[2])
ids = [int(x, 16) for x in sys.argv[3:]] or [0x57, 0x58]
fd = bms.open_port(dev)
for i in ids:
    fr = bytes.fromhex(bms.build(adr, i))
    rx = bms.txrx(fd, fr, 1.5)
    print("tx", fr.hex(), "rx", rx.hex() if rx else None)
    if rx and len(rx) >= 6 + 2 and rx[3] >= 2:
        print("   dato16 =", int.from_bytes(rx[4:6], "big"))
