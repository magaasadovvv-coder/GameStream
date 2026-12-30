"""
GameStream PC — компаньон для приложения GameStream на телефоне.

• Сообщает телефону в сети (Wi‑Fi или USB), где находится ПК — телефон находит его сам.
• Одной кнопкой добавляет в OBS источник, который принимает картинку и звук игры с телефона.
• Сам открывает OBS, когда телефон начинает стрим.
• Меряет задержку картинки и выставляет такой же сдвиг микрофону — голос совпадает с игрой.
"""

import json
import os
import socket
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

from obs_ws import (ObsError, add_phone_source, apply_saved_sync, measure_and_sync, obs_running,
                    toggle_virtual_camera)

import updater

try:
    import invites
except ImportError:  # без библиотеки cryptography окно ключей просто не откроется
    invites = None

DISCOVERY_PORT = 47800   # ПК → телефон: «я здесь»
COMMAND_PORT = 47801     # ПК → телефон: команды (вспышка для замера)
PHONE_PORT = 47802       # телефон → ПК: «я стримлю»
STREAM_PORT = 9000
SRT_URL = f"srt://0.0.0.0:{STREAM_PORT}?mode=listener&latency=200000"
APP_NAME = "GameStreamPC"

BG = "#101016"
CARD = "#1e1e28"
FG = "#ffffff"
DIM = "#a0a0af"
ACCENT = "#e6283c"
OK = "#5fd38d"
BAD = "#ff7b7b"


# ---------- Настройки ----------

def settings_path():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    folder = os.path.join(base, APP_NAME)
    os.makedirs(folder, exist_ok=True)
    return os.path.join(folder, "settings.json")


def settings_folder():
    return os.path.dirname(settings_path())


def load_settings():
    defaults = {"password": "", "autostart": False, "open_obs": True, "auto_sync": True, "invites": [],
                "sync_offsets": {}}
    try:
        with open(settings_path(), encoding="utf-8") as f:
            defaults.update(json.load(f))
    except (OSError, ValueError):
        pass
    return defaults


def save_settings(s):
    try:
        with open(settings_path(), "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False)
    except OSError:
        pass


# ---------- Windows: автозапуск и поиск OBS ----------

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def set_autostart(enabled):
    """Запуск вместе с Windows (только для текущего пользователя). Возвращает текст ошибки или None."""
    if os.name != "nt":
        return "Автозапуск работает только в Windows"
    if not getattr(sys, "frozen", False):
        return "Автозапуск доступен только в собранной программе (exe)"
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, f'"{sys.executable}" --minimized')
            else:
                try:
                    winreg.DeleteValue(key, APP_NAME)
                except FileNotFoundError:
                    pass
        return None
    except OSError as e:
        return f"Не удалось изменить автозапуск: {e}"


def find_obs():
    """Путь к obs64.exe или None."""
    if os.name != "nt":
        return None
    candidates = []
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for sub in (r"SOFTWARE\OBS Studio", r"SOFTWARE\WOW6432Node\OBS Studio"):
                try:
                    with winreg.OpenKey(root, sub) as key:
                        folder = winreg.QueryValueEx(key, "")[0]
                        candidates.append(os.path.join(folder, "bin", "64bit", "obs64.exe"))
                except OSError:
                    pass
    except ImportError:
        pass
    for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
        base = os.environ.get(env)
        if base:
            candidates.append(os.path.join(base, "obs-studio", "bin", "64bit", "obs64.exe"))
    steam = os.environ.get("ProgramFiles(x86)")
    if steam:
        candidates.append(os.path.join(steam, "Steam", "steamapps", "common", "OBS Studio", "bin", "64bit", "obs64.exe"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def launch_obs():
    path = find_obs()
    if not path:
        return "OBS не найден — запусти его вручную"
    try:
        # OBS нужно запускать из его папки, иначе он не находит свои файлы
        subprocess.Popen([path, "--disable-shutdown-check"], cwd=os.path.dirname(path))
        return None
    except OSError as e:
        return f"Не удалось запустить OBS: {e}"


# ---------- Сеть ----------

def local_ips():
    """IP-адреса этого ПК во всех сетях (Wi‑Fi, кабель, USB-модем телефона)."""
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in ips if not ip.startswith("127.") and not ip.startswith("169.254."))


def beacon_loop(stop_event):
    """Раз в секунду сообщает в каждую сеть «я здесь» — телефон ловит это и узнаёт IP."""
    name = socket.gethostname()[:40].replace("|", " ")
    msg = f"GAMESTREAM_PC|{name}|{STREAM_PORT}".encode()
    while not stop_event.is_set():
        targets = {"255.255.255.255"}
        for ip in local_ips():
            parts = ip.split(".")
            targets.add(".".join(parts[:3] + ["255"]))
        for t in targets:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                s.sendto(msg, (t, DISCOVERY_PORT))
                s.close()
            except OSError:
                pass
        stop_event.wait(1.0)


class PhoneWatcher:
    """Слушает сигналы телефона: «начинаю стрим», «в эфире», «закончил»."""

    TIMEOUT = 6.0

    def __init__(self, on_event):
        self.on_event = on_event
        self.ip = None
        self.model = ""
        self.state = None
        self.last = 0.0
        self.last_flash = 0.0
        self.stop_event = threading.Event()
        threading.Thread(target=self._listen, daemon=True).start()
        threading.Thread(target=self._timeout_loop, daemon=True).start()

    def _listen(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(("", PHONE_PORT))
        except OSError:
            self.on_event("error", "Порт 47802 занят — GameStream PC уже запущен?")
            return
        sock.settimeout(1.0)
        while not self.stop_event.is_set():
            try:
                data, addr = sock.recvfrom(512)
            except socket.timeout:
                continue
            except OSError:
                continue
            parts = data.decode("utf-8", "replace").split("|")
            if len(parts) < 3 or parts[0] != "GAMESTREAM_PHONE":
                continue
            state = parts[2]
            changed = state != self.state or addr[0] != self.ip
            self.ip, self.model, self.last = addr[0], parts[1], time.time()
            if changed:
                self.state = state
                self.on_event(state, self.model)

    def _timeout_loop(self):
        while not self.stop_event.wait(1.0):
            if self.state in ("start", "live") and time.time() - self.last > self.TIMEOUT:
                self.state = "stop"
                self.on_event("stop", self.model)

    def send_flash(self):
        if not self.ip:
            raise ObsError("Телефон не на связи")
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.sendto(f"GS_FLASH|{int(time.time() * 1000)}".encode(), (self.ip, COMMAND_PORT))
            self.last_flash = time.time()
        finally:
            s.close()

    def flash_wait(self):
        """Сколько секунд подождать до нового замера: телефон не даёт затемнять картинку слишком часто."""
        return max(0, int(self.last_flash + 21 - time.time()))

    def link_key(self):
        """Телефон + сеть: по Wi‑Fi и по USB задержка разная, поэтому храним её отдельно."""
        return f"{self.model}|{(self.ip or '').rpartition('.')[0]}"

    def stop(self):
        self.stop_event.set()


# ---------- Окно ----------

class App:
    def __init__(self, root, minimized=False):
        self.root = root
        self.settings = load_settings()
        self.syncing = False
        self.synced_this_session = False

        root.title("GameStream PC")
        root.configure(bg=BG)
        root.geometry("540x800")
        root.minsize(480, 640)

        self.stop_event = threading.Event()
        threading.Thread(target=beacon_loop, args=(self.stop_event,), daemon=True).start()
        self.phone = PhoneWatcher(lambda ev, info: root.after(0, lambda: self.on_phone(ev, info)))

        pad = {"padx": 18}
        tk.Label(root, text="● GameStream PC", fg=ACCENT, bg=BG, font=("Segoe UI", 20, "bold")).pack(anchor="w", pady=(16, 0), **pad)
        tk.Label(root, text="Картинка и звук игры — с телефона, всё остальное — в OBS на ПК"
                 + (f"   ·   версия 1.{updater.VERSION}" if updater.VERSION else ""),
                 fg=DIM, bg=BG, font=("Segoe UI", 10)).pack(anchor="w", **pad)

        # Кнопка обновления — появляется сама, если на GitHub есть версия новее
        self.update_btn = tk.Button(root, text="", command=self.on_update, bg="#2e7d32", fg="white",
                                    activebackground="#1b5e20", activeforeground="white",
                                    relief="flat", font=("Segoe UI", 10, "bold"), cursor="hand2")
        self.update_info = None

        # Статус
        card = tk.Frame(root, bg=CARD)
        card.pack(fill="x", pady=(12, 0), **pad)
        ips = local_ips()
        tk.Label(card, text="📡 ПК виден телефонам в сети", fg=OK, bg=CARD,
                 font=("Segoe UI", 11, "bold")).pack(anchor="w", padx=12, pady=(10, 2))
        tk.Label(card, text="IP этого ПК: " + (", ".join(ips) if ips else "не определён"),
                 fg=FG, bg=CARD, font=("Segoe UI", 10), wraplength=480, justify="left").pack(anchor="w", padx=12)
        self.phone_label = tk.Label(card, text="📱 Телефон: ждёт начала стрима", fg=DIM, bg=CARD,
                                    font=("Segoe UI", 10, "bold"))
        self.phone_label.pack(anchor="w", padx=12, pady=(6, 10))

        # OBS
        tk.Label(root, text="OBS", fg=FG, bg=BG, font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(14, 2), **pad)
        tk.Label(root, justify="left", wraplength=490, fg=DIM, bg=BG, font=("Segoe UI", 9), text=(
            "Один раз: в OBS открой Сервис → Настройки сервера WebSocket → «Включить сервер WebSocket». "
            "Если там стоит пароль — впиши его ниже."
        )).pack(anchor="w", **pad)

        row = tk.Frame(root, bg=BG)
        row.pack(fill="x", pady=(8, 0), **pad)
        tk.Label(row, text="Пароль WebSocket:", fg=FG, bg=BG, font=("Segoe UI", 10)).pack(side="left")
        self.password = tk.Entry(row, show="•", font=("Segoe UI", 10))
        self.password.insert(0, self.settings.get("password", ""))
        self.password.pack(side="left", fill="x", expand=True, padx=(8, 0))
        self.password.bind("<FocusOut>", lambda e: self.save())

        btns = tk.Frame(root, bg=BG)
        btns.pack(fill="x", pady=(10, 0), **pad)
        self.add_btn = self.button(btns, "➕ Добавить телефон в OBS", self.on_add)
        self.add_btn.pack(side="left", fill="x", expand=True, ipady=6)
        self.sync_btn = self.button(btns, "🎙 Синхронизировать голос", self.on_sync)
        self.sync_btn.pack(side="left", fill="x", expand=True, ipady=6, padx=(8, 0))

        self.status = tk.Label(root, text="", fg=DIM, bg=BG, wraplength=490, justify="left", font=("Segoe UI", 10))
        self.status.pack(anchor="w", pady=(6, 0), **pad)

        extra = tk.Frame(root, bg=BG)
        extra.pack(fill="x", pady=(10, 0), **pad)
        self.tiktok_btn = self.button(extra, "🎵 Картинка в TikTok", self.on_tiktok)
        self.tiktok_btn.pack(side="left", fill="x", expand=True, ipady=4)
        self.button(extra, "👥 Ключи для друзей", self.open_invites).pack(
            side="left", fill="x", expand=True, ipady=4, padx=(8, 0))

        # Автоматизация
        tk.Label(root, text="Автоматически", fg=FG, bg=BG, font=("Segoe UI", 13, "bold")).pack(anchor="w", pady=(14, 2), **pad)
        self.var_autostart = self.check("Запускать вместе с Windows (свёрнутым)", "autostart", self.on_autostart)
        self.var_open_obs = self.check("Открывать OBS, когда телефон начинает стрим", "open_obs")
        self.var_auto_sync = self.check("Синхронизировать голос при старте стрима", "auto_sync")
        tk.Label(root, justify="left", wraplength=490, fg=DIM, bg=BG, font=("Segoe UI", 9), text=(
            "В первый раз картинка стрима 2–3 раза на миг темнеет (на экране телефона этого не видно): "
            "так программа меряет задержку. Дальше она помнит её и ставит сама, без затемнений. "
            "Голос разошёлся с игрой — нажми «Синхронизировать голос» в лобби."
        )).pack(anchor="w", pady=(4, 0), **pad)

        # Ручной вариант
        tk.Label(root, text="Адрес для OBS вручную", fg=FG, bg=BG, font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(14, 2), **pad)
        url_row = tk.Frame(root, bg=BG)
        url_row.pack(fill="x", **pad)
        url = ttk.Entry(url_row, font=("Consolas", 9))
        url.insert(0, SRT_URL)
        url.configure(state="readonly")
        url.pack(side="left", fill="x", expand=True)
        tk.Button(url_row, text="Копировать", command=lambda: self.copy(SRT_URL), relief="flat").pack(side="left", padx=(6, 0))

        tk.Label(root, justify="left", wraplength=490, fg=DIM, bg=BG, font=("Segoe UI", 9), text=(
            "Если Windows спросит про доступ к сети для GameStreamPC и OBS — нажми «Разрешить» "
            "(частные сети). По USB: подключи телефон кабелем и включи на нём «USB-модем»."
        )).pack(anchor="w", pady=(12, 0), **pad)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        if updater.can_update():
            root.after(1500, self.check_updates)
        if minimized:
            root.after(100, root.iconify)

    # --- элементы ---

    def button(self, parent, text, cmd):
        return tk.Button(parent, text=text, command=cmd, bg=ACCENT, fg="white",
                         activebackground="#b81e30", activeforeground="white",
                         relief="flat", font=("Segoe UI", 10, "bold"), cursor="hand2")

    def check(self, text, key, extra=None):
        var = tk.BooleanVar(value=bool(self.settings.get(key)))

        def changed():
            self.settings[key] = var.get()
            self.save()
            if extra:
                extra(var.get())

        tk.Checkbutton(self.root, text=text, variable=var, command=changed, bg=BG, fg=FG,
                       selectcolor=CARD, activebackground=BG, activeforeground=FG,
                       font=("Segoe UI", 10), anchor="w").pack(fill="x", padx=14)
        return var

    def say(self, text, color=DIM):
        self.status.configure(text=text, fg=color)

    def save(self):
        self.settings["password"] = self.password.get()
        save_settings(self.settings)

    def copy(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.say("Скопировано", OK)

    def background(self, work, done):
        """Выполнить work() в фоне и показать результат через done(result, error)."""
        def run():
            try:
                result, error = work(), None
            except (ObsError, updater.UpdateError) as e:
                result, error = None, str(e)
            except Exception as e:  # noqa: BLE001 — показать любую ошибку пользователю
                result, error = None, f"Ошибка: {e}"
            self.root.after(0, lambda: done(result, error))
        threading.Thread(target=run, daemon=True).start()

    # --- действия ---

    def on_autostart(self, enabled):
        err = set_autostart(enabled)
        if err:
            self.say(err, BAD)

    def on_add(self):
        self.save()
        self.add_btn.configure(state="disabled")
        self.say("Подключаюсь к OBS…")
        pw = self.password.get()

        def done(msg, err):
            self.add_btn.configure(state="normal")
            self.say(err or msg, BAD if err else OK)

        self.background(lambda: add_phone_source(SRT_URL, pw), done)

    def on_sync(self, auto=False):
        if self.syncing:
            return
        if self.phone.state != "live":
            if not auto:
                self.say("Сначала начни стрим на телефоне (режим «На ПК»)", BAD)
            return
        if auto:
            if self.synced_this_session:
                return
            self.synced_this_session = True   # один раз за стрим, даже если замер не удался
        key = self.phone.link_key()
        saved = self.settings["sync_offsets"].get(key) if auto else None
        if saved is None and self.phone.flash_wait():
            if not auto:
                self.say(f"Подожди ещё {self.phone.flash_wait()} с — и можно мерить снова", BAD)
            return
        self.save()
        self.syncing = True
        self.sync_btn.configure(state="disabled")
        self.say("Синхронизирую голос…")
        pw = self.password.get()

        def log(m):
            self.root.after(0, lambda: self.say(m))

        def done(result, err):
            self.syncing = False
            self.sync_btn.configure(state="normal")
            if err:
                self.say("Синхронизация: " + err, BAD)
                return
            offset, mics = result
            self.synced_this_session = True
            if saved is not None:
                self.say(f"✓ Поставил прошлую задержку {offset / 1000:.2f} с без замера. "
                         "Если голос расходится с игрой — нажми «Синхронизировать голос»", OK)
                return
            self.settings["sync_offsets"][key] = offset
            self.save()
            self.say(f"✓ Готово: картинка приходит через {offset / 1000:.2f} с — "
                     f"микрофон ({', '.join(mics)}) задержан на столько же", OK)

        if saved is not None:
            self.background(lambda: apply_saved_sync(saved, pw), done)
        else:
            self.background(lambda: measure_and_sync(self.phone.send_flash, pw, log=log), done)

    def on_tiktok(self):
        self.save()
        self.tiktok_btn.configure(state="disabled")
        pw = self.password.get()

        def done(active, err):
            self.tiktok_btn.configure(state="normal")
            if err:
                self.say(err, BAD)
            elif active:
                self.tiktok_btn.configure(text="⏹ Выключить для TikTok")
                self.say("✓ Камера включена. В TikTok LIVE Studio: Добавить источник → Камера → OBS Virtual Camera. "
                         "Звук камера не передаёт — его добавь отдельно", OK)
            else:
                self.tiktok_btn.configure(text="🎵 Картинка в TikTok")
                self.say("Виртуальная камера выключена")

        self.background(lambda: toggle_virtual_camera(pw), done)

    def on_phone(self, event, info):
        if event == "error":
            self.say(info, BAD)
        elif event == "start":
            self.phone_label.configure(text=f"📱 Телефон {info}: подключается…", fg="#e6a23c")
            if self.settings.get("open_obs") and not obs_running():
                err = launch_obs()
                self.say(err or "Открываю OBS…", BAD if err else DIM)
                if not err:
                    self.prepare_obs_after_launch()
        elif event == "live":
            self.phone_label.configure(text=f"📱 Телефон {info}: в эфире ({self.phone.ip})", fg=OK)
            if self.settings.get("auto_sync") and not self.synced_this_session:
                # Даём картинке устояться, потом меряем
                self.root.after(5000, lambda: self.on_sync(auto=True))
        elif event == "stop":
            self.synced_this_session = False
            self.phone_label.configure(text="📱 Телефон: ждёт начала стрима", fg=DIM)

    def prepare_obs_after_launch(self):
        """Ждём, пока OBS откроется, и проверяем, что источник телефона на месте."""
        pw = self.password.get()

        def work():
            for _ in range(40):
                if obs_running():
                    time.sleep(2)   # WebSocket открывается чуть раньше, чем OBS готов
                    return add_phone_source(SRT_URL, pw)
                time.sleep(1)
            raise ObsError("OBS открылся, но WebSocket не отвечает — включи его в Сервис → Настройки сервера WebSocket")

        self.background(work, lambda msg, err: self.say(err or ("OBS готов. " + msg), BAD if err else OK))

    # --- обновления ---

    def check_updates(self):
        def done(info, err):
            if info:
                self.update_info = info
                self.update_btn.configure(text=f"🔔 Доступна версия 1.{info[0]} — обновить", state="normal")
                self.update_btn.pack(fill="x", padx=18, pady=(8, 0), ipady=4,
                                     after=self.root.winfo_children()[1])
        self.background(updater.check, done)

    def on_update(self):
        if not self.update_info:
            return
        self.save()
        self.update_btn.configure(state="disabled", text="Скачиваю… 0%")

        def progress(p):
            self.root.after(0, lambda: self.update_btn.configure(text=f"Скачиваю… {p}%"))

        def done(script, err):
            if err:
                self.update_btn.configure(state="normal", text=f"🔔 Доступна версия 1.{self.update_info[0]} — обновить")
                self.say("Обновление не скачалось: " + err, BAD)
                return
            self.update_btn.configure(text="Устанавливаю… программа перезапустится")
            updater.run_script(script)
            self.root.after(300, self.on_close)

        self.background(lambda: updater.download_and_prepare(self.update_info[1], progress), done)

    # --- ключи для друзей ---

    def open_invites(self):
        if invites is None:
            self.say("Окно ключей недоступно в этой версии программы", BAD)
            return
        InvitesWindow(self)

    def on_close(self):
        self.save()
        self.stop_event.set()
        self.phone.stop()
        self.root.destroy()


class InvitesWindow:
    """Создание ключей, по которым друзья активируют GameStream на своих телефонах."""

    DURATIONS = [("Навсегда", 0), ("30 дней", 30), ("7 дней", 7), ("1 год", 365)]

    def __init__(self, app):
        from tkinter import filedialog
        self.app = app
        self.filedialog = filedialog
        self.key_file = invites.owner_key_path(settings_folder())

        win = tk.Toplevel(app.root)
        self.win = win
        win.title("Ключи для друзей")
        win.configure(bg=BG)
        win.geometry("520x640")
        pad = {"padx": 18}

        tk.Label(win, text="👥 Ключи для друзей", fg=FG, bg=BG, font=("Segoe UI", 15, "bold")).pack(anchor="w", pady=(16, 2), **pad)
        tk.Label(win, justify="left", wraplength=480, fg=DIM, bg=BG, font=("Segoe UI", 9), text=(
            "Друг ставит GameStream и видит «Код этого телефона». Он присылает код тебе, ты создаёшь "
            "ключ и отправляешь обратно. Ключ работает только на его телефоне — переслать его другим не выйдет."
        )).pack(anchor="w", **pad)

        self.owner_label = tk.Label(win, text="", bg=BG, font=("Segoe UI", 10, "bold"), wraplength=480, justify="left")
        self.owner_label.pack(anchor="w", pady=(12, 0), **pad)
        self.load_btn = tk.Button(win, text="📂 Загрузить ключ владельца (GameStream-owner-key.pem)",
                                  command=self.load_owner, relief="flat")
        self.load_btn.pack(fill="x", pady=(4, 0), **pad)

        form = tk.Frame(win, bg=BG)
        form.pack(fill="x", pady=(14, 0), **pad)
        tk.Label(form, text="Код телефона друга:", fg=FG, bg=BG, font=("Segoe UI", 10)).grid(row=0, column=0, sticky="w")
        self.device = tk.Entry(form, font=("Consolas", 11))
        self.device.grid(row=0, column=1, sticky="ew", padx=(8, 0), pady=2)
        tk.Label(form, text="Кому (для себя):", fg=FG, bg=BG, font=("Segoe UI", 10)).grid(row=1, column=0, sticky="w")
        self.name = tk.Entry(form, font=("Segoe UI", 10))
        self.name.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=2)
        tk.Label(form, text="Срок:", fg=FG, bg=BG, font=("Segoe UI", 10)).grid(row=2, column=0, sticky="w")
        self.duration = ttk.Combobox(form, state="readonly", values=[d[0] for d in self.DURATIONS])
        self.duration.current(0)
        self.duration.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=2)
        form.columnconfigure(1, weight=1)

        self.app.button(win, "🔑 Создать ключ", self.create).pack(fill="x", pady=(10, 0), ipady=5, **pad)
        self.result = tk.Text(win, height=3, font=("Consolas", 9), wrap="char")
        self.result.pack(fill="x", pady=(8, 0), **pad)
        tk.Button(win, text="📋 Скопировать ключ", command=self.copy_key, relief="flat").pack(fill="x", pady=(4, 0), **pad)
        self.status = tk.Label(win, text="", fg=DIM, bg=BG, font=("Segoe UI", 9), wraplength=480, justify="left")
        self.status.pack(anchor="w", pady=(4, 0), **pad)

        tk.Label(win, text="Выданные ключи", fg=FG, bg=BG, font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(12, 2), **pad)
        self.history = tk.Listbox(win, height=8, font=("Segoe UI", 9))
        self.history.pack(fill="both", expand=True, pady=(0, 16), **pad)

        self.refresh()

    def owner_key(self):
        try:
            with open(self.key_file, "rb") as f:
                return invites.load_owner_key(f.read())
        except (OSError, invites.InviteError):
            return None

    def refresh(self):
        if self.owner_key():
            self.owner_label.configure(text="✓ Ключ владельца загружен — можно создавать ключи", fg=OK)
            self.load_btn.configure(text="📂 Заменить ключ владельца")
        else:
            self.owner_label.configure(text="Сначала загрузи файл GameStream-owner-key.pem — он есть только у тебя", fg=BAD)
        self.history.delete(0, "end")
        for item in reversed(self.app.settings.get("invites", [])):
            self.history.insert("end", f"{item.get('date', '')}  {item.get('name') or 'без имени'}  —  "
                                       f"{item.get('device', '')}  ({item.get('duration', '')})")

    def load_owner(self):
        path = self.filedialog.askopenfilename(parent=self.win, title="Ключ владельца",
                                               filetypes=[("Ключ GameStream", "*.pem"), ("Все файлы", "*.*")])
        if not path:
            return
        try:
            with open(path, "rb") as f:
                data = f.read()
            invites.load_owner_key(data)
            with open(self.key_file, "wb") as f:
                f.write(data)
            self.say("Ключ владельца сохранён в настройках программы", OK)
        except (OSError, invites.InviteError) as e:
            self.say(str(e), BAD)
        self.refresh()

    def create(self):
        key = self.owner_key()
        if not key:
            self.say("Сначала загрузи ключ владельца", BAD)
            return
        label, days = self.DURATIONS[self.duration.current()]
        try:
            invite = invites.make_invite(key, self.device.get(), days)
        except invites.InviteError as e:
            self.say(str(e), BAD)
            return
        self.result.delete("1.0", "end")
        self.result.insert("1.0", invite)
        device = self.device.get().strip().upper()
        self.app.settings.setdefault("invites", []).append({
            "name": self.name.get().strip(), "device": device, "duration": label,
            "date": time.strftime("%d.%m.%Y"),
        })
        self.app.save()
        self.copy_key()
        self.refresh()

    def copy_key(self):
        text = self.result.get("1.0", "end").strip()
        if not text:
            return
        self.win.clipboard_clear()
        self.win.clipboard_append(text)
        self.say("✓ Ключ скопирован — отправь его другу", OK)

    def say(self, text, color=DIM):
        self.status.configure(text=text, fg=color)


if __name__ == "__main__":
    root = tk.Tk()
    App(root, minimized="--minimized" in sys.argv)
    root.mainloop()
