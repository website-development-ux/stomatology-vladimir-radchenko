import os, sqlite3, hmac, hashlib, secrets, time, re, json, urllib.request, urllib.error
from pathlib import Path
from typing import Optional
from fastapi import FastAPI, HTTPException, Request, Response, Depends
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")
DB_PATH = Path(os.getenv("DATABASE_PATH", str(BASE / "clinic.db")))
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
AI_PROVIDER = os.getenv("AI_PROVIDER", "deepseek").strip().lower()
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").strip().rstrip("/")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-flash").strip()
SESSION_SECRET = os.getenv("SESSION_SECRET", "")
if len(SESSION_SECRET) < 32:
    raise RuntimeError("SESSION_SECRET должен содержать минимум 32 символа. Запустите run.bat ещё раз или заполните .env.")

def ai_is_configured():
    if AI_PROVIDER == "deepseek":
        return bool(DEEPSEEK_API_KEY)
    if AI_PROVIDER == "openai":
        return bool(OPENAI_API_KEY)
    return False

def ask_ai(system_prompt: str, user_message: str) -> str:
    """Общий серверный запрос к выбранному ИИ-провайдеру."""
    if AI_PROVIDER == "deepseek":
        api_key = DEEPSEEK_API_KEY
        endpoint = f"{DEEPSEEK_BASE_URL}/chat/completions"
        model = DEEPSEEK_MODEL
        provider_name = "DeepSeek"
    elif AI_PROVIDER == "openai":
        api_key = OPENAI_API_KEY
        endpoint = "https://api.openai.com/v1/chat/completions"
        model = "gpt-4.1-mini"
        provider_name = "OpenAI"
    else:
        raise HTTPException(503, "Неизвестный AI_PROVIDER. Укажите deepseek или openai в .env.")

    if not api_key:
        raise HTTPException(503, f"Не найден API-ключ {provider_name}. Проверьте .env и перезапустите сервер.")

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message}
        ],
        "temperature": 0.3,
        "max_tokens": 350
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as response:
            result = json.loads(response.read().decode("utf-8"))
        return result["choices"][0]["message"]["content"].strip()
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise HTTPException(502, f"{provider_name} не принял API-ключ. Проверьте ключ и доступ к API.")
        if exc.code == 429:
            raise HTTPException(503, f"{provider_name}: лимит или баланс API недоступен.")
        raise HTTPException(502, f"{provider_name} временно вернул ошибку (HTTP {exc.code}).")
    except (urllib.error.URLError, TimeoutError):
        raise HTTPException(502, f"Не удалось подключиться к {provider_name}. Проверьте интернет.")
    except (KeyError, IndexError, ValueError, TypeError):
        raise HTTPException(502, f"{provider_name} вернул некорректный ответ.")

app = FastAPI(title="Стоматология — API")
app.mount("/assets", StaticFiles(directory=str(BASE / "assets")), name="assets")
SESSIONS = {}
PUBLIC_CHAT_HITS = {}
SESSION_TTL = 12 * 60 * 60

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def immediate_db():
    """Open a write transaction early to avoid concurrent double bookings."""
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    return conn

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS slots(
          id INTEGER PRIMARY KEY AUTOINCREMENT, date TEXT NOT NULL, time TEXT NOT NULL,
          note TEXT DEFAULT '', UNIQUE(date,time)
        );
        CREATE TABLE IF NOT EXISTS bookings(
          id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, phone TEXT NOT NULL,
          service TEXT NOT NULL, date TEXT NOT NULL, time TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'Новая', created_at INTEGER NOT NULL,
          slot_reserved INTEGER NOT NULL DEFAULT 0, slot_note TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """)
        defaults = {
          "bot_enabled":"false", "only_free":"true", "ask_confirm":"true",
          "owner_number":"+7 905 461-95-75",
          "welcome":"Здравствуйте! Вы обратились в Цифровую Стоматологию Владимира Радченко. Помогу подобрать удобное время для записи. Подскажите, пожалуйста, как к вам обращаться?",
          "confirm":"Спасибо! Ваша запись предварительно подтверждена. Если планы изменятся, пожалуйста, сообщите нам."
        }
        # Safe, backward-compatible migrations for databases created by older versions.
        cols = {row["name"] for row in c.execute("PRAGMA table_info(bookings)").fetchall()}
        if "slot_reserved" not in cols:
            c.execute("ALTER TABLE bookings ADD COLUMN slot_reserved INTEGER NOT NULL DEFAULT 0")
        if "slot_note" not in cols:
            c.execute("ALTER TABLE bookings ADD COLUMN slot_note TEXT NOT NULL DEFAULT ''")
        for k,v in defaults.items():
            c.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)",(k,v))
        # Prevent two active bookings for the same date/time.
        c.execute("""CREATE UNIQUE INDEX IF NOT EXISTS uq_active_booking_slot
                     ON bookings(date,time) WHERE status != 'Отменена'""")
init_db()

def sign(token):
    return hmac.new(SESSION_SECRET.encode(), token.encode(), hashlib.sha256).hexdigest()

def auth(request: Request):
    raw = request.cookies.get("clinic_session","")
    if "." not in raw: raise HTTPException(401,"Требуется вход")
    token, sig = raw.rsplit(".",1)
    if not hmac.compare_digest(sign(token),sig): raise HTTPException(401,"Сессия недействительна")
    expiry = SESSIONS.get(token)
    if not expiry or expiry < time.time():
        SESSIONS.pop(token,None)
        raise HTTPException(401,"Сессия истекла")
    return True

class LoginBody(BaseModel):
    password: str
class SlotBody(BaseModel):
    date: str
    time: str
    note: str = ""
class BookingBody(BaseModel):
    name: str = Field(min_length=2,max_length=100)
    phone: str = Field(min_length=5,max_length=40)
    service: str = Field(min_length=2,max_length=120)
    date: str
    time: str
class StatusBody(BaseModel):
    status: str
class AssistantChatBody(BaseModel):
    message: str = Field(min_length=1, max_length=2000)

class SettingsBody(BaseModel):
    enabled: bool = False
    onlyFree: bool = True
    askConfirm: bool = True
    ownerNumber: str = "+7 905 461-95-75"
    welcome: str = ""
    confirm: str = ""

def valid_slot(date,time_text):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",date or "") or not re.fullmatch(r"\d{2}:\d{2}",time_text or ""):
        raise HTTPException(400,"Проверьте дату и время")
    from datetime import date as D
    try: d=D.fromisoformat(date)
    except ValueError: raise HTTPException(400,"Некорректная дата")
    if d.weekday()==6: raise HTTPException(400,"Воскресенье — выходной день")
    from datetime import datetime, time as T
    try:
        parsed_time = datetime.strptime(time_text, "%H:%M").time()
    except ValueError:
        raise HTTPException(400,"Некорректное время")
    if parsed_time.minute not in (0, 30) or not (T(9, 0) <= parsed_time <= T(19, 30)):
        raise HTTPException(400,"Выберите время с шагом 30 минут в пределах 09:00–19:30")
    if d < D.today():
        raise HTTPException(400,"Нельзя выбрать дату в прошлом")
    return True

@app.get("/")
def home(): return FileResponse(BASE/"index.html")
@app.get("/admin")
@app.get("/admin.html")
def admin_page(): return FileResponse(BASE/"admin.html")

@app.post("/api/login")
def login(body: LoginBody, response: Response):
    if not hmac.compare_digest(body.password, ADMIN_PASSWORD):
        raise HTTPException(401,"Неверный пароль")
    token=secrets.token_urlsafe(32)
    SESSIONS[token]=time.time()+SESSION_TTL
    response.set_cookie("clinic_session",token+"."+sign(token),httponly=True,samesite="strict",secure=False,max_age=SESSION_TTL,path="/")
    return {"ok":True}

@app.post("/api/logout", dependencies=[Depends(auth)])
def logout(request: Request, response: Response):
    raw=request.cookies.get("clinic_session","")
    token=raw.rsplit(".",1)[0] if "." in raw else ""
    SESSIONS.pop(token,None)
    response.delete_cookie("clinic_session",path="/")
    return {"ok":True}

@app.get("/api/me")
def me(request: Request):
    try: auth(request); return {"authenticated":True}
    except HTTPException: return {"authenticated":False}

@app.get("/api/dashboard", dependencies=[Depends(auth)])
def dashboard():
    with db() as c:
        slots=c.execute("SELECT COUNT(*) n FROM slots WHERE date>=date('now','localtime')").fetchone()["n"]
        bookings=c.execute("SELECT COUNT(*) n FROM bookings").fetchone()["n"]
        nextb=c.execute("SELECT * FROM bookings WHERE status!='Отменена' AND date>=date('now','localtime') ORDER BY date,time LIMIT 1").fetchone()
        bot=c.execute("SELECT value FROM settings WHERE key='bot_enabled'").fetchone()["value"]
        return {"slots":slots,"bookings":bookings,"botEnabled":bot=="true","next":dict(nextb) if nextb else None}

@app.get("/api/slots", dependencies=[Depends(auth)])
def get_slots():
    with db() as c: return [dict(x) for x in c.execute("SELECT * FROM slots ORDER BY date,time").fetchall()]

@app.post("/api/slots", dependencies=[Depends(auth)])
def add_slot(body: SlotBody):
    valid_slot(body.date,body.time)
    with db() as c:
        try:
            cur=c.execute("INSERT INTO slots(date,time,note) VALUES(?,?,?)",(body.date,body.time,body.note[:250]))
        except sqlite3.IntegrityError: raise HTTPException(409,"Такой интервал уже добавлен")
        return {"id":cur.lastrowid,"date":body.date,"time":body.time,"note":body.note}

@app.delete("/api/slots/{slot_id}", dependencies=[Depends(auth)])
def delete_slot(slot_id:int):
    with immediate_db() as c:
        slot = c.execute("SELECT date,time FROM slots WHERE id=?",(slot_id,)).fetchone()
        if not slot:
            raise HTTPException(404,"Интервал не найден")
        booked = c.execute(
            "SELECT 1 FROM bookings WHERE date=? AND time=? AND status!='Отменена' LIMIT 1",
            (slot["date"],slot["time"])
        ).fetchone()
        if booked:
            raise HTTPException(409,"Нельзя удалить интервал: на это время уже есть запись")
        c.execute("DELETE FROM slots WHERE id=?",(slot_id,))
    return {"ok":True}

@app.get("/api/bookings", dependencies=[Depends(auth)])
def get_bookings():
    with db() as c: return [dict(x) for x in c.execute("SELECT * FROM bookings ORDER BY date DESC,time DESC").fetchall()]

@app.post("/api/bookings", dependencies=[Depends(auth)])
def add_booking(body: BookingBody):
    valid_slot(body.date,body.time)
    with immediate_db() as c:
        occupied = c.execute(
            "SELECT 1 FROM bookings WHERE date=? AND time=? AND status!='Отменена' LIMIT 1",
            (body.date,body.time)
        ).fetchone()
        if occupied:
            raise HTTPException(409,"Это время уже занято другой записью")
        slot = c.execute(
            "SELECT id,note FROM slots WHERE date=? AND time=? LIMIT 1",
            (body.date,body.time)
        ).fetchone()
        cur=c.execute(
            """INSERT INTO bookings(name,phone,service,date,time,status,created_at,slot_reserved,slot_note)
               VALUES(?,?,?,?,?,'Новая',?,?,?)""",
            (body.name.strip(),body.phone.strip(),body.service.strip(),body.date,body.time,
             int(time.time()),1 if slot else 0,slot["note"] if slot else "")
        )
        if slot:
            c.execute("DELETE FROM slots WHERE id=?",(slot["id"],))
        return {"id":cur.lastrowid,"name":body.name.strip(),"phone":body.phone.strip(),
                "service":body.service.strip(),"date":body.date,"time":body.time,"status":"Новая"}

@app.patch("/api/bookings/{booking_id}/status", dependencies=[Depends(auth)])
def update_booking(booking_id:int, body:StatusBody):
    allowed={"Новая","Подтверждена","Завершена","Отменена"}
    if body.status not in allowed: raise HTTPException(400,"Недопустимый статус")
    with immediate_db() as c:
        booking=c.execute("SELECT * FROM bookings WHERE id=?",(booking_id,)).fetchone()
        if not booking:
            raise HTTPException(404,"Запись не найдена")
        if body.status != "Отменена":
            other=c.execute(
                "SELECT 1 FROM bookings WHERE date=? AND time=? AND status!='Отменена' AND id!=? LIMIT 1",
                (booking["date"],booking["time"],booking_id)
            ).fetchone()
            if other:
                raise HTTPException(409,"Это время уже занято другой записью")
        c.execute("UPDATE bookings SET status=? WHERE id=?",(body.status,booking_id))
        if body.status == "Отменена" and booking["slot_reserved"]:
            c.execute(
                "INSERT OR IGNORE INTO slots(date,time,note) VALUES(?,?,?)",
                (booking["date"],booking["time"],booking["slot_note"])
            )
        elif booking["status"] == "Отменена" and body.status != "Отменена" and booking["slot_reserved"]:
            c.execute("DELETE FROM slots WHERE date=? AND time=?",(booking["date"],booking["time"]))
    return {"ok":True}

@app.delete("/api/bookings/{booking_id}", dependencies=[Depends(auth)])
def delete_booking(booking_id:int):
    with immediate_db() as c:
        booking=c.execute("SELECT * FROM bookings WHERE id=?",(booking_id,)).fetchone()
        if not booking:
            raise HTTPException(404,"Запись не найдена")
        if booking["slot_reserved"] and booking["status"] != "Отменена":
            c.execute(
                "INSERT OR IGNORE INTO slots(date,time,note) VALUES(?,?,?)",
                (booking["date"],booking["time"],booking["slot_note"])
            )
        c.execute("DELETE FROM bookings WHERE id=?",(booking_id,))
    return {"ok":True}


@app.post("/api/assistant/chat", dependencies=[Depends(auth)])
def assistant_chat(body: AssistantChatBody):
    if not ai_is_configured():
        raise HTTPException(503, "Не найден API-ключ выбранного ИИ в файле .env. Добавьте его и перезапустите сервер.")
    prompt = (
        "Ты — виртуальный администратор Цифровой Стоматологии Владимира Радченко в Пятигорске. "
        "Отвечай по-русски, вежливо, кратко и понятно. Телефон клиники: +7 (996) 417-76-84. "
        "Адрес: Пятигорск, ул. Розы Люксембург, 72. График: понедельник–суббота 09:00–20:00, "
        "воскресенье выходной. Основные услуги: чистка, удаление и лечение зубов. "
        "Не ставь диагнозы, не назначай лекарства, не оценивай снимки и не давай персональных медицинских рекомендаций. "
        "При боли, отёке, травме или других симптомах предложи связаться с клиникой и обратиться к стоматологу. "
        "Не выдумывай цены, свободные интервалы, факты о врачах и подтверждения записи. "
        "Сейчас это тестовый чат администратора: не утверждай, что запись создана или сообщение отправлено. "
        "Не запрашивай паспортные данные и лишнюю медицинскую информацию."
    )
    return {"reply": ask_ai(prompt, body.message.strip())}

@app.post("/api/public/assistant/chat")
def public_assistant_chat(body: AssistantChatBody, request: Request):
    """Public website chat. Keep rate-limited and do not accept patient records."""
    if not ai_is_configured():
        raise HTTPException(503, "ИИ временно недоступен. Проверьте API-ключ в настройках сервера.")
    now = time.time()
    ip = request.client.host if request.client else "unknown"
    hits = [t for t in PUBLIC_CHAT_HITS.get(ip, []) if now - t < 60]
    if len(hits) >= 8:
        raise HTTPException(429, "Слишком много сообщений. Подождите минуту и попробуйте снова.")
    hits.append(now)
    PUBLIC_CHAT_HITS[ip] = hits
    with db() as c:
        enabled = c.execute("SELECT value FROM settings WHERE key='bot_enabled'").fetchone()
    if not enabled or enabled["value"] != "true":
        raise HTTPException(503, "ИИ-помощник сейчас отключён. Позвоните в клинику: +7 (996) 417-76-84.")
    prompt = (
        "Ты — виртуальный администратор Цифровой Стоматологии Владимира Радченко в Пятигорске. "
        "Отвечай по-русски, вежливо, кратко и понятно. Телефон клиники: +7 (996) 417-76-84. "
        "Адрес: Пятигорск, ул. Розы Люксембург, 72. График: понедельник–суббота 09:00–20:00, воскресенье выходной. "
        "Услуги: чистка, удаление и лечение зубов. Не ставь диагнозы, не назначай лекарства, "
        "не оценивай снимки и не давай персональных медицинских рекомендаций. При симптомах предложи обратиться к стоматологу. "
        "Не выдумывай цены, свободные интервалы или подтверждения записи. Этот чат пока только информационный: "
        "не утверждай, что запись создана. Не запрашивай паспортные данные, адрес, телефон или подробную медицинскую историю."
    )
    return {"reply": ask_ai(prompt, body.message.strip())}

@app.get("/api/settings", dependencies=[Depends(auth)])
def get_settings():
    with db() as c: d={x["key"]:x["value"] for x in c.execute("SELECT * FROM settings")}
    return {"enabled":d.get("bot_enabled")=="true","onlyFree":d.get("only_free")=="true",
      "askConfirm":d.get("ask_confirm")=="true","ownerNumber":d.get("owner_number","+7 905 461-95-75"),
      "welcome":d.get("welcome",""),"confirm":d.get("confirm","")}

@app.put("/api/settings", dependencies=[Depends(auth)])
def put_settings(body:SettingsBody):
    vals={"bot_enabled":str(body.enabled).lower(),"only_free":str(body.onlyFree).lower(),
      "ask_confirm":str(body.askConfirm).lower(),"owner_number":body.ownerNumber[:40],
      "welcome":body.welcome[:2000],"confirm":body.confirm[:2000]}
    with db() as c:
        for k,v in vals.items(): c.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(k,v))
    return {"ok":True}
