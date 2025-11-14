import logging
import sqlite3
import os
import json
from dataclasses import dataclass
from datetime import datetime, time
from typing import Tuple, Optional, Dict, List

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from openai import OpenAI

# ==== CONFIG ============================================================
# BOT TOKEN của bạn (đã điền)
BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    print("CRITICAL: BOT_TOKEN not found in environment variables. Bot stopping.")
    exit()
DB_PATH = "casino_bot.db"

# Điểm tin nhắn / daily / quiz
MIN_MSG_LEN = 14
MSG_POINTS = 1
MAX_MSG_POINTS_PER_DAY = 10
DAILY_BONUS_POINTS = 10
QUIZ_POINTS = 5

# ID group dùng để gửi quiz
QUIZ_CHAT_ID = -1003243802255  # group ID bạn gửi ở trên

# Khung giờ gửi quiz (theo giờ máy chạy code)
# Để tắt tự động: để list rỗng []
QUIZ_TIMES: List[time] = []      # ví dụ bật lại: [time(hour=20, minute=0)]

# ID admin được phép chỉnh shop (user_id)
# TODO: lấy user_id bằng lệnh /myid rồi thay 111111111 bằng ID của bạn
ADMIN_IDS = {7185527191}

# ==== LOGGING ===========================================================
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
    handlers=[
        logging.FileHandler("casino_bot.log"),  # Log to a file
        logging.StreamHandler()                # Also log to the console
    ]
)
logger = logging.getLogger(__name__)

# ==== OPENAI CLIENT =====================================================
# Cách 1 (khuyên dùng): set biến môi trường OPENAI_API_KEY.
#   PowerShell:   setx OPENAI_API_KEY "sk-proj-...."
# Cách 2: Ghi trực tiếp API key vào đây (kém an toàn hơn):
#   OPENAI_API_KEY = "sk-proj-...."
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")

client: Optional[OpenAI] = None
if OPENAI_API_KEY:
    client = OpenAI(api_key=OPENAI_API_KEY)
else:
    logger.warning("OPENAI_API_KEY chưa được set, quiz sẽ dùng câu hỏi fallback đơn giản.")

# ==== DB HELPERS ========================================================

def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            points INTEGER DEFAULT 0,
            last_daily TEXT,
            msg_points_date TEXT,
            msg_points_count INTEGER DEFAULT 0
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS rewards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            cost_points INTEGER NOT NULL,
            description TEXT
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            change INTEGER NOT NULL,
            reason TEXT,
            created_at TEXT NOT NULL
        )
        """
    )

    # seed shop nếu đang trống
    cur.execute("SELECT COUNT(*) FROM rewards")
    count = cur.fetchone()[0]
    if count == 0:
        sample_rewards = [
            ("20 FS de 100 ARS", 300, "Requisito de apuesta x20"),
            ("100 FS de 200 ARS", 500, "Requisito de apuesta x20"),
            ("Bonificación misteriosa", 1000, "Habla con el admin para reclamar"),
        ]
        cur.executemany(
            "INSERT INTO rewards(name, cost_points, description) VALUES (?,?,?)",
            sample_rewards,
        )

    conn.commit()
    conn.close()


def get_today_str() -> str:
    return datetime.utcnow().strftime("%Y-%m-%d")


def ensure_user(user_id: int, username: Optional[str], first_name: Optional[str]):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT user_id FROM users WHERE user_id = ?", (user_id,))
    if cur.fetchone() is None:
        cur.execute(
            """
            INSERT INTO users(user_id, username, first_name, points)
            VALUES (?, ?, ?, 0)
            """,
            (user_id, username, first_name),
        )
        conn.commit()
    conn.close()


def get_user_points_and_activity(user_id: int) -> Tuple[int, int, int]:
    """Trả về (points, msg_points_today, remaining_today)"""
    today = get_today_str()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        SELECT points, msg_points_date, msg_points_count
        FROM users WHERE user_id = ?
        """,
        (user_id,),
    )
    row = cur.fetchone()
    if row is None:
        conn.close()
        return 0, 0, MAX_MSG_POINTS_PER_DAY

    points = row["points"] or 0
    msg_date = row["msg_points_date"]
    msg_count = row["msg_points_count"] or 0

    if msg_date != today:
        msg_count_today = 0
    else:
        msg_count_today = msg_count

    remaining = max(0, MAX_MSG_POINTS_PER_DAY - msg_count_today)
    conn.close()
    return points, msg_count_today, remaining


def add_points(user_id: int, amount: int, reason: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET points = COALESCE(points,0) + ? WHERE user_id = ?",
        (amount, user_id),
    )
    cur.execute(
        "INSERT INTO transactions(user_id, change, reason, created_at) VALUES (?,?,?,?)",
        (user_id, amount, reason, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()


def can_give_msg_points(user_id: int) -> bool:
    today = get_today_str()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT msg_points_date, msg_points_count FROM users WHERE user_id = ?",
        (user_id,),
    )
    row = cur.fetchone()
    if row is None:
        conn.close()
        return True

    date = row["msg_points_date"]
    count = row["msg_points_count"] or 0

    if date != today:
        result = True
    else:
        result = count < MAX_MSG_POINTS_PER_DAY

    conn.close()
    return result


def register_msg_point(user_id: int):
    today = get_today_str()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE users
        SET msg_points_date = ?,
            msg_points_count = CASE
                WHEN msg_points_date = ? THEN COALESCE(msg_points_count,0) + 1
                ELSE 1
            END
        WHERE user_id = ?
        """,
        (today, today, user_id),
    )
    conn.commit()
    conn.close()


def has_taken_daily(user_id: int) -> bool:
    today = get_today_str()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT last_daily FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    if row is None:
        return False
    last_daily = row["last_daily"]
    return last_daily == today


def mark_daily(user_id: int):
    today = get_today_str()
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "UPDATE users SET last_daily = ? WHERE user_id = ?",
        (today, user_id),
    )
    conn.commit()
    conn.close()


def get_rewards() -> List[sqlite3.Row]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "SELECT id, name, cost_points, description FROM rewards ORDER BY cost_points ASC"
    )
    rows = cur.fetchall()
    conn.close()
    return rows


def add_reward(name: str, cost_points: int, description: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO rewards(name, cost_points, description) VALUES (?,?,?)",
        (name, cost_points, description),
    )
    conn.commit()
    conn.close()


def delete_reward(reward_id: int) -> bool:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("DELETE FROM rewards WHERE id = ?", (reward_id,))
    deleted = cur.rowcount > 0
    conn.commit()
    conn.close()
    return deleted


def try_redeem(user_id: int, reward_id: int) -> Tuple[bool, str]:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT points FROM users WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    if row is None:
        conn.close()
        return False, "No tienes puntos suficientes todavía."
    points = row["points"] or 0

    cur.execute(
        "SELECT id, name, cost_points, description FROM rewards WHERE id = ?",
        (reward_id,),
    )
    reward = cur.fetchone()
    if reward is None:
        conn.close()
        return False, "Ese premio no existe."

    cost = reward["cost_points"]
    if points < cost:
        conn.close()
        return False, f"Te faltan puntos. Necesitas {cost} puntos y solo tienes {points}."

    cur.execute(
        "UPDATE users SET points = points - ? WHERE user_id = ?",
        (cost, user_id),
    )
    cur.execute(
        "INSERT INTO transactions(user_id, change, reason, created_at) VALUES (?,?,?,?)",
        (
            user_id,
            -cost,
            f"Canje de premio {reward['name']}",
            datetime.utcnow().isoformat(),
        ),
    )
    conn.commit()
    conn.close()
    return True, (
        f"✅ Canje realizado por {reward['name']}.\n"
        "Un admin se pondrá en contacto contigo para entregar el premio."
    )

# ==== QUIZ STATE ========================================================

@dataclass
class QuizState:
    chat_id: int
    message_id: int
    question: str
    options: List[str]
    correct_index: int
    winner_user_id: Optional[int] = None


# key = message_id của quiz
ACTIVE_QUIZZES: Dict[int, QuizState] = {}


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


def generate_ai_quiz() -> QuizState:
    """
    Gọi OpenAI tạo 1 câu hỏi quiz (4 đáp án) dạng JSON.
    Nếu lỗi / không có API key thì dùng câu hỏi fallback.
    """
    question = "¿Qué selección ganó la Copa Mundial de la FIFA 2022?"
    options = ["Argentina", "Brasil", "Francia", "Alemania"]
    correct_index = 0  # Argentina

    if client is None:
        return QuizState(
            chat_id=0,
            message_id=0,
            question=question,
            options=options,
            correct_index=correct_index,
        )

    try:
        prompt = (
            "Genera una sola pregunta de trivia sobre fútbol o cultura general sencilla "
            "para un grupo de Telegram. Responde SOLO con un JSON válido con esta forma exacta:\n"
            '{ "question": "texto de la pregunta", '
            '"options": ["opcion A", "opcion B", "opcion C", "opcion D"], '
            '"correct_index": 0 }\n'
            "Usa español neutro y mantén la pregunta amigable. No agregues texto fuera del JSON."
        )
        completion = client.chat.completions.create(
            model="gpt-4o-mini",
            messages=[{"role": "user", "content": prompt}],
            temperature=0.7,
        )
        text = completion.choices[0].message.content
        data = json.loads(text)
        question = data.get("question", question)
        options = data.get("options", options)
        correct_index = int(data.get("correct_index", correct_index))
        if not (0 <= correct_index < len(options)):
            correct_index = 0
    except Exception as e:
        logger.warning("Lỗi gọi OpenAI, dùng quiz fallback. Error: %s", e)

    return QuizState(
        chat_id=0,
        message_id=0,
        question=question,
        options=options,
        correct_index=correct_index,
    )

# ==== HANDLERS CƠ BẢN ===================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ensure_user(user.id, user.username, user.first_name)

    text = (
        "🎰 Bienvenido al Casino Bot de Puntos\n\n"
        "Gana puntos participando en el chat del grupo và cámbialos por premios.\n\n"
        "Comandos disponibles:\n"
        "• /balance – ver tus puntos\n"
        "• /daily – reclamar bonus diario\n"
        "• /shop – ver tienda de premios\n"
        "• /redeem – canjear premios\n"
        "• /myid – ver tu ID\n"
        "• /mychatid – ver ID del chat (en grupos)\n"
        "• /quiznow – lanzar un quiz manual (solo admin)\n\n"
        "Solo los mensajes útiles (14+ caracteres) cuentan puntos y hay límite por día."
    )
    await update.message.reply_text(text)


async def balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ensure_user(user.id, user.username, user.first_name)

    points, used_today, remaining = get_user_points_and_activity(user.id)
    text = (
        f"💰 Tu saldo: {points} puntos\n\n"
        "Actividad de hoy:\n"
        f"• Mensajes que ya dieron puntos: {used_today}/{MAX_MSG_POINTS_PER_DAY}\n"
        f"• Mensajes que aún pueden dar puntos: {remaining}\n\n"
        "Sigue participando en el chat para ganar más puntos."
    )
    await update.message.reply_text(text)


async def daily(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ensure_user(user.id, user.username, user.first_name)

    if has_taken_daily(user.id):
        await update.message.reply_text(
            "Ya has reclamado tu bonus diario hoy. Vuelve mañana 🕒"
        )
        return

    add_points(user.id, DAILY_BONUS_POINTS, "Bonus diario")
    mark_daily(user.id)

    await update.message.reply_text(
        f"✅ Has recibido tu bonus diario de {DAILY_BONUS_POINTS} puntos."
    )


async def shop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ensure_user(user.id, user.username, user.first_name)

    rewards = get_rewards()
    if not rewards:
        await update.message.reply_text("La tienda aún no tiene premios configurados.")
        return

    lines = ["🎁 TIENDA DE PREMIOS\n"]
    for r in rewards:
        lines.append(
            f"ID {r['id']}: {r['name']}\n"
            f"   Precio: {r['cost_points']} puntos\n"
            f"   {r['description'] or ''}\n"
        )
    lines.append("\nPara canjear usa: /redeem ID_PREMIO (ejemplo /redeem 1)")
    text = "\n".join(lines)
    await update.message.reply_text(text)


async def redeem(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    ensure_user(user.id, user.username, user.first_name)

    if not context.args:
        await update.message.reply_text("Uso: /redeem ID_PREMIO (ejemplo: /redeem 1)")
        return

    try:
        reward_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("ID de premio inválido.")
        return

    ok, msg = try_redeem(user.id, reward_id)
    await update.message.reply_text(msg)


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    await update.message.reply_text(f"Tu user_id: {user.id}")


async def mychatid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    await update.message.reply_text(f"Chat id: {chat.id}")

# ==== SHOP ADMIN COMMANDS ===============================================

async def addreward_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Solo los admins pueden modificar la tienda.")
        return

    if not context.args:
        await update.message.reply_text(
            "Uso: /addreward Nombre del premio | costo | descripción\n"
            "Ejemplo:\n"
            "/addreward 50 FS de 100 ARS | 400 | Rollover x25"
        )
        return

    raw = " ".join(context.args)
    parts = [p.strip() for p in raw.split("|")]
    if len(parts) < 2:
        await update.message.reply_text(
            "Formato incorrecto. Usa: nombre | costo | descripción"
        )
        return

    name = parts[0]
    try:
        cost = int(parts[1])
    except ValueError:
        await update.message.reply_text("Costo inválido, debe ser un número entero.")
        return

    description = parts[2] if len(parts) > 2 else ""
    add_reward(name, cost, description)
    await update.message.reply_text(
        f"✅ Premio agregado:\n{name} ({cost} puntos)\n{description}"
    )


async def delreward_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Solo los admins pueden modificar la tienda.")
        return

    if not context.args:
        await update.message.reply_text("Uso: /delreward ID_PREMIO")
        return

    try:
        reward_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("ID inválido.")
        return

    deleted = delete_reward(reward_id)
    if deleted:
        await update.message.reply_text(f"✅ Premio ID {reward_id} eliminado.")
    else:
        await update.message.reply_text("No se encontró ese premio.")

# ==== ĐIỂM TIN NHẮN TRONG GROUP ========================================

async def handle_group_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user

    if user is None or message.from_user.is_bot:
        return

    text = message.text or ""
    if len(text.strip()) < MIN_MSG_LEN:
        return

    ensure_user(user.id, user.username, user.first_name)

    if not can_give_msg_points(user.id):
        return

    add_points(user.id, MSG_POINTS, "Mensaje en grupo")
    register_msg_point(user.id)

    try:
        await message.reply_text(f"+{MSG_POINTS} punto para {user.first_name} 🎉")
    except Exception as e:
        logger.warning("No se pudo responder al mensaje: %s", e)

async def unknown(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text("Comando no reconocido.")

# ==== QUIZ HANDLERS =====================================================

def build_quiz_text(q: QuizState) -> str:
    letters = ["A", "B", "C", "D"]
    lines = [f"❓ Pregunta rápida:\n{q.question}\n"]
    for i, opt in enumerate(q.options):
        if i >= len(letters):
            break
        lines.append(f"{letters[i]}) {opt}")
    lines.append("\nToca un botón para responder. ¡Solo el primero en acertar gana puntos!")
    return "\n".join(lines)


def build_quiz_keyboard(q: QuizState) -> InlineKeyboardMarkup:
    letters = ["A", "B", "C", "D"]
    buttons = []
    for i, _ in enumerate(q.options):
        if i >= len(letters):
            break
        buttons.append(
            InlineKeyboardButton(
                letters[i],
                callback_data=f"quiz|{i}",
            )
        )
    keyboard = InlineKeyboardMarkup.from_row(buttons)
    return keyboard


async def send_scheduled_quiz(context: ContextTypes.DEFAULT_TYPE):
    if QUIZ_CHAT_ID is None:
        logger.warning("QUIZ_CHAT_ID chưa config, không gửi quiz.")
        return

    quiz = generate_ai_quiz()
    quiz.chat_id = QUIZ_CHAT_ID

    text = build_quiz_text(quiz)
    keyboard = build_quiz_keyboard(quiz)

    try:
        msg = await context.bot.send_message(
            chat_id=QUIZ_CHAT_ID,
            text=text,
            reply_markup=keyboard,
        )
    except Exception as e:
        logger.error("Lỗi gửi quiz tới group: %s", e)
        return

    quiz.message_id = msg.message_id
    ACTIVE_QUIZZES[msg.message_id] = quiz
    logger.info("Quiz sent to chat %s, message_id=%s", QUIZ_CHAT_ID, msg.message_id)


async def handle_quiz_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not query.data.startswith("quiz|"):
        return

    user = query.from_user
    await query.answer()

    try:
        chosen_index = int(query.data.split("|")[1])
    except Exception:
        return

    msg = query.message
    quiz = ACTIVE_QUIZZES.get(msg.message_id)
    if quiz is None:
        await query.answer("Este quiz ya terminó.", show_alert=True)
        return

    ensure_user(user.id, user.username, user.first_name)

    # đã có winner
    if quiz.winner_user_id is not None:
        await query.answer("Ya tenemos ganador 🏆", show_alert=True)
        return

    if chosen_index == quiz.correct_index:
        quiz.winner_user_id = user.id
        add_points(user.id, QUIZ_POINTS, "Respuesta correcta en quiz")
        winner_text = (
            build_quiz_text(quiz)
            + f"\n\n🏆 Ganador: {user.first_name} (+{QUIZ_POINTS} puntos)"
        )
        try:
            await query.edit_message_text(winner_text)
        except Exception as e:
            logger.warning("No se pudo editar mensaje de quiz: %s", e)
        await query.answer("¡Correcto! Has ganado puntos 🎉", show_alert=True)
    else:
        await query.answer("Respuesta incorrecta, intenta otra vez 😉", show_alert=True)

# lệnh /quiznow để bắn quiz ngay (chỉ admin)
async def quiznow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not is_admin(user.id):
        await update.message.reply_text("Solo los admins pueden lanzar un quiz manual.")
        return

    chat = update.effective_chat
    quiz = generate_ai_quiz()
    quiz.chat_id = chat.id

    text = build_quiz_text(quiz)
    keyboard = build_quiz_keyboard(quiz)

    msg = await context.bot.send_message(
        chat_id=chat.id,
        text=text,
        reply_markup=keyboard,
    )

    quiz.message_id = msg.message_id
    ACTIVE_QUIZZES[msg.message_id] = quiz

# ==== MAIN ==============================================================

def main():
    init_db()

    app = Application.builder().token(BOT_TOKEN).build()

    # Commands
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("balance", balance))
    app.add_handler(CommandHandler("shop", shop))
    app.add_handler(CommandHandler("daily", daily))
    app.add_handler(CommandHandler("redeem", redeem))
    app.add_handler(CommandHandler("myid", myid))
    app.add_handler(CommandHandler("mychatid", mychatid))
    app.add_handler(CommandHandler("addreward", addreward_cmd))
    app.add_handler(CommandHandler("delreward", delreward_cmd))
    app.add_handler(CommandHandler("quiznow", quiznow_cmd))

    # Tin nhắn trong group (tính điểm)
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND,
            handle_group_message,
        )
    )

    # Callback quiz
    app.add_handler(CallbackQueryHandler(handle_quiz_callback))

    # Unknown commands
    app.add_handler(MessageHandler(filters.COMMAND, unknown))

    # Schedule quiz theo QUIZ_TIMES (nếu bạn muốn bật hẹn giờ)
    for t in QUIZ_TIMES:
        app.job_queue.run_daily(send_scheduled_quiz, t)

    logger.info("Bot AI quiz đang chạy...")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
