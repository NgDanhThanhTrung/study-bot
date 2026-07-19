"""
study_bot/main.py
=================
Ứng dụng học từ vựng tích hợp FastAPI (Web Backend) + aiogram (Telegram Bot via Webhook)
Tối ưu hóa nghiêm ngặt cho server cấu hình cực thấp: 512MB RAM, 1 CPU Core.

Khởi chạy:
    uvicorn main:app --host 0.0.0.0 --port 8000 --workers 1
"""

import asyncio
import os
import io
import hashlib
import secrets
import logging
import gc
import time
from contextlib import asynccontextmanager
from typing import Optional

import docx
from bson import ObjectId
from fastapi import (
    FastAPI, Request, Response, HTTPException,
    Cookie, Depends, APIRouter,
)
from fastapi import Path as FPath
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, EmailStr

from aiogram import Bot, Dispatcher, F
from aiogram.types import (
    Message,
    CallbackQuery,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    BotCommand,
    Update,
)
from aiogram.filters import CommandStart, Command, CommandObject
from aiogram.exceptions import TelegramBadRequest

# ---------------------------------------------------------------------------
# Cấu hình Logging - Chỉ ghi WARNING trở lên để tiết kiệm RAM I/O
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("study_bot")

# ---------------------------------------------------------------------------
# Biến môi trường - Tất cả bí mật phải được đặt trước khi khởi động
# ---------------------------------------------------------------------------
MONGODB_URI: str = os.environ["MONGODB_URI"]         # MongoDB Atlas connection string
TELEGRAM_BOT_TOKEN: str = os.environ["TELEGRAM_BOT_TOKEN"]  # Bot token từ @BotFather
WEBHOOK_URL: str = os.environ["WEBHOOK_URL"]          # Ví dụ: https://yourdomain.com
WEBHOOK_SECRET: str = os.getenv(                      # Bí mật để xác thực webhook từ Telegram
    "WEBHOOK_SECRET", secrets.token_hex(32)
)
WEBSITE_URL: str = os.getenv("WEBSITE_URL", WEBHOOK_URL)  # URL trang web cho người dùng

WEBHOOK_PATH = "/webhook"                              # Đường dẫn endpoint nhận webhook
PBKDF2_ITERATIONS = 50_000                            # Số vòng lặp PBKDF2 - đủ an toàn, không quá tải CPU thấp
# Mật khẩu admin để bảo vệ các endpoint có dữ liệu nhạy cảm
# Đặt trong biến môi trường ADMIN_PASSWORD trước khi khởi động
ADMIN_PASSWORD: str = os.environ["ADMIN_PASSWORD"]

# ---------------------------------------------------------------------------
# Khởi tạo Motor (MongoDB Async Client) - Kết nối lười biếng (lazy connection)
# ---------------------------------------------------------------------------
mongo_client: AsyncIOMotorClient = AsyncIOMotorClient(
    MONGODB_URI,
    maxPoolSize=5,          # Giới hạn connection pool để tiết kiệm RAM
    minPoolSize=1,
    serverSelectionTimeoutMS=5000,
)
db = mongo_client["study_bot"]

# Collections
users_col = db["users"]
flashcards_col = db["flashcards"]
progress_col = db["progress"]

# Lưu session trong bộ nhớ - Phù hợp với single-worker, RAM nhỏ
# Lưu dạng dict để chứa thông tin expires_at, tránh phình to bộ nhớ.
_session_store: dict[str, dict] = {}


def _prune_expired_sessions():
    """Xóa các session hoặc link token đã hết hạn khỏi bộ nhớ để tiết kiệm RAM."""
    now = time.time()
    expired = [k for k, v in _session_store.items() if v.get("expires_at", 0) < now]
    for k in expired:
        _session_store.pop(k, None)


def _set_session(key: str, user_id: str, ttl_seconds: int = 86400 * 7):
    """Lưu session/token mới vào bộ nhớ với thời gian hết hạn."""
    _prune_expired_sessions()
    _session_store[key] = {
        "user_id": user_id,
        "expires_at": time.time() + ttl_seconds
    }


def _get_session(key: str) -> Optional[str]:
    """Lấy user_id từ session, trả về None nếu không tìm thấy hoặc đã hết hạn."""
    _prune_expired_sessions()
    session = _session_store.get(key)
    if not session:
        return None
    if session.get("expires_at", 0) < time.time():
        _session_store.pop(key, None)
        return None
    return session["user_id"]


def _delete_session(key: str):
    """Xóa session thủ công khi logout hoặc khi đã liên kết xong."""
    _session_store.pop(key, None)


# ---------------------------------------------------------------------------
# Khởi tạo aiogram Bot và Dispatcher
# ---------------------------------------------------------------------------
bot = Bot(token=TELEGRAM_BOT_TOKEN)
dp = Dispatcher()

# ===========================================================================
#  HELPER FUNCTIONS - Các hàm tiện ích
# ===========================================================================

def _hash_password(password: str, salt: str) -> str:
    """
    Băm mật khẩu bằng PBKDF2-SHA256 với số vòng lặp tối ưu.
    Không dùng bcrypt/argon2 để tránh quá tải CPU/RAM trên phần cứng yếu.
    """
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    )
    return dk.hex()


def _verify_password(password: str, salt: str, stored_hash: str) -> bool:
    """Xác minh mật khẩu người dùng so với hash đã lưu."""
    return _hash_password(password, salt) == stored_hash


async def _get_user_by_telegram_id(telegram_id: int) -> Optional[dict]:
    """Truy vấn người dùng theo Telegram ID từ MongoDB."""
    return await users_col.find_one({"telegram_id": str(telegram_id)})


async def _get_user_by_email(email: str) -> Optional[dict]:
    """Truy vấn người dùng theo email từ MongoDB."""
    return await users_col.find_one({"email": email.lower().strip()})


def _make_learn_keyboard(flashcard_id: str) -> InlineKeyboardMarkup:
    """Tạo bàn phím inline cho bài học từ vựng với 2 nút nằm ngang."""
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="✅ Đã thuộc",
            callback_data=f"fc_thuoc_{flashcard_id}",
        ),
        InlineKeyboardButton(
            text="❌ Chưa thuộc",
            callback_data=f"fc_chua_{flashcard_id}",
        ),
    ]])


async def _fetch_random_card(user_id: ObjectId) -> Optional[dict]:
    """
    Lấy 1 flashcard ngẫu nhiên từ MongoDB dùng $sample trong aggregation pipeline.
    Ưu tiên: card của user hiện tại HOẶC card công khai (is_public: true).
    """
    pipeline = [
        {"$match": {
            "$or": [
                {"user_id": user_id},
                {"is_public": True},
            ]
        }},
        {"$sample": {"size": 1}},  # Lấy ngẫu nhiên 1 document - tiết kiệm băng thông
    ]
    async for card in flashcards_col.aggregate(pipeline):
        return card
    return None


def _format_card_message(card: dict) -> str:
    """Định dạng tin nhắn hiển thị flashcard bằng tiếng Việt."""
    return (
        f"📝 *Từ vựng:* {card['question']}\n\n"
        f"💡 *Ý nghĩa:* {card['answer']}"
    )


# ===========================================================================
#  LIFESPAN - Sự kiện khởi động và tắt ứng dụng FastAPI
# ===========================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Quản lý toàn bộ vòng đời của ứng dụng.
    Chạy khi khởi động: Tạo index, đăng ký webhook, set menu bot.
    Chạy khi tắt: Đóng kết nối, xóa webhook.
    """
    # --- KHỞI ĐỘNG ---
    logger.warning("🚀 Đang khởi động Study Bot...")

    # Tạo Unique Index cho collection 'users'
    await users_col.create_index("email", unique=True, background=True)
    await users_col.create_index("telegram_id", unique=True, sparse=True, background=True)
    # sparse=True: Cho phép nhiều document không có telegram_id (chưa liên kết)

    # Tạo Compound Unique Index cho collection 'progress'
    await progress_col.create_index(
        [("user_id", 1), ("flashcard_id", 1)],
        unique=True,
        background=True,
    )

    logger.warning("✅ Đã tạo các index MongoDB.")

    # Đăng ký menu lệnh của bot trong giao diện Telegram
    await bot.set_my_commands([
        BotCommand(command="start", description="Bắt đầu / Kích hoạt tài khoản"),
        BotCommand(command="help", description="Xem hướng dẫn sử dụng"),
        BotCommand(command="hoc", description="Học từ vựng ngẫu nhiên"),
        BotCommand(command="tientrinh", description="Xem tiến trình học cá nhân"),
    ])

    # Đăng ký webhook - Bắt buộc phải dùng webhook thay vì long polling để tiết kiệm RAM
    await bot.set_webhook(
        url=f"{WEBHOOK_URL}{WEBHOOK_PATH}",
        secret_token=WEBHOOK_SECRET,
        drop_pending_updates=True,   # Bỏ qua các update tồn đọng khi restart
        max_connections=5,           # Giới hạn kết nối đồng thời từ Telegram server
    )
    logger.warning(f"✅ Đã đăng ký Webhook tại: {WEBHOOK_URL}{WEBHOOK_PATH}")

    yield  # Ứng dụng đang chạy bình thường

    # --- TẮT MÁY ---
    logger.warning("🛑 Đang tắt Study Bot...")
    await bot.delete_webhook(drop_pending_updates=True)
    mongo_client.close()
    logger.warning("✅ Đã đóng kết nối và dọn dẹp.")


# ===========================================================================
#  KHỞI TẠO FastAPI APP
# ===========================================================================

app = FastAPI(
    title="Study Bot",
    version="1.0.0",
    docs_url=None,      # Tắt Swagger UI trong môi trường production để tiết kiệm RAM
    redoc_url=None,
    lifespan=lifespan,
)

# Phục vụ file tĩnh (HTML/CSS/JS) từ thư mục /static
# Toàn bộ render UI được đẩy về trình duyệt client để giảm tải server
app.mount("/static", StaticFiles(directory="static", html=True), name="static")


# ===========================================================================
#  TELEGRAM BOT HANDLERS - Xử lý các lệnh và sự kiện Telegram
# ===========================================================================

@dp.message(CommandStart())
async def cmd_start(message: Message, command: CommandObject):
    """
    Xử lý lệnh /start với 3 luồng:
    - Flow A: Đăng nhập nhanh qua /start <email> <password>
    - Flow B: Kích hoạt Deep Link từ web (start=lienket_<token>)
    - Flow C: /start thông thường (kiểm tra trạng thái liên kết)
    """
    tg_id = message.from_user.id
    args_raw = command.args  # Lấy phần tham số sau /start

    # -----------------------------------------------------------------------
    # FLOW A: Đăng nhập nhanh /start <email> <password>
    # -----------------------------------------------------------------------
    if args_raw and not args_raw.startswith("lienket_"):
        # Xóa tin nhắn chứa mật khẩu ngay lập tức để bảo mật
        # Thực hiện ngay cả trước khi xử lý để đảm bảo bảo mật tuyệt đối
        try:
            await bot.delete_message(
                chat_id=message.chat.id,
                message_id=message.message_id,
            )
        except TelegramBadRequest:
            pass  # Bỏ qua nếu không xóa được (bot thiếu quyền)

        parts = args_raw.strip().split(maxsplit=1)
        if len(parts) < 2:
            await message.answer(
                "⚠️ *Cú pháp không hợp lệ!*\n\n"
                "Vui lòng sử dụng:\n"
                "`/start email@example.com MatKhauCuaBan`\n\n"
                "Hoặc nhập `/help` để xem hướng dẫn đầy đủ.",
                parse_mode="Markdown",
            )
            return

        email_input, password_input = parts[0].lower().strip(), parts[1].strip()
        user_doc = await _get_user_by_email(email_input)

        if not user_doc or not _verify_password(
            password_input, user_doc["salt"], user_doc["password_hash"]
        ):
            await message.answer(
                "❌ *Đăng nhập thất bại!*\n\n"
                "Email hoặc mật khẩu không chính xác. Vui lòng kiểm tra lại.\n\n"
                "Bạn chưa có tài khoản? Hãy đăng ký tại website của chúng tôi!",
                parse_mode="Markdown",
            )
            return

        # Cập nhật telegram_id vào tài khoản người dùng
        await users_col.update_one(
            {"_id": user_doc["_id"]},
            {"$set": {"telegram_id": str(tg_id)}},
        )
        await message.answer(
            f"🎉 *Đăng nhập & Kích hoạt tài khoản nhanh thành công!*\n\n"
            f"Hệ thống đã liên kết ID Telegram với tài khoản `{email_input}` của bạn.\n\n"
            f"Gõ /hoc để bắt đầu học từ vựng ngay! 📚",
            parse_mode="Markdown",
        )
        return

    # -----------------------------------------------------------------------
    # FLOW B: Kích hoạt Deep Link từ web - /start lienket_<session_token>
    # -----------------------------------------------------------------------
    if args_raw and args_raw.startswith("lienket_"):
        token = args_raw[len("lienket_"):]

        # Kiểm tra token trong session store (được tạo từ Web API /api/link-telegram)
        user_id_str = _get_session(f"link:{token}")
 
        if not user_id_str:
            sent = await message.answer(
                "⚠️ *Link kích hoạt không hợp lệ hoặc đã hết hạn!*\n\n"
                "Vui lòng đăng nhập web và tạo link kích hoạt mới.",
                parse_mode="Markdown",
            )
            return
 
        # Xóa token khỏi session store sau khi đã dùng (one-time use)
        _delete_session(f"link:{token}")

        user_doc = await users_col.find_one({"_id": ObjectId(user_id_str)})
        if not user_doc:
            await message.answer("❌ Không tìm thấy tài khoản liên kết.")
            return

        await users_col.update_one(
            {"_id": ObjectId(user_id_str)},
            {"$set": {"telegram_id": str(tg_id)}},
        )

        # Dùng edit_message_text để thay thế tin nhắn cũ - tiết kiệm màn hình chat
        try:
            await bot.edit_message_text(
                chat_id=message.chat.id,
                message_id=message.message_id,
                text=(
                    f"🎉 *Kích hoạt tài khoản thành công!*\n\n"
                    f"Tài khoản `{user_doc['email']}` đã được liên kết với Telegram của bạn.\n\n"
                    f"📚 *Hướng dẫn nhanh:*\n"
                    f"• /hoc — Học từ vựng ngẫu nhiên\n"
                    f"• /tientrinh — Xem tiến trình học\n"
                    f"• /help — Xem toàn bộ hướng dẫn\n\n"
                    f"Gõ /hoc để bắt đầu ngay! 🚀"
                ),
                parse_mode="Markdown",
            )
        except TelegramBadRequest:
            # Fallback: Gửi tin nhắn mới nếu không sửa được
            await message.answer(
                f"🎉 *Kích hoạt tài khoản thành công!*\n\n"
                f"Tài khoản `{user_doc['email']}` đã được liên kết với Telegram của bạn.\n"
                f"Gõ /hoc để bắt đầu học từ vựng! 📚",
                parse_mode="Markdown",
            )
        return

    # -----------------------------------------------------------------------
    # FLOW C: /start thông thường - Kiểm tra trạng thái tài khoản
    # -----------------------------------------------------------------------
    user_doc = await _get_user_by_telegram_id(tg_id)

    if user_doc:
        # Tài khoản đã liên kết
        await message.answer(
            f"👋 *Xin chào {message.from_user.first_name}!*\n\n"
            f"ID Telegram của bạn đã kết nối với tài khoản `{user_doc['email']}`.\n\n"
            f"Gõ /hoc để bắt đầu học từ vựng! 📚",
            parse_mode="Markdown",
        )
    else:
        # Tài khoản chưa liên kết - Hướng dẫn đăng ký hoặc đăng nhập nhanh
        await message.answer(
            "👋 *Xin chào! Chào mừng đến với Study Bot!*\n\n"
            "Tài khoản Telegram của bạn *chưa được kích hoạt*.\n\n"
            "📌 *Bạn có thể:*\n"
            "1️⃣ Đăng ký tài khoản mới trên website\n"
            "2️⃣ Đăng nhập nhanh bằng lệnh:\n"
            "   `/start email@example.com MatKhauCuaBan`\n\n"
            "_(Lưu ý: Tin nhắn có mật khẩu sẽ bị xóa ngay để bảo mật)_",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(
                    text="🌐 Đăng ký / Đăng nhập Web",
                    url=WEBSITE_URL,
                ),
            ]]),
        )


@dp.message(Command("help"))
async def cmd_help(message: Message):
    """Hiển thị hướng dẫn sử dụng đầy đủ bằng tiếng Việt."""
    await message.answer(
        "📖 *HƯỚNG DẪN SỬ DỤNG STUDY BOT*\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        "🤖 *Các lệnh có sẵn:*\n\n"
        "▪️ /hoc — Học từ vựng ngẫu nhiên\n"
        "▪️ /tientrinh — Xem tiến trình học cá nhân\n"
        "▪️ /help — Hiển thị hướng dẫn này\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "📁 *Đóng góp từ vựng:*\n"
        "Gửi file *.docx* vào chat. Mỗi dòng là 1 từ vựng.\n"
        "Định dạng dòng: `Từ vựng : Nghĩa` hoặc `Từ vựng - Nghĩa`\n\n"
        "_Ví dụ nội dung file:_\n"
        "`apple : quả táo`\n"
        "`book - quyển sách`\n\n"
        "━━━━━━━━━━━━━━━━━━━━━━━\n"
        "⚡ *Đăng nhập nhanh:*\n"
        "Nếu chưa liên kết tài khoản, gõ:\n"
        "`/start email@example.com MatKhauCuaBan`\n\n"
        "_(Mật khẩu sẽ bị xóa ngay để bảo mật bạn)_",
        parse_mode="Markdown",
    )


@dp.message(Command("hoc"))
async def cmd_hoc(message: Message):
    """
    Bắt đầu phiên học từ vựng.
    Lấy 1 flashcard ngẫu nhiên và hiển thị với bàn phím inline.
    """
    user_doc = await _get_user_by_telegram_id(message.from_user.id)
    if not user_doc:
        await message.answer(
            "🔒 *Bạn chưa đăng nhập!*\n\n"
            "Gõ /start để xem hướng dẫn kích hoạt tài khoản.",
            parse_mode="Markdown",
        )
        return

    user_id = user_doc["_id"]
    card = await _fetch_random_card(user_id)

    if not card:
        await message.answer(
            "📭 *Chưa có từ vựng nào!*\n\n"
            "Hãy gửi file .docx vào chat để đóng góp từ vựng cho hệ thống.\n"
            "Xem hướng dẫn tại /help.",
            parse_mode="Markdown",
        )
        return

    card_id = str(card["_id"])
    await message.answer(
        _format_card_message(card),
        parse_mode="Markdown",
        reply_markup=_make_learn_keyboard(card_id),
    )


@dp.message(Command("tientrinh"))
async def cmd_tientrinh(message: Message):
    """
    Hiển thị tiến trình học từ vựng cá nhân.
    Đếm số từ đã thuộc và chưa thuộc từ collection progress.
    """
    user_doc = await _get_user_by_telegram_id(message.from_user.id)
    if not user_doc:
        await message.answer(
            "🔒 *Bạn chưa đăng nhập!*\n\n"
            "Gõ /start để xem hướng dẫn kích hoạt tài khoản.",
            parse_mode="Markdown",
        )
        return

    user_id = user_doc["_id"]

    # Đếm đồng thời 2 truy vấn để tiết kiệm thời gian chờ
    count_thuoc, count_chua = await asyncio.gather(
        progress_col.count_documents({"user_id": user_id, "status": "thuoc"}),
        progress_col.count_documents({"user_id": user_id, "status": "chua_thuoc"}),
    )

    total = count_thuoc + count_chua
    pct = round(count_thuoc / total * 100) if total > 0 else 0

    # Tạo thanh tiến trình trực quan bằng ký tự Unicode
    bar_filled = "█" * (pct // 10)
    bar_empty = "░" * (10 - pct // 10)

    await message.answer(
        f"📊 *TIẾN TRÌNH HỌC CỦA BẠN*\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        f"✅ Đã thuộc:    *{count_thuoc}* từ\n"
        f"❌ Chưa thuộc: *{count_chua}* từ\n"
        f"📚 Tổng cộng:   *{total}* từ\n\n"
        f"🏆 Tỷ lệ thành thạo:\n"
        f"`{bar_filled}{bar_empty}` *{pct}%*\n\n"
        f"💪 Tiếp tục cố gắng nhé! Gõ /hoc để học thêm.",
        parse_mode="Markdown",
    )


@dp.callback_query(F.data.startswith("fc_thuoc_") | F.data.startswith("fc_chua_"))
async def callback_flashcard(callback: CallbackQuery):
    """
    Xử lý khi người dùng nhấn nút "Đã thuộc" hoặc "Chưa thuộc".
    - Cập nhật tiến trình vào MongoDB với upsert=True.
    - Hiện thông báo flash ngắn (answer_callback_query).
    - QUAN TRỌNG: Dùng edit_message_text để ghi đè card mới lên tin nhắn cũ.
      Tránh làm đầy chat và tiết kiệm tài nguyên server.
    """
    user_doc = await _get_user_by_telegram_id(callback.from_user.id)
    if not user_doc:
        await callback.answer("❌ Tài khoản chưa được kích hoạt!", show_alert=True)
        return

    data = callback.data
    is_thuoc = data.startswith("fc_thuoc_")
    flashcard_id_str = data[len("fc_thuoc_"):] if is_thuoc else data[len("fc_chua_"):]

    try:
        flashcard_oid = ObjectId(flashcard_id_str)
    except Exception:
        await callback.answer("❌ Dữ liệu không hợp lệ.", show_alert=True)
        return

    user_id = user_doc["_id"]
    new_status = "thuoc" if is_thuoc else "chua_thuoc"

    # Cập nhật tiến trình - upsert=True để tạo mới nếu chưa có
    update_op = {
        "$set": {
            "user_id": user_id,
            "flashcard_id": flashcard_oid,
            "status": new_status,
        }
    }
    if is_thuoc:
        # Chỉ tăng điểm khi trả lời "Đã thuộc"
        update_op["$inc"] = {"score": 1}

    await progress_col.update_one(
        {"user_id": user_id, "flashcard_id": flashcard_oid},
        update_op,
        upsert=True,
    )

    # Phản hồi nhanh (flash notification) - không block UI người dùng
    notify_text = "🎉 Đã ghi nhận: Thuộc từ!" if is_thuoc else "📝 Đã ghi nhận: Chưa thuộc."
    await callback.answer(notify_text)

    # Lấy card mới và ghi đè lên tin nhắn hiện tại
    next_card = await _fetch_random_card(user_id)

    if not next_card:
        try:
            await callback.message.edit_text(
                "🎊 *Bạn đã ôn tập toàn bộ từ vựng hiện có!*\n\n"
                "Gõ /hoc để học lại hoặc gửi file .docx để thêm từ mới.",
                parse_mode="Markdown",
            )
        except TelegramBadRequest:
            pass
        return

    next_card_id = str(next_card["_id"])
    try:
        await callback.message.edit_text(
            _format_card_message(next_card),
            parse_mode="Markdown",
            reply_markup=_make_learn_keyboard(next_card_id),
        )
    except TelegramBadRequest as e:
        # Bỏ qua lỗi "message is not modified" (cùng nội dung)
        if "message is not modified" not in str(e).lower():
            logger.warning(f"edit_text thất bại: {e}")


@dp.message(F.document)
async def handle_document(message: Message):
    """
    Xử lý file .docx được gửi vào chat.
    - Tải file THẲNG vào RAM (BytesIO) - Không lưu ra đĩa.
    - Phân tích từng dòng để trích xuất cặp từ vựng/nghĩa.
    - Bulk insert vào MongoDB để giảm thiểu độ trễ mạng.
    """
    user_doc = await _get_user_by_telegram_id(message.from_user.id)
    if not user_doc:
        await message.answer(
            "🔒 *Bạn chưa đăng nhập!*\n\n"
            "Gõ /start để xem hướng dẫn kích hoạt tài khoản.",
            parse_mode="Markdown",
        )
        return

    doc_file = message.document
    file_name = doc_file.file_name or ""

    # Kiểm tra định dạng file
    if not file_name.lower().endswith(".docx"):
        await message.answer(
            "⚠️ *Định dạng file không hợp lệ!*\n\n"
            "Vui lòng gửi file *.docx* (Microsoft Word).\n"
            "Xem hướng dẫn định dạng nội dung tại /help.",
            parse_mode="Markdown",
        )
        return

    # Bảo vệ RAM máy chủ: Giới hạn kích thước file gửi lên tối đa 1MB
    MAX_FILE_SIZE = 1 * 1024 * 1024  # 1MB
    if doc_file.file_size and doc_file.file_size > MAX_FILE_SIZE:
        await message.answer(
            "⚠️ *Dung lượng file quá lớn!*\n\n"
            "Vui lòng chỉ gửi các file *.docx* nhỏ hơn 1MB để tránh làm quá tải bộ nhớ RAM của máy chủ.",
            parse_mode="Markdown",
        )
        return

    # Thông báo đang xử lý
    processing_msg = await message.answer("⏳ Đang xử lý file, vui lòng chờ...")

    try:
        # Tải file vào RAM bằng BytesIO - Không tạo file tạm trên đĩa
        file_info = await bot.get_file(doc_file.file_id)
        file_bytes_io = io.BytesIO()
        await bot.download_file(file_info.file_path, destination=file_bytes_io)
        file_bytes_io.seek(0)  # Reset con trỏ về đầu file

        # Phân tích file docx từ bộ nhớ - Tiết kiệm I/O đĩa
        word_doc = docx.Document(file_bytes_io)

        user_id = user_doc["_id"]
        cards_to_insert = []
        skipped = 0

        # Duyệt tuần tự qua từng đoạn văn (paragraph) - Stream xử lý từng dòng
        for para in word_doc.paragraphs:
            line = para.text.strip()
            if not line:
                skipped += 1
                continue  # Bỏ qua dòng trống

            # Thử tách theo dấu ":" trước, sau đó thử "-"
            question = answer = None
            for delimiter in (":", "-"):
                if delimiter in line:
                    parts = line.split(delimiter, maxsplit=1)
                    q = parts[0].strip()
                    a = parts[1].strip()
                    if q and a:
                        question, answer = q, a
                        break

            if question is None:
                skipped += 1
                continue  # Bỏ qua dòng không đúng định dạng

            cards_to_insert.append({
                "user_id": user_id,
                "question": question,
                "answer": answer,
                "is_public": True,  # Mặc định công khai để mọi người đều học được
            })

        if not cards_to_insert:
            await processing_msg.edit_text(
                "⚠️ *Không tìm thấy từ vựng hợp lệ trong file!*\n\n"
                "Kiểm tra định dạng: Mỗi dòng phải là `Từ vựng : Nghĩa` hoặc `Từ vựng - Nghĩa`.\n"
                "Xem hướng dẫn tại /help.",
                parse_mode="Markdown",
            )
            # Dọn dẹp RAM
            del word_doc
            del file_bytes_io
            gc.collect()
            return

        # Bulk insert để giảm thiểu số lần gọi mạng tới MongoDB
        result = await flashcards_col.insert_many(cards_to_insert, ordered=False)
        imported_count = len(result.inserted_ids)

        await processing_msg.edit_text(
            f"✅ *Nhập từ vựng thành công!*\n\n"
            f"📥 Đã thêm: *{imported_count}* từ vựng\n"
            f"⏭️ Bỏ qua: *{skipped}* dòng (trống hoặc sai định dạng)\n\n"
            f"Gõ /hoc để bắt đầu học ngay! 🚀",
            parse_mode="Markdown",
        )

        # Giải phóng các đối tượng nặng khỏi RAM ngay lập tức
        del word_doc
        del file_bytes_io
        gc.collect()

    except Exception as e:
        logger.warning(f"Lỗi xử lý file docx: {e}")
        await processing_msg.edit_text(
            "❌ *Có lỗi xảy ra khi xử lý file!*\n\n"
            "Vui lòng kiểm tra lại file và thử lại. "
            "Đảm bảo file không bị hỏng và đúng định dạng .docx.",
            parse_mode="Markdown",
        )
        gc.collect()


# ===========================================================================
#  FASTAPI ENDPOINTS - API Web
# ===========================================================================

class RegisterRequest(BaseModel):
    email: EmailStr
    password: str


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


@app.post("/api/register")
async def api_register(body: RegisterRequest):
    """
    Đăng ký tài khoản mới.
    - Tạo salt ngẫu nhiên và băm mật khẩu bằng PBKDF2-SHA256.
    - Lưu vào MongoDB. Trả về lỗi nếu email đã tồn tại.
    """
    email = body.email.lower().strip()
    password = body.password

    if len(password) < 8:
        raise HTTPException(status_code=400, detail="Mật khẩu phải có ít nhất 8 ký tự.")

    salt = secrets.token_hex(32)  # Salt 256-bit ngẫu nhiên
    password_hash = _hash_password(password, salt)

    try:
        await users_col.insert_one({
            "email": email,
            "password_hash": password_hash,
            "salt": salt,
            "telegram_id": None,  # Chưa liên kết Telegram
        })
    except Exception as e:
        if "duplicate key" in str(e).lower() or "E11000" in str(e):
            raise HTTPException(status_code=409, detail="Email này đã được đăng ký.")
        logger.warning(f"Lỗi đăng ký: {e}")
        raise HTTPException(status_code=500, detail="Lỗi server, vui lòng thử lại sau.")

    return {"message": "Đăng ký thành công! Vui lòng đăng nhập để tiếp tục."}


@app.post("/api/login")
async def api_login(body: LoginRequest, response: Response):
    """
    Đăng nhập tài khoản.
    - Xác minh email và mật khẩu.
    - Tạo session token và lưu vào cookie (HttpOnly để bảo mật).
    """
    email = body.email.lower().strip()
    user_doc = await _get_user_by_email(email)

    if not user_doc or not _verify_password(
        body.password, user_doc["salt"], user_doc["password_hash"]
    ):
        raise HTTPException(status_code=401, detail="Email hoặc mật khẩu không chính xác.")

    # Tạo session token ngẫu nhiên 256-bit
    session_token = secrets.token_hex(32)
    _set_session(f"session:{session_token}", str(user_doc["_id"]), ttl_seconds=86400 * 7)

    # Đặt cookie bảo mật - HttpOnly ngăn JS đọc token
    response.set_cookie(
        key="session_token",
        value=session_token,
        httponly=True,
        secure=True,       # Chỉ gửi qua HTTPS
        samesite="lax",    # Bảo vệ CSRF
        max_age=86400 * 7, # Hết hạn sau 7 ngày
    )
    return {
        "message": "Đăng nhập thành công!",
        "email": email,
    }


# ===========================================================================
#  PROTECTED ROUTER - Các endpoint có dữ liệu nhạy cảm
#  Tất cả route trong router này đều nằm dưới prefix:
#      /admin/{admin_password}/api/<tên_endpoint>
#  Dependency kiểm tra password trong URL path so với biến môi trường
#  ADMIN_PASSWORD. Trả về 403 ngay lập tức nếu sai - không tiết lộ lý do.
# ===========================================================================


def _check_admin_password(admin_password: str = FPath(...)) -> None:
    """
    FastAPI Dependency: So sánh password trong URL path với ADMIN_PASSWORD.
    Dùng secrets.compare_digest để chống timing attack.
    Raise HTTP 403 (không phải 401) để tránh tiết lộ endpoint tồn tại.
    """
    if not secrets.compare_digest(admin_password, ADMIN_PASSWORD):
        raise HTTPException(status_code=403, detail="Forbidden")


# Router với prefix động chứa password trong URL
protected_router = APIRouter(
    prefix="/admin/{admin_password}/api",
    dependencies=[Depends(_check_admin_password)],
    tags=["protected"],
)
@protected_router.post("/logout")
async def api_logout(
    response: Response,
    admin_password: str = FPath(...),  # Nhận từ URL, đã được validate bởi dependency
    session_token: Optional[str] = Cookie(None),
):
    """Đăng xuất - Xóa session token khỏi store và cookie."""
    if session_token:
        _delete_session(f"session:{session_token}")
    response.delete_cookie("session_token")
    return {"message": "Đã đăng xuất thành công."}


@protected_router.get("/link-telegram")
async def api_link_telegram(
    admin_password: str = FPath(...),
    session_token: Optional[str] = Cookie(None),
):
    """
    Tạo Deep Link để liên kết Telegram từ web.
    Trả về URL dạng: t.me/BotName?start=lienket_<token>
    """
    if not session_token:
        raise HTTPException(status_code=401, detail="Chưa đăng nhập.")

    user_id_str = _get_session(f"session:{session_token}")
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Phiên đăng nhập hết hạn.")

    # Tạo token one-time-use để liên kết Telegram (hạn sử dụng 10 phút để tăng bảo mật)
    link_token = secrets.token_hex(16)
    _set_session(f"link:{link_token}", user_id_str, ttl_seconds=600)

    # Lấy username của bot để tạo deep link
    bot_info = await bot.get_me()
    deep_link = f"https://t.me/{bot_info.username}?start=lienket_{link_token}"

    return {"link": deep_link}


@protected_router.get("/my-progress")
async def api_my_progress(
    admin_password: str = FPath(...),
    session_token: Optional[str] = Cookie(None),
):
    """
    Trả về thống kê tiến trình học của người dùng cho Web Dashboard.
    Xác thực qua session cookie VÀ admin_password trong URL.
    """
    if not session_token:
        raise HTTPException(status_code=401, detail="Chưa đăng nhập.")

    user_id_str = _get_session(f"session:{session_token}")
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Phiên đăng nhập hết hạn.")

    try:
        user_oid = ObjectId(user_id_str)
    except Exception:
        raise HTTPException(status_code=401, detail="Phiên không hợp lệ.")

    # Đếm song song để giảm thời gian chờ
    count_thuoc, count_chua, total_cards = await asyncio.gather(
        progress_col.count_documents({"user_id": user_oid, "status": "thuoc"}),
        progress_col.count_documents({"user_id": user_oid, "status": "chua_thuoc"}),
        flashcards_col.count_documents({
            "$or": [{"user_id": user_oid}, {"is_public": True}]
        }),
    )

    total_learned = count_thuoc + count_chua
    pct = round(count_thuoc / total_learned * 100) if total_learned > 0 else 0

    user_doc = await users_col.find_one({"_id": user_oid}, {"email": 1, "telegram_id": 1})

    return {
        "email": user_doc.get("email") if user_doc else None,
        "telegram_linked": bool(user_doc.get("telegram_id")) if user_doc else False,
        "stats": {
            "thuoc": count_thuoc,
            "chua_thuoc": count_chua,
            "total_learned": total_learned,
            "total_available": total_cards,
            "completion_percent": pct,
        },
    }


# Đăng ký Protected Router vào app - phải gọi SAU khi protected_router được định nghĩa hoàn chỉnh
app.include_router(protected_router)

# ===========================================================================
#  HEALTH CHECK ENDPOINT - Kiểm tra tình trạng hệ thống
# ===========================================================================

import time as _time
_START_TIME = _time.monotonic()  # Ghi lại thời điểm khởi động để tính uptime


@app.get("/health")
async def health_check():
    """
    Health check endpoint - Dùng cho monitoring (UptimeRobot, systemd watchdog, v.v.)
    Kiểm tra kết nối MongoDB và trạng thái bot.
    Trả về HTTP 200 nếu mọi thứ bình thường, HTTP 503 nếu có lỗi.
    """
    uptime_seconds = round(_time.monotonic() - _START_TIME)
    status: dict = {
        "status": "ok",
        "uptime_seconds": uptime_seconds,
        "database": "unknown",
        "bot": "unknown",
    }
    http_status = 200

    # Kiểm tra kết nối MongoDB bằng lệnh ping nhẹ
    try:
        await mongo_client.admin.command("ping")
        status["database"] = "connected"
    except Exception as e:
        status["database"] = f"error: {e}"
        status["status"] = "degraded"
        http_status = 503

    # Kiểm tra bot token còn hợp lệ không
    try:
        bot_info = await bot.get_me()
        status["bot"] = f"@{bot_info.username}"
    except Exception as e:
        status["bot"] = f"error: {e}"
        status["status"] = "degraded"
        http_status = 503

    return JSONResponse(content=status, status_code=http_status)


# ===========================================================================
#  WEBHOOK ENDPOINT - Nhận update từ Telegram
# ===========================================================================

@app.post(WEBHOOK_PATH)
async def telegram_webhook(request: Request):
    """
    Endpoint nhận Webhook từ Telegram server.
    Xác thực bí mật để ngăn chặn request giả mạo.
    Xử lý bất đồng bộ hoàn toàn - Không block event loop.
    """
    # Xác thực secret header từ Telegram
    secret_header = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
    if secret_header != WEBHOOK_SECRET:
        raise HTTPException(status_code=403, detail="Forbidden")

    # Parse JSON thành đối tượng Update của aiogram
    update_data = await request.json()
    update = Update.model_validate(update_data)

    # Feed update vào Dispatcher của aiogram để routing
    await dp.feed_update(bot, update)

    return {"ok": True}



