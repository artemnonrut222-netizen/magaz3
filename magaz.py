#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RAWWEAR Telegram Shop Bot
Финальная версия с исправлением ошибки NOT NULL constraint
"""

import asyncio
import logging
import os
import sqlite3
from contextlib import contextmanager
from typing import List, Optional, Dict, Any

from aiogram import Bot, Dispatcher, types, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton
)
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

# -------------------- CONFIG --------------------
load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN not set in environment")

ADMIN_IDS_STR = os.getenv("ADMIN_IDS", "")
ADMIN_IDS = [int(x.strip()) for x in ADMIN_IDS_STR.split(",") if x.strip()]

BOT_AVATAR_FILE_ID = os.getenv("BOT_AVATAR_FILE_ID", "")
DATABASE = "shop.db"

# -------------------- LOGGING --------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s"
)
logger = logging.getLogger(__name__)

# -------------------- СТАТУСЫ ЗАКАЗОВ НА РУССКОМ --------------------
ORDER_STATUSES = {
    'new': '🟡 Новый',
    'processing': '🟠 В обработке',
    'shipped': '🔵 Отправлен',
    'completed': '✅ Завершён',
    'cancelled': '❌ Отменён'
}

# -------------------- DATABASE --------------------
@contextmanager
def db_connection():
    conn = sqlite3.connect(DATABASE)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception as e:
        conn.rollback()
        logger.error(f"Database error: {e}")
        raise
    finally:
        conn.close()

def init_db():
    """Создание таблиц с категориями и подкатегориями, миграция существующей БД"""
    with db_connection() as conn:
        cursor = conn.cursor()

        # Пользователи
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE NOT NULL,
                username TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Категории
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL
            )
        """)

        # Подкатегории
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS subcategories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                UNIQUE(category_id, name),
                FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE CASCADE
            )
        """)

        # Товары - сначала проверим, есть ли старая таблица с category_id
        cursor.execute("PRAGMA table_info(products)")
        columns = [col[1] for col in cursor.fetchall()]
        
        if 'category_id' in columns:
            # Если есть колонка category_id, пересоздаём таблицу без неё
            logger.info("Detected legacy category_id column, recreating products table")
            cursor.execute("ALTER TABLE products RENAME TO products_old")
            cursor.execute("""
                CREATE TABLE products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    description TEXT,
                    price INTEGER NOT NULL,
                    sizes TEXT,
                    subcategory_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (subcategory_id) REFERENCES subcategories(id) ON DELETE SET NULL
                )
            """)
            cursor.execute("""
                INSERT INTO products (id, name, description, price, sizes, subcategory_id, created_at)
                SELECT id, name, description, price, sizes, subcategory_id, created_at FROM products_old
            """)
            cursor.execute("DROP TABLE products_old")
            logger.info("Products table recreated successfully")
        else:
            # Создаём таблицу, если её нет
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS products (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    description TEXT,
                    price INTEGER NOT NULL,
                    sizes TEXT,
                    subcategory_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (subcategory_id) REFERENCES subcategories(id) ON DELETE SET NULL
                )
            """)

        # Изображения товаров
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS product_images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                file_id TEXT NOT NULL,
                position INTEGER DEFAULT 0,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            )
        """)

        # Корзина
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS cart (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                size TEXT,
                quantity INTEGER DEFAULT 1,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
            )
        """)

        # Заказы
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                status TEXT DEFAULT 'new',
                total_price INTEGER NOT NULL,
                contact TEXT,
                address TEXT,
                comment TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Позиции заказа
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                product_id INTEGER NOT NULL,
                size TEXT,
                quantity INTEGER NOT NULL,
                price INTEGER NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(id) ON DELETE CASCADE,
                FOREIGN KEY (product_id) REFERENCES products(id)
            )
        """)

        # Индексы
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_cart_user ON cart(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_product_images_product ON product_images(product_id)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_products_subcategory ON products(subcategory_id)")

        # Заполнение начальными данными
        for cat_name in ['Одежда', 'Обувь', 'Аксессуары']:
            cursor.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (cat_name,))

        cursor.execute("SELECT id, name FROM categories")
        cat_map = {row['name']: row['id'] for row in cursor.fetchall()}

        clothes_subs = [
            ('Куртки', cat_map['Одежда']),
            ('Джинсы/Брюки', cat_map['Одежда']),
            ('Футболки/Майки', cat_map['Одежда']),
            ('Худи/Зипки', cat_map['Одежда']),
            ('Свитшоты/Лонгсливы', cat_map['Одежда']),
            ('Шорты', cat_map['Одежда']),
            ('Свитеры', cat_map['Одежда'])
        ]
        shoes_subs = [
            ('Кроссовки', cat_map['Обувь']),
            ('Кеды', cat_map['Обувь']),
            ('Прочее', cat_map['Обувь'])
        ]
        accessories_subs = [
            ('Шапки', cat_map['Аксессуары']),
            ('Очки', cat_map['Аксессуары']),
            ('Ремни', cat_map['Аксессуары']),
            ('Сумки', cat_map['Аксессуары']),
            ('Кепки', cat_map['Аксессуары']),
            ('Рюкзаки', cat_map['Аксессуары']),
            ('Украшения', cat_map['Аксессуары'])
        ]

        for sub_name, cat_id in clothes_subs + shoes_subs + accessories_subs:
            cursor.execute(
                "INSERT OR IGNORE INTO subcategories (category_id, name) VALUES (?, ?)",
                (cat_id, sub_name)
            )

        # Удаление дублей
        cursor.execute("""
            DELETE FROM subcategories
            WHERE id NOT IN (
                SELECT MIN(id) FROM subcategories GROUP BY category_id, name
            )
        """)

# -------------------- DATABASE FUNCTIONS --------------------
def add_user(telegram_id: int, username: str = None):
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO users (telegram_id, username) VALUES (?, ?)",
            (telegram_id, username)
        )

def get_all_products(offset: int = 0, limit: int = 10) -> List[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, name, price FROM products ORDER BY name LIMIT ? OFFSET ?",
            (limit, offset)
        )
        return [dict(row) for row in cursor.fetchall()]

def count_all_products() -> int:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM products")
        return cursor.fetchone()[0]

def get_product(product_id: int) -> Optional[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, name, description, price, sizes, subcategory_id FROM products WHERE id = ?",
            (product_id,)
        )
        row = cursor.fetchone()
        return dict(row) if row else None

def add_product(name: str, description: str, price: int, sizes: str, subcategory_id: Optional[int] = None) -> int:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO products (name, description, price, sizes, subcategory_id) VALUES (?, ?, ?, ?, ?)",
            (name, description, price, sizes, subcategory_id)
        )
        return cursor.lastrowid

def delete_product(product_id: int):
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM products WHERE id = ?", (product_id,))

def add_product_image(product_id: int, file_id: str, position: int = 0):
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT INTO product_images (product_id, file_id, position) VALUES (?, ?, ?)",
            (product_id, file_id, position)
        )

def get_product_images(product_id: int) -> List[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, file_id, position FROM product_images WHERE product_id = ? ORDER BY position",
            (product_id,)
        )
        return [dict(row) for row in cursor.fetchall()]

def delete_product_images(product_id: int):
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM product_images WHERE product_id = ?", (product_id,))

def search_products(query: str, limit: int = 10, offset: int = 0) -> List[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, name, price FROM products WHERE name LIKE ? ORDER BY name LIMIT ? OFFSET ?",
            (f"%{query}%", limit, offset)
        )
        return [dict(row) for row in cursor.fetchall()]

def count_search_products(query: str) -> int:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM products WHERE name LIKE ?", (f"%{query}%",))
        return cursor.fetchone()[0]

def get_cart(user_id: int) -> List[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT cart.id, cart.product_id, cart.size, cart.quantity,
                   products.name, products.price
            FROM cart
            JOIN products ON cart.product_id = products.id
            WHERE cart.user_id = ?
        """, (user_id,))
        rows = cursor.fetchall()
        cart_items = []
        for row in rows:
            item = dict(row)
            item['total'] = item['price'] * item['quantity']
            cart_items.append(item)
        return cart_items

def add_to_cart(user_id: int, product_id: int, size: str = None) -> bool:
    with db_connection() as conn:
        cursor = conn.cursor()
        product = get_product(product_id)
        if not product:
            return False
        cursor.execute(
            "SELECT id, quantity FROM cart WHERE user_id = ? AND product_id = ? AND size IS ?",
            (user_id, product_id, size)
        )
        existing = cursor.fetchone()
        if existing:
            cursor.execute(
                "UPDATE cart SET quantity = quantity + 1 WHERE id = ?",
                (existing['id'],)
            )
        else:
            cursor.execute(
                "INSERT INTO cart (user_id, product_id, size) VALUES (?, ?, ?)",
                (user_id, product_id, size)
            )
        return True

def update_cart_quantity(cart_item_id: int, delta: int) -> bool:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT quantity FROM cart WHERE id = ?", (cart_item_id,))
        row = cursor.fetchone()
        if not row:
            return False
        new_qty = row['quantity'] + delta
        if new_qty <= 0:
            cursor.execute("DELETE FROM cart WHERE id = ?", (cart_item_id,))
        else:
            cursor.execute("UPDATE cart SET quantity = ? WHERE id = ?", (new_qty, cart_item_id))
        return True

def remove_from_cart(cart_item_id: int):
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM cart WHERE id = ?", (cart_item_id,))

def clear_cart(user_id: int):
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM cart WHERE user_id = ?", (user_id,))

def create_order(user_id: int, contact: str, address: str, comment: str = "") -> Optional[int]:
    cart_items = get_cart(user_id)
    if not cart_items:
        return None
    total_price = sum(item['price'] * item['quantity'] for item in cart_items)
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO orders (user_id, total_price, contact, address, comment, status)
            VALUES (?, ?, ?, ?, ?, 'new')
        """, (user_id, total_price, contact, address, comment))
        order_id = cursor.lastrowid
        for item in cart_items:
            cursor.execute("""
                INSERT INTO order_items (order_id, product_id, size, quantity, price)
                VALUES (?, ?, ?, ?, ?)
            """, (order_id, item['product_id'], item['size'], item['quantity'], item['price']))
        cursor.execute("DELETE FROM cart WHERE user_id = ?", (user_id,))
    return order_id

def get_orders(status: Optional[str] = None) -> List[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        if status:
            cursor.execute("""
                SELECT o.*, u.username
                FROM orders o
                LEFT JOIN users u ON o.user_id = u.telegram_id
                WHERE o.status = ?
                ORDER BY o.created_at DESC
            """, (status,))
        else:
            cursor.execute("""
                SELECT o.*, u.username
                FROM orders o
                LEFT JOIN users u ON o.user_id = u.telegram_id
                ORDER BY o.created_at DESC
            """)
        orders = [dict(row) for row in cursor.fetchall()]
        for order in orders:
            cursor.execute("""
                SELECT oi.*, p.name
                FROM order_items oi
                JOIN products p ON oi.product_id = p.id
                WHERE oi.order_id = ?
            """, (order['id'],))
            order['items'] = [dict(row) for row in cursor.fetchall()]
        return orders

def get_user_orders(user_id: int) -> List[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT o.*, u.username
            FROM orders o
            LEFT JOIN users u ON o.user_id = u.telegram_id
            WHERE o.user_id = ?
            ORDER BY o.created_at DESC
        """, (user_id,))
        orders = [dict(row) for row in cursor.fetchall()]
        for order in orders:
            cursor.execute("""
                SELECT oi.*, p.name
                FROM order_items oi
                JOIN products p ON oi.product_id = p.id
                WHERE oi.order_id = ?
            """, (order['id'],))
            order['items'] = [dict(row) for row in cursor.fetchall()]
        return orders

def update_order_status(order_id: int, status: str) -> bool:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        return cursor.rowcount > 0

def get_order(order_id: int) -> Optional[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM orders WHERE id = ?", (order_id,))
        order = cursor.fetchone()
        if not order:
            return None
        order = dict(order)
        cursor.execute("""
            SELECT oi.*, p.name
            FROM order_items oi
            JOIN products p ON oi.product_id = p.id
            WHERE oi.order_id = ?
        """, (order_id,))
        order['items'] = [dict(row) for row in cursor.fetchall()]
        return order

def get_statistics() -> Dict[str, Any]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM users")
        users = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM products")
        products = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM orders")
        orders = cursor.fetchone()[0]
        cursor.execute("SELECT SUM(total_price) FROM orders WHERE status = 'completed'")
        revenue = cursor.fetchone()[0] or 0
        return {
            "users": users,
            "products": products,
            "orders": orders,
            "revenue": revenue
        }

# -------------------- ФУНКЦИИ ДЛЯ КАТЕГОРИЙ/ПОДКАТЕГОРИЙ --------------------
def get_all_categories() -> List[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id, name FROM categories ORDER BY name")
        return [dict(row) for row in cursor.fetchall()]

def get_subcategories(category_id: int) -> List[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, name FROM subcategories WHERE category_id = ? ORDER BY name",
            (category_id,)
        )
        return [dict(row) for row in cursor.fetchall()]

def get_all_subcategories_with_category() -> List[Dict[str, Any]]:
    """Возвращает все подкатегории с названием категории для отображения в админке"""
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT s.id, s.name, c.name as category_name
            FROM subcategories s
            JOIN categories c ON s.category_id = c.id
            ORDER BY c.name, s.name
        """)
        return [dict(row) for row in cursor.fetchall()]

def get_products_by_subcategory(subcategory_id: int, offset: int = 0, limit: int = 10) -> List[Dict[str, Any]]:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, name, price FROM products WHERE subcategory_id = ? ORDER BY name LIMIT ? OFFSET ?",
            (subcategory_id, limit, offset)
        )
        return [dict(row) for row in cursor.fetchall()]

def count_products_by_subcategory(subcategory_id: int) -> int:
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM products WHERE subcategory_id = ?", (subcategory_id,))
        return cursor.fetchone()[0]

# -------------------- KEYBOARDS --------------------
def get_main_menu_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    buttons = [
        [KeyboardButton(text="🛍 Ассортимент")],
        [KeyboardButton(text="🛒 Корзина"), KeyboardButton(text="📦 Мои заказы")],
        [KeyboardButton(text="ℹ️ О нас"), KeyboardButton(text="📞 Поддержка")]
    ]
    if is_admin:
        buttons.append([KeyboardButton(text="🔧 Админ панель")])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)

def admin_menu_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(InlineKeyboardButton(text="➕ Добавить товар", callback_data="admin_add_product"))
    builder.row(InlineKeyboardButton(text="🗑 Удалить товар", callback_data="admin_delete_product"))
    builder.row(InlineKeyboardButton(text="📦 Заказы", callback_data="admin_orders"))
    builder.row(InlineKeyboardButton(text="📊 Статистика", callback_data="admin_stats"))
    builder.row(InlineKeyboardButton(text="🔙 Выход", callback_data="back_to_main"))
    return builder.as_markup()

def assortment_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    categories = get_all_categories()
    for cat in categories:
        if cat['name'] == 'Одежда':
            builder.row(InlineKeyboardButton(text="👕 Одежда", callback_data=f"cat_{cat['id']}"))
        elif cat['name'] == 'Обувь':
            builder.row(InlineKeyboardButton(text="👟 Обувь", callback_data=f"cat_{cat['id']}"))
        elif cat['name'] == 'Аксессуары':
            builder.row(InlineKeyboardButton(text="🎒 Аксессуары", callback_data=f"cat_{cat['id']}"))
    builder.row(InlineKeyboardButton(text="🔙 Назад", callback_data="back_to_main"))
    return builder.as_markup()

def subcategories_keyboard(subcategories: List[Dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for sub in subcategories:
        builder.row(InlineKeyboardButton(
            text=sub['name'],
            callback_data=f"subcat_{sub['id']}"
        ))
    builder.row(InlineKeyboardButton(text="🔙 К категориям", callback_data="back_to_assortment"))
    return builder.as_markup()

def products_keyboard(products: List[Dict[str, Any]], page: int, total_pages: int, subcategory_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for prod in products:
        builder.row(InlineKeyboardButton(
            text=f"{prod['name']} - {prod['price']} ₽",
            callback_data=f"prod_{prod['id']}_{subcategory_id}"
        ))

    nav_buttons = []
    if page > 1:
        nav_buttons.append(InlineKeyboardButton(text="⬅️", callback_data=f"subcat_prod_page_{subcategory_id}_{page-1}"))
    nav_buttons.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data="ignore"))
    if page < total_pages:
        nav_buttons.append(InlineKeyboardButton(text="➡️", callback_data=f"subcat_prod_page_{subcategory_id}_{page+1}"))

    if nav_buttons:
        builder.row(*nav_buttons)

    builder.row(InlineKeyboardButton(text="🔙 К подкатегориям", callback_data=f"back_to_subcats_{subcategory_id}"))
    return builder.as_markup()

def product_detail_keyboard(
    product_id: int,
    sizes: List[str],
    current_image: int,
    total_images: int,
    subcategory_id: Optional[int] = None
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()

    if sizes:
        size_buttons = [InlineKeyboardButton(text=s, callback_data=f"size_{product_id}_{s}") for s in sizes]
        for i in range(0, len(size_buttons), 3):
            builder.row(*size_buttons[i:i+3])

    if total_images > 1:
        nav_photo = []
        if current_image > 1:
            nav_photo.append(InlineKeyboardButton(text="⬅️", callback_data=f"photo_{product_id}_{current_image-1}"))
        nav_photo.append(InlineKeyboardButton(text=f"{current_image}/{total_images}", callback_data="ignore"))
        if current_image < total_images:
            nav_photo.append(InlineKeyboardButton(text="➡️", callback_data=f"photo_{product_id}_{current_image+1}"))
        builder.row(*nav_photo)

    builder.row(InlineKeyboardButton(text="➕ Добавить в корзину", callback_data=f"add_{product_id}_"))

    if subcategory_id:
        builder.row(InlineKeyboardButton(text="🔙 К товарам", callback_data=f"back_to_subcat_products_{subcategory_id}"))
    else:
        builder.row(InlineKeyboardButton(text="🔙 К товарам", callback_data="back_to_products_all"))
    return builder.as_markup()

def cart_keyboard(cart_items: List[Dict[str, Any]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for item in cart_items:
        row = [
            InlineKeyboardButton(text="➖", callback_data=f"cart_dec_{item['id']}"),
            InlineKeyboardButton(text=f"{item['name'][:12]}... {item.get('size','')} x{item['quantity']}", callback_data="ignore"),
            InlineKeyboardButton(text="➕", callback_data=f"cart_inc_{item['id']}"),
            InlineKeyboardButton(text="❌", callback_data=f"cart_del_{item['id']}")
        ]
        builder.row(*row)

    builder.row(
        InlineKeyboardButton(text="🗑 Очистить", callback_data="cart_clear"),
        InlineKeyboardButton(text="✅ Оформить", callback_data="checkout")
    )
    builder.row(InlineKeyboardButton(text="🔙 В ассортимент", callback_data="back_to_assortment"))
    return builder.as_markup()

def checkout_confirm_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="✅ Подтвердить", callback_data="checkout_confirm"),
        InlineKeyboardButton(text="❌ Отменить", callback_data="checkout_cancel")
    )
    return builder.as_markup()

def admin_orders_keyboard(orders: List[Dict[str, Any]], page: int = 1, total_pages: int = 1) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for order in orders:
        status_display = ORDER_STATUSES.get(order['status'], order['status'])
        builder.row(InlineKeyboardButton(
            text=f"Заказ #{order['id']} ({status_display}) - {order['total_price']} ₽",
            callback_data=f"admin_order_{order['id']}"
        ))
    nav_buttons = []
    if page > 1:
        nav_buttons.append(InlineKeyboardButton(text="⬅️", callback_data=f"admin_orders_page_{page-1}"))
    nav_buttons.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data="ignore"))
    if page < total_pages:
        nav_buttons.append(InlineKeyboardButton(text="➡️", callback_data=f"admin_orders_page_{page+1}"))
    if nav_buttons:
        builder.row(*nav_buttons)
    builder.row(InlineKeyboardButton(text="🔙 В админку", callback_data="admin_back"))
    return builder.as_markup()

def admin_order_detail_keyboard(order_id: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    statuses = [
        ('new', '🟡 Новый'),
        ('processing', '🟠 В обработке'),
        ('shipped', '🔵 Отправлен'),
        ('completed', '✅ Завершён'),
        ('cancelled', '❌ Отменён')
    ]
    status_buttons = []
    for status_key, status_name in statuses:
        status_buttons.append(InlineKeyboardButton(
            text=status_name,
            callback_data=f"set_status_{order_id}_{status_key}"
        ))
    for i in range(0, len(status_buttons), 2):
        builder.row(*status_buttons[i:i+2])
    builder.row(InlineKeyboardButton(text="🔙 К заказам", callback_data="admin_orders"))
    return builder.as_markup()

def search_keyboard(results: List[Dict[str, Any]], page: int, total_pages: int, query: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for prod in results:
        builder.row(InlineKeyboardButton(
            text=f"{prod['name']} - {prod['price']} ₽",
            callback_data=f"prod_{prod['id']}_0"
        ))
    nav_buttons = []
    if page > 1:
        nav_buttons.append(InlineKeyboardButton(text="⬅️", callback_data=f"search_page_{query}_{page-1}"))
    nav_buttons.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data="ignore"))
    if page < total_pages:
        nav_buttons.append(InlineKeyboardButton(text="➡️", callback_data=f"search_page_{query}_{page+1}"))
    if nav_buttons:
        builder.row(*nav_buttons)
    builder.row(InlineKeyboardButton(text="🔙 Главное меню", callback_data="back_to_main"))
    return builder.as_markup()

def user_orders_keyboard(orders: List[Dict[str, Any]], page: int, total_pages: int) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for order in orders:
        status_display = ORDER_STATUSES.get(order['status'], order['status'])
        builder.row(InlineKeyboardButton(
            text=f"Заказ #{order['id']} {status_display} - {order['total_price']} ₽",
            callback_data=f"user_order_{order['id']}"
        ))
    nav_buttons = []
    if page > 1:
        nav_buttons.append(InlineKeyboardButton(text="⬅️", callback_data=f"user_orders_page_{page-1}"))
    nav_buttons.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data="ignore"))
    if page < total_pages:
        nav_buttons.append(InlineKeyboardButton(text="➡️", callback_data=f"user_orders_page_{page+1}"))
    if nav_buttons:
        builder.row(*nav_buttons)
    builder.row(InlineKeyboardButton(text="🔙 Главное меню", callback_data="back_to_main"))
    return builder.as_markup()

# -------------------- STATES --------------------
class AddProduct(StatesGroup):
    subcategory = State()        # выбор подкатегории
    name = State()
    description = State()
    price = State()
    sizes = State()
    photo = State()

class Checkout(StatesGroup):
    contact = State()
    address = State()
    comment = State()
    confirm = State()

class Search(StatesGroup):
    query = State()

# -------------------- SERVICES --------------------
async def notify_admins(bot: Bot, message: str, parse_mode: str = "HTML"):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, message, parse_mode=parse_mode)
        except Exception as e:
            logger.error(f"Failed to notify admin {admin_id}: {e}")

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS

def parse_sizes(sizes_str: str) -> List[str]:
    if not sizes_str:
        return []
    return [s.strip() for s in sizes_str.split(',') if s.strip()]

async def safe_edit_message(message: Message, text: str, reply_markup=None, parse_mode=ParseMode.MARKDOWN):
    try:
        await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            pass
        elif "message can't be edited" in str(e).lower():
            await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
        else:
            logger.error(f"Error editing message: {e}")
            raise

async def safe_edit_callback(callback: CallbackQuery, text: str, reply_markup=None, parse_mode=ParseMode.MARKDOWN):
    try:
        await callback.message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            await callback.answer("✅")
        elif "message can't be edited" in str(e).lower():
            await callback.message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
        else:
            logger.error(f"Error editing callback message: {e}")
            await callback.answer("❌ Ошибка")

async def safe_delete_message(message: Message):
    try:
        await message.delete()
    except (TelegramBadRequest, TelegramForbiddenError):
        pass

# -------------------- ВРЕМЕННЫЙ ХЕНДЛЕР ДЛЯ ПОЛУЧЕНИЯ ФОТО ID --------------------
async def cmd_get_my_photo_id(message: Message):
    if message.photo:
        file_id = message.photo[-1].file_id
        await message.answer(f"✅ Вот `file_id` этого фото:\n`{file_id}`")
    else:
        await message.answer("📸 Отправь фото, чтобы я показал его ID.")

# -------------------- ХЕНДЛЕРЫ --------------------
async def cmd_start(message: Message, bot: Bot):
    user_id = message.from_user.id
    username = message.from_user.username
    add_user(user_id, username)

    welcome_text = (
        "👋 Привет! Я ваш бот‑помощник телеграма RAWWEAR\n"
        "Помогу вам в выборе и заказе самой актуальной и качественной одежды⬇️"
    )

    if BOT_AVATAR_FILE_ID:
        try:
            await bot.send_photo(
                chat_id=message.chat.id,
                photo=BOT_AVATAR_FILE_ID,
                caption=welcome_text
            )
        except Exception as e:
            logger.error(f"Failed to send avatar: {e}")
            await message.answer(welcome_text)
    else:
        await message.answer(welcome_text)

    admin_flag = is_admin(user_id)
    await message.answer(
        "👇 Выберите действие:",
        reply_markup=get_main_menu_keyboard(admin_flag)
    )

async def cmd_search(message: Message, state: FSMContext):
    await state.set_state(Search.query)
    await message.answer("🔍 Введите название товара для поиска:")

async def search_query(message: Message, state: FSMContext):
    query = message.text.strip()
    if len(query) < 2:
        await message.answer("❌ Слишком короткий запрос. Введите минимум 2 символа.")
        return
    await state.clear()
    await show_search_results(message, query, page=1)

async def show_search_results(message: Message, query: str, page: int):
    offset = (page - 1) * 10
    results = search_products(query, limit=10, offset=offset)
    total = count_search_products(query)
    total_pages = (total + 9) // 10
    if not results:
        await message.answer("😕 Ничего не найдено.")
        return
    text = f"🔍 Результаты поиска по запросу «{query}» (стр. {page}/{total_pages}):"
    await message.answer(text, reply_markup=search_keyboard(results, page, total_pages, query))

async def handle_assortment(message: Message):
    await message.answer(
        "📂 Выберите категорию:",
        reply_markup=assortment_keyboard()
    )

async def handle_admin_panel(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return
    await message.answer("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())

async def handle_cart(message: Message):
    user_id = message.from_user.id
    cart_items = get_cart(user_id)
    if not cart_items:
        await message.answer("🛒 Ваша корзина пуста.")
        return
    text = "🛒 *Ваша корзина:*\n\n"
    total = 0
    for item in cart_items:
        text += f"• {item['name']} "
        if item['size']:
            text += f"(размер {item['size']}) "
        text += f"x{item['quantity']} = {item['price'] * item['quantity']} ₽\n"
        total += item['price'] * item['quantity']
    text += f"\n💰 *Итого: {total} ₽*"
    await message.answer(
        text,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=cart_keyboard(cart_items)
    )

async def handle_my_orders(message: Message):
    user_id = message.from_user.id
    orders = get_user_orders(user_id)
    if not orders:
        await message.answer("📭 У вас пока нет заказов.")
        return
    page = 1
    per_page = 5
    total_pages = (len(orders) + per_page - 1) // per_page
    start = (page - 1) * per_page
    end = start + per_page
    page_orders = orders[start:end]
    text = f"📦 *Ваши заказы* (стр. {page}/{total_pages}):\n\n"
    for order in page_orders:
        status_display = ORDER_STATUSES.get(order['status'], order['status'])
        text += f"• #{order['id']} от {order['created_at'][:10]} — {order['total_price']} ₽ ({status_display})\n"
    await message.answer(
        text,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=user_orders_keyboard(page_orders, page, total_pages)
    )

async def handle_about(message: Message):
    await message.answer(
        "ℹ️ *О нас*\n\n"
        "Мы — RAWWEAR, бренд уличной одежды.\n"
        "Работаем с 2025 года. Все товары сертифицированы.\n\n"
        "✨ Спасибо, что выбираете нас!",
        parse_mode=ParseMode.MARKDOWN
    )

async def handle_support(message: Message):
    await message.answer(
        "📞 Поддержка\n\n"
        "Если у вас возникли вопросы, напишите нам:\n"
        "📱 Telegram: @matpluuux\n"
        "⏰ Время работы: круглосуточно"
    )

# -------------------- ОБРАБОТЧИКИ КАТЕГОРИЙ/ПОДКАТЕГОРИЙ --------------------
async def callback_show_subcategories(callback: CallbackQuery):
    await callback.answer()
    category_id = int(callback.data.split('_')[1])
    subcategories = get_subcategories(category_id)
    if not subcategories:
        await callback.message.edit_text("😕 В этой категории пока нет подкатегорий.")
        return
    await safe_edit_callback(
        callback,
        "📂 Выберите подкатегорию:",
        reply_markup=subcategories_keyboard(subcategories)
    )

async def callback_show_products_by_subcategory(callback: CallbackQuery):
    await callback.answer()
    subcategory_id = int(callback.data.split('_')[1])
    await show_products_by_subcategory(callback.message, subcategory_id, page=1)

async def show_products_by_subcategory(message: Message, subcategory_id: int, page: int):
    offset = (page - 1) * 10
    products = get_products_by_subcategory(subcategory_id, offset=offset)
    total = count_products_by_subcategory(subcategory_id)
    total_pages = (total + 9) // 10

    if not products:
        await safe_edit_message(
            message,
            "📭 В этой подкатегории пока нет товаров.",
            reply_markup=InlineKeyboardBuilder().row(
                InlineKeyboardButton(text="🔙 К подкатегориям", callback_data=f"back_to_subcats_{subcategory_id}")
            ).as_markup()
        )
        return

    await safe_edit_message(
        message,
        f"📦 Товары (стр. {page}/{total_pages}):",
        reply_markup=products_keyboard(products, page, total_pages, subcategory_id)
    )

async def callback_subcat_products_page(callback: CallbackQuery):
    await callback.answer()
    parts = callback.data.split('_')
    subcategory_id = int(parts[3])
    page = int(parts[4])
    await show_products_by_subcategory(callback.message, subcategory_id, page)

async def callback_back_to_subcategories(callback: CallbackQuery):
    await callback.answer()
    subcategory_id = int(callback.data.split('_')[3])
    with db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT category_id FROM subcategories WHERE id = ?", (subcategory_id,))
        row = cursor.fetchone()
        if not row:
            await callback.message.edit_text("❌ Ошибка: подкатегория не найдена.")
            return
        category_id = row['category_id']
    subcategories = get_subcategories(category_id)
    await safe_edit_callback(
        callback,
        "📂 Выберите подкатегорию:",
        reply_markup=subcategories_keyboard(subcategories)
    )

async def callback_back_to_assortment(callback: CallbackQuery):
    await callback.answer()
    await safe_edit_callback(
        callback,
        "📂 Выберите категорию:",
        reply_markup=assortment_keyboard()
    )

# -------------------- ОБРАБОТЧИКИ ТОВАРОВ --------------------
async def callback_product(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    parts = callback.data.split('_')
    prod_id = int(parts[1])
    subcategory_id = int(parts[2]) if len(parts) > 2 and parts[2] != '0' else None
    product = get_product(prod_id)
    if not product:
        await callback.message.edit_text("❌ Товар не найден.")
        return

    sizes_list = parse_sizes(product['sizes'])
    images = get_product_images(prod_id)

    if not images:
        text = f"🧥 *{product['name']}*\n\n"
        text += f"💰 *Цена:* {product['price']} ₽\n"
        text += f"📝 *Описание:* {product['description']}\n"
        if sizes_list:
            text += f"📏 *Размеры:* {', '.join(sizes_list)}\n"
        else:
            text += "📏 Размеры: единый размер.\n"
        keyboard = product_detail_keyboard(prod_id, sizes_list, 0, 0, subcategory_id)
        await safe_edit_callback(callback, text, reply_markup=keyboard, parse_mode=ParseMode.MARKDOWN)
    else:
        current = 1
        total = len(images)
        img = images[0]
        text = f"🧥 *{product['name']}*\n\n"
        text += f"💰 *Цена:* {product['price']} ₽\n"
        text += f"📝 *Описание:* {product['description']}\n"
        if sizes_list:
            text += f"📏 *Размеры:* {', '.join(sizes_list)}\n"
        else:
            text += "📏 Размеры: единый размер.\n"
        keyboard = product_detail_keyboard(prod_id, sizes_list, current, total, subcategory_id)
        await safe_delete_message(callback.message)
        await bot.send_photo(
            chat_id=callback.message.chat.id,
            photo=img['file_id'],
            caption=text,
            parse_mode=ParseMode.MARKDOWN,
            reply_markup=keyboard
        )

async def callback_product_photo_nav(callback: CallbackQuery, bot: Bot):
    await callback.answer()
    parts = callback.data.split('_')
    prod_id = int(parts[1])
    target = int(parts[2])
    product = get_product(prod_id)
    if not product:
        await callback.message.edit_text("❌ Товар не найден.")
        return

    images = get_product_images(prod_id)
    if not images or target < 1 or target > len(images):
        await callback.answer("❌ Изображение не найдено.")
        return

    sizes_list = parse_sizes(product['sizes'])
    img = images[target - 1]
    text = f"🧥 *{product['name']}*\n\n"
    text += f"💰 *Цена:* {product['price']} ₽\n"
    text += f"📝 *Описание:* {product['description']}\n"
    if sizes_list:
        text += f"📏 *Размеры:* {', '.join(sizes_list)}\n"
    else:
        text += "📏 Размеры: единый размер.\n"
    keyboard = product_detail_keyboard(prod_id, sizes_list, target, len(images), product.get('subcategory_id'))

    try:
        await callback.message.edit_media(
            types.InputMediaPhoto(media=img['file_id'], caption=text, parse_mode=ParseMode.MARKDOWN),
            reply_markup=keyboard
        )
    except TelegramBadRequest as e:
        if "message is not modified" in str(e).lower():
            await callback.answer()
        else:
            await safe_delete_message(callback.message)
            await bot.send_photo(
                chat_id=callback.message.chat.id,
                photo=img['file_id'],
                caption=text,
                parse_mode=ParseMode.MARKDOWN,
                reply_markup=keyboard
            )

async def callback_size(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    parts = callback.data.split('_')
    prod_id = int(parts[1])
    size = parts[2]
    await state.update_data(selected_size=size, selected_product=prod_id)
    await callback.message.answer(f"📏 Выбран размер {size}. Теперь нажмите «➕ Добавить в корзину».")

async def callback_add_to_cart(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    parts = callback.data.split('_')
    prod_id = int(parts[1])
    data = await state.get_data()
    size = data.get('selected_size')
    success = add_to_cart(callback.from_user.id, prod_id, size)
    await state.clear()
    if success:
        await callback.message.answer("✅ Товар добавлен в корзину.")
    else:
        await callback.message.answer("❌ Не удалось добавить товар.")

async def callback_back_to_subcat_products(callback: CallbackQuery):
    await callback.answer()
    subcategory_id = int(callback.data.split('_')[4])
    await show_products_by_subcategory(callback.message, subcategory_id, page=1)

async def callback_back_to_products_all(callback: CallbackQuery):
    await callback.answer()
    await callback_back_to_assortment(callback)

# -------------------- ОБРАБОТЧИКИ КОРЗИНЫ --------------------
async def cart_increase(callback: CallbackQuery):
    await callback.answer()
    item_id = int(callback.data.split('_')[2])
    update_cart_quantity(item_id, delta=1)
    await update_cart_message(callback)

async def cart_decrease(callback: CallbackQuery):
    await callback.answer()
    item_id = int(callback.data.split('_')[2])
    update_cart_quantity(item_id, delta=-1)
    await update_cart_message(callback)

async def cart_delete(callback: CallbackQuery):
    await callback.answer()
    item_id = int(callback.data.split('_')[2])
    remove_from_cart(item_id)
    await update_cart_message(callback)

async def cart_clear(callback: CallbackQuery):
    await callback.answer()
    clear_cart(callback.from_user.id)
    await safe_edit_callback(callback, "🛒 Корзина очищена.")

async def update_cart_message(callback: CallbackQuery):
    user_id = callback.from_user.id
    cart_items = get_cart(user_id)
    if not cart_items:
        await safe_edit_callback(callback, "🛒 Корзина пуста.")
        return
    text = "🛒 *Ваша корзина:*\n\n"
    total = 0
    for item in cart_items:
        text += f"• {item['name']} "
        if item['size']:
            text += f"(размер {item['size']}) "
        text += f"x{item['quantity']} = {item['price'] * item['quantity']} ₽\n"
        total += item['price'] * item['quantity']
    text += f"\n💰 *Итого: {total} ₽*"
    await safe_edit_callback(
        callback,
        text,
        reply_markup=cart_keyboard(cart_items),
        parse_mode=ParseMode.MARKDOWN
    )

# -------------------- ОБРАБОТЧИКИ ОФОРМЛЕНИЯ ЗАКАЗА --------------------
async def callback_checkout(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    user_id = callback.from_user.id
    cart_items = get_cart(user_id)
    if not cart_items:
        await callback.message.answer("🛒 Корзина пуста.")
        return
    await state.set_state(Checkout.contact)
    await callback.message.answer(
        "📞 Напишите свой юзернейм или номер телефона, чтобы мы могли связаться с вами."
    )

async def checkout_contact(message: Message, state: FSMContext):
    contact = message.text.strip()
    await state.update_data(contact=contact)
    await state.set_state(Checkout.address)
    await message.answer("🏙 Введите ваш город и адрес доставки.")

async def checkout_address(message: Message, state: FSMContext):
    address = message.text.strip()
    await state.update_data(address=address)
    await state.set_state(Checkout.comment)
    await message.answer("📝 Введите комментарий к заказу (необязательно). Можно отправить прочерк '-'.")

async def checkout_comment(message: Message, state: FSMContext):
    comment = message.text.strip()
    if comment == '-':
        comment = ""
    await state.update_data(comment=comment)
    data = await state.get_data()
    user_id = message.from_user.id
    cart_items = get_cart(user_id)
    if not cart_items:
        await message.answer("🛒 Корзина пуста. Заказ отменён.")
        await state.clear()
        return
    text = "📦 *Проверьте данные заказа:*\n\n"
    text += f"📞 *Контакт:* {data['contact']}\n"
    text += f"🏙 *Адрес:* {data['address']}\n"
    if data['comment']:
        text += f"📝 *Комментарий:* {data['comment']}\n"
    text += "\n🛍 *Состав корзины:*\n"
    total = 0
    for item in cart_items:
        text += f"• {item['name']} "
        if item['size']:
            text += f"(размер {item['size']}) "
        text += f"x{item['quantity']} = {item['price'] * item['quantity']} ₽\n"
        total += item['price'] * item['quantity']
    text += f"\n💰 *Итого: {total} ₽*"
    await state.set_state(Checkout.confirm)
    await message.answer(
        text,
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=checkout_confirm_keyboard()
    )

async def checkout_confirm(callback: CallbackQuery, state: FSMContext, bot: Bot):
    await callback.answer()
    data = await state.get_data()
    user_id = callback.from_user.id
    order_id = create_order(user_id, data['contact'], data['address'], data.get('comment', ''))
    await state.clear()
    if order_id:
        await callback.message.edit_text("✅ Заказ успешно оформлен! Мы свяжемся с вами для подтверждения.")
        order = get_order(order_id)
        items_text = ""
        for item in order['items']:
            items_text += f"• {item['name']} x{item['quantity']} = {item['price']*item['quantity']} ₽\n"
        admin_msg = (
            f"🆕 *Новый заказ #{order_id}*\n\n"
            f"👤 *Пользователь:* {callback.from_user.full_name} (@{callback.from_user.username})\n"
            f"📞 *Контакт:* {order['contact']}\n"
            f"🏙 *Адрес:* {order['address']}\n"
            f"📝 *Комментарий:* {order['comment'] or '—'}\n\n"
            f"🛍 *Состав:*\n{items_text}"
            f"💰 *Итого:* {order['total_price']} ₽"
        )
        await notify_admins(bot, admin_msg, parse_mode=ParseMode.MARKDOWN)
    else:
        await callback.message.edit_text("❌ Ошибка при оформлении заказа. Попробуйте позже.")

async def checkout_cancel(callback: CallbackQuery, state: FSMContext):
    await callback.answer()
    await state.clear()
    await callback.message.edit_text("❌ Оформление заказа отменено.")

# -------------------- ОБРАБОТЧИКИ ЗАКАЗОВ ПОЛЬЗОВАТЕЛЯ --------------------
async def callback_user_order_detail(callback: CallbackQuery):
    await callback.answer()
    order_id = int(callback.data.split('_')[2])
    order = get_order(order_id)
    if not order:
        await callback.message.edit_text("❌ Заказ не найден.")
        return
    status_display = ORDER_STATUSES.get(order['status'], order['status'])
    text = f"📦 *Заказ #{order['id']}*\n"
    text += f"📅 *Дата:* {order['created_at']}\n"
    text += f"📌 *Статус:* {status_display}\n"
    text += f"📞 *Контакт:* {order['contact']}\n"
    text += f"🏙 *Адрес:* {order['address']}\n"
    if order['comment']:
        text += f"📝 *Комментарий:* {order['comment']}\n"
    text += "🛍 *Состав:*\n"
    for item in order['items']:
        text += f"  • {item['name']} x{item['quantity']} = {item['price']*item['quantity']} ₽"
        if item['size']:
            text += f" (размер {item['size']})"
        text += "\n"
    text += f"💰 *Итого: {order['total_price']} ₽*"
    await safe_edit_callback(callback, text, parse_mode=ParseMode.MARKDOWN)

async def callback_user_orders_page(callback: CallbackQuery):
    await callback.answer()
    page = int(callback.data.split('_')[3])
    user_id = callback.from_user.id
    orders = get_user_orders(user_id)
    per_page = 5
    total_pages = (len(orders) + per_page - 1) // per_page
    start = (page - 1) * per_page
    end = start + per_page
    page_orders = orders[start:end]
    text = f"📦 *Ваши заказы* (стр. {page}/{total_pages}):\n\n"
    for order in page_orders:
        status_display = ORDER_STATUSES.get(order['status'], order['status'])
        text += f"• #{order['id']} от {order['created_at'][:10]} — {order['total_price']} ₽ ({status_display})\n"
    await safe_edit_callback(
        callback,
        text,
        reply_markup=user_orders_keyboard(page_orders, page, total_pages),
        parse_mode=ParseMode.MARKDOWN
    )

# -------------------- АДМИН ОБРАБОТЧИКИ (ДОБАВЛЕНИЕ ТОВАРА) - УПРОЩЁННЫЙ ПОРЯДОК --------------------
async def admin_add_product_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    # Получаем все подкатегории с названиями категорий
    all_subs = get_all_subcategories_with_category()
    if not all_subs:
        await callback.message.edit_text("❌ Нет доступных подкатегорий.")
        return

    # Строим клавиатуру
    builder = InlineKeyboardBuilder()
    emoji_map = {
        'Одежда': '👕',
        'Обувь': '👟',
        'Аксессуары': '🎒'
    }
    for sub in all_subs:
        emoji = emoji_map.get(sub['category_name'], '•')
        builder.row(InlineKeyboardButton(
            text=f"{emoji} {sub['category_name']} – {sub['name']}",
            callback_data=f"admin_sub_{sub['id']}"
        ))
    # Добавляем кнопку отмены
    builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="admin_cancel_add"))
    await state.set_state(AddProduct.subcategory)
    await callback.message.edit_text(
        "📂 Выберите подкатегорию для нового товара:",
        reply_markup=builder.as_markup()
    )

async def admin_choose_subcategory(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    subcategory_id = int(callback.data.split('_')[2])
    await state.update_data(subcategory_id=subcategory_id)

    await state.set_state(AddProduct.name)
    await callback.message.edit_text(
        "📝 Введите название товара (или /cancel для отмены):"
    )

async def admin_cancel_add(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    await callback.message.edit_text("❌ Добавление товара отменено.")
    await callback.message.answer("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())

async def admin_add_product_name(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return
    if message.text == '/cancel':
        await state.clear()
        await message.answer("❌ Добавление отменено.")
        await message.answer("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())
        return
    await state.update_data(name=message.text)
    await state.set_state(AddProduct.description)
    await message.answer("📄 Введите описание товара (или /cancel для отмены):")

async def admin_add_product_description(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return
    if message.text == '/cancel':
        await state.clear()
        await message.answer("❌ Добавление отменено.")
        await message.answer("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())
        return
    await state.update_data(description=message.text)
    await state.set_state(AddProduct.price)
    await message.answer("💰 Введите цену товара (только число, в рублях):")

async def admin_add_product_price(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return
    if message.text == '/cancel':
        await state.clear()
        await message.answer("❌ Добавление отменено.")
        await message.answer("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())
        return
    try:
        price = int(message.text)
        if price <= 0:
            raise ValueError
    except ValueError:
        await message.answer("❌ Цена должна быть положительным целым числом. Попробуйте снова:")
        return
    await state.update_data(price=price)
    await state.set_state(AddProduct.sizes)
    await message.answer(
        "📏 Введите размеры через запятую (например: S,M,L,XL,36,37,38) или отправьте прочерк (-), если размеров нет:\n"
        "(или /cancel для отмены)"
    )

async def admin_add_product_sizes(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return
    if message.text == '/cancel':
        await state.clear()
        await message.answer("❌ Добавление отменено.")
        await message.answer("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())
        return
    sizes = message.text.strip()
    if sizes == '-':
        sizes = ''
    await state.update_data(sizes=sizes)
    await state.set_state(AddProduct.photo)
    await message.answer(
        "🖼 Отправьте фото товара (можно несколько). После каждого фото бот спросит, добавить ли ещё.\n"
        "Отправьте фото сейчас или /skip чтобы пропустить, /cancel для отмены."
    )

async def admin_add_product_photo(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return
    data = await state.get_data()
    photos = data.get('photos', [])
    if message.photo:
        file_id = message.photo[-1].file_id
        photos.append(file_id)
        await state.update_data(photos=photos)
        kb = InlineKeyboardBuilder()
        kb.row(
            InlineKeyboardButton(text="➕ Добавить ещё фото", callback_data="admin_add_more_photo"),
            InlineKeyboardButton(text="✅ Закончить", callback_data="admin_finish_photos"),
            InlineKeyboardButton(text="❌ Отмена", callback_data="admin_cancel_add")
        )
        await message.answer("🖼 Фото добавлено. Хотите добавить ещё?", reply_markup=kb.as_markup())
    else:
        await message.answer("❌ Пожалуйста, отправьте фото или используйте кнопки.")

async def admin_add_more_photo(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text("🖼 Отправьте следующее фото:")

async def admin_finish_photos(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    data = await state.get_data()
    product_id = add_product(
        name=data['name'],
        description=data['description'],
        price=data['price'],
        sizes=data['sizes'],
        subcategory_id=data.get('subcategory_id')
    )
    photos = data.get('photos', [])
    for idx, file_id in enumerate(photos):
        add_product_image(product_id, file_id, position=idx)
    await state.clear()
    await callback.message.edit_text(f"✅ Товар успешно добавлен! ID: {product_id}")
    await callback.message.answer("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())

async def admin_add_product_skip_photo(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Доступ запрещён.")
        return
    data = await state.get_data()
    product_id = add_product(
        name=data['name'],
        description=data['description'],
        price=data['price'],
        sizes=data['sizes'],
        subcategory_id=data.get('subcategory_id')
    )
    await state.clear()
    await message.answer(f"✅ Товар успешно добавлен без фото! ID: {product_id}")
    await message.answer("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())

# -------------------- АДМИН ОБРАБОТЧИКИ (УДАЛЕНИЕ, ЗАКАЗЫ, СТАТИСТИКА) --------------------
async def admin_delete_product_start(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    products = get_all_products(limit=100)
    if not products:
        await callback.message.edit_text("📭 Нет товаров.")
        return
    builder = InlineKeyboardBuilder()
    for prod in products:
        builder.row(InlineKeyboardButton(
            text=f"❌ {prod['name']}",
            callback_data=f"adm_del_prod_{prod['id']}"
        ))
    builder.row(InlineKeyboardButton(text="🔙 Назад", callback_data="admin_back"))
    builder.row(InlineKeyboardButton(text="❌ Отмена", callback_data="admin_cancel_delete"))
    await callback.message.edit_text(
        "🗑 Выберите товар для удаления:",
        reply_markup=builder.as_markup()
    )

async def admin_cancel_delete(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    await callback.message.edit_text("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())

async def admin_delete_product_confirm(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    prod_id = int(callback.data.split('_')[3])
    product = get_product(prod_id)
    if not product:
        await callback.message.edit_text("❌ Товар не найден.")
        return
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"adm_del_prod_yes_{prod_id}"),
        InlineKeyboardButton(text="❌ Нет", callback_data="admin_back")
    )
    await callback.message.edit_text(
        f"Вы уверены, что хотите удалить товар «{product['name']}»?",
        reply_markup=builder.as_markup()
    )

async def admin_delete_product_yes(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    prod_id = int(callback.data.split('_')[4])
    delete_product_images(prod_id)
    delete_product(prod_id)
    await callback.message.edit_text("✅ Товар удалён.")
    await callback.message.answer("🔧 Админ-панель:", reply_markup=admin_menu_keyboard())

async def admin_orders(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    orders = get_orders()
    if not orders:
        await callback.message.edit_text("📭 Заказов пока нет.")
        return
    page = 1
    per_page = 5
    total_pages = (len(orders) + per_page - 1) // per_page
    start = (page - 1) * per_page
    end = start + per_page
    page_orders = orders[start:end]
    await safe_edit_callback(
        callback,
        "📦 Список заказов:",
        reply_markup=admin_orders_keyboard(page_orders, page, total_pages)
    )

async def admin_orders_page(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    page = int(callback.data.split('_')[3])
    orders = get_orders()
    per_page = 5
    total_pages = (len(orders) + per_page - 1) // per_page
    start = (page - 1) * per_page
    end = start + per_page
    page_orders = orders[start:end]
    await safe_edit_callback(
        callback,
        "📦 Список заказов:",
        reply_markup=admin_orders_keyboard(page_orders, page, total_pages)
    )

async def admin_order_detail(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    order_id = int(callback.data.split('_')[2])
    order = get_order(order_id)
    if not order:
        await callback.message.edit_text("❌ Заказ не найден.")
        return
    status_display = ORDER_STATUSES.get(order['status'], order['status'])
    text = f"📦 *Заказ #{order['id']}*\n"
    text += f"📅 *Дата:* {order['created_at']}\n"
    text += f"👤 *Пользователь:* {order.get('username', order['user_id'])}\n"
    text += f"📞 *Контакт:* {order['contact']}\n"
    text += f"🏙 *Адрес:* {order['address']}\n"
    if order['comment']:
        text += f"📝 *Комментарий:* {order['comment']}\n"
    text += f"📌 *Статус:* {status_display}\n"
    text += "🛍 *Состав:*\n"
    for item in order['items']:
        text += f"  • {item['name']} x{item['quantity']} = {item['price']*item['quantity']} ₽"
        if item['size']:
            text += f" (размер {item['size']})"
        text += "\n"
    text += f"💰 *Итого: {order['total_price']} ₽*"
    await safe_edit_callback(
        callback,
        text,
        reply_markup=admin_order_detail_keyboard(order_id),
        parse_mode=ParseMode.MARKDOWN
    )

async def admin_set_order_status(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    parts = callback.data.split('_')
    order_id = int(parts[2])
    status = parts[3]
    update_order_status(order_id, status)
    order = get_order(order_id)
    if order:
        status_display = ORDER_STATUSES.get(order['status'], order['status'])
        text = f"📦 *Заказ #{order['id']}*\n"
        text += f"📅 *Дата:* {order['created_at']}\n"
        text += f"👤 *Пользователь:* {order.get('username', order['user_id'])}\n"
        text += f"📞 *Контакт:* {order['contact']}\n"
        text += f"🏙 *Адрес:* {order['address']}\n"
        if order['comment']:
            text += f"📝 *Комментарий:* {order['comment']}\n"
        text += f"📌 *Статус:* {status_display}\n"
        text += "🛍 *Состав:*\n"
        for item in order['items']:
            text += f"  • {item['name']} x{item['quantity']} = {item['price']*item['quantity']} ₽"
            if item['size']:
                text += f" (размер {item['size']})"
            text += "\n"
        text += f"💰 *Итого: {order['total_price']} ₽*"
        await safe_edit_callback(
            callback,
            text,
            reply_markup=admin_order_detail_keyboard(order_id),
            parse_mode=ParseMode.MARKDOWN
        )

async def admin_stats(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    stats = get_statistics()
    text = (
        f"📊 *Статистика*\n\n"
        f"👤 Пользователей: {stats['users']}\n"
        f"📦 Товаров: {stats['products']}\n"
        f"🛍 Заказов: {stats['orders']}\n"
        f"💰 Выручка (завершённые): {stats['revenue']} ₽"
    )
    await safe_edit_callback(callback, text, parse_mode=ParseMode.MARKDOWN)

async def callback_admin_back(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ запрещён.", show_alert=True)
        return
    await callback.answer()
    await safe_edit_callback(
        callback,
        "🔧 Админ-панель:",
        reply_markup=admin_menu_keyboard()
    )

# -------------------- ОБЩИЕ --------------------
async def callback_back_to_main(callback: CallbackQuery):
    await callback.answer()
    await safe_delete_message(callback.message)
    admin_flag = is_admin(callback.from_user.id)
    await callback.message.answer(
        "🏠 Главное меню:",
        reply_markup=get_main_menu_keyboard(admin_flag)
    )

async def callback_search_page(callback: CallbackQuery):
    await callback.answer()
    parts = callback.data.split('_')
    query = parts[2]
    page = int(parts[3])
    await show_search_results(callback.message, query, page)

async def callback_ignore(callback: CallbackQuery):
    await callback.answer()

# -------------------- РЕГИСТРАЦИЯ --------------------
def register_handlers(dp: Dispatcher):
    # Команды
    dp.message.register(cmd_start, Command("start"))
    dp.message.register(cmd_search, Command("search"))
    dp.message.register(cmd_get_my_photo_id, F.photo)

    # Кнопки главного меню
    dp.message.register(handle_assortment, F.text == "🛍 Ассортимент")
    dp.message.register(handle_cart, F.text == "🛒 Корзина")
    dp.message.register(handle_my_orders, F.text == "📦 Мои заказы")
    dp.message.register(handle_about, F.text == "ℹ️ О нас")
    dp.message.register(handle_support, F.text == "📞 Поддержка")
    dp.message.register(handle_admin_panel, F.text == "🔧 Админ панель")

    # Навигация по категориям/подкатегориям
    dp.callback_query.register(callback_show_subcategories, F.data.startswith("cat_"))
    dp.callback_query.register(callback_show_products_by_subcategory, F.data.startswith("subcat_"))
    dp.callback_query.register(callback_subcat_products_page, F.data.startswith("subcat_prod_page_"))
    dp.callback_query.register(callback_back_to_subcategories, F.data.startswith("back_to_subcats_"))
    dp.callback_query.register(callback_back_to_assortment, F.data == "back_to_assortment")

    # Товары
    dp.callback_query.register(callback_product, F.data.startswith("prod_"))
    dp.callback_query.register(callback_product_photo_nav, F.data.startswith("photo_"))
    dp.callback_query.register(callback_size, F.data.startswith("size_"))
    dp.callback_query.register(callback_add_to_cart, F.data.startswith("add_"))
    dp.callback_query.register(callback_back_to_subcat_products, F.data.startswith("back_to_subcat_products_"))
    dp.callback_query.register(callback_back_to_products_all, F.data == "back_to_products_all")

    # Корзина
    dp.callback_query.register(cart_increase, F.data.startswith("cart_inc_"))
    dp.callback_query.register(cart_decrease, F.data.startswith("cart_dec_"))
    dp.callback_query.register(cart_delete, F.data.startswith("cart_del_"))
    dp.callback_query.register(cart_clear, F.data == "cart_clear")
    dp.callback_query.register(callback_checkout, F.data == "checkout")

    # Оформление заказа
    dp.message.register(checkout_contact, Checkout.contact)
    dp.message.register(checkout_address, Checkout.address)
    dp.message.register(checkout_comment, Checkout.comment)
    dp.callback_query.register(checkout_confirm, F.data == "checkout_confirm", Checkout.confirm)
    dp.callback_query.register(checkout_cancel, F.data == "checkout_cancel", Checkout.confirm)

    # Заказы пользователя
    dp.callback_query.register(callback_user_order_detail, F.data.startswith("user_order_"))
    dp.callback_query.register(callback_user_orders_page, F.data.startswith("user_orders_page_"))

    # Админка - добавление товара (упрощённый порядок)
    dp.callback_query.register(admin_add_product_start, F.data == "admin_add_product")
    dp.callback_query.register(admin_choose_subcategory, F.data.startswith("admin_sub_"), AddProduct.subcategory)
    dp.callback_query.register(admin_cancel_add, F.data == "admin_cancel_add", AddProduct.subcategory)
    dp.callback_query.register(admin_cancel_add, F.data == "admin_cancel_add", AddProduct.photo)
    dp.message.register(admin_add_product_name, AddProduct.name)
    dp.message.register(admin_add_product_description, AddProduct.description)
    dp.message.register(admin_add_product_price, AddProduct.price)
    dp.message.register(admin_add_product_sizes, AddProduct.sizes)
    dp.message.register(admin_add_product_photo, AddProduct.photo, F.photo)
    dp.message.register(admin_add_product_skip_photo, Command("skip"), AddProduct.photo)
    dp.callback_query.register(admin_add_more_photo, F.data == "admin_add_more_photo", AddProduct.photo)
    dp.callback_query.register(admin_finish_photos, F.data == "admin_finish_photos", AddProduct.photo)

    # Админка - удаление товара
    dp.callback_query.register(admin_delete_product_start, F.data == "admin_delete_product")
    dp.callback_query.register(admin_cancel_delete, F.data == "admin_cancel_delete")
    dp.callback_query.register(admin_delete_product_confirm, F.data.startswith("adm_del_prod_") & ~F.data.startswith("adm_del_prod_yes_"))
    dp.callback_query.register(admin_delete_product_yes, F.data.startswith("adm_del_prod_yes_"))

    # Админка - заказы
    dp.callback_query.register(admin_orders, F.data == "admin_orders")
    dp.callback_query.register(admin_orders_page, F.data.startswith("admin_orders_page_"))
    dp.callback_query.register(admin_order_detail, F.data.startswith("admin_order_"))
    dp.callback_query.register(admin_set_order_status, F.data.startswith("set_status_"))

    # Админка - статистика и возврат
    dp.callback_query.register(admin_stats, F.data == "admin_stats")
    dp.callback_query.register(callback_admin_back, F.data == "admin_back")

    # Поиск
    dp.message.register(search_query, Search.query)
    dp.callback_query.register(callback_search_page, F.data.startswith("search_page_"))

    # Общие
    dp.callback_query.register(callback_back_to_main, F.data == "back_to_main")
    dp.callback_query.register(callback_ignore, F.data == "ignore")

# -------------------- MAIN --------------------
async def main():
    init_db()
    logger.info("Database initialized")

    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    dp = Dispatcher(storage=MemoryStorage())

    register_handlers(dp)

    logger.info("Starting bot polling")
    await dp.start_polling(bot)

if __name__ == "__main__":
    asyncio.run(main())