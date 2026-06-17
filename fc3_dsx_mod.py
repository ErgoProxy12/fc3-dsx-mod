#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FC3 DSX Mod — адаптивные курки и хаптик для Far Cry 3 через DSX на Windows.

Запуск БЕЗ аргументов = программа в трее (значок у часов): мод сразу работает в
фоне, правый клик по значку -> меню (проверить DSX / проверить адреса / выход).
config.json зашит внутрь exe; если положить config.json рядом с exe — он перекроет встроенный.

Как работает:
  1. Читает память Far Cry 3 (pymem): магазины каждого класса оружия.
  2. По тому, какой магазин уменьшается, определяет активное оружие и выстрел.
  3. Шлёт в DSX по UDP (порт 6969): сопротивление R2 под оружие, хаптик-импульс
     отдачи, непрерывную вибрацию очереди, эффект перезарядки, натяжение L2 при прицеливании.

Аргументы (для опытных / автозапуска):
  (без аргументов)        — трей-программа (по умолчанию)
  --run                   — запустить мод в консоли без трея
  --menu                  — текстовое меню в консоли
  --selftest-dsx          — прогнать эффекты курков без игры
  --check                 — проверить, подходят ли адреса твоей версии
  --watch                 — печатать значения магазинов
  --calibrate-weapon      — авто-найти имя оружия в памяти (без Cheat Engine)

Протокол DSX v3 подтверждён по github.com/Paliverse/DSX и DSXProtocol.h (tpetsas/DSXpp).
"""

import argparse
import json
import logging
import os
import socket
import sys
import threading
import time

LOG = logging.getLogger("fc3dsx")

# --- Протокол DSX (UDP) -------------------------------------------------------
TRIGGER_UPDATE = 1
RESET_TO_USER_SETTINGS = 7

# TriggerMode (числовые коды, DSX v3) — подтверждено по DSXProtocol.h
TM_VIBRATE_TRIGGER = 8     # v2: чистый импульс/вибрация в курке, один параметр 0-255
TM_OFF = 20
TM_FEEDBACK = 21           # [start 1-9, strength 1-8]
TM_WEAPON = 22             # [start 2-7, end 3-8, strength 1-8]
TM_VIBRATION = 23          # [start 1-9, amplitude 1-8, frequency 1-40]
TM_SLOPE_FEEDBACK = 24     # [start 1-8, end 2-9, startStr 1-8, endStr 1-8]

TRIGGER_LEFT = 1
TRIGGER_RIGHT = 2

_MODE_BY_NAME = {
    "OFF": TM_OFF, "FEEDBACK": TM_FEEDBACK, "WEAPON": TM_WEAPON,
    "VIBRATION": TM_VIBRATION, "SLOPE_FEEDBACK": TM_SLOPE_FEEDBACK,
    "VIBRATE_TRIGGER": TM_VIBRATE_TRIGGER,
}


class DSXClient:
    """Fire-and-forget UDP клиент к DSX. DSX ack не шлёт, 'connected' = сокет открыт."""

    def __init__(self, host, port, controller_index=0):
        self._addr = (host, port)
        self._ci = controller_index
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        LOG.info("DSX UDP -> %s:%d (controller %d)", host, port, controller_index)

    def _send(self, instructions):
        data = json.dumps({"instructions": instructions}, separators=(",", ":")).encode("ascii")
        try:
            self._sock.sendto(data, self._addr)
        except OSError as e:
            LOG.debug("DSX send failed: %s", e)

    def _instr(self, trigger, mode, *values):
        return {"type": TRIGGER_UPDATE, "parameters": [self._ci, trigger, mode, *values]}

    def instr(self, trigger, mode, *values):
        return self._instr(trigger, mode, *values)

    def set_trigger(self, trigger, mode, params):
        self._send([self._instr(trigger, mode, *params)])

    def set_both(self, left_instr, right_instr):
        self._send([left_instr, right_instr])

    def reset(self):
        self._send([{"type": RESET_TO_USER_SETTINGS, "parameters": [self._ci]}])

    def close(self):
        try:
            self.reset()
            self._sock.close()
        except OSError:
            pass


# --- Чтение геймпада через XInput (для прицеливания L2) -----------------------
import ctypes


class _XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [
        ("wButtons", ctypes.c_ushort), ("bLeftTrigger", ctypes.c_ubyte),
        ("bRightTrigger", ctypes.c_ubyte), ("sThumbLX", ctypes.c_short),
        ("sThumbLY", ctypes.c_short), ("sThumbRX", ctypes.c_short), ("sThumbRY", ctypes.c_short),
    ]


class _XINPUT_STATE(ctypes.Structure):
    _fields_ = [("dwPacketNumber", ctypes.c_ulong), ("Gamepad", _XINPUT_GAMEPAD)]


class XInputReader:
    """Читает курки с эмулируемого Xbox-пада (его создаёт DSX через ViGEmBus)."""

    def __init__(self, index=0):
        self.index = index
        self._x = None
        try:
            for dll in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
                try:
                    self._x = getattr(ctypes.windll, dll)
                    break
                except Exception:
                    continue
        except Exception:
            self._x = None
        if self._x is None:
            LOG.warning("XInput недоступен — прицеливание L2 выключено.")

    def triggers(self):
        """(left, right) 0-255, либо (None, None) если пада нет."""
        if self._x is None:
            return None, None
        st = _XINPUT_STATE()
        if self._x.XInputGetState(self.index, ctypes.byref(st)) == 0:
            return st.Gamepad.bLeftTrigger, st.Gamepad.bRightTrigger
        return None, None

    def left_trigger(self):
        return self.triggers()[0]


# --- Чтение памяти Far Cry 3 --------------------------------------------------
class GameMemory:
    """Резолвер многоуровневых указателей через pymem."""

    def __init__(self, process_names, pointer_size=4):
        try:
            import pymem
        except ImportError:
            raise SystemExit("Не установлен pymem. Выполни: pip install pymem")
        self._pymem = pymem
        self._pm = None
        self._base = None
        self._psize = pointer_size
        self._names = process_names

    def attach(self):
        for name in self._names:
            try:
                pm = self._pymem.Pymem(name)
            except Exception:
                continue
            module = self._pymem.process.module_from_name(pm.process_handle, name)
            if module is None:
                continue
            self._pm = pm
            self._base = module.lpBaseOfDll
            LOG.info("Подключился к %s (base=0x%X)", name, self._base)
            return True
        return False

    @property
    def attached(self):
        return self._pm is not None

    def detach(self):
        self._pm = None
        self._base = None

    def _read_ptr(self, addr):
        if self._psize == 8:
            return self._pm.read_ulonglong(addr)
        return self._pm.read_uint(addr)

    def resolve(self, base_offset, offsets):
        addr = self._read_ptr(self._base + base_offset)
        for off in offsets[:-1]:
            addr = self._read_ptr(addr + off)
        return addr + offsets[-1]

    def read_value(self, base_offset, offsets):
        try:
            return self._pm.read_uint(self.resolve(base_offset, offsets))
        except Exception:
            return None

    def read_string_abs(self, addr, max_len=24):
        try:
            s = self._pm.read_string(addr, max_len)
            return s.strip() or None
        except Exception:
            return None

    def read_string(self, base_offset, offsets, max_len=24):
        try:
            return self.read_string_abs(self.resolve(base_offset, offsets), max_len)
        except Exception:
            return None

    def read_string_rel(self, base_offset, offsets, rel, max_len=24):
        try:
            return self.read_string_abs(self.resolve(base_offset, offsets) + rel, max_len)
        except Exception:
            return None

    def read_window(self, base_offset, offsets, before=8192, after=8192):
        try:
            addr = self.resolve(base_offset, offsets)
            start = addr - before
            return addr, start, self._pm.read_bytes(start, before + after)
        except Exception:
            return None


# --- Конфиг / утилиты ---------------------------------------------------------
def _h(x):
    return int(x, 16) if isinstance(x, str) else int(x)


def _norm_ptr(d):
    d["base"] = _h(d["base"])
    d["offsets"] = [_h(o) for o in d["offsets"]]


def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    for w in cfg["memory"]["magazines"].values():
        _norm_ptr(w)
    if cfg.get("aim", {}).get("enabled") and cfg["aim"].get("source") == "memory":
        _norm_ptr(cfg["aim"])
    if cfg.get("weapon_id", {}).get("enabled") and cfg["weapon_id"].get("mode", "pointer") == "pointer":
        _norm_ptr(cfg["weapon_id"])
    return cfg


def u8(v):
    return max(0, min(255, int(v)))


# --- Калибровка оружия (общие помощники) --------------------------------------
def _find_weapon_offsets(mem, mags, name):
    target = name.encode("ascii") + b"\x00"
    out = []
    for cls, ptr in mags.items():
        w = mem.read_window(ptr["base"], ptr["offsets"])
        if not w:
            continue
        anchor, start, data = w
        i = data.find(target)
        while i != -1:
            out.append((cls, (start + i) - anchor))
            i = data.find(target, i + 1)
    return out


def _confirm_and_pick(mem, mags, cands, name2):
    confirmed = [(c, o) for (c, o) in cands
                 if mem.read_string_rel(mags[c]["base"], mags[c]["offsets"], o, 24) == name2]
    pool = confirmed or cands
    if not pool:
        return None, False
    return min(pool, key=lambda co: abs(co[1])), bool(confirmed)


def _save_weapon_id(src_path, dst_path, anchor, rel):
    with open(src_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    raw["weapon_id"] = {
        "_comment": "Авто-калибровка (--calibrate-weapon): имя оружия рядом с магазином.",
        "enabled": True, "type": "string", "mode": "relative",
        "anchor": anchor, "rel_offset": rel, "max_len": 24,
        "base": "0x0", "offsets": ["0x0"],
    }
    with open(dst_path, "w", encoding="utf-8") as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)


# --- Фоновый рабочий поток мода -----------------------------------------------
class ModWorker(threading.Thread):
    """Основной цикл мода в отдельном потоке (для трея). Поддерживает паузу/стоп/статус."""

    def __init__(self, cfg):
        super().__init__(daemon=True)
        self.cfg = cfg
        self._stop = threading.Event()
        self._pause = threading.Event()
        self.status = "Запуск…"
        self.mag_ok = set()
        self.attached = False

    def stop(self):
        self._stop.set()

    def pause(self):
        self._pause.set()

    def resume(self):
        self._pause.clear()

    @property
    def paused(self):
        return self._pause.is_set()

    def run(self):
        cfg = self.cfg
        dsx = DSXClient(cfg["dsx"]["host"], cfg["dsx"]["port"], cfg["dsx"]["controller_index"])
        mem = GameMemory(cfg["process"]["names"], cfg["process"].get("pointer_size", 4))

        mags = cfg["memory"]["magazines"]
        profiles = cfg["profiles"]
        default_prof = cfg["default_profile"]
        overrides = {k: v for k, v in cfg.get("weapon_overrides", {}).items() if not k.startswith("_")}
        period = 1.0 / max(1, cfg["loop"]["poll_hz"])
        pulse_secs = cfg["loop"]["shot_pulse_ms"] / 1000.0
        auto_hold_secs = cfg["loop"].get("auto_hold_ms", 130) / 1000.0

        rl = cfg.get("reload", {})
        reload_on = rl.get("enabled", False)
        reload_mode = _MODE_BY_NAME.get(rl.get("mode", "SLOPE_FEEDBACK"), TM_SLOPE_FEEDBACK)
        reload_params = rl.get("params", [])
        reload_secs = rl.get("duration_ms", 500) / 1000.0

        aim = cfg.get("aim", {})
        aim_on = aim.get("enabled", False)
        aim_source = aim.get("source", "xinput")
        aim_threshold = aim.get("threshold", 30)
        aim_nonzero = aim.get("aiming_when_nonzero", True)
        aim_mode = _MODE_BY_NAME.get(aim.get("effect", {}).get("mode", "FEEDBACK"), TM_FEEDBACK)
        aim_params = aim.get("effect", {}).get("params", [])

        fire = cfg.get("fire", {})
        fire_source = fire.get("source", "xinput")     # "xinput" (надёжно) | "memory" (по адресам)
        fire_threshold = fire.get("threshold", 30)

        # один XInput-ридер на оба курка (если он где-то нужен)
        pad = None
        if (fire_source == "xinput") or (aim_on and aim_source == "xinput"):
            pad = XInputReader(cfg["dsx"]["controller_index"])

        lt = cfg["left_trigger"]
        left_mode = _MODE_BY_NAME.get(lt.get("mode", "OFF"), TM_OFF)
        left_params = lt.get("params", [])

        wid = cfg.get("weapon_id", {})
        wid_on = wid.get("enabled", False)
        wid_str = wid.get("type", "string") == "string"
        wid_maxlen = wid.get("max_len", 24)
        wid_mode = wid.get("mode", "pointer")
        wid_anchor = wid.get("anchor")
        wid_rel = wid.get("rel_offset", 0)

        def read_weapon_key():
            if wid_mode == "relative" and wid_anchor in mags:
                a = mags[wid_anchor]
                return mem.read_string_rel(a["base"], a["offsets"], wid_rel, wid_maxlen)
            if wid_str:
                return mem.read_string(wid["base"], wid["offsets"], wid_maxlen)
            v = mem.read_value(wid["base"], wid["offsets"])
            return None if v is None else str(v)

        def profile_for(cls):
            if wid_on:
                key = read_weapon_key()
                if key and key in overrides:
                    return overrides[key]
            return profiles.get(cls, default_prof) if cls else default_prof

        self.status = "Ожидание Far Cry 3…"
        while not mem.attached and not self._stop.is_set():
            if mem.attach():
                break
            time.sleep(2.0)

        prev = {}            # memory-режим: пред. значение магазина
        prev_fire = {}       # xinput-режим: база, пока зажат R2 (детект типа оружия)
        active = None
        pulse_until = 0.0
        reload_until = 0.0
        last_state = None
        was_paused = False
        was_firing = False
        empty_misses = 0

        while not self._stop.is_set():
            if self._pause.is_set():
                was_paused = True
                time.sleep(0.05)
                continue
            if was_paused:
                was_paused = False
                last_state = None

            now = time.time()
            if not mem.attached:
                self.attached = False
                if mem.attach():
                    self.status = "В игре"
                else:
                    self.status = "Ожидание Far Cry 3…"
                    time.sleep(2.0)
                    continue

            lt = rt = None
            if pad is not None:
                lt, rt = pad.triggers()
            firing_input = (fire_source == "xinput") and (rt is not None) and (rt > fire_threshold)

            # читаем магазины: vals для логики, ok для живости
            vals = {}
            for cls, ptr in mags.items():
                v = mem.read_value(ptr["base"], ptr["offsets"])
                if v is not None and v <= 1000:
                    vals[cls] = v
            self.mag_ok = set(vals.keys())
            self.attached = True

            # живость: давно нет валидных чтений -> отцепимся для переподключения.
            # ВАЖНО: курки тут НЕ сбрасываем (это и вызывало мигание).
            if vals:
                empty_misses = 0
            else:
                empty_misses += 1
                if empty_misses > cfg["loop"]["poll_hz"] * 5:
                    mem.detach()
                    prev.clear()
                    prev_fire.clear()
                    empty_misses = 0
                    time.sleep(0.5)

            cur_val = None
            if fire_source == "xinput":
                # тип оружия определяем по тому, чей магазин падает ПОКА зажат R2
                if firing_input:
                    for cls, v in vals.items():
                        old = prev_fire.get(cls)
                        if old is not None and v < old and (old - v) <= 50:
                            active = cls
                        prev_fire[cls] = v
                else:
                    prev_fire.clear()
                if active is not None:
                    cur_val = vals.get(active)
                prof = profile_for(active)
                is_auto = bool(prof.get("auto", False))
                if firing_input and not was_firing and not is_auto:
                    pulse_until = now + pulse_secs
                was_firing = firing_input

                if active is None and not firing_input:
                    right = ("OFF",)                          # меню/нет оружия -> курок свободен
                elif active is not None and cur_val == 0:
                    right = ("EMPTY",)
                elif firing_input and is_auto:
                    right = ("AUTO", tuple(prof.get("auto_vibration", [1, 7, 16])))
                elif (not is_auto) and now < pulse_until:
                    right = ("PULSE", int(prof["pulse"]))
                else:
                    right = ("REST", tuple(prof["weapon"]))
            else:
                # memory-режим (по-выстрельно): нужен точный адрес магазина
                shot = False
                for cls, v in vals.items():
                    old = prev.get(cls)
                    if old is not None:
                        if v < old and (old - v) <= 50:
                            shot = True
                            active = cls
                            cur_val = v
                        elif v > old and cls == active and reload_on:
                            reload_until = now + reload_secs
                    prev[cls] = v
                if active is not None and cur_val is None:
                    cur_val = prev.get(active)
                prof = profile_for(active)
                is_auto = bool(prof.get("auto", False))
                if shot:
                    pulse_until = now + (auto_hold_secs if is_auto else pulse_secs)
                if now < reload_until:
                    right = ("RELOAD",)
                elif active is not None and cur_val == 0:
                    right = ("EMPTY",)
                elif now < pulse_until and is_auto:
                    right = ("AUTO", tuple(prof.get("auto_vibration", [1, 7, 16])))
                elif now < pulse_until:
                    right = ("PULSE", int(prof["pulse"]))
                else:
                    right = ("REST", tuple(prof["weapon"]))

            self.status = f"В игре · {active}" if active else "В игре"

            left = ("REST", left_mode, tuple(left_params))
            if aim_on:
                if aim_source == "xinput":
                    aiming = (lt is not None) and (lt > aim_threshold)
                else:
                    av = mem.read_value(aim["base"], aim["offsets"])
                    aiming = (av not in (None, 0)) if aim_nonzero else (av == 0)
                if aiming:
                    left = ("AIM", aim_mode, tuple(aim_params))

            state = (left, right)
            if state != last_state:
                if right[0] == "RELOAD":
                    ri = dsx.instr(TRIGGER_RIGHT, reload_mode, *reload_params)
                elif right[0] in ("EMPTY", "OFF"):
                    ri = dsx.instr(TRIGGER_RIGHT, TM_OFF)
                elif right[0] == "AUTO":
                    ri = dsx.instr(TRIGGER_RIGHT, TM_VIBRATION, *right[1])
                elif right[0] == "PULSE":
                    ri = dsx.instr(TRIGGER_RIGHT, TM_VIBRATE_TRIGGER, u8(right[1]))
                else:
                    ri = dsx.instr(TRIGGER_RIGHT, TM_WEAPON, *prof["weapon"])
                li = dsx.instr(TRIGGER_LEFT, left[1], *left[2])
                dsx.set_both(li, ri)
                last_state = state

            time.sleep(period)

        dsx.close()
        self.status = "Остановлено"


# --- Консольные режимы --------------------------------------------------------
def run_mod(cfg):
    """Запуск мода в консоли (без трея). Ctrl+C — выход."""
    worker = ModWorker(cfg)
    worker.start()
    LOG.info("Мод запущен. Стреляй в игре. Ctrl+C — выход.")
    try:
        while worker.is_alive():
            worker.join(0.5)
    except KeyboardInterrupt:
        LOG.info("Выход, сбрасываю курки.")
        worker.stop()
        worker.join(timeout=3)


def selftest_dsx(cfg):
    dsx = DSXClient(cfg["dsx"]["host"], cfg["dsx"]["port"], cfg["dsx"]["controller_index"])
    seq = [
        ("WEAPON (оружие)", TM_WEAPON, [2, 6, 8]),
        ("VibrateTrigger (импульс)", TM_VIBRATE_TRIGGER, [200]),
        ("FEEDBACK (натяжение)", TM_FEEDBACK, [2, 8]),
        ("VIBRATION (буз)", TM_VIBRATION, [1, 8, 10]),
        ("OFF (свободно)", TM_OFF, []),
    ]
    print("Курок R2 должен менять ощущение каждые ~1.5 c. Если нет — включи в DSX")
    print("UDP-сервер (Settings -> Controller -> Networking), порт 6969.\n")
    try:
        for name, mode, params in seq:
            print(" ->", name)
            dsx.set_trigger(TRIGGER_RIGHT, mode, params)
            time.sleep(1.5)
    finally:
        dsx.close()
        print("Готово, курки сброшены.")


def watch_memory(cfg):
    mem = GameMemory(cfg["process"]["names"], cfg["process"].get("pointer_size", 4))
    print("Жду процесс Far Cry 3...")
    while not mem.attach():
        time.sleep(2.0)
    mags = cfg["memory"]["magazines"]
    extra = []
    if cfg.get("aim", {}).get("enabled") and cfg["aim"].get("source") == "memory":
        extra.append(("aim", cfg["aim"]))
    if cfg.get("weapon_id", {}).get("enabled"):
        extra.append(("weapon_id", cfg["weapon_id"]))
    print("Значения магазинов (должны совпадать с патронами; стреляй/меняй оружие):\n")
    try:
        while True:
            parts = []
            for cls, ptr in mags.items():
                v = mem.read_value(ptr["base"], ptr["offsets"])
                parts.append(f"{cls}={'--' if v is None else v}")
            for name, ptr in extra:
                if name == "weapon_id" and ptr.get("mode", "pointer") == "relative" \
                        and ptr.get("anchor") in mags:
                    a = mags[ptr["anchor"]]
                    v = mem.read_string_rel(a["base"], a["offsets"], ptr.get("rel_offset", 0))
                elif name == "weapon_id" and ptr.get("type", "string") == "string":
                    v = mem.read_string(ptr["base"], ptr["offsets"], ptr.get("max_len", 24))
                else:
                    v = mem.read_value(ptr["base"], ptr["offsets"])
                parts.append(f"{name}={'--' if v is None else v}")
            print("  " + "  ".join(parts) + "        ", end="\r", flush=True)
            time.sleep(0.2)
    except KeyboardInterrupt:
        print("\nВыход.")


def check_addresses(cfg):
    mem = GameMemory(cfg["process"]["names"], cfg["process"].get("pointer_size", 4))
    print("Самопроверка адресов. Запусти игру и ЗАГРУЗИ СЕЙВ.\nЖду процесс...")
    while not mem.attach():
        time.sleep(2.0)
    mags = cfg["memory"]["magazines"]
    seen, t_end = set(), time.time() + 3.0
    while time.time() < t_end:
        for cls, ptr in mags.items():
            v = mem.read_value(ptr["base"], ptr["offsets"])
            if v is not None and v <= 1000:
                seen.add(cls)
        time.sleep(0.1)
    ok, total = len(seen), len(mags)
    print(f"\nЧитается магазинов: {ok}/{total} -> {', '.join(sorted(seen)) or 'ни одного'}")
    if ok == 0:
        print("Адреса НЕ подходят твоей версии (возьми оружие в руки и проверь ещё раз).")
    elif ok < total:
        print("Частично — возможно, не всё оружие в наличии. Мод будет работать с тем, что читается.")
    else:
        print("Всё отлично — адреса подходят.")
    return ok, total


def calibrate_weapon(cfg, src_path, dst_path):
    mem = GameMemory(cfg["process"]["names"], cfg["process"].get("pointer_size", 4))
    mags = cfg["memory"]["magazines"]
    known = {k for k in cfg.get("weapon_overrides", {}) if not k.startswith("_")}
    print("== Авто-калибровка оружия (без Cheat Engine) ==")
    print("Имена:", ", ".join(sorted(known)), "\n\nЗапусти игру, загрузи сейв. Жду процесс...")
    while not mem.attach():
        time.sleep(2.0)
    name1 = input("1) Возьми оружие В РУКИ и впиши его имя (напр. ak47): ").strip().lower()
    cands = _find_weapon_offsets(mem, mags, name1)
    if not cands:
        print("\nНе найдено рядом с магазином — авто-способ тут не сработает. Оружие всё равно различается по классу.")
        return
    name2 = input("2) Смени оружие (лучше того же типа) и впиши его имя: ").strip().lower()
    pick, confirmed = _confirm_and_pick(mem, mags, cands, name2)
    anchor, rel = pick
    _save_weapon_id(src_path, dst_path, anchor, rel)
    print(f"\nСохранено: anchor='{anchor}', rel_offset={rel} "
          f"({'подтверждено' if confirmed else 'без подтверждения — проверь в --watch'}).")


def interactive_menu(cfg, src_path, dst_path):
    while True:
        print("\n" + "=" * 38)
        print("  FC3 DSX Mod")
        print("=" * 38)
        print(" [1] Играть (запустить мод)   <- Enter")
        print(" [2] Проверить связь с DSX")
        print(" [3] Проверить адреса (сначала запусти игру)")
        print(" [4] Авто-настройка оружия")
        print(" [0] Выход")
        choice = input("Выбор: ").strip()
        if choice == "2":
            selftest_dsx(cfg)
        elif choice == "3":
            check_addresses(cfg)
        elif choice == "4":
            calibrate_weapon(cfg, src_path, dst_path)
        elif choice == "0":
            return
        else:
            run_mod(cfg)
            return


# --- Трей-программа ------------------------------------------------------------
def _make_icon_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((6, 6, 58, 58), fill=(20, 28, 44, 255))
    d.ellipse((18, 18, 46, 46), fill=(0, 150, 255, 255))
    return img


def run_tray(cfg, src_path, dst_path):
    try:
        import pystray
    except ImportError:
        _tray_error("Не установлен pystray. Выполни: pip install pystray pillow")
        return

    worker = ModWorker(cfg)
    worker.start()

    def notify(icon, msg, title="FC3 DSX Mod"):
        try:
            icon.notify(msg, title)
        except Exception:
            pass

    def on_test(icon, item):
        def job():
            worker.pause()
            time.sleep(0.1)
            dsx = DSXClient(cfg["dsx"]["host"], cfg["dsx"]["port"], cfg["dsx"]["controller_index"])
            for mode, params in [(TM_WEAPON, [2, 6, 8]), (TM_VIBRATE_TRIGGER, [200]),
                                 (TM_FEEDBACK, [2, 8]), (TM_VIBRATION, [1, 8, 10]), (TM_OFF, [])]:
                dsx.set_trigger(TRIGGER_RIGHT, mode, params)
                time.sleep(1.5)
            dsx.close()
            worker.resume()
            notify(icon, "Тест DSX завершён. Курок R2 менял ощущение? Если нет — включи UDP в DSX (порт 6969).")
        notify(icon, "Проверяю DSX ~8 сек — следи за правым курком R2…")
        threading.Thread(target=job, daemon=True).start()

    def on_check(icon, item):
        if not worker.attached:
            notify(icon, "Игра не найдена. Запусти Far Cry 3 и загрузи сейв.")
            return
        ok = sorted(worker.mag_ok)
        total = len(cfg["memory"]["magazines"])
        if not ok:
            notify(icon, "Магазины не читаются — возьми оружие в руки. Если пусто и дальше — адреса не под твою версию.")
        else:
            notify(icon, f"Читается {len(ok)}/{total}: {', '.join(ok)}. Мод работает.")

    def on_calibrate(icon, item):
        threading.Thread(target=lambda: _calibrate_dialog(cfg, src_path, dst_path, icon, notify),
                         daemon=True).start()

    def on_quit(icon, item):
        worker.stop()
        worker.join(timeout=2)      # даём воркеру сбросить курки к профилю DSX
        try:
            icon.stop()
        except Exception:
            pass
        os._exit(0)                 # гарантированно закрываем процесс

    menu = pystray.Menu(
        pystray.MenuItem(lambda item: worker.status, None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Проверить связь с DSX", on_test),
        pystray.MenuItem("Проверить адреса", on_check),
        pystray.MenuItem("Авто-настройка оружия", on_calibrate),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", on_quit),
    )
    icon = pystray.Icon("fc3dsx", _make_icon_image(), "FC3 DSX Mod", menu)
    icon.run()


def _calibrate_dialog(cfg, src_path, dst_path, icon, notify):
    try:
        import tkinter as tk
        from tkinter import simpledialog, messagebox
    except Exception:
        notify(icon, "Калибровка недоступна (нет tkinter).")
        return
    root = tk.Tk()
    root.withdraw()
    try:
        mem = GameMemory(cfg["process"]["names"], cfg["process"].get("pointer_size", 4))
        if not mem.attach():
            messagebox.showinfo("FC3 DSX", "Игра не найдена. Запусти Far Cry 3 и загрузи сейв.")
            return
        mags = cfg["memory"]["magazines"]
        n1 = simpledialog.askstring("Калибровка 1/2", "Возьми оружие В РУКИ и впиши его имя (напр. ak47):", parent=root)
        if not n1:
            return
        cands = _find_weapon_offsets(mem, mags, n1.strip().lower())
        if not cands:
            messagebox.showinfo("FC3 DSX", "Имя оружия не нашлось рядом с магазином.\nОружие всё равно различается по классу — калибровка не обязательна.")
            return
        n2 = simpledialog.askstring("Калибровка 2/2", "Смени оружие (лучше того же типа) и впиши его имя:", parent=root)
        if not n2:
            return
        pick, confirmed = _confirm_and_pick(mem, mags, cands, n2.strip().lower())
        anchor, rel = pick
        _save_weapon_id(src_path, dst_path, anchor, rel)
        messagebox.showinfo("FC3 DSX", f"Готово: anchor='{anchor}', rel_offset={rel}.\n"
                                       f"{'Подтверждено.' if confirmed else 'Без подтверждения — проверь в --watch.'}\n"
                                       f"Перезапусти мод, чтобы применить.")
    finally:
        root.destroy()


def _tray_error(msg):
    try:
        import tkinter as tk
        from tkinter import messagebox
        r = tk.Tk(); r.withdraw()
        messagebox.showerror("FC3 DSX Mod", msg)
        r.destroy()
    except Exception:
        print(msg)


# --- main ---------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="FC3 -> DSX адаптивные курки и хаптик")
    ap.add_argument("--config", default=None)
    ap.add_argument("--run", action="store_true", help="запустить мод в консоли (без трея)")
    ap.add_argument("--menu", action="store_true", help="текстовое меню в консоли")
    ap.add_argument("--selftest-dsx", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--calibrate-weapon", action="store_true")
    ap.add_argument("--watch", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    base_dir = os.path.dirname(os.path.abspath(sys.argv[0]))
    local_cfg = os.path.join(base_dir, "config.json")
    bundled_cfg = os.path.join(getattr(sys, "_MEIPASS", base_dir), "config.json")
    load_path = args.config or (local_cfg if os.path.exists(local_cfg) else bundled_cfg)
    write_path = args.config or local_cfg
    if not os.path.exists(load_path):
        raise SystemExit(f"Не найден config.json: {load_path}")
    cfg = load_config(load_path)

    if args.selftest_dsx:
        selftest_dsx(cfg)
    elif args.calibrate_weapon:
        calibrate_weapon(cfg, load_path, write_path)
    elif args.check:
        check_addresses(cfg)
    elif args.watch:
        watch_memory(cfg)
    elif args.menu:
        interactive_menu(cfg, load_path, write_path)
    elif args.run:
        run_mod(cfg)
    else:
        lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            lock.bind(("127.0.0.1", 50613))   # уже запущено? тогда bind упадёт
            lock.listen(1)
        except OSError:
            _tray_error("FC3 DSX Mod уже запущен (значок у часов). Вторую копию запускать не нужно.")
            return
        run_tray(cfg, load_path, write_path)


if __name__ == "__main__":
    main()
