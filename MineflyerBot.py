"""
Minecraft Multi-Bot — Mineflayer + javascript
Все боты управляются командами в чате.

Команды (любой игрок пишет в чат):
  hello                    — все боты поздороваются
  BotName: goto 100 200    — конкретный бот идёт к X=100 Z=200
  BotName: goto 100 64 200 — с указанием Y
  BotName: goto stop       — остановить движение
  BotName: mine 10         — копать 10 блоков
  BotName: mine stop
  BotName: pos             — показать координаты
  BotName: collect
  BotName: scan
  BotName: guard on        — включить автоатаку (по умолчанию вкл)
  BotName: guard off       — выключить автоатаку
  all: guard off           — команда сразу всем ботам

─── Настройка ботов — редактируй только список BOTS ──────────────────────────
"""

import time
import math
import threading
from javascript import require, On, Once

# ═══════════════════════════════════════════════════════════════════════════════
#  СПИСОК БОТОВ — добавляй/убирай словари
# ═══════════════════════════════════════════════════════════════════════════════
BOTS = [
    {
        "host":     "127.0.0.1",
        "port":     50934,
        "username": "bottapok",
        "password": "andrewBreak1",
        "version":  "1.16.5",
        "auth":     "offline",
    },
    #
    # {
    #     "host":     "f1.rustix.me",
    #     "port":     29704,
    #     "username": "BotBeta",
    #     "password": "andrewBreak1",
    #     "version":  "1.16.5",
    #     "auth":     "offline",
    # },
]
# ═══════════════════════════════════════════════════════════════════════════════

MAX_REACH     = 4.0
MAX_VEIN      = 32
PICKUP_RADIUS = 3.0

ORES = {
    "coal_ore", "iron_ore", "gold_ore", "diamond_ore",
    "emerald_ore", "lapis_ore", "redstone_ore",
    "nether_quartz_ore", "nether_gold_ore", "ancient_debris",
    "gilded_blackstone",
}
AIR = ("air", "cave_air", "void_air")

REGISTER_TRIGGERS = ["не зарегистрированы", "please register", "зарегистрируйтесь",
                     "register to play", "введите: /register", "/reg "]
LOGIN_TRIGGERS    = ["please login", "/login", "войдите", "log in", "авторизуйтесь",
                     "не авторизованы", "введите: /login"]

# Глобальный замок: javascript — однопоточный мост Python↔Node.js.
# Когда несколько ботов одновременно делают JS-вызовы (dig, blockAt, entity…)
# они конкурируют за один канал и получают таймаут.
# Семафор гарантирует что тяжёлые вызовы идут строго по одному.
_JS_LOCK = threading.Semaphore(1)

mineflayer = require("mineflayer")
pathfinder = require("mineflayer-pathfinder")
Vec3       = require("vec3")
Movements  = pathfinder.Movements
GoalXZ     = pathfinder.goals.GoalXZ
GoalBlock  = pathfinder.goals.GoalBlock
GoalNear   = pathfinder.goals.GoalNear


# ─────────────────────────────────────────────────────────────────────────────
class MinecraftBot:
    def __init__(self, cfg: dict):
        self.host     = cfg["host"]
        self.port     = cfg["port"]
        self.username = cfg["username"]
        self.password = cfg.get("password", "")
        self.version  = cfg.get("version", "1.16.5")

        # Состояние
        self.mining    = {"active": False}
        self.combat    = {"enabled": True, "target_id": None}
        self.auth      = {"done": False, "sent_register": False, "sent_login": False}
        self._auth_lock = threading.Lock()
        self._dig_event = threading.Event()
        self._dig_lock  = threading.Lock()

        self.bot = mineflayer.createBot({
            "host":    self.host,
            "port":    self.port,
            "username": self.username,
            "version": self.version,
            "auth":    cfg.get("auth", "offline"),
        })

        self._register_events()
        self.log("Создан, подключаюсь...")

    def log(self, msg):
        print(f"[{self.username}] {msg}")

    # ── Подключение событий ───────────────────────────────────────────────────

    def _register_events(self):
        bot = self.bot

        @Once(bot, "spawn")
        def on_spawn(*args):
            self.log("На сервере!")
            bot.loadPlugin(pathfinder.pathfinder)
            mcData = require("minecraft-data")(bot.version)
            mv = Movements(bot, mcData)
            mv.allowSprinting = True
            mv.canDig = False
            bot.pathfinder.setMovements(mv)
            # Запускаем фоновый цикл боя
            threading.Thread(target=self._combat_loop, daemon=True).start()

        @On(bot, "diggingCompleted")
        def on_dig_done(this, *a): self._dig_event.set()

        @On(bot, "diggingAborted")
        def on_dig_abort(this, *a): self._dig_event.set()

        @On(bot, "message")
        def on_message(this, json_msg, position, *args):
            try:
                text = str(json_msg.toString()) if json_msg else ""
            except Exception:
                try:    text = str(json_msg) if json_msg else ""
                except: text = ""
            if text:
                self.log(f"[Sys] {text}")
                threading.Thread(target=self._try_auth, args=(text,), daemon=True).start()

        @On(bot, "chat")
        def on_chat(this, username, message, *args):
            username = str(username) if username else ""
            message  = str(message).strip() if message else ""
            self.log(f"[Чат] <{username}> {message}")
            if username == self.username:
                return
            threading.Thread(target=self._try_auth, args=(message,), daemon=True).start()
            threading.Thread(target=self._handle_command, args=(username, message), daemon=True).start()

        @On(bot, "error")
        def on_error(this, *args):
            self.log(f"Ошибка: {args[0] if args else 'unknown'}")

        @On(bot, "end")
        def on_end(this, *args):
            reason = args[0] if args else "unknown"
            self.log(f"Отключён: {reason}")

    # ── Авторизация ───────────────────────────────────────────────────────────

    def _try_auth(self, text: str):
        if self.auth["done"]:
            return
        low = text.lower()
        if low.startswith("usage:"):
            return
        with self._auth_lock:
            if any(t in low for t in REGISTER_TRIGGERS) and not self.auth["sent_register"]:
                self.auth["sent_register"] = True
                self.log("Регистрируюсь...")
                time.sleep(0.8)
                self.bot.chat(f"/register {self.password}")
                return
            if any(t in low for t in LOGIN_TRIGGERS) and not self.auth["sent_login"]:
                self.auth["sent_login"] = True
                self.log("Вхожу...")
                time.sleep(0.8)
                self.bot.chat(f"/login {self.password}")
                self.auth["done"] = True
                time.sleep(1.5)
                self.bot.chat("Bot online!")

    # ── Разбор команд из чата ─────────────────────────────────────────────────

    def _handle_command(self, sender: str, message: str):
        """
        Форматы:
          hello                    — всем
          BotName: команда         — конкретному боту
          all: команда             — всем ботам
        """
        low = message.lower()

        # Команда конкретному боту
        prefix_me  = f"{self.username.lower()}:"
        prefix_all = "all:"

        if low.startswith(prefix_me):
            cmd = message[len(prefix_me):].strip()
        elif low.startswith(prefix_all):
            cmd = message[len(prefix_all):].strip()
        elif low == "hello":
            self.bot.chat(f"Hello, {sender}!")
            return
        else:
            return  # команда не для меня

        self._exec(sender, cmd)

    def _exec(self, sender: str, cmd: str):
        low = cmd.lower()

        if low == "pos":
            cx, cy, cz = self._get_pos()
            self.bot.chat(f"{self.username}: X={cx:.1f} Y={cy:.1f} Z={cz:.1f}")

        elif low == "collect":
            threading.Thread(target=self._collect_cmd, daemon=True).start()

        elif low == "scan":
            threading.Thread(target=self._scan_cmd, daemon=True).start()

        elif low == "mine stop":
            self._mine_stop()

        elif low.startswith("mine "):
            parts = cmd.split()
            if len(parts) == 2 and parts[1].isdigit():
                if self.mining["active"]:
                    self.bot.chat(f"{self.username}: уже копаю!")
                    return
                threading.Thread(target=self._mine_tunnel, args=(int(parts[1]),), daemon=True).start()
            else:
                self.bot.chat(f"{self.username}: mine <число> | mine stop")

        elif low == "goto stop":
            try:
                with _JS_LOCK:
                    self.bot.pathfinder.stop()
                self.bot.chat(f"{self.username}: остановился.")
            except Exception as e:
                self.log(f"goto stop ошибка: {e}")

        elif low == "guard off":
            self.combat["enabled"] = False
            self.bot.chat(f"{self.username}: режим охраны выключен.")

        elif low == "guard on" or low == "guard":
            self.combat["enabled"] = True
            self.bot.chat(f"{self.username}: режим охраны включён!")

        elif low.startswith("goto "):
            threading.Thread(target=self._goto_cmd, args=(cmd,), daemon=True).start()

        else:
            self.bot.chat(f"{self.username}: не знаю команду '{cmd}'")

    # ── Утилиты ───────────────────────────────────────────────────────────────

    def _get_pos(self):
        with _JS_LOCK:
            p = self.bot.entity.position
            return float(str(p.x)), float(str(p.y)), float(str(p.z))

    def _get_forward_dir(self):
        with _JS_LOCK:
            yaw = float(str(self.bot.entity.yaw)) % (2 * math.pi)
        sector = round(yaw / (math.pi / 2)) % 4
        return [(0, 1), (-1, 0), (0, -1), (1, 0)][sector]

    def _block_at(self, x, y, z):
        with _JS_LOCK:
            return self.bot.blockAt(Vec3(int(math.floor(x)), int(math.floor(y)), int(math.floor(z))))

    def _block_name(self, b):
        try:
            with _JS_LOCK:
                return str(b.name) if b else "none"
        except:
            return "none"

    def _is_air(self, b):   return self._block_name(b) in AIR
    def _is_solid(self, b): return self._block_name(b) not in (*AIR, "water", "lava", "none")
    def _is_ore(self, b):   return self._block_name(b) in ORES

    def _can_reach(self, x, y, z):
        cx, cy, cz = self._get_pos()
        return math.sqrt((cx-(x+.5))**2 + (cy+1.6-(y+.5))**2 + (cz-(z+.5))**2) <= MAX_REACH

    # ── Бой ───────────────────────────────────────────────────────────────────

    # Враждебные мобы — расширяй список по желанию
    HOSTILE_MOBS = {
        "zombie", "skeleton", "creeper", "spider", "cave_spider",
        "witch", "slime", "magma_cube", "blaze", "ghast",
        "enderman", "pillager", "vindicator", "ravager",
        "phantom", "drowned", "husk", "stray", "wither_skeleton",
        "guardian", "elder_guardian", "shulker", "silverfish",
        "endermite", "hoglin", "piglin_brute", "zoglin",
    }

    COMBAT_RADIUS  = 8.0   # метров — дальше бот не замечает
    ATTACK_REACH   = 3.5   # метров — достаточно близко для удара
    COMBAT_TICK    = 0.1   # секунд между проверками

    def _combat_loop(self):
        """Фоновый цикл: ищет ближайшего врага и атакует."""
        while True:
            time.sleep(self.COMBAT_TICK)
            if not self.combat["enabled"]:
                continue
            try:
                self._combat_tick()
            except Exception as e:
                self.log(f"[Combat] ошибка: {e}")

    def _combat_tick(self):
        cx, cy, cz = self._get_pos()

        # nearestEntity принимает JS-функцию фильтра.
        # Передаём её как строку через eval — это единственный надёжный
        # способ передать колбэк через IPC-мост без таймаута.
        filter_js = (
            "entity => entity.type === 'mob' && ["
            + ",".join(f'"{m}"' for m in self.HOSTILE_MOBS)
            + "].includes(entity.name) && entity.position && "
            f"Math.sqrt(Math.pow(entity.position.x-{cx},2)+"
            f"Math.pow(entity.position.y-{cy},2)+"
            f"Math.pow(entity.position.z-{cz},2)) < {self.COMBAT_RADIUS}"
            ")"
        )

        try:
            with _JS_LOCK:
                js_eval = require("javascript").eval
                filter_fn = js_eval(filter_js)
                target = self.bot.nearestEntity(filter_fn)
        except Exception as e:
            # eval недоступен — запасной вариант без фильтра
            try:
                with _JS_LOCK:
                    target = self.bot.nearestEntity()
                if target is None:
                    return
                with _JS_LOCK:
                    etype = str(target.type) if hasattr(target, "type") else ""
                    ename = str(target.name) if hasattr(target, "name") else ""
                if etype != "mob" or ename.lower() not in self.HOSTILE_MOBS:
                    return
            except Exception:
                return

        if target is None:
            return

        # Получаем позицию цели
        try:
            with _JS_LOCK:
                epos = target.position
                ename = str(target.name) if hasattr(target, "name") else "mob"
            ex = float(str(epos.x))
            ey = float(str(epos.y))
            ez = float(str(epos.z))
        except Exception:
            return

        dist = math.sqrt((cx-ex)**2 + (cy-ey)**2 + (cz-ez)**2)

        try:
            with _JS_LOCK:
                self.bot.lookAt(epos)
        except Exception:
            pass

        if dist <= self.ATTACK_REACH:
            # Останавливаем pathfinder перед ударом чтобы не мешал
            try:
                with _JS_LOCK:
                    self.bot.pathfinder.stop()
            except Exception:
                pass
            try:
                with _JS_LOCK:
                    self.bot.attack(target)
                self.log(f"[Combat] ⚔ {ename} ({dist:.1f}м)")
            except Exception as e:
                self.log(f"[Combat] attack ошибка: {e}")
        else:
            # Идём к цели
            try:
                goal = GoalNear(ex, ey, ez, 2)
                with _JS_LOCK:
                    self.bot.pathfinder.setGoal(goal, True)
            except Exception as e:
                self.log(f"[Combat] pathfinder ошибка: {e}")

    # ── Collect ───────────────────────────────────────────────────────────────

    def _collect_cmd(self):
        n = self._collect_nearby()
        self.bot.chat(f"{self.username}: собрано {n}" if n else f"{self.username}: нет предметов рядом.")

    def _collect_nearby(self):
        collected = 0
        deadline = time.time() + 6.0
        while time.time() < deadline:
            try:
                with _JS_LOCK:
                    entity = self.bot.nearestEntity()
                if not entity: break
                try:
                    with _JS_LOCK:
                        ename = str(entity.name) if hasattr(entity, "name") else ""
                except: break
                if ename != "item": break
                with _JS_LOCK:
                    pos = entity.position
                if not pos: break
                ex, ey, ez = float(str(pos.x)), float(str(pos.y)), float(str(pos.z))
                cx, cy, cz = self._get_pos()
                dist = math.sqrt((cx-ex)**2+(cy-ey)**2+(cz-ez)**2)
                if dist > PICKUP_RADIUS: break
                if dist > 1.0:
                    try:
                        with _JS_LOCK:
                            self.bot.entity.yaw = math.atan2(-(ex-cx), -(ez-cz))
                    except: pass
                    with _JS_LOCK:
                        self.bot.setControlState("forward", True)
                    t = time.time() + 2.0
                    while time.time() < t:
                        cx, cy, cz = self._get_pos()
                        if math.sqrt((cx-ex)**2+(cz-ez)**2) < 0.8: break
                        time.sleep(0.05)
                    with _JS_LOCK:
                        self.bot.setControlState("forward", False)
                time.sleep(0.2)
                collected += 1
            except Exception as e:
                self.log(f"collect ошибка: {e}"); break
        return collected

    # ── Dig ───────────────────────────────────────────────────────────────────

    def _dig_sync(self, block, timeout=0.5):
        if block is None: return False
        with _JS_LOCK:
            bx = int(math.floor(float(str(block.position.x))))
            by = int(math.floor(float(str(block.position.y))))
            bz = int(math.floor(float(str(block.position.z))))
        if not self._can_reach(bx, by, bz): return False
        with self._dig_lock:
            with _JS_LOCK:
                try: self.bot.stopDigging()
                except: pass
            time.sleep(0.1)
            self._dig_event.clear()
            with _JS_LOCK:
                try: self.bot.dig(block)
                except Exception as e:
                    self.log(f"dig ошибка: {e}"); return False
            if not self._dig_event.wait(timeout=timeout):
                with _JS_LOCK:
                    try: self.bot.stopDigging()
                    except: pass
                return False
            time.sleep(0.15)
            return self._is_air(self._block_at(bx, by, bz))

    def _dig_vein(self, x, y, z, visited, count):
        key = (int(x), int(y), int(z))
        if key in visited or count[0] >= MAX_VEIN: return
        visited.add(key)
        if not self._can_reach(x, y, z): return
        b = self._block_at(x, y, z)
        if not self._is_ore(b): return
        count[0] += 1
        if self._dig_sync(b):
            for dd in [(1,0,0),(-1,0,0),(0,1,0),(0,-1,0),(0,0,1),(0,0,-1)]:
                self._dig_vein(x+dd[0], y+dd[1], z+dd[2], visited, count)

    def _scan_sides(self, cx, cy, cz, dx, dz, verbose=False):
        feet_y = int(math.floor(cy))
        found = []
        for label, (sdx, sdz) in (("L", (-dz, dx)), ("R", (dz, -dx))):
            for dy in [0, 1]:
                b = self._block_at(cx+sdx, feet_y+dy, cz+sdz)
                name = self._block_name(b)
                if verbose: self.log(f"  [{label} dy={dy}] {name}" + (" *** РУДА" if name in ORES else ""))
                if self._is_ore(b): found.append((b, cx+sdx, feet_y+dy, cz+sdz))
        return found

    def _scan_cmd(self):
        cx, cy, cz = self._get_pos()
        dx, dz = self._get_forward_dir()
        ores = self._scan_sides(cx, cy, cz, dx, dz, verbose=True)
        self.bot.chat(f"{self.username}: руд по бокам: {len(ores)}" if ores else f"{self.username}: руд нет.")

    # ── Mine ──────────────────────────────────────────────────────────────────

    def _mine_stop(self):
        if self.mining["active"]:
            self.mining["active"] = False
            with _JS_LOCK:
                self.bot.setControlState("forward", False)
            try:
                with _JS_LOCK:
                    self.bot.stopDigging()
            except: pass
            self.bot.chat(f"{self.username}: останавливаю...")
        else:
            self.bot.chat(f"{self.username}: не копаю.")

    def _mine_tunnel(self, steps):
        self.mining["active"] = True
        dx, dz = self._get_forward_dir()
        self.bot.chat(f"{self.username}: копаю {steps} блоков!")
        for step in range(steps):
            if not self.mining["active"]: break
            cx, cy, cz = self._get_pos()
            feet_y = int(math.floor(cy))
            with _JS_LOCK:
                try: self.bot.entity.yaw = math.atan2(-dx, -dz)
                except: pass
            for b, bx, by, bz in self._scan_sides(cx, cy, cz, dx, dz):
                if not self.mining["active"]: break
                self._dig_vein(bx, by, bz, set(), [0])
            if not self.mining["active"]: break
            fx, fz = cx+dx, cz+dz
            for y in [feet_y+1, feet_y]:
                b = self._block_at(fx, y, fz)
                if self._is_solid(b): self._dig_sync(b)
            sx, _, sz = self._get_pos()
            with _JS_LOCK:
                self.bot.setControlState("forward", True)
            t = time.time() + 3.0
            while time.time() < t:
                cx2, _, cz2 = self._get_pos()
                if (cx2-sx)*dx + (cz2-sz)*dz >= 0.8: break
                time.sleep(0.1)
            with _JS_LOCK:
                self.bot.setControlState("forward", False)
            time.sleep(0.3)
            self._collect_nearby()
        self.mining["active"] = False
        with _JS_LOCK:
            self.bot.setControlState("forward", False)
        self.bot.chat(f"{self.username}: готово!")

    # ── Goto ──────────────────────────────────────────────────────────────────

    def _goto_cmd(self, cmd: str):
        parts = cmd.split()
        try:
            if len(parts) == 3:
                tx, tz = int(parts[1]), int(parts[2])
                goal = GoalXZ(tx, tz)
                label = f"X={tx} Z={tz}"
            elif len(parts) == 4:
                tx, ty, tz = int(parts[1]), int(parts[2]), int(parts[3])
                goal = GoalBlock(tx, ty, tz)
                label = f"X={tx} Y={ty} Z={tz}"
            else:
                self.bot.chat(f"{self.username}: goto <x> <z>  или  goto <x> <y> <z>")
                return
        except ValueError:
            self.bot.chat(f"{self.username}: координаты — целые числа.")
            return

        self.bot.chat(f"{self.username}: иду к {label}...")
        done = threading.Event()

        from javascript import Once as JOnce

        def on_reached(this, *a):
            self.bot.chat(f"{self.username}: добрался до {label}!")
            done.set()

        JOnce(self.bot, "goal_reached")(on_reached)

        try:
            with _JS_LOCK:
                self.bot.pathfinder.setGoal(goal)
        except Exception as e:
            self.bot.chat(f"{self.username}: не могу построить путь.")
            self.log(f"goto ошибка: {e}")
            return

        if not done.wait(timeout=300):
            self.bot.chat(f"{self.username}: время вышло.")
            try:
                with _JS_LOCK:
                    self.bot.pathfinder.stop()
            except: pass


# ─── Запуск ───────────────────────────────────────────────────────────────────

active_bots = []
for cfg in BOTS:
    time.sleep(1.5)   # небольшая пауза между подключениями
    active_bots.append(MinecraftBot(cfg))

print(f"\n{'='*50}")
print(f"Запущено ботов: {len(active_bots)}")
print(f"Команды: hello | <имя>: goto x z | all: goto x z | <имя>: mine N | <имя>: pos | <имя>: guard on/off")
print(f"{'='*50}\n")

try:
    while True:
        time.sleep(1)
except KeyboardInterrupt:
    print("Остановка...")
    for b in active_bots:
        try:
            b.bot.setControlState("forward", False)
            b.bot.stopDigging()
        except:
            pass
