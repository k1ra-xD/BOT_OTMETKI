import math
import asyncio
import logging
from datetime import datetime, timedelta
from aiogram import Bot, Router, F, BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, 
    ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardRemove, WebAppInfo,
    MenuButtonDefault, MenuButtonWebApp
)

from config import (
    ADMIN_ID, DEFAULT_RADIUS, DEFAULT_UNI_LAT, DEFAULT_UNI_LON,
    DAYS_MAP, ASTANA_TZ, TARGET_GROUP, LOCAL_FILE_NAME, get_webapp_url
)
from db import get_setting, set_setting
from parser import download_schedule_file, parse_excel_schedule

class BroadcastStates(StatesGroup):
    waiting_for_custom_text = State()

router = Router()

class RegStates(StatesGroup):
    waiting_for_name = State()
    waiting_for_radius = State()
    waiting_for_ban_id = State()
    waiting_for_unban_id = State()
    waiting_for_uni_location = State()

class ScheduleAdminStates(StatesGroup):
    waiting_for_schedule_text = State()

db_pool_ref = None

def set_db_pool(pool):
    global db_pool_ref
    db_pool_ref = pool

def get_db_pool():
    return db_pool_ref

def parse_time_to_minutes(time_str: str) -> int:
    clean_str = time_str.replace('.', ':').strip()
    parts = clean_str.split(':')
    return int(parts[0]) * 60 + int(parts[1])

def calculate_distance(lat1, lon1, lat2, lon2):
    R = 6371000   
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = math.sin(dphi/2)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c

# Middleware проверки бана
class BannedMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        pool = get_db_pool()
        if user and user.id != ADMIN_ID and pool:
            async with pool.acquire() as conn:
                banned = await conn.fetchrow("SELECT telegram_id FROM banned_users WHERE telegram_id = $1", user.id)
            if banned:
                if isinstance(event, Message):
                    await event.answer("⛔️ Доступ закрыт. Вы заблокированы администратором.", reply_markup=ReplyKeyboardRemove())
                elif isinstance(event, CallbackQuery):
                    await event.answer("⛔️ Доступ закрыт. Вы заблокированы администратором.", show_alert=True)
                return
        return await handler(event, data)

router.message.middleware(BannedMiddleware())
router.callback_query.middleware(BannedMiddleware())

# Клавиатура СТУДЕНТА
student_main_kb = ReplyKeyboardMarkup(
    keyboard=[
        [
            KeyboardButton(text="📅 Расписание"), 
            KeyboardButton(text="📍 Я здесь", request_location=True)
        ],
        [
            KeyboardButton(text="📤 Сдать СРО"),
            KeyboardButton(text="📁 Лекции на Google Диске")
        ]
    ],
    resize_keyboard=True
)

schedule_inline_kb = InlineKeyboardMarkup(inline_keyboard=[
    [
        InlineKeyboardButton(text="Сегодня", callback_data="sched_today"),
        InlineKeyboardButton(text="Завтра", callback_data="sched_tomorrow")
    ],
    [InlineKeyboardButton(text="📅 На всю неделю", callback_data="sched_week")]
])

# Команда /start
@router.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext, bot: Bot):
    try:
        if message.from_user.id == ADMIN_ID:
            await bot.set_chat_menu_button(
                chat_id=message.chat.id,
                menu_button=MenuButtonWebApp(
                    text="📊 Дашборд",
                    web_app=WebAppInfo(url=f"{get_webapp_url()}/dashboard?v=3")
                )
            )
        else:
            await bot.set_chat_menu_button(
                chat_id=message.chat.id,
                menu_button=MenuButtonDefault()
            )
    except Exception as e:
        logging.error(f"Ошибка меню кнопки: {e}")

    # Панель Администратора
    if message.from_user.id == ADMIN_ID:
        pool = get_db_pool()
        radius = await get_setting(pool, 'radius', DEFAULT_RADIUS)
        lat = await get_setting(pool, 'lat', DEFAULT_UNI_LAT)
        lon = await get_setting(pool, 'lon', DEFAULT_UNI_LON)
        
        admin_kb = ReplyKeyboardMarkup(
            keyboard=[
                [KeyboardButton(text="🎯 Установить центр ВУЗа"), KeyboardButton(text="⚙️ Изменить радиус зоны")],
                [KeyboardButton(text="👥 Список студентов"), KeyboardButton(text="🗑 Удалить студента")],
                [KeyboardButton(text="🚫 Блокировать ID"), KeyboardButton(text="✅ Разблокировать ID")],
                [KeyboardButton(text="📤 Сдать СРО"), KeyboardButton(text="📢 Рассылка обновления")],
                [KeyboardButton(text="📅 Расписание")]
            ],
            resize_keyboard=True
        )

        admin_inline_panel = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📊 WebApp Дашборд", web_app=WebAppInfo(url=f"{get_webapp_url()}/dashboard?v=3"))],
            [InlineKeyboardButton(text="🔄 Авто-обновить с сайта (esil.edu.kz)", callback_data="admin_auto_update_schedule")],
            [InlineKeyboardButton(text="✏️ Ввести расписание вручную", callback_data="admin_edit_schedule")]
        ])

        await message.answer(
            f"👋 <b>Панель администратора</b>\n\n"
            f"📍 Координаты ВУЗа: <code>{lat}, {lon}</code>\n"
            f"📏 Радиус зоны: <b>{radius}м</b>",
            reply_markup=admin_kb,
            parse_mode="HTML"
        )
        await message.answer("Управление расписанием и статистикой:", reply_markup=admin_inline_panel)
        return

    # Раздел для Студентов
    async with get_db_pool().acquire() as conn:
        row = await conn.fetchrow("SELECT full_name FROM students WHERE telegram_id = $1", message.from_user.id)

    if row:
        await message.answer(f"Привет, {row['full_name']}! Вы зарегистрированы в системе.", reply_markup=student_main_kb)
    else:
        await message.answer("Привет! Для регистрации отправьте свои **Имя и Фамилию** (например: *Иван Иванов*).")
        await state.set_state(RegStates.waiting_for_name)

@router.message(RegStates.waiting_for_name)
async def process_name(message: Message, state: FSMContext):
    full_name = message.text.strip()
    if len(full_name.split()) < 2:
        await message.answer("Пожалуйста, введите корректно Имя и Фамилию.")
        return

    async with get_db_pool().acquire() as conn:
        await conn.execute("""
            INSERT INTO students (telegram_id, full_name) VALUES ($1, $2)
            ON DUPLICATE KEY UPDATE full_name = VALUES(full_name)
        """, message.from_user.id, full_name)

    await state.clear()
    await message.answer(f"Спасибо, {full_name}! Регистрация прошла успешно.", reply_markup=student_main_kb)

# Просмотр расписания
@router.message(F.text == "📅 Расписание")
async def show_schedule_menu(message: Message):
    await message.answer("Выберите период для просмотра расписания:", reply_markup=schedule_inline_kb)

async def format_day_schedule(conn, day_code: int) -> str:
    lessons = await conn.fetch("SELECT * FROM schedule WHERE day_of_week = $1 ORDER BY time_start ASC", day_code)
    day_name = DAYS_MAP.get(day_code, "")
    if not lessons:
        return f"<b>{day_name}:</b>\n🎉 Парочек нет, отдыхаем!\n"
    
    text = f"🗓 <b>{day_name}:</b>\n\n"
    for l in lessons:
        teacher_str = f"👨‍🏫 {l['teacher']} | " if l['teacher'] != 'не указан' else ""
        text += (
            f"⏰ <code>{l['time_start']} - {l['time_end']}</code>\n"
            f"📖 <b>{l['subject']}</b> ({l['lesson_type']})\n"
            f"{teacher_str}🚪 <b>{l['room']}</b>\n"
            f"-------------------------------\n"
        )
    return text

@router.callback_query(F.data.startswith("sched_"))
async def process_schedule_callback(callback: CallbackQuery):
    now = datetime.now(ASTANA_TZ)
    text = ""
    async with get_db_pool().acquire() as conn:
        if callback.data == "sched_today":
            text = await format_day_schedule(conn, now.weekday())
        elif callback.data == "sched_tomorrow":
            text = await format_day_schedule(conn, (now.weekday() + 1) % 7)
        elif callback.data == "sched_week":
            text = "📅 <b>Расписание на всю неделю:</b>\n\n"
            for d in range(5):
                text += await format_day_schedule(conn, d) + "\n"

    if text:
        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=schedule_inline_kb)
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e):
                raise

    await callback.answer()

# Авто-обновление расписания
async def update_schedule_workflow(status_msg: Message):
    try:
        await status_msg.edit_text("⏳ <b>[1/5]</b> Подключение к <code>esil.edu.kz</code> и поиск файла...", parse_mode="HTML")
        await asyncio.to_thread(download_schedule_file)
        await status_msg.edit_text("✅ <b>[1/5]</b> Файл скачан!\n⏳ <b>[2/5]</b> Открытие структуры Excel...", parse_mode="HTML")
    except Exception as e:
        await status_msg.edit_text(f"❌ <b>Ошибка скачивания:</b> {e}", parse_mode="HTML")
        return

    try:
        await status_msg.edit_text("⏳ <b>[3/5]</b> Разбор структуры и объединений ячеек...", parse_mode="HTML")
        parsed_lessons = await asyncio.to_thread(parse_excel_schedule)
        
        step4_text = (
            f"✅ <b>[4/5]</b> Извлечение завершено! Найдено пар: <b>{len(parsed_lessons)}</b>.\n"
            f"⏳ <b>[5/5]</b> Сохранение расписания в базу данных..."
        )
        await status_msg.edit_text(step4_text, parse_mode="HTML")
    except Exception as e:
        await status_msg.edit_text(f"❌ <b>Ошибка при разборе Excel:</b> {e}", parse_mode="HTML")
        return

    try:
        async with get_db_pool().acquire() as conn:
            await conn.execute("TRUNCATE TABLE schedule")
            for item in parsed_lessons:
                await conn.execute("""
                    INSERT INTO schedule (day_of_week, time_start, time_end, subject, lesson_type, teacher, room)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                """, *item)

        summary = f"🎉 <b>Расписание успешно обновлено в базе данных!</b>\n\n"
        summary += f"👥 <b>Группа:</b> <code>{TARGET_GROUP}</code>\n"
        summary += f"📊 <b>Всего предметов:</b> {len(parsed_lessons)}\n\n"

        by_day = {}
        for l in parsed_lessons:
            by_day.setdefault(l[0], []).append(l)

        for day_code in sorted(by_day.keys()):
            summary += f"• <b>{DAYS_MAP.get(day_code, '')}:</b> {len(by_day[day_code])} пар(ы)\n"

        await status_msg.edit_text(summary, parse_mode="HTML")
    except Exception as e:
        await status_msg.edit_text(f"❌ <b>Ошибка записи в БД:</b> {e}", parse_mode="HTML")

@router.callback_query(F.data == "admin_auto_update_schedule")
async def start_auto_schedule_update(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("У вас нет прав.", show_alert=True)
    await callback.answer()
    status_msg = await callback.message.answer("🚀 <b>Начинаю процесс обновления расписания...</b>", parse_mode="HTML")
    asyncio.create_task(update_schedule_workflow(status_msg))

# Ручной ввод расписания
@router.callback_query(F.data == "admin_edit_schedule")
async def start_schedule_edit(callback: CallbackQuery, state: FSMContext):
    if callback.from_user.id != ADMIN_ID:
        return await callback.answer("У вас нет прав.", show_alert=True)
    await state.set_state(ScheduleAdminStates.waiting_for_schedule_text)
    await callback.message.answer(
        "📝 <b>Отправьте расписание текстом:</b>\n\n"
        "<code>Понедельник\n"
        "10.00-10.50 Предмет, лекция, Преподаватель ауд 211</code>\n\n"
        "Для отмены: /cancel", parse_mode="HTML"
    )
    await callback.answer()

@router.message(ScheduleAdminStates.waiting_for_schedule_text)
async def process_new_schedule_text(message: Message, state: FSMContext):
    if message.text == "/cancel":
        await state.clear()
        return await message.answer("Обновление расписания отменено.")
    
    lines = message.text.strip().split("\n")
    current_day = None
    parsed_items = []
    day_mapping = {"понедельник": 0, "вторник": 1, "среда": 2, "четверг": 3, "пятница": 4, "суббота": 5, "воскресенье": 6}

    try:
        for line in lines:
            line_clean = line.strip()
            if not line_clean: continue
            if line_clean.lower() in day_mapping:
                current_day = day_mapping[line_clean.lower()]
                continue
            if current_day is not None and "-" in line_clean:
                parts = line_clean.split(" ", 1)
                times = parts[0].replace(".", ":").split("-")
                t_start, t_end = times[0], times[1]
                details = parts[1] if len(parts) > 1 else ""
                room = "не указана"
                if "ауд" in details.lower():
                    details_split = details.lower().split("ауд")
                    room = "ауд " + details_split[1].strip(" .")
                    details = details[:details.lower().find("ауд")]
                elif "онлайн" in details.lower():
                    room = "Онлайн"
                parsed_items.append((current_day, t_start, t_end, details.strip(", "), "занятие", "не указан", room))

        if not parsed_items:
            return await message.answer("⚠️ Не удалось распознать формат. Нажмите /cancel.")

        async with get_db_pool().acquire() as conn:
            await conn.execute("TRUNCATE TABLE schedule")
            for item in parsed_items:
                await conn.execute("""
                    INSERT INTO schedule (day_of_week, time_start, time_end, subject, lesson_type, teacher, room)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                """, *item)

        await state.clear()
        await message.answer("✅ <b>Расписание обновлено вручную!</b>", parse_mode="HTML")
    except Exception as e:
        await message.answer(f"❌ Ошибка: {e}")

# Обработка геопозиции от студентов
@router.message(F.location)
async def handle_location(message: Message, state: FSMContext):
    try:
        current_state = await state.get_state()
        pool = get_db_pool()

        if current_state == RegStates.waiting_for_uni_location.state:
            if message.from_user.id != ADMIN_ID: 
                return
            await set_setting(pool, 'lat', message.location.latitude)
            await set_setting(pool, 'lon', message.location.longitude)
            await state.clear()
            return await message.answer("✅ Координаты ВУЗа сохранены!", parse_mode="HTML")

        now = datetime.now(ASTANA_TZ)
        now_naive = now.replace(tzinfo=None)

        # 🛑 ЗАЩИТА ОТ СПАМА: проверяем, отправлял ли студент гео за последние 50 минут
        time_threshold = now_naive - timedelta(minutes=50)
        async with pool.acquire() as conn:
            existing_checkin = await conn.fetchrow("""
                SELECT id FROM attendance 
                WHERE telegram_id = $1 AND checkin_time >= $2
            """, message.from_user.id, time_threshold)

            if existing_checkin and message.from_user.id != ADMIN_ID:
                return await message.answer(
                    "⚠️ <b>Вы уже отметились на этой паре!</b>\nПовторная отправка геолокации заблокирована.",
                    parse_mode="HTML",
                    reply_markup=student_main_kb
                )

        lat, lon = message.location.latitude, message.location.longitude
        uni_lat = await get_setting(pool, 'lat', DEFAULT_UNI_LAT)
        uni_lon = await get_setting(pool, 'lon', DEFAULT_UNI_LON)
        radius = await get_setting(pool, 'radius', DEFAULT_RADIUS)
        
        dist = calculate_distance(uni_lat, uni_lon, lat, lon)
        is_inside = dist <= radius

        now_minutes = now.hour * 60 + now.minute
        day_code = now.weekday()

        async with pool.acquire() as conn:
            if not is_inside:
                await conn.execute("""
                    INSERT INTO attendance (telegram_id, subject, checkin_time, status, distance)
                    VALUES ($1, $2, $3, $4, $5)
                """, message.from_user.id, "Вне зоны ВУЗа", now_naive, "❌ Вне зоны", int(dist))

                return await message.answer(
                    f"❌ <b>Вы вне зоны ВУЗа!</b>\n"
                    f"Расстояние до ВУЗа: ~<b>{int(dist)}м</b> (допустимо: {radius}м).\n"
                    f"Отметка сохранена в историю как 'Вне зоны'.",
                    parse_mode="HTML",
                    reply_markup=student_main_kb
                )

            lessons = await conn.fetch("SELECT * FROM schedule WHERE day_of_week = $1 ORDER BY time_start ASC", day_code)
            
            current_lesson = None
            status_text = ""

            for l in lessons:
                start_min = parse_time_to_minutes(l['time_start'])
                end_min = parse_time_to_minutes(l['time_end'])

                if (start_min - 15) <= now_minutes <= end_min:
                    current_lesson = l
                    if now_minutes <= (start_min + 5):
                        status_text = "✅ Вовремя"
                    else:
                        late_by = now_minutes - start_min
                        status_text = f"⚠️ Опоздание на {late_by} мин."
                    break

            if current_lesson:
                subject_name = current_lesson['subject']
                await conn.execute("""
                    INSERT INTO attendance (telegram_id, subject, checkin_time, status, distance)
                    VALUES ($1, $2, $3, $4, $5)
                """, message.from_user.id, subject_name, now_naive, status_text, int(dist))

                msg = (
                    f"🎯 <b>Отметка принята!</b>\n\n"
                    f"📖 Предмет: <b>{subject_name}</b>\n"
                    f"⏰ Статус: <b>{status_text}</b>\n"
                    f"📍 Расстояние: ~<b>{int(dist)}м</b>"
                )
            else:
                msg = (
                    f"📍 <b>Геопозиция принята!</b> (~{int(dist)}м)\n"
                    f"ℹ️ Сейчас по расписанию нет активных пар, отметка сохранена."
                )
                await conn.execute("""
                    INSERT INTO attendance (telegram_id, subject, checkin_time, status, distance)
                    VALUES ($1, $2, $3, $4, $5)
                """, message.from_user.id, "Вне пар", now_naive, "Вне расписания", int(dist))

        await message.answer(msg, parse_mode="HTML", reply_markup=student_main_kb)
    except Exception as e:
        logging.error(f"Ошибка при сохранении геолокации: {e}", exc_info=True)
        await message.answer(f"❌ Произошла ошибка при сохранении отметки: {e}", reply_markup=student_main_kb)

# Настройки администратора
@router.message(F.text == "🎯 Установить центр ВУЗа")
async def admin_set_uni_start(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    kb = ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📍 Отправить новые координаты", request_location=True)]], resize_keyboard=True, one_time_keyboard=True)
    await message.answer("Отправьте геопозицию центра ВУЗа:", reply_markup=kb)
    await state.set_state(RegStates.waiting_for_uni_location)

@router.message(F.text == "👥 Список студентов")
async def admin_list_students(message: Message):
    if message.from_user.id != ADMIN_ID: return
    async with get_db_pool().acquire() as conn:
        rows = await conn.fetch("SELECT telegram_id, full_name FROM students")
        banned = [r['telegram_id'] for r in await conn.fetch("SELECT telegram_id FROM banned_users")]
    if not rows: return await message.answer("📁 База студентов пуста.")
    text = f"📋 <b>Студенты ({len(rows)}):</b>\n\n" + "\n".join([f"{i}. {r['full_name']} (<code>{r['telegram_id']}</code>){' (🚫 Забанен)' if r['telegram_id'] in banned else ''}" for i, r in enumerate(rows, 1)])
    await message.answer(text, parse_mode="HTML")

@router.message(F.text == "🗑 Удалить студента")
async def admin_start_delete(message: Message):
    if message.from_user.id != ADMIN_ID: return
    async with get_db_pool().acquire() as conn:
        rows = await conn.fetch("SELECT telegram_id, full_name FROM students")
    if not rows: return await message.answer("📁 База пуста.")
    inline_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"❌ {r['full_name']}", callback_data=f"del_{r['telegram_id']}")] for r in rows])
    await message.answer("👇 Выберите студента для удаления:", reply_markup=inline_kb)

@router.callback_query(F.data.startswith("del_"))
async def admin_process_delete_callback(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID: return
    target_id = int(callback.data.split("_")[1])
    async with get_db_pool().acquire() as conn:
        await conn.execute("DELETE FROM students WHERE telegram_id = $1", target_id)
    await callback.message.edit_text("✅ Студент удален.")
    await callback.answer()

@router.message(F.text == "🚫 Блокировать ID")
async def admin_start_ban(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    await message.answer("Введите ID для блокировки:")
    await state.set_state(RegStates.waiting_for_ban_id)

@router.message(RegStates.waiting_for_ban_id)
async def admin_process_ban(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    try: target_id = int(message.text.strip())
    except ValueError: return await message.answer("❌ Введите корректный ID.")
    async with get_db_pool().acquire() as conn:
        await conn.execute("INSERT IGNORE INTO banned_users (telegram_id) VALUES ($1)", target_id)
        await conn.execute("DELETE FROM students WHERE telegram_id = $1", target_id)
    await state.clear()
    await message.answer(f"✅ Пользователь <code>{target_id}</code> заблокирован.", parse_mode="HTML")

@router.message(F.text == "✅ Разблокировать ID")
async def admin_start_unban(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    await message.answer("Введите ID для разблокировки:")
    await state.set_state(RegStates.waiting_for_unban_id)

@router.message(RegStates.waiting_for_unban_id)
async def admin_process_unban(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    try: target_id = int(message.text.strip())
    except ValueError: return await message.answer("❌ Введите корректный ID.")
    async with get_db_pool().acquire() as conn:
        await conn.execute("DELETE FROM banned_users WHERE telegram_id = $1", target_id)
    await state.clear()
    await message.answer(f"✅ Пользователь <code>{target_id}</code> разблокирован.", parse_mode="HTML")

@router.message(F.text == "⚙️ Изменить радиус зоны")
async def admin_start_radius(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    current_r = await get_setting(get_db_pool(), 'radius', DEFAULT_RADIUS)
    await message.answer(f"Текущий радиус: <b>{current_r}м</b>. Введите новый радиус в метрах:", parse_mode="HTML")
    await state.set_state(RegStates.waiting_for_radius)

@router.message(RegStates.waiting_for_radius)
async def admin_process_radius(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID: return
    try: new_radius = int(message.text.strip())
    except ValueError: return await message.answer("❌ Введите корректное число.")
    await set_setting(get_db_pool(), 'radius', new_radius)
    await state.clear()
    await message.answer(f"✅ Новый радиус: <b>{new_radius}м</b>", parse_mode="HTML")

@router.message(F.text == "📁 Лекции на Google Диске")
async def show_lectures_link(message: Message):
    await message.answer(
        "📚 **Материалы и лекции:**\n\n"
        "Все загруженные лекции и файлы по предметам вы можете найти в общей папке:\n"
        "👉 [Открыть папку с лекциями на Google Диске](https://drive.google.com/drive/folders/1282un1P5x8Qk0tejGYAUjj-cPU_k1JxQ)",
        parse_mode="Markdown"
    )

DEFAULT_UPDATE_TEXT = (
    "🚀 <b>Большое обновление бота: Сдача СРО и лабораторных!</b>\n\n"
    "Теперь вы можете сдавать выполненные работы прямо через Telegram, а бот автоматически загрузит их на Google Диск по нужным папкам.\n\n"
    "📌 <b>Как это работает:</b>\n"
    "1️⃣ Нажмите кнопку <b>«📤 Сдать СРО»</b> в главном меню.\n"
    "2️⃣ <b>Выберите предмет</b> из предложенного списка.\n"
    "3️⃣ <b>Выберите номер СРО</b> (например, <i>СРО 1</i>, <i>СРО 2</i>) или нажмите <i>«Ввести другое название»</i>, чтобы создать папку с темой (например, <i>Лабораторная 3</i> или <i>Курсовая</i>).\n"
    "4️⃣ <b>Отправьте файл или альбом файлов</b> (Word, PDF, фото, архив) — бот сохранит их на Диске.\n\n"
    "🔄 <b>Дозагрузка файлов:</b>\n"
    "Если вы забыли прикрепить файл или хотите дослать дополнение, просто выберите предмет ещё раз — бот покажет ваши созданные папки, и вы сможете отправить работу прямо в них без дублирования!\n\n"
    "<i>Успешной учёбы! 🎓</i>"
)

# Меню рассылки
@router.message(F.text == "📢 Рассылка обновления")
async def start_broadcast_menu(message: Message, state: FSMContext):
    if message.from_user.id != ADMIN_ID:
        return

    preview_kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🚀 Отправить готовый шаблон", callback_data="bc_send_default")],
        [InlineKeyboardButton(text="✏️ Написать свой текст", callback_data="bc_write_custom")],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="bc_cancel")]
    ])

    await message.answer(
        f"📢 <b>Предпросмотр сообщения об обновлении:</b>\n\n"
        f"----------------------------------------\n"
        f"{DEFAULT_UPDATE_TEXT}\n"
        f"----------------------------------------\n\n"
        f"Отправить этот текст всем студентам или написать свой?",
        reply_markup=preview_kb,
        parse_mode="HTML"
    )

@router.callback_query(F.data == "bc_cancel")
async def cancel_broadcast(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("❌ Рассылка отменена.")
    await callback.answer()

@router.callback_query(F.data == "bc_write_custom")
async def ask_custom_broadcast(callback: CallbackQuery, state: FSMContext):
    await state.set_state(BroadcastStates.waiting_for_custom_text)
    await callback.message.edit_text(
        "✏️ Отправьте сообщение, которое хотите разослать всем студентам (поддерживается HTML-разметка).\n\n"
        "Для отмены отправьте /cancel",
        parse_mode="HTML"
    )
    await callback.answer()

@router.message(BroadcastStates.waiting_for_custom_text, F.text == "/cancel")
async def cancel_custom_broadcast(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("❌ Рассылка отменена.")

@router.message(BroadcastStates.waiting_for_custom_text, F.text)
async def process_custom_broadcast(message: Message, state: FSMContext, bot: Bot):
    custom_text = message.text
    await state.clear()
    await run_broadcast(bot, message.chat.id, custom_text)

@router.callback_query(F.data == "bc_send_default")
async def send_default_broadcast(callback: CallbackQuery, bot: Bot):
    await callback.message.edit_text("⏳ Запускаю рассылку обновления студентам...")
    await callback.answer()
    await run_broadcast(bot, callback.message.chat.id, DEFAULT_UPDATE_TEXT)

async def run_broadcast(bot: Bot, admin_chat_id: int, text_to_send: str):
    pool = get_db_pool()
    if not pool:
        return await bot.send_message(admin_chat_id, "⚠️ Ошибка подключения к базе данных.")

    async with pool.acquire() as conn:
        students = await conn.fetch("SELECT telegram_id, full_name FROM students")

    if not students:
        return await bot.send_message(admin_chat_id, "📁 В базе нет зарегистрированных студентов.")

    success_count = 0
    fail_count = 0

    progress_msg = await bot.send_message(
        admin_chat_id, 
        f"📤 Рассылка запущена для <b>{len(students)}</b> студентов...", 
        parse_mode="HTML"
    )

    for student in students:
        try:
            await bot.send_message(student['telegram_id'], text_to_send, parse_mode="HTML")
            success_count += 1
            await asyncio.sleep(0.05)  # Защита от лимитов Telegram API
        except Exception:
            fail_count += 1

    await progress_msg.edit_text(
        f"✅ <b>Рассылка завершена!</b>\n\n"
        f"📊 <b>Результаты:</b>\n"
        f"• Успешно доставлено: <b>{success_count}</b>\n"
        f"• Не удалось доставить (заблокировали бота): <b>{fail_count}</b>",
        parse_mode="HTML"
    )

# Загрузка расписания через Excel-файл напрямую от админа (обход блокировки 403)
@router.message(
    F.from_user.id == ADMIN_ID,
    F.document,
    F.document.file_name,
    F.document.file_name.lower().endswith((".xlsx", ".xls"))
)
async def admin_upload_schedule_excel(message: Message, bot: Bot):
    status_msg = await message.answer("⏳ Скачиваю и обрабатываю файл расписания...")
    
    try:
        tg_file = await bot.get_file(message.document.file_id)
        downloaded_file = await bot.download_file(tg_file.file_path)
        
        # Сохраняем как локальный файл расписания
        with open(LOCAL_FILE_NAME, "wb") as f:
            f.write(downloaded_file.getvalue())

        # Парсим через parser.py
        parsed_lessons = await asyncio.to_thread(parse_excel_schedule)

        async with get_db_pool().acquire() as conn:
            await conn.execute("TRUNCATE TABLE schedule")
            for item in parsed_lessons:
                await conn.execute("""
                    INSERT INTO schedule (day_of_week, time_start, time_end, subject, lesson_type, teacher, room)
                    VALUES ($1, $2, $3, $4, $5, $6, $7)
                """, *item)

        summary = (
            f"🎉 <b>Расписание успешно обновлено из файла!</b>\n\n"
            f"👥 Группа: <code>{TARGET_GROUP}</code>\n"
            f"📊 Всего предметов/пар: <b>{len(parsed_lessons)}</b>"
        )
        await status_msg.edit_text(summary, parse_mode="HTML")

    except Exception as e:
        await status_msg.edit_text(f"❌ <b>Ошибка при разборе файла:</b>\n<code>{e}</code>", parse_mode="HTML")