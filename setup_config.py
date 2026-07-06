# -*- coding: utf-8 -*-
"""
setup_config.py — wird von start.bat vor dem Tool-Start ausgefuehrt.
Sorgt dafuer, dass config.json existiert und der Remote-Modus
(steward.snailpaceracing.org/racecontrol/) eingerichtet ist.
Fragt beim allerersten Start EINMAL nach dem HOST_KEY.
Danach laeuft alles automatisch, es wird nichts mehr gefragt.
"""
import json
import os
import sys

CONFIG = "config.json"
RELAY_URL = "wss://racecontrol-api.snailpaceracing.org/rc/host"


def load():
    if os.path.isfile(CONFIG):
        try:
            with open(CONFIG, encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print("[Setup] config.json ist beschaedigt (%s)." % e)
            print("[Setup] Es wird eine neue angelegt, alte gesichert als config.json.kaputt")
            try:
                os.replace(CONFIG, CONFIG + ".kaputt")
            except Exception:
                pass
    return {}


def save(cfg):
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


def main():
    cfg = load()
    changed = False

    remote = cfg.get("remote") or {}
    if remote.get("relay_url") != RELAY_URL:
        remote["relay_url"] = RELAY_URL
        changed = True

    key = str(remote.get("host_key") or "").strip()
    if not key:
        print("")
        print("=" * 60)
        print("  ERSTEINRICHTUNG REMOTE-MODUS (einmalig)")
        print("")
        print("  Damit alle Stewards auf")
        print("  steward.snailpaceracing.org/racecontrol/ live mitsehen")
        print("  und bedienen koennen, wird der HOST_KEY benoetigt.")
        print("  (Der lange Zufallsstring, der im Cloudflare-Worker")
        print("   spr-racecontrol-relay als Secret HOST_KEY gesetzt ist.)")
        print("")
        print("  Einfuegen in dieses Fenster: RECHTSKLICK")
        print("=" * 60)
        try:
            key = input("  HOST_KEY: ").strip()
        except EOFError:
            key = ""
        if key:
            remote["host_key"] = key
            remote["enabled"] = True
            changed = True
            print("[Setup] Remote-Modus eingerichtet und aktiviert.")
        else:
            remote.setdefault("host_key", "")
            remote.setdefault("enabled", False)
            changed = True
            print("[Setup] Kein Key eingegeben -> Tool startet NUR lokal.")
            print("[Setup] Beim naechsten Start wird erneut gefragt.")
    else:
        if not remote.get("enabled"):
            remote["enabled"] = True
            changed = True

    cfg["remote"] = remote

    if changed:
        save(cfg)
        print("[Setup] config.json aktualisiert.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
