"""دسترسی به دیتابیس PostgreSQL مشترک با سایت Atomic Shop (accshop).

جدول‌ها و ستون‌ها PascalCase هستند و داخل گیومه قرار می‌گیرند.
"""
import os
import json
import logging
import re
import threading
from decimal import Decimal, InvalidOperation
from pathlib import Path

from psycopg_pool import ConnectionPool
from dotenv import load_dotenv

import g2bulk
import profitability
from payment_safety import checked_amount, order_amounts, valid_owner

load_dotenv(dotenv_path=Path(__file__).parent / '.env')

_CONN = {
    'host': os.getenv('DB_HOST', os.getenv('DB_SERVER', 'localhost')),
    'port': os.getenv('DB_PORT', '5432'),
    'dbname': os.getenv('DB_NAME', 'accshop'),
    'user': os.getenv('DB_USER', 'postgres'),
    'password': os.getenv('DB_PASSWORD', 'postgres'),
}
_POOL = None
_POOL_LOCK = threading.Lock()
_LOG = logging.getLogger(__name__)


def _payment_ttl_minutes():
    try:
        value = int(os.getenv('ORDER_PAYMENT_TTL_MINUTES', '15'))
    except ValueError:
        value = 15
    return max(5, min(value, 120))


def open_db_pool():
    """Open a bounded reusable connection pool once per bot process."""
    global _POOL
    if _POOL is not None:
        return _POOL
    with _POOL_LOCK:
        if _POOL is None:
            try:
                max_size = int(os.getenv('DB_POOL_MAX_SIZE', '16'))
            except ValueError:
                max_size = 16
            max_size = max(2, min(max_size, 50))
            pool = ConnectionPool(
                conninfo='',
                kwargs=_CONN,
                min_size=1,
                max_size=max_size,
                timeout=5,
                open=False,
                name='atomic-telegram-db',
            )
            pool.open(wait=True, timeout=10)
            _POOL = pool
    return _POOL


def close_db_pool():
    global _POOL
    with _POOL_LOCK:
        pool, _POOL = _POOL, None
    if pool is not None:
        pool.close()


def get_conn():
    """Return a context manager that safely returns the connection to the pool."""
    return open_db_pool().connection()


# ─── Users ──────────────────────────────────────────────────────────────────────
def get_or_create_user(telegram_id, first_name='', last_name='', username='',
                       is_premium=None):
    tg = str(telegram_id)
    uname_tg = (username or '').lstrip('@').strip()
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT "Id" FROM "Users" WHERE "TelegramId"=%s', (tg,))
        row = cur.fetchone()
        if row:
            # همیشه نام و آیدی تلگرام را تازه نگه دار
            if is_premium is None:
                cur.execute(
                    'UPDATE "Users" SET "FirstName"=%s, "LastName"=%s, '
                    '"TelegramUsername"=%s WHERE "Id"=%s',
                    (first_name or '', last_name or '', uname_tg, row[0]),
                )
            else:
                cur.execute(
                    'UPDATE "Users" SET "FirstName"=%s, "LastName"=%s, '
                    '"TelegramUsername"=%s, "IsTelegramPremium"=%s WHERE "Id"=%s',
                    (first_name or '', last_name or '', uname_tg,
                     bool(is_premium), row[0]),
                )
            conn.commit()
            return row[0], False

        uname = uname_tg or f"tg_{tg}"
        cur.execute('SELECT 1 FROM "Users" WHERE "Username"=%s', (uname,))
        if cur.fetchone():
            uname = f"tg_{tg}"
        email = f"tg_{tg}@telegram.bot"

        cur.execute(
            'INSERT INTO "Users" '
            '("password", "Username", "Email", "FirstName", "LastName", '
            '"IsStaff", "IsActive", "IsSuperUser", "TelegramId", "TelegramUsername", '
            '"IsTelegramPremium", "DateJoined") '
            'VALUES (%s, %s, %s, %s, %s, false, true, false, %s, %s, %s, now()) '
            'RETURNING "Id"',
            ('', uname, email, first_name or '', last_name or '', tg, uname_tg,
             bool(is_premium))
        )
        new_id = cur.fetchone()[0]
        conn.commit()
        return new_id, True


# ─── Gem Packages ───────────────────────────────────────────────────────────────
# خروجی get_gems/get_gem:
# Id, Title, Amount, BonusAmount, Price, OldPrice, PlanType, PurchaseType,
# AutoDeliver, G2BulkCatalogueName, Stock, IsAvailable

_GEM_COLS = (
    '"Id", "Title", "Amount", "BonusAmount", "Price", "OldPrice", '
    '"PlanType", "PurchaseType", "AutoDeliver", "G2BulkCatalogueName", '
    '"Stock", "IsAvailable"'
)


def get_gems_by_id():
    """بسته‌های فعال جم با آیدی — بدون لول‌آپ (از فروش برداشته شده)."""
    sql = (
        f'SELECT {_GEM_COLS} FROM "GemPackages" '
        'WHERE "IsActive"=true AND "IsAvailable"=true '
        'AND "PurchaseType"=\'by_id\' '
        'AND "PlanType"=\'once\' '
        'AND COALESCE("G2BulkCatalogueName",\'\') NOT ILIKE \'Level Up Package%\' '
        'ORDER BY "SortOrder", "Id"'
    )
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(sql)
            return cur.fetchall()
    except Exception as e:
        import logging
        logging.getLogger(__name__).exception('get_gems_by_id failed: %s', e)
        return []


CREDENTIAL_UID_GIFT_PLAN = 'gift'
CREDENTIAL_UID_GIFT_AMOUNT = 90_004
CREDENTIAL_UID_GIFT_CATALOGUE = 'Booyah Pass Gift'


def is_uid_gift_credential_package(plan_type=None, amount=None, catalogue=None):
    """بویاه پس گیفتی: جم با اطلاعات، ولی فقط آیدی بازی لازم است."""
    plan = str(plan_type or '').strip().lower()
    cat = str(catalogue or '').strip()
    try:
        amt = int(amount or 0)
    except (TypeError, ValueError):
        amt = 0
    return (
        plan == CREDENTIAL_UID_GIFT_PLAN
        or amt == CREDENTIAL_UID_GIFT_AMOUNT
        or cat == CREDENTIAL_UID_GIFT_CATALOGUE
    )


def get_gems_by_credentials():
    """Active weekly/monthly/gift/levelup packages fulfilled by support, not G2Bulk auto."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f'SELECT {_GEM_COLS} FROM "GemPackages" '
            'WHERE "IsActive"=true AND "IsAvailable"=true '
            'AND "PurchaseType"=\'by_credentials\' '
            'AND "PlanType" IN (\'weekly\',\'monthly\',\'gift\',\'levelup\',\'weekly_lite\') '
            'ORDER BY "SortOrder","Id"'
        )
        return cur.fetchall()


def get_levelup_packages():
    """Active levelup packages for multi-selection."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f'SELECT {_GEM_COLS} FROM "GemPackages" '
            'WHERE "IsActive"=true AND "IsAvailable"=true '
            'AND "PurchaseType"=\'by_credentials\' '
            'AND "PlanType"=\'levelup\' '
            'ORDER BY "SortOrder","Id"'
        )
        return cur.fetchall()


def get_gem(pk):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f'SELECT {_GEM_COLS} FROM "GemPackages" '
            'WHERE "Id"=%s AND "IsActive"=true',
            (pk,),
        )
        return cur.fetchone()


def decrement_gem_stock(gem_package_id, qty=1):
    qty = checked_amount(qty, maximum=1_000, label='تعداد')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "GemPackages" SET "Stock" = "Stock" - %s '
            'WHERE "Id"=%s AND COALESCE("AutoDeliver", false)=false AND "Stock">=%s',
            (qty, gem_package_id, qty),
        )
        conn.commit()
        return cur.rowcount == 1


# ─── Orders ─────────────────────────────────────────────────────────────────────
def create_order(user_db_id, total, telegram_id='', full_name='', phone='',
                 payment_method='zarinpal'):
    total = checked_amount(total, label='مبلغ سفارش')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "Orders" '
            '("UserId", "FullName", "Email", "Phone", "TelegramId", "TotalAmount", '
            '"DiscountAmount", "PaymentMethod", "Status","PaymentExpiresAt","CreatedAt") '
            'VALUES (%s, %s, %s, %s, %s, %s, 0, %s, %s,'
            'now()+(%s*interval \'1 minute\'),now()) '
            'RETURNING "Id"',
            (
                user_db_id,
                full_name or 'کاربر تلگرام',
                f"tg_{telegram_id or user_db_id}@telegram.bot",
                phone or '',
                str(telegram_id),
                total,
                payment_method,
                'pending',
                _payment_ttl_minutes(),
            ),
        )
        order_id = cur.fetchone()[0]
        conn.commit()
        return order_id


def _insert_pending_order(cur, user_db_id, total, telegram_id='', full_name='',
                          phone='', payment_method='pending'):
    """Insert an order using the caller's transaction and return its id."""
    total = checked_amount(total, label='مبلغ سفارش')
    cur.execute(
        'INSERT INTO "Orders" '
        '("UserId", "FullName", "Email", "Phone", "TelegramId", "TotalAmount", '
        '"DiscountAmount", "PaymentMethod", "Status","PaymentExpiresAt","CreatedAt") '
        'VALUES (%s, %s, %s, %s, %s, %s, 0, %s, \'pending\','
        'now()+(%s*interval \'1 minute\'),now()) RETURNING "Id"',
        (
            user_db_id,
            full_name or 'کاربر تلگرام',
            f"tg_{telegram_id or user_db_id}@telegram.bot",
            phone or '',
            str(telegram_id),
            total,
            payment_method,
            _payment_ttl_minutes(),
        ),
    )
    return cur.fetchone()[0]


def create_gem_order_atomic(user_db_id, gem_package_id, expected_price, *,
                            telegram_id='', full_name='', game_uid='',
                            player_name=None):
    """Create the gem order, item snapshot and delivery row atomically.

    The current package is locked and its price is compared with the price the
    buyer confirmed.  An admin price/availability change therefore cannot
    silently produce a partial or differently-priced order.
    """
    expected_price = checked_amount(expected_price, label='قیمت مورد تأیید')
    game_uid = str(game_uid or '').strip()
    if not game_uid or len(game_uid) > 128:
        raise ValueError('شناسه بازی نامعتبر است.')
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                'SELECT "Title","Price","Stock",COALESCE("AutoDeliver",false) '
                'FROM "GemPackages" WHERE "Id"=%s AND "IsActive"=true '
                'AND "IsAvailable"=true AND "PurchaseType"=\'by_id\' '
                'AND "PlanType"=\'once\' '
                'AND COALESCE("G2BulkCatalogueName",\'\') NOT ILIKE \'Level Up Package%%\' '
                'FOR UPDATE',
                (int(gem_package_id),),
            )
            package = cur.fetchone()
            if not package:
                raise ValueError('این بسته دیگر فعال یا قابل خرید نیست.')
            title, price, stock, auto_deliver = package
            price = checked_amount(price, label='قیمت بسته')
            if price != expected_price:
                raise ValueError('قیمت بسته تغییر کرده است؛ دوباره از فهرست انتخاب کن.')
            if not auto_deliver and int(stock or 0) < 1:
                raise ValueError('موجودی این بسته تمام شده است.')

            reservation_status = ''
            if not auto_deliver:
                cur.execute(
                    'UPDATE "GemPackages" SET "Stock"="Stock"-1 '
                    'WHERE "Id"=%s AND "Stock">0',
                    (int(gem_package_id),),
                )
                if cur.rowcount != 1:
                    raise ValueError('موجودی این بسته تمام شده است.')
                reservation_status = 'MANUAL_RESERVED'

            order_id = _insert_pending_order(
                cur, user_db_id, price, telegram_id=telegram_id,
                full_name=full_name, payment_method='pending',
            )
            cur.execute(
                'INSERT INTO "OrderItems" '
                '("OrderId", "ProductId", "ProductName", "Price", "Quantity") '
                'VALUES (%s, NULL, %s, %s, 1) RETURNING "Id"',
                (order_id, title, price),
            )
            item_id = cur.fetchone()[0]
            cur.execute(
                'INSERT INTO "GemOrderInfo" '
                '("OrderId", "OrderItemId", "GemPackageId", "PurchaseType", '
                '"TelegramId", "GameUID", "PlayerName", "G2BulkStatus") '
                'VALUES (%s, %s, %s, \'by_id\', %s, %s, %s, %s)',
                (
                    order_id, item_id, int(gem_package_id), str(telegram_id),
                    game_uid, player_name, reservation_status,
                ),
            )
            conn.commit()
            return order_id, str(title), price
        except Exception:
            conn.rollback()
            raise


def create_credential_gem_order_atomic(
    user_db_id, gem_package_id, expected_price, *, telegram_id='',
    full_name='', login_method='', credential_ciphertext='', two_factor_enabled=False,
    quantity=1,
):
    """Create a manual membership order without ever persisting plaintext secrets."""
    expected_price = checked_amount(expected_price, label='قیمت مورد تأیید')
    quantity = int(quantity or 1)
    if quantity < 1 or quantity > 50:
        raise ValueError('تعداد نامعتبر است.')
    login_method = str(login_method or '').strip().lower()
    if login_method not in ('google', 'facebook', 'vk'):
        raise ValueError('روش ورود نامعتبر است.')
    credential_ciphertext = str(credential_ciphertext or '').strip()
    if not credential_ciphertext or len(credential_ciphertext) > 10_000:
        raise ValueError('اطلاعات رمزگذاری‌شده نامعتبر است.')
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                'SELECT "Title","Price","Stock" FROM "GemPackages" '
                'WHERE "Id"=%s AND "IsActive"=true AND "IsAvailable"=true '
                'AND "PurchaseType"=\'by_credentials\' '
                'AND "PlanType" IN (\'weekly\',\'monthly\',\'levelup\') FOR UPDATE',
                (int(gem_package_id),),
            )
            package = cur.fetchone()
            if not package:
                raise ValueError('این محصول دیگر فعال یا موجود نیست.')
            title, unit_price, stock = package
            unit_price = checked_amount(unit_price, label='قیمت محصول')
            total = checked_amount(unit_price * quantity, label='مبلغ کل')
            if total != expected_price:
                raise ValueError('قیمت تغییر کرده است؛ دوباره محصول را انتخاب کن.')
            if int(stock or 0) < quantity:
                raise ValueError('ظرفیت این محصول برای این تعداد کافی نیست.')
            cur.execute(
                'UPDATE "GemPackages" SET "Stock"="Stock"-%s '
                'WHERE "Id"=%s AND "Stock">=%s',
                (quantity, int(gem_package_id), quantity),
            )
            if cur.rowcount != 1:
                raise ValueError('ظرفیت این محصول برای این تعداد کافی نیست.')
            order_id = _insert_pending_order(
                cur, user_db_id, total, telegram_id=telegram_id,
                full_name=full_name, payment_method='pending',
            )
            cur.execute(
                'INSERT INTO "OrderItems" '
                '("OrderId","ProductId","ProductName","Price","Quantity") '
                'VALUES (%s,NULL,%s,%s,%s) RETURNING "Id"',
                (order_id, title, unit_price, quantity),
            )
            item_id = cur.fetchone()[0]
            cur.execute(
                'INSERT INTO "GemOrderInfo" '
                '("OrderId","OrderItemId","GemPackageId","PurchaseType",'
                '"TelegramId","LoginMethod","CredentialCiphertext",'
                '"CredentialStatus","CredentialTwoFactorEnabled",'
                '"CredentialUpdatedAt","G2BulkStatus") '
                'VALUES (%s,%s,%s,\'by_credentials\',%s,%s,%s,\'awaiting_payment\','
                '%s,now(),\'MANUAL_RESERVED\')',
                (
                    order_id, item_id, int(gem_package_id), str(telegram_id),
                    login_method, credential_ciphertext, bool(two_factor_enabled),
                ),
            )
            conn.commit()
            return order_id, str(title), total
        except Exception:
            conn.rollback()
            raise


def create_multi_credential_gem_order_atomic(
    user_db_id, package_ids, expected_price, *, telegram_id='',
    full_name='', login_method='', credential_ciphertext='', two_factor_enabled=False,
):
    """Create a multi-pack credential order with 10% discount if more than 1 pack."""
    expected_price = checked_amount(expected_price, label='قیمت مورد تأیید')
    if not package_ids or not isinstance(package_ids, (list, tuple)):
        raise ValueError('هیچ پکی انتخاب نشده است.')
    package_ids = [int(pid) for pid in package_ids]
    if len(package_ids) > 10:
        raise ValueError('حداکثر ۱۰ پک می‌توانید همزمان انتخاب کنید.')
    login_method = str(login_method or '').strip().lower()
    if login_method not in ('google', 'facebook', 'vk'):
        raise ValueError('روش ورود نامعتبر است.')
    credential_ciphertext = str(credential_ciphertext or '').strip()
    if not credential_ciphertext or len(credential_ciphertext) > 10_000:
        raise ValueError('اطلاعات رمزگذاری‌شده نامعتبر است.')

    with get_conn() as conn, conn.cursor() as cur:
        try:
            packages = []
            for pid in sorted(package_ids):
                cur.execute(
                    'SELECT "Id","Title","Price","Stock" FROM "GemPackages" '
                    'WHERE "Id"=%s AND "IsActive"=true AND "IsAvailable"=true '
                    'AND "PurchaseType"=\'by_credentials\' '
                    'AND "PlanType" IN (\'weekly\',\'monthly\',\'levelup\') FOR UPDATE',
                    (pid,),
                )
                pkg = cur.fetchone()
                if not pkg:
                    raise ValueError(f'پک با شناسه {pid} دیگر فعال یا موجود نیست.')
                packages.append({
                    'id': pkg[0],
                    'title': str(pkg[1]),
                    'price': checked_amount(pkg[2], label='قیمت محصول'),
                    'stock': int(pkg[3] or 0),
                })

            raw_sum = sum(p['price'] for p in packages)
            discount = int(raw_sum * 0.10) if len(packages) > 1 else 0
            total = checked_amount(raw_sum - discount, label='مبلغ کل')

            if total != expected_price:
                raise ValueError('قیمت یا تخفیف تغییر کرده است؛ لطفاً دوباره انتخاب کنید.')

            for p in packages:
                if p['stock'] < 1:
                    raise ValueError(f'ظرفیت محصول {p["title"]} کافی نیست.')
                cur.execute(
                    'UPDATE "GemPackages" SET "Stock"="Stock"-1 '
                    'WHERE "Id"=%s AND "Stock">=1',
                    (p['id'],),
                )
                if cur.rowcount != 1:
                    raise ValueError(f'ظرفیت محصول {p["title"]} کافی نیست.')

            order_title = ' + '.join(p['title'] for p in packages)
            if discount > 0:
                order_title += ' (با ۱۰٪ تخفیف)'
            if len(order_title) > 250:
                order_title = f'{len(packages)} پک لول‌آپ انتخابی (با ۱۰٪ تخفیف)'

            order_id = _insert_pending_order(
                cur, user_db_id, total, telegram_id=telegram_id,
                full_name=full_name, payment_method='pending',
            )

            first_item_id = None
            for p in packages:
                item_price = int(p['price'] * 0.90) if len(packages) > 1 else p['price']
                cur.execute(
                    'INSERT INTO "OrderItems" '
                    '("OrderId","ProductId","ProductName","Price","Quantity") '
                    'VALUES (%s,NULL,%s,%s,1) RETURNING "Id"',
                    (order_id, p['title'], item_price),
                )
                iid = cur.fetchone()[0]
                if first_item_id is None:
                    first_item_id = iid

            cur.execute(
                'INSERT INTO "GemOrderInfo" '
                '("OrderId","OrderItemId","GemPackageId","PurchaseType",'
                '"TelegramId","LoginMethod","CredentialCiphertext",'
                '"CredentialStatus","CredentialTwoFactorEnabled",'
                '"CredentialUpdatedAt","G2BulkStatus","AdminNote") '
                'VALUES (%s,%s,%s,\'by_credentials\',%s,%s,%s,\'awaiting_payment\','
                '%s,now(),\'MANUAL_RESERVED\',%s)',
                (
                    order_id, first_item_id, packages[0]['id'], str(telegram_id),
                    login_method, credential_ciphertext, bool(two_factor_enabled),
                    order_title[:500],
                ),
            )
            conn.commit()
            return order_id, order_title, total
        except Exception:
            conn.rollback()
            raise


def create_credential_uid_gift_order_atomic(
    user_db_id, gem_package_id, expected_price, *, telegram_id='',
    full_name='', game_uid='', quantity=1,
):
    """سفارش بویاه پس گیفتی: بدون رمز اکانت، فقط آیدی بازی."""
    expected_price = checked_amount(expected_price, label='قیمت مورد تأیید')
    quantity = int(quantity or 1)
    if quantity < 1 or quantity > 50:
        raise ValueError('تعداد نامعتبر است.')
    game_uid = str(game_uid or '').strip()
    if not game_uid.isdigit() or not (5 <= len(game_uid) <= 20):
        raise ValueError('آیدی بازی نامعتبر است.')
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                'SELECT "Title","Price","Stock","PlanType","Amount",'
                '"G2BulkCatalogueName" FROM "GemPackages" '
                'WHERE "Id"=%s AND "IsActive"=true AND "IsAvailable"=true '
                'AND "PurchaseType"=\'by_credentials\' FOR UPDATE',
                (int(gem_package_id),),
            )
            package = cur.fetchone()
            if not package:
                raise ValueError('این محصول دیگر فعال یا موجود نیست.')
            title, unit_price, stock, plan_type, amount, catalogue = package
            if not is_uid_gift_credential_package(plan_type, amount, catalogue):
                raise ValueError('این محصول گیفتی آیدی‌دار نیست.')
            unit_price = checked_amount(unit_price, label='قیمت محصول')
            total = checked_amount(unit_price * quantity, label='مبلغ کل')
            if total != expected_price:
                raise ValueError('قیمت تغییر کرده است؛ دوباره محصول را انتخاب کن.')
            if int(stock or 0) < quantity:
                raise ValueError('ظرفیت این محصول برای این تعداد کافی نیست.')
            cur.execute(
                'UPDATE "GemPackages" SET "Stock"="Stock"-%s '
                'WHERE "Id"=%s AND "Stock">=%s',
                (quantity, int(gem_package_id), quantity),
            )
            if cur.rowcount != 1:
                raise ValueError('ظرفیت این محصول برای این تعداد کافی نیست.')
            order_id = _insert_pending_order(
                cur, user_db_id, total, telegram_id=telegram_id,
                full_name=full_name, payment_method='pending',
            )
            cur.execute(
                'INSERT INTO "OrderItems" '
                '("OrderId","ProductId","ProductName","Price","Quantity") '
                'VALUES (%s,NULL,%s,%s,%s) RETURNING "Id"',
                (order_id, title, unit_price, quantity),
            )
            item_id = cur.fetchone()[0]
            cur.execute(
                'INSERT INTO "GemOrderInfo" '
                '("OrderId","OrderItemId","GemPackageId","PurchaseType",'
                '"TelegramId","GameUID","LoginMethod","CredentialCiphertext",'
                '"CredentialStatus","CredentialTwoFactorEnabled",'
                '"CredentialUpdatedAt","G2BulkStatus") '
                'VALUES (%s,%s,%s,\'by_credentials\',%s,%s,\'uid\',\'\','
                '\'awaiting_payment\',false,now(),\'MANUAL_RESERVED\')',
                (
                    order_id, item_id, int(gem_package_id), str(telegram_id),
                    game_uid,
                ),
            )
            conn.commit()
            return order_id, str(title), total
        except Exception:
            conn.rollback()
            raise


def create_sense_order_atomic(user_db_id, package_id, expected_price, *,
                              telegram_id='', full_name=''):
    """Create a sensitivity order and its immutable item snapshot atomically."""
    expected_price = checked_amount(expected_price, label='قیمت مورد تأیید')
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                'SELECT "Title","Price" FROM "SensePackages" '
                'WHERE "Id"=%s AND "IsActive"=true FOR UPDATE',
                (int(package_id),),
            )
            package = cur.fetchone()
            if not package:
                raise ValueError('این بسته دیگر فعال یا قابل خرید نیست.')
            title, price = package
            price = checked_amount(price, label='قیمت بسته')
            if price != expected_price:
                raise ValueError('قیمت بسته تغییر کرده است؛ دوباره از فهرست انتخاب کن.')
            order_id = _insert_pending_order(
                cur, user_db_id, price, telegram_id=telegram_id,
                full_name=full_name, payment_method='pending',
            )
            cur.execute(
                'INSERT INTO "OrderItems" '
                '("OrderId", "ProductId", "ProductName", "Price", "Quantity") '
                'VALUES (%s, NULL, %s, %s, 1)',
                (order_id, title, price),
            )
            conn.commit()
            return order_id, str(title), price
        except Exception:
            conn.rollback()
            raise


def giftcard_profit_percent():
    raw = str(get_setting('giftcard_profit_percent', '10') or '10')
    try:
        value = int(raw.replace('%', '').replace('٪', '').replace(',', ''))
    except (TypeError, ValueError):
        value = 10
    return max(1, min(200, value))


def stars_profit_percent():
    raw = str(get_setting('stars_profit_percent', '10') or '10')
    try:
        value = int(raw.replace('%', '').replace('٪', '').replace(',', ''))
    except (TypeError, ValueError):
        value = 10
    return max(1, min(200, value))


def _gift_card_sale_toman(cost_usd, rate, profit=None):
    return compute_gem_sale_price(
        cost_usd, rate, profit if profit is not None else giftcard_profit_percent()
    )


def _gift_codes_from_row(raw):
    text = str(raw or '').strip()
    if not text:
        return []
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return [str(item).strip() for item in data if str(item).strip()]
    except (TypeError, ValueError):
        pass
    return [text] if text else []


def _gift_catalog_from_rows(rows, *, brand=None, profit=None, rate=None):
    profit = giftcard_profit_percent() if profit is None else profit
    wanted = str(brand or '').strip()
    items = []
    brands = {key: [] for key in g2bulk.GIFT_CARD_BRAND_ORDER}
    usd_rate = int(rate or 0)
    for row in rows:
        (
            product_id, item_brand, title, face_label, face_amount, face_currency,
            cost_usd, sale_toman, stock, in_stock, is_active,
        ) = row
        if wanted and item_brand != wanted:
            continue
        if not is_active:
            continue
        can_buy = bool(in_stock and is_active and int(sale_toman or 0) > 0)
        priced = {
            'id': int(product_id),
            'brand': item_brand,
            'brand_title': g2bulk.gift_card_brand_title(item_brand),
            'title': title,
            'unit_price': Decimal(str(cost_usd)),
            'stock': int(stock or 0),
            'in_stock': bool(in_stock),
            'face_amount': face_amount,
            'face_currency': face_currency or '',
            'face_label': face_label,
            'sale_toman': int(sale_toman),
            'can_buy': can_buy,
            'usd_toman_rate': usd_rate,
            'profit_percent': profit,
        }
        items.append(priced)
        brands.setdefault(item_brand, []).append(priced)
    for key in brands:
        brands[key].sort(key=lambda item: (
            item.get('face_amount') or 10_000,
            item['unit_price'],
        ))
    items.sort(key=lambda item: (
        g2bulk.GIFT_CARD_BRAND_ORDER.index(item['brand'])
        if item['brand'] in g2bulk.GIFT_CARD_BRAND_ORDER else 99,
        item.get('face_amount') or 10_000,
        item['unit_price'],
    ))
    return {
        'ok': True,
        'items': items,
        'brands': brands,
        'profit_percent': profit,
        'usd_toman_rate': usd_rate,
        'balance': None,
        'fx_fallback': False,
    }


def _load_gift_catalog_rows():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "G2ProductId","Brand","ProductTitle","FaceLabel","FaceAmount",'
            '"FaceCurrency","CostUsd","SaleToman","Stock","InStock","IsActive" '
            'FROM "GiftCardCatalog" ORDER BY "Brand","FaceAmount","G2ProductId"'
        )
        return cur.fetchall()


def priced_gift_cards(*, brand=None, force=False):
    """لیست گیفت‌کارت از کاتالوگ ذخیره‌شده — بدون انتظار G2B روی دکمه."""
    profit = giftcard_profit_percent()
    if force:
        sync_gift_card_catalog(force=True)
    try:
        rows = _load_gift_catalog_rows()
    except Exception:
        rows = []
    if not rows:
        sync_gift_card_catalog(force=True)
        try:
            rows = _load_gift_catalog_rows()
        except Exception:
            rows = []
    if not rows:
        return {
            'ok': False,
            'error': 'کاتالوگ گیفت‌کارت هنوز آماده نیست.',
            'items': [],
            'brands': {},
            'profit_percent': profit,
        }
    rate = 0
    try:
        rate = int(get_setting('giftcard_usd_toman_rate', '0') or 0)
    except (TypeError, ValueError):
        rate = 0
    return _gift_catalog_from_rows(rows, brand=brand, profit=profit, rate=rate)


def get_priced_gift_card(product_id, force=False):
    catalog = priced_gift_cards(force=force)
    if not catalog.get('ok'):
        return catalog
    try:
        product_id = int(product_id)
    except (TypeError, ValueError):
        return {'ok': False, 'error': 'شناسه گیفت‌کارت نامعتبر است.'}
    for row in catalog.get('items') or []:
        if int(row['id']) == product_id:
            return {'ok': True, **row, 'profit_percent': catalog['profit_percent']}
    return {'ok': False, 'error': 'این گیفت‌کارت پیدا نشد یا از کاتالوگ خارج شده است.'}


def create_gift_card_order_atomic(
    user_db_id, product_id, expected_price, *, telegram_id='', full_name='',
):
    """ثبت سفارش گیفت با قفل قیمت/موجودی زنده؛ بدون ساخت سفارش اگر موجود نباشد."""
    expected_price = checked_amount(expected_price, label='قیمت مورد تأیید')
    live = get_priced_gift_card(product_id, force=False)
    if not live.get('ok'):
        raise ValueError(live.get('error') or 'گیفت‌کارت در دسترس نیست.')
    if not live.get('can_buy'):
        raise ValueError('موجودی این گیفت‌کارت در حال حاضر کافی نیست.')
    available, _cost, _balance, error = g2bulk.can_fulfill_gift_card(
        product_id, force=True
    )
    if not available:
        raise ValueError(error or 'موجودی این گیفت‌کارت در حال حاضر کافی نیست.')
    price = checked_amount(live['sale_toman'], label='قیمت گیفت‌کارت')
    if price != expected_price:
        raise ValueError('قیمت گیفت‌کارت تغییر کرده است؛ دوباره از فهرست انتخاب کن.')
    brand_title = live['brand_title']
    face_label = live['face_label']
    title = f"{brand_title} — {face_label}"
    with get_conn() as conn, conn.cursor() as cur:
        try:
            order_id = _insert_pending_order(
                cur, user_db_id, price, telegram_id=telegram_id,
                full_name=full_name, payment_method='pending',
            )
            cur.execute(
                'INSERT INTO "OrderItems" '
                '("OrderId", "ProductId", "ProductName", "Price", "Quantity") '
                'VALUES (%s, NULL, %s, %s, 1) RETURNING "Id"',
                (order_id, title, price),
            )
            item_id = cur.fetchone()[0]
            cur.execute(
                'INSERT INTO "GiftCardOrders" '
                '("OrderId","OrderItemId","Brand","G2ProductId","ProductTitle",'
                '"FaceLabel","CostUsd","SaleToman","UsdTomanRate","G2Status") '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,\'\')',
                (
                    order_id, item_id, live['brand'], int(live['id']),
                    live['title'], face_label, str(live['unit_price']),
                    price, int(live['usd_toman_rate']),
                ),
            )
            conn.commit()
            return order_id, title, price
        except Exception:
            conn.rollback()
            raise


def get_gift_card_order(order_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","OrderId","Brand","G2ProductId","ProductTitle","FaceLabel",'
            '"CostUsd","SaleToman","UsdTomanRate","G2OrderId","G2Status","DeliveryCodes",'
            'COALESCE("LastError",\'\') FROM "GiftCardOrders" WHERE "OrderId"=%s',
            (int(order_id),),
        )
        row = cur.fetchone()
    if not row:
        return None
    brand = row[2]
    return {
        'id': row[0],
        'order_id': row[1],
        'brand': brand,
        'brand_title': g2bulk.gift_card_brand_title(brand),
        'product_id': row[3],
        'product_title': row[4],
        'face_label': row[5],
        'cost_usd': row[6],
        'sale_toman': row[7],
        'usd_toman_rate': row[8],
        'g2_order_id': row[9],
        'g2_status': str(row[10] or '').upper(),
        'codes': _gift_codes_from_row(row[11]),
        'last_error': row[12] or '',
    }


def claim_gift_issue_notice(order_id):
    """فقط یک‌بار برای هر سفارش: خبرِ «خرید شد ولی کد نیامد» به مدیر."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "GiftCardOrders" SET "IssueNotifiedAt"=now() '
            'WHERE "OrderId"=%s AND "IssueNotifiedAt" IS NULL RETURNING "Id"',
            (int(order_id),),
        )
        claimed = bool(cur.fetchone())
        conn.commit()
    return claimed


def gift_card_user_delivery_text(order_id):
    info = get_gift_card_order(order_id)
    if not info:
        return None
    codes = info.get('codes') or []
    if not codes:
        return (
            f"✅ سفارش #{order_id} پرداخت شد و گیفت‌کارت در حال صدور است.\n"
            f"🎁 {info['brand_title']} — {info['face_label']}\n"
            "کد به‌محض آماده شدن برایت ارسال می‌شود."
        )
    code_lines = '\n'.join(codes)
    return (
        f"✅ سفارش #{order_id} تحویل شد\n"
        f"🎁 {info['brand_title']} — {info['face_label']}\n"
        f"مبلغ پرداختی: {int(info['sale_toman']):,} تومان\n\n"
        f"کد گیفت‌کارت:\n{code_lines}\n\n"
        "این کد را در همان فروشگاه منطقه‌ای که خریدی وارد کن."
    )


def update_gift_card_g2(gift_id, *, order_id_g2=None, status=None, codes=None, error=None):
    with get_conn() as conn, conn.cursor() as cur:
        fields = ['"UpdatedAt"=now()']
        values = []
        if error is not None:
            fields.append('"LastError"=%s')
            values.append(str(error)[:4000])
        if order_id_g2 is not None:
            fields.append('"G2OrderId"=%s')
            values.append(str(order_id_g2))
        if status is not None:
            fields.append('"G2Status"=%s')
            values.append(str(status))
        if codes is not None:
            fields.append('"DeliveryCodes"=%s')
            values.append(json.dumps(list(codes), ensure_ascii=False))
        values.append(int(gift_id))
        cur.execute(
            f'UPDATE "GiftCardOrders" SET {", ".join(fields)} WHERE "Id"=%s',
            values,
        )
        conn.commit()


def claim_gift_card_submission(gift_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "GiftCardOrders" SET '
            '"G2Status"=\'SUBMITTING\',"UpdatedAt"=now() '
            'WHERE "Id"=%s AND "G2OrderId" IS NULL '
            'AND COALESCE("G2Status",\'\')=\'\' '
            'RETURNING "Id"',
            (int(gift_id),),
        )
        claimed = bool(cur.fetchone())
        conn.commit()
        return claimed


def _fulfill_gift_card(order_id, gift):
    """تحویل کد گیفت پس از اثبات پرداخت؛ خرید جم را صدا نمی‌زند."""
    status = str(gift.get('g2_status') or '').upper()
    if status == 'COMPLETED' and gift.get('codes'):
        update_order_status(order_id, 'delivered')
        return True, 'delivered'
    if gift.get('g2_order_id') and status in {'PENDING', 'PROCESSING', 'SUBMITTING',
                                              g2bulk.GIFT_NO_CODE}:
        live = g2bulk.poll_gift_card_delivery(gift['g2_order_id'])
        if live.get('ok') and live.get('status') == 'COMPLETED' and live.get('codes'):
            update_gift_card_g2(
                gift['id'],
                order_id_g2=live.get('order_id') or gift['g2_order_id'],
                status='COMPLETED',
                codes=live['codes'],
            )
            update_order_status(order_id, 'delivered')
            return True, 'delivered'
        if live.get('refunded') or live.get('status') == 'FAILED':
            update_gift_card_g2(gift['id'], status='FAILED',
                                error=f'تامین‌کننده برگشت داد: {live.get("error") or "—"}')
            ok_refund, refunded = _refund_failed_order(order_id)
            if ok_refund:
                return False, f'refunded:{int(refunded)}'
            return False, live.get('error') or 'تحویل گیفت‌کارت ناموفق بود.'
        if live.get('status') == g2bulk.GIFT_NO_CODE and status != g2bulk.GIFT_NO_CODE:
            update_gift_card_g2(gift['id'], status=g2bulk.GIFT_NO_CODE,
                                error=f'جواب تامین‌کننده: {live.get("raw") or "—"}')
        update_order_status(order_id, 'processing')
        return True, 'processing'

    # موجودی پیش از ساختِ سفارش چک شده (create_gift_card_order_atomic). چکِ
    # دوباره بعد از پرداخت فقط ضرر داشت: هر قطعیِ لحظه‌ایِ کاتالوگ یا تصویرِ
    # کهنهٔ موجودی، سفارشِ پرداخت‌شده را بی‌آنکه خریدی امتحان شود ریفاند
    # می‌کرد. حالا مستقیم خرید می‌شود و فقط ردِ صریحِ تامین‌کننده ریفاند دارد.
    if not claim_gift_card_submission(gift['id']):
        update_order_status(order_id, 'processing')
        return True, 'processing'

    result = g2bulk.purchase_gift_card(
        gift['product_id'],
        idempotency_key=g2bulk.gift_card_idempotency_key(order_id, gift['id']),
    )
    if result.get('ok') and result.get('status') == 'COMPLETED' and result.get('codes'):
        update_gift_card_g2(
            gift['id'],
            order_id_g2=result.get('order_id'),
            status='COMPLETED',
            codes=result['codes'],
        )
        update_order_status(order_id, 'delivered')
        return True, 'delivered'
    if result.get('ok') and result.get('status') == g2bulk.GIFT_NO_CODE:
        # خرید شد ولی کدی نیامد: نه شکست، نه ریفاند؛ مدیر خبردار می‌شود.
        update_gift_card_g2(
            gift['id'], order_id_g2=result.get('order_id'), status=g2bulk.GIFT_NO_CODE,
            error=f'جواب تامین‌کننده: {result.get("raw") or "—"}',
        )
        update_order_status(order_id, 'processing')
        return True, 'processing'
    if result.get('ok') and result.get('order_id'):
        update_gift_card_g2(
            gift['id'],
            order_id_g2=result['order_id'],
            status=result.get('status') or 'PENDING',
        )
        update_order_status(order_id, 'processing')
        return True, 'processing'
    if result.get('uncertain'):
        update_gift_card_g2(gift['id'], status='SUBMIT_UNKNOWN',
                            error=f'نامعلوم: {result.get("error") or "—"}')
        update_order_status(order_id, 'processing')
        return True, 'processing'
    update_gift_card_g2(gift['id'], status='REJECTED',
                        error=f'رد تامین‌کننده: {result.get("error") or "—"}')
    ok_refund, refunded = _refund_failed_order(order_id)
    if ok_refund:
        return False, f'refunded:{int(refunded)}'
    return False, result.get('error') or 'خرید گیفت‌کارت ناموفق بود.'


def _stars_title(stars_amount, catalogue_name=''):
    try:
        amount = int(stars_amount)
    except (TypeError, ValueError):
        amount = 0
    if amount > 0:
        return f'⭐ {amount:,} استارز'
    months = g2bulk.parse_premium_months(catalogue_name)
    if months:
        return premium_title(months)
    return str(catalogue_name or 'استارز تلگرام').strip()


def premium_title(months):
    return f'💎 تلگرام پرمیوم {int(months)} ماهه'


def is_premium_package(pkg):
    """بستهٔ پرمیوم (نه استارز) — از ستونِ Kind، یا از نامِ کاتالوگ برای ردیف‌های قدیمی."""
    if not pkg:
        return False
    return (pkg.get('kind') == 'premium'
            or bool(g2bulk.parse_premium_months(pkg.get('catalogue') or '')))


def list_star_packages(kind='stars'):
    """بسته‌های استارز (یا پرمیومِ تلگرام با kind='premium') — سریع برای دکمه‌ها."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","CatalogueName","Title","StarsAmount","CostUsd","Price",'
            '"IsAvailable","IsActive","SortOrder",COALESCE("IsManual",false),'
            'COALESCE("Kind",\'stars\'),COALESCE("Months",0) '
            'FROM "StarPackages" WHERE "IsActive"=true AND COALESCE("Kind",\'stars\')=%s '
            'ORDER BY "SortOrder","StarsAmount","Months","Id"',
            (kind,),
        )
        rows = cur.fetchall()
    return [
        {
            'id': row[0],
            'catalogue': row[1],
            'title': row[2],
            'stars': int(row[3] or 0),
            'cost_usd': Decimal(str(row[4])),
            'price': int(row[5]),
            'available': (bool(row[6]) or bool(row[9])) if bool(row[7]) else False,
            'active': bool(row[7]),
            'sort': int(row[8] or 0),
            'is_manual': bool(row[9]),
            'kind': row[10],
            'months': int(row[11] or 0),
        }
        for row in rows
    ]


def get_star_package(package_id):
    try:
        package_id = int(package_id)
    except (TypeError, ValueError):
        return None
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","CatalogueName","Title","StarsAmount","CostUsd","Price",'
            '"IsAvailable","IsActive",COALESCE("IsManual",false),'
            'COALESCE("Kind",\'stars\'),COALESCE("Months",0) FROM "StarPackages" WHERE "Id"=%s',
            (package_id,),
        )
        row = cur.fetchone()
    if not row:
        return None
    is_manual = bool(row[8])
    return {
        'id': row[0],
        'catalogue': row[1],
        'title': row[2],
        'stars': int(row[3] or 0),
        'cost_usd': Decimal(str(row[4])),
        'price': int(row[5]),
        'available': (bool(row[6]) or is_manual) and bool(row[7]),
        'active': bool(row[7]),
        'is_manual': is_manual,
        'kind': row[9],
        'months': int(row[10] or 0),
    }



def create_star_order_atomic(
    user_db_id, package_id, expected_price, *, telegram_id='', full_name='',
    target_username='', player_name='',
):
    expected_price = checked_amount(expected_price, label='قیمت مورد تأیید')
    username = normalize_telegram_username(target_username)
    if not username:
        raise ValueError('آیدی تلگرام نامعتبر است.')
    pkg = get_star_package(package_id)
    if not pkg or not pkg.get('available'):
        raise ValueError('این بسته استارز دیگر موجود نیست.')
    price = checked_amount(pkg['price'], label='قیمت استارز')
    if price != expected_price:
        raise ValueError('قیمت استارز تغییر کرده است؛ دوباره از فهرست انتخاب کن.')
    is_manual = bool(pkg.get('is_manual'))
    if not is_manual:
        available, _cost, _balance, error = g2bulk.can_fulfill_stars(
            pkg['catalogue'], force=True
        )
        if not available:
            raise ValueError(error or 'موجودی استارز کافی نیست.')
    title = pkg['title'] or _stars_title(pkg['stars'], pkg['catalogue'])
    with get_conn() as conn, conn.cursor() as cur:
        try:
            order_id = _insert_pending_order(
                cur, user_db_id, price, telegram_id=telegram_id,
                full_name=full_name, payment_method='pending',
            )
            cur.execute(
                'INSERT INTO "OrderItems" '
                '("OrderId", "ProductId", "ProductName", "Price", "Quantity") '
                'VALUES (%s, NULL, %s, %s, 1) RETURNING "Id"',
                (order_id, title, price),
            )
            item_id = cur.fetchone()[0]
            cur.execute(
                'INSERT INTO "StarOrders" '
                '("OrderId","OrderItemId","PackageId","CatalogueName","StarsAmount",'
                '"TargetUsername","PlayerName","CostUsd","SaleToman","UsdTomanRate",'
                '"G2Status","IsManual") '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                (
                    order_id, item_id, int(pkg['id']), pkg['catalogue'],
                    int(pkg['stars']), username, str(player_name or '')[:120],
                    str(pkg['cost_usd']), price,
                    int(get_setting('stars_usd_toman_rate', '0') or 0) or None,
                    'MANUAL_PENDING' if is_manual else '',
                    is_manual,
                ),
            )
            conn.commit()
            return order_id, title, price
        except Exception:
            conn.rollback()
            raise


def get_star_order(order_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","OrderId","PackageId","CatalogueName","StarsAmount",'
            '"TargetUsername","PlayerName","CostUsd","SaleToman","UsdTomanRate",'
            '"G2OrderId","G2Status",COALESCE("IsManual",false) FROM "StarOrders" WHERE "OrderId"=%s',
            (int(order_id),),
        )
        row = cur.fetchone()
    if not row:
        return None
    return {
        'id': row[0],
        'order_id': row[1],
        'package_id': row[2],
        'catalogue': row[3],
        'stars': int(row[4] or 0),
        'target_username': row[5],
        'player_name': row[6] or '',
        'cost_usd': row[7],
        'sale_toman': row[8],
        'usd_toman_rate': row[9],
        'g2_order_id': row[10],
        'g2_status': str(row[11] or '').upper(),
        'is_manual': bool(row[12]),
        'title': _stars_title(row[4], row[3]),
    }


def star_user_delivery_text(order_id):
    info = get_star_order(order_id)
    if not info:
        return None
    handle = f"@{info['target_username']}"
    premium = bool(g2bulk.parse_premium_months(info.get('catalogue')))
    if str(info.get('g2_status') or '').upper() == 'COMPLETED':
        return (
            f"✅ سفارش #{order_id} تحویل شد\n"
            f"{info['title']}\n"
            f"اکانت: {handle}\n"
            f"مبلغ پرداختی: {int(info['sale_toman']):,} تومان\n\n"
            + ("تلگرام پرمیوم روی همان اکانت فعال شد؛ اگر تیکِ پرمیوم را نمی‌بینی، یک‌بار "
               "تلگرام را ببند و باز کن." if premium else
               "استارز روی همان اکانت نشسته است. از تنظیمات تلگرام → Stars چک کن.")
        )
    return (
        f"✅ سفارش #{order_id} پرداخت شد و "
        + ("پرمیوم در حال فعال‌سازی است.\n" if premium else "استارز در حال واریز است.\n")
        + f"{info['title']}\n"
        f"اکانت: {handle}\n"
        "نتیجه نهایی به‌صورت خودکار برایت ارسال می‌شود."
    )


def auto_delivery_user_text(order_id):
    import games_db
    return (gift_card_user_delivery_text(order_id) or star_user_delivery_text(order_id)
            or games_db.game_user_delivery_text(order_id))


def update_star_g2(star_id, *, order_id_g2=None, status=None, player_name=None):
    with get_conn() as conn, conn.cursor() as cur:
        fields = ['"UpdatedAt"=now()']
        values = []
        if order_id_g2 is not None:
            fields.append('"G2OrderId"=%s')
            values.append(str(order_id_g2))
        if status is not None:
            fields.append('"G2Status"=%s')
            values.append(str(status))
        if player_name is not None:
            fields.append('"PlayerName"=%s')
            values.append(str(player_name or '')[:120])
        values.append(int(star_id))
        cur.execute(
            f'UPDATE "StarOrders" SET {", ".join(fields)} WHERE "Id"=%s',
            values,
        )
        conn.commit()


def claim_star_submission(star_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "StarOrders" SET '
            '"G2Status"=\'SUBMITTING\',"UpdatedAt"=now() '
            'WHERE "Id"=%s AND "G2OrderId" IS NULL '
            'AND COALESCE("G2Status",\'\')=\'\' '
            'RETURNING "Id"',
            (int(star_id),),
        )
        claimed = bool(cur.fetchone())
        conn.commit()
        return claimed


def _fulfill_star_order(order_id, star):
    if star.get('is_manual'):
        update_star_g2(star['id'], status='MANUAL_PENDING')
        update_order_status(order_id, 'processing')
        return True, 'manual_star'

    status = str(star.get('g2_status') or '').upper()
    username = str(star.get('target_username') or '').strip()
    if status == 'COMPLETED' and star.get('g2_order_id'):
        update_order_status(order_id, 'delivered')
        return True, 'delivered'

    if star.get('g2_order_id') and status in {'PENDING', 'PROCESSING', 'SUBMITTING'}:
        live = g2bulk.get_game_order_status(star['g2_order_id'])
        if live.get('ok'):
            live_status = str(live.get('status') or '').upper()
            update_star_g2(
                star['id'],
                status=live_status,
                player_name=live.get('player_name') or star.get('player_name'),
            )
            if live_status == 'COMPLETED':
                update_order_status(order_id, 'delivered')
                return True, 'delivered'
            if _is_terminal_g2_failure(live_status):
                update_star_g2(star['id'], status='FAILED')
                ok_refund, refunded = _refund_failed_order(order_id)
                if ok_refund:
                    return False, f'refunded:{int(refunded)}'
                return False, 'واریز استارز ناموفق بود.'
        update_order_status(order_id, 'processing')
        return True, 'processing'

    if status in {'SUBMITTING', 'SUBMIT_UNKNOWN', 'FAILED'}:
        recovered = g2bulk.find_game_order_by_remark(
            f'Atomic Bot stars #{order_id}'
        )
        if recovered.get('found'):
            recovered_status = str(recovered.get('status') or 'PENDING').upper()
            update_star_g2(
                star['id'],
                order_id_g2=recovered['order_id'],
                status=recovered_status,
                player_name=recovered.get('player_name') or star.get('player_name'),
            )
            if recovered_status == 'COMPLETED':
                update_order_status(order_id, 'delivered')
                return True, 'delivered'
            if _is_terminal_g2_failure(recovered_status):
                ok_refund, refunded = _refund_failed_order(order_id)
                if ok_refund:
                    return False, f'refunded:{int(refunded)}'
                return False, 'واریز استارز ناموفق بود.'
            update_order_status(order_id, 'processing')
            return True, 'processing'
        update_order_status(order_id, 'processing')
        return True, 'processing'

    if status in {'REJECTED', 'FAILED'} and not star.get('g2_order_id'):
        ok_refund, refunded = _refund_failed_order(order_id)
        if ok_refund:
            return False, f'refunded:{int(refunded)}'
        return False, 'واریز استارز ناموفق بود.'

    # موجودی پیش از ساختِ سفارش چک شده (create_star_order_atomic). چکِ دوباره بعد
    # از پرداخت هر قطعیِ لحظه‌ایِ کاتالوگ را به ریفاندِ سفارشِ پرداخت‌شده تبدیل
    # می‌کرد، بی‌آنکه سفارشی ثبت شود؛ حالا فقط ردِ صریحِ تامین‌کننده ریفاند دارد.
    if not username:
        update_star_g2(star['id'], status='REJECTED')
        ok_refund, refunded = _refund_failed_order(order_id)
        if ok_refund:
            return False, f'refunded:{int(refunded)}'
        return False, 'آیدی تلگرام سفارش خالی است.'
    if not claim_star_submission(star['id']):
        update_order_status(order_id, 'processing')
        return True, 'processing'
    result = g2bulk.place_game_order(
        catalogue_name=star['catalogue'],
        player_id=username,
        remark=f'Atomic Bot stars #{order_id}',
        idempotency_key=g2bulk.stars_idempotency_key(order_id, star['id']),
        game_code=g2bulk.TELEGRAM_GAME_CODE,
    )
    if result.get('ok') and result.get('order_id'):
        api_status = str(result.get('status') or 'PENDING').upper()
        update_star_g2(
            star['id'],
            order_id_g2=result['order_id'],
            status=api_status,
            player_name=result.get('player_name') or star.get('player_name'),
        )
        if api_status == 'COMPLETED':
            update_order_status(order_id, 'delivered')
            return True, 'delivered'
        if _is_terminal_g2_failure(api_status):
            ok_refund, refunded = _refund_failed_order(order_id)
            if ok_refund:
                return False, f'refunded:{int(refunded)}'
            return False, 'واریز استارز ناموفق بود.'
        update_order_status(order_id, 'processing')
        return True, 'processing'
    if result.get('uncertain'):
        update_star_g2(star['id'], status='SUBMIT_UNKNOWN')
        update_order_status(order_id, 'processing')
        return True, 'processing'
    update_star_g2(star['id'], status='REJECTED')
    _set_star_error(star['id'], f'رد تامین‌کننده: {result.get("error") or "—"}')
    ok_refund, refunded = _refund_failed_order(order_id)
    if ok_refund:
        return False, f'refunded:{int(refunded)}'
    return False, result.get('error') or 'ثبت سفارش استارز ناموفق بود.'


def _set_star_error(star_id, error):
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute('UPDATE "StarOrders" SET "LastError"=%s,"UpdatedAt"=now() WHERE "Id"=%s',
                        (str(error)[:4000], int(star_id)))
            conn.commit()
    except Exception:  # noqa: BLE001 — دلیل کمکی است، نه شرطِ ریفاند
        _LOG.exception('star order error note failed id=%s', star_id)


def star_order_error(order_id):
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute('SELECT COALESCE("LastError",\'\') FROM "StarOrders" WHERE "OrderId"=%s',
                        (int(order_id),))
            row = cur.fetchone()
        return row[0] if row else ''
    except Exception:  # noqa: BLE001
        return ''


def toggle_star_package_manual(package_id):
    """تغییر وضعیت انجام دستی/خودکار بسته استارز توسط ادمین."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "StarPackages" SET "IsManual"=NOT COALESCE("IsManual",false),"UpdatedAt"=now() '
            'WHERE "Id"=%s RETURNING COALESCE("IsManual",false)',
            (int(package_id),),
        )
        row = cur.fetchone()
        conn.commit()
        return bool(row[0]) if row else False


def set_star_package_manual(package_id, is_manual=True):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "StarPackages" SET "IsManual"=%s,"UpdatedAt"=now() '
            'WHERE "Id"=%s',
            (bool(is_manual), int(package_id)),
        )
        conn.commit()


def list_manual_star_orders(limit=50):
    """لیست سفارش‌های استارز دستی در انتظار واریز ادمین."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT o."Id", o."TelegramId", o."TotalAmount", o."Status", '
            'o."PaymentMethod", o."CreatedAt", s."TargetUsername", s."StarsAmount", '
            's."CatalogueName", s."PlayerName", u."FirstName", u."TelegramUsername" '
            'FROM "Orders" o '
            'JOIN "StarOrders" s ON s."OrderId"=o."Id" '
            'LEFT JOIN "Users" u ON u."Id"=o."UserId" '
            'WHERE (s."IsManual"=true OR s."G2Status"=\'MANUAL_PENDING\') '
            'AND o."Status" IN (\'paid\', \'processing\') '
            'ORDER BY o."Id" DESC LIMIT %s',
            (max(1, min(int(limit), 100)),),
        )
        return cur.fetchall()


def count_pending_manual_star_orders():
    """تعداد سفارش‌های استارز دستی در انتظار واریز ادمین."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT COUNT(*) FROM "Orders" o '
            'JOIN "StarOrders" s ON s."OrderId"=o."Id" '
            'WHERE (s."IsManual"=true OR s."G2Status"=\'MANUAL_PENDING\') '
            'AND o."Status" IN (\'paid\', \'processing\')'
        )
        row = cur.fetchone()
        return int(row[0] or 0) if row else 0


def admin_complete_star_order(order_id):
    """تکمیل دستی سفارش استارز توسط ادمین."""
    order_id = int(order_id)
    star = get_star_order(order_id)
    if not star:
        return False, None, 'سفارش استارز پیدا نشد.'
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Status","TelegramId" FROM "Orders" WHERE "Id"=%s',
            (order_id,),
        )
        row = cur.fetchone()
        if not row:
            return False, None, 'سفارش پیدا نشد.'
        status, tg_id = row[0], row[1]
        if status in ('delivered', 'completed'):
            star['g2_status'] = 'COMPLETED'
            return True, tg_id, star
        if status not in ('paid', 'processing'):
            return False, tg_id, f'وضعیت سفارش {status} است و قابل تحویل نیست.'
        cur.execute(
            'UPDATE "Orders" SET "Status"=\'delivered\' WHERE "Id"=%s',
            (order_id,),
        )
        cur.execute(
            'UPDATE "StarOrders" SET "G2Status"=\'COMPLETED\',"UpdatedAt"=now() WHERE "OrderId"=%s',
            (order_id,),
        )
        conn.commit()
    star['g2_status'] = 'COMPLETED'
    return True, tg_id, star



def normalize_telegram_username(raw):
    text = str(raw or '').strip()
    text = text.translate(str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789'))
    text = re.sub(r'^https?://', '', text, flags=re.I)
    text = re.sub(r'^(?:t\.me|telegram\.me|telegram\.dog)/', '', text, flags=re.I)
    text = text.lstrip('@').split('?')[0].split('/')[0].strip()
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{4,31}', text or ''):
        return ''
    return text


def sync_gift_card_catalog(force=False):
    """موجودی و قیمت گیفت‌کارت را از G2B در دیتابیس ذخیره کن."""
    from datetime import datetime, timezone
    if not force:
        raw = get_setting('giftcard_catalog_last_sync', '')
        if raw:
            try:
                last = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
                if (datetime.now(timezone.utc) - last).total_seconds() < 24 * 3600:
                    return 0
            except (TypeError, ValueError):
                pass
    fx = profitability.get_usd_toman_rate(force=True)
    if not fx.get('ok'):
        return _reprice_gift_catalog_from_stored()
    rate = int(fx['rate'])
    catalog = g2bulk.list_gift_card_products(force=True)
    if not catalog.get('ok'):
        _LOG.warning('gift catalog sync failed: %s', catalog.get('error'))
        return _reprice_gift_catalog_from_stored(rate)
    profit = giftcard_profit_percent()
    live_ids = []
    updated = 0
    with get_conn() as conn, conn.cursor() as cur:
        for row in catalog.get('items') or []:
            product_id = int(row['id'])
            live_ids.append(product_id)
            sale = _gift_card_sale_toman(row['unit_price'], rate, profit)
            cur.execute(
                '''INSERT INTO "GiftCardCatalog"
                   ("G2ProductId","Brand","ProductTitle","FaceLabel","FaceAmount",
                    "FaceCurrency","CostUsd","SaleToman","Stock","InStock",
                    "IsActive","UpdatedAt")
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,true,now())
                   ON CONFLICT ("G2ProductId") DO UPDATE SET
                     "Brand"=EXCLUDED."Brand",
                     "ProductTitle"=EXCLUDED."ProductTitle",
                     "FaceLabel"=EXCLUDED."FaceLabel",
                     "FaceAmount"=EXCLUDED."FaceAmount",
                     "FaceCurrency"=EXCLUDED."FaceCurrency",
                     "CostUsd"=EXCLUDED."CostUsd",
                     "SaleToman"=EXCLUDED."SaleToman",
                     "Stock"=EXCLUDED."Stock",
                     "InStock"=EXCLUDED."InStock",
                     "IsActive"=true,
                     "UpdatedAt"=now()''',
                (
                    product_id, row['brand'], row['title'], row['face_label'],
                    row.get('face_amount'), row.get('face_currency') or '',
                    str(row['unit_price']), sale, int(row.get('stock') or 0),
                    bool(row.get('in_stock')),
                ),
            )
            updated += 1
        if live_ids:
            cur.execute(
                'UPDATE "GiftCardCatalog" SET "IsActive"=false,"InStock"=false,'
                '"UpdatedAt"=now() WHERE "G2ProductId" <> ALL(%s)',
                (live_ids,),
            )
        cur.execute(
            '''INSERT INTO "BotSettings"("Key","Value","UpdatedAt") VALUES(%s,%s,now())
               ON CONFLICT ("Key") DO UPDATE SET "Value"=EXCLUDED."Value",
               "UpdatedAt"=now()''',
            ('giftcard_catalog_last_sync', datetime.now(timezone.utc).isoformat()),
        )
        cur.execute(
            '''INSERT INTO "BotSettings"("Key","Value","UpdatedAt") VALUES(%s,%s,now())
               ON CONFLICT ("Key") DO UPDATE SET "Value"=EXCLUDED."Value",
               "UpdatedAt"=now()''',
            ('giftcard_usd_toman_rate', str(rate)),
        )
        conn.commit()
    return updated


def _reprice_gift_catalog_from_stored(rate=None):
    if rate is None:
        fx = profitability.get_usd_toman_rate(force=False)
        if not fx.get('ok'):
            return 0
        rate = int(fx['rate'])
    profit = giftcard_profit_percent()
    updated = 0
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "G2ProductId","CostUsd","SaleToman" FROM "GiftCardCatalog" '
            'WHERE "IsActive"=true'
        )
        rows = cur.fetchall()
        for product_id, cost_usd, sale in rows:
            new_price = _gift_card_sale_toman(cost_usd, rate, profit)
            if int(new_price) != int(sale or 0):
                cur.execute(
                    'UPDATE "GiftCardCatalog" SET "SaleToman"=%s,"UpdatedAt"=now() '
                    'WHERE "G2ProductId"=%s',
                    (new_price, product_id),
                )
                updated += 1
        cur.execute(
            '''INSERT INTO "BotSettings"("Key","Value","UpdatedAt") VALUES(%s,%s,now())
               ON CONFLICT ("Key") DO UPDATE SET "Value"=EXCLUDED."Value",
               "UpdatedAt"=now()''',
            ('giftcard_usd_toman_rate', str(rate)),
        )
        conn.commit()
    return updated


def sync_star_packages(force=False):
    """کاتالوگ استارز G2B را در دیتابیس ذخیره کن."""
    from datetime import datetime, timezone
    if not force:
        raw = get_setting('stars_catalog_last_sync', '')
        if raw:
            try:
                last = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
                if (datetime.now(timezone.utc) - last).total_seconds() < 24 * 3600:
                    return 0
            except (TypeError, ValueError):
                pass
    fx = profitability.get_usd_toman_rate(force=True)
    if not fx.get('ok'):
        return _reprice_star_packages_from_stored()
    rate = int(fx['rate'])
    snapshot = g2bulk.get_stars_snapshot(force=True)
    if not snapshot.get('ok'):
        _LOG.warning('stars catalog sync failed: %s', snapshot.get('error'))
        return _reprice_star_packages_from_stored(rate)
    profit = stars_profit_percent()
    live_names = []
    updated = 0
    pg_int_max = 2_147_483_647
    with get_conn() as conn, conn.cursor() as cur:
        for index, item in enumerate(snapshot.get('items') or []):
            name = item['name']
            kind = item.get('kind') or 'stars'
            months = int(item.get('months') or 0)
            sale = int(compute_gem_sale_price(item['cost_usd'], rate, profit))
            valid = (months > 0) if kind == 'premium' else g2bulk.stars_amount_for_sale(item['stars'])
            if not valid or sale <= 0 or sale > pg_int_max:
                _LOG.warning(
                    'skip star package %s amount=%s months=%s price=%s',
                    name, item.get('stars'), months, sale,
                )
                continue
            live_names.append(name)
            title = premium_title(months) if kind == 'premium' else _stars_title(item['stars'], name)
            savepoint = f'star_pkg_{index}'
            cur.execute(f'SAVEPOINT {savepoint}')
            try:
                is_manual_default = kind == 'stars' and (
                    int(item['stars']) in (1500, 2500) or name in ('1.5K Stars', '2.5K Stars'))
                cur.execute(
                    '''INSERT INTO "StarPackages"
                       ("CatalogueName","Title","StarsAmount","CostUsd","Price",
                        "IsAvailable","IsActive","SortOrder","IsManual","Kind","Months","UpdatedAt")
                       VALUES (%s,%s,%s,%s,%s,true,true,%s,%s,%s,%s,now())
                       ON CONFLICT ("CatalogueName") DO UPDATE SET
                         "Title"=EXCLUDED."Title",
                         "StarsAmount"=EXCLUDED."StarsAmount",
                         "CostUsd"=EXCLUDED."CostUsd",
                         "Price"=EXCLUDED."Price",
                         "IsAvailable"=true,
                         "IsActive"=true,
                         "SortOrder"=EXCLUDED."SortOrder",
                         "Kind"=EXCLUDED."Kind",
                         "Months"=EXCLUDED."Months",
                         "UpdatedAt"=now()''',
                    (name, title, int(item['stars']), str(item['cost_usd']), sale, index,
                     is_manual_default, kind, months),
                )
                cur.execute(f'RELEASE SAVEPOINT {savepoint}')
                updated += 1
            except Exception:
                cur.execute(f'ROLLBACK TO SAVEPOINT {savepoint}')
                cur.execute(f'RELEASE SAVEPOINT {savepoint}')
                _LOG.exception('star package upsert failed name=%s', name)
                continue
        if live_names:
            cur.execute(
                'UPDATE "StarPackages" SET "IsActive"=false,"IsAvailable"=false,'
                '"UpdatedAt"=now() WHERE "CatalogueName" <> ALL(%s)',
                (live_names,),
            )
        cur.execute(
            '''INSERT INTO "BotSettings"("Key","Value","UpdatedAt") VALUES(%s,%s,now())
               ON CONFLICT ("Key") DO UPDATE SET "Value"=EXCLUDED."Value",
               "UpdatedAt"=now()''',
            ('stars_catalog_last_sync', datetime.now(timezone.utc).isoformat()),
        )
        cur.execute(
            '''INSERT INTO "BotSettings"("Key","Value","UpdatedAt") VALUES(%s,%s,now())
               ON CONFLICT ("Key") DO UPDATE SET "Value"=EXCLUDED."Value",
               "UpdatedAt"=now()''',
            ('stars_usd_toman_rate', str(rate)),
        )
        conn.commit()
    try:
        _copy_premium_emoji_to_star_keys()
    except Exception:
        _LOG.exception('star package premium emoji copy failed')
    return updated


def _reprice_star_packages_from_stored(rate=None):
    if rate is None:
        fx = profitability.get_usd_toman_rate(force=False)
        if not fx.get('ok'):
            return 0
        rate = int(fx['rate'])
    profit = stars_profit_percent()
    updated = 0
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","CostUsd","Price" FROM "StarPackages" WHERE "IsActive"=true'
        )
        for pkg_id, cost_usd, price in cur.fetchall():
            new_price = compute_gem_sale_price(cost_usd, rate, profit)
            if int(new_price) != int(price or 0):
                cur.execute(
                    'UPDATE "StarPackages" SET "Price"=%s,"UpdatedAt"=now() WHERE "Id"=%s',
                    (new_price, pkg_id),
                )
                updated += 1
        cur.execute(
            '''INSERT INTO "BotSettings"("Key","Value","UpdatedAt") VALUES(%s,%s,now())
               ON CONFLICT ("Key") DO UPDATE SET "Value"=EXCLUDED."Value",
               "UpdatedAt"=now()''',
            ('stars_usd_toman_rate', str(rate)),
        )
        conn.commit()
    return updated


def sync_gift_and_star_catalogs(force=False):
    gift = 0
    stars = 0
    try:
        gift = sync_gift_card_catalog(force=force)
    except Exception:
        _LOG.exception('gift card catalog sync crashed')
    try:
        stars = sync_star_packages(force=force)
    except Exception:
        _LOG.exception('stars catalog sync crashed')
    games = 0
    try:
        import games_db
        # همیشه با فاصلهٔ ۲۴ ساعته (برای هر بازی یک درخواست کاتالوگ)؛ استارتِ ربات
        # منتظرش نمی‌ماند مگر از آخرین بار یک روز گذشته باشد.
        games = games_db.sync_game_packages(force=False)
    except Exception:
        _LOG.exception('game top-up catalog sync crashed')
    try:
        _copy_premium_emoji_to_product_keys()
    except Exception:
        _LOG.exception('product premium emoji copy after catalog sync failed')
    return gift + stars + games


def set_order_authority(order_id, authority, payment_method='zarinpal',
                        expected_amount=None, user_db_id=None):
    """سازگاری با فراخوان‌های قدیمی؛ ثبت بدون مبلغ مورد انتظار ممنوع است."""
    if payment_method != 'zarinpal' or expected_amount is None:
        return False, 'ثبت درگاه بدون مبلغ ثابت مجاز نیست.'
    return bind_order_authority(
        order_id, authority, expected_amount, user_db_id=user_db_id
    )


def _locked_order_financials(cur, order_id):
    cur.execute(
        'SELECT "Id","UserId","TelegramId","TotalAmount","DiscountAmount",'
        'COALESCE("WalletPaid",0),"Status","PaymentMethod","PaymentAuthority",'
        '"PaymentExpectedAmount","PaymentVerifiedAt",'
        'COALESCE("PaymentExpiresAt"<=now(),false) '
        'FROM "Orders" WHERE "Id"=%s FOR UPDATE',
        (int(order_id),),
    )
    row = cur.fetchone()
    if not row:
        raise ValueError('سفارش پیدا نشد.')
    cur.execute(
        'SELECT COALESCE(SUM("Price"*"Quantity"),0) FROM "OrderItems" WHERE "OrderId"=%s',
        (int(order_id),),
    )
    item_total = int(cur.fetchone()[0] or 0)
    net_total, payable = order_amounts(row[3], row[4], row[5], item_total)
    return row, net_total, payable


def validate_order_financials(order_id):
    try:
        with get_conn() as conn, conn.cursor() as cur:
            row, net_total, payable = _locked_order_financials(cur, order_id)
            conn.rollback()
            return True, net_total, payable, None
    except ValueError as e:
        return False, 0, 0, str(e)


def order_belongs_to(order_id, *, user_db_id=None, telegram_id=None):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "UserId","TelegramId" FROM "Orders" WHERE "Id"=%s',
            (int(order_id),),
        )
        row = cur.fetchone()
        return bool(row and valid_owner(
            row[0], row[1], user_db_id=user_db_id, telegram_id=telegram_id
        ))


def bind_order_authority(order_id, authority, expected_amount, user_db_id=None):
    """Authority را همراه مبلغ ثابت و فقط روی سفارش سالم/درانتظار ثبت می‌کند."""
    authority = str(authority or '').strip()
    if not authority or len(authority) > 100:
        return False, 'کد درگاه نامعتبر است.'
    try:
        expected_amount = checked_amount(
            expected_amount, minimum=1, label='مبلغ مورد انتظار درگاه'
        )
        with get_conn() as conn, conn.cursor() as cur:
            row, _net, payable = _locked_order_financials(cur, order_id)
            if row[6] != 'pending' or row[10]:
                return False, 'سفارش دیگر قابل پرداخت نیست.'
            if row[11]:
                return False, 'مهلت پرداخت سفارش تمام شده است.'
            if user_db_id is not None and int(row[1]) != int(user_db_id):
                return False, 'سفارش متعلق به این کاربر نیست.'
            if row[8] and row[8] != authority:
                return False, 'برای سفارش از قبل یک لینک درگاه فعال است.'
            if payable != expected_amount:
                return False, 'مبلغ سفارش هنگام ساخت لینک تغییر کرده است.'
            cur.execute(
                'UPDATE "Orders" SET "PaymentAuthority"=%s,"PaymentMethod"=\'zarinpal\','
                '"PaymentExpectedAmount"=%s WHERE "Id"=%s AND "Status"=\'pending\'',
                (authority, expected_amount, int(order_id)),
            )
            conn.commit()
            return cur.rowcount == 1, None
    except ValueError as e:
        return False, str(e)


def prepare_card_order_payment(order_id, user_db_id):
    """انتخاب کارت‌به‌کارت فقط برای سفارش سالمی که لینک درگاه فعال ندارد."""
    try:
        with get_conn() as conn, conn.cursor() as cur:
            row, _net, payable = _locked_order_financials(cur, order_id)
            if row[6] != 'pending' or row[10]:
                return False, 0, 'سفارش قابل پرداخت نیست.'
            if row[11]:
                return False, 0, 'مهلت پرداخت سفارش تمام شده است.'
            if int(row[1]) != int(user_db_id):
                return False, 0, 'سفارش متعلق به این کاربر نیست.'
            if row[8]:
                return False, 0, (
                    'برای این سفارش لینک زرین‌پال فعال است؛ همان لینک را بررسی کن '
                    'یا سفارش را لغو و دوباره ثبت کن.'
                )
            checked_amount(payable, label='مبلغ کارت‌به‌کارت')
            cur.execute(
                'UPDATE "Orders" SET "PaymentMethod"=\'card_transfer\','
                '"PaymentExpectedAmount"=%s WHERE "Id"=%s AND "Status"=\'pending\'',
                (payable, int(order_id)),
            )
            conn.commit()
            return cur.rowcount == 1, payable, None
    except ValueError as e:
        return False, 0, str(e)


def _ensure_pending_gateway_wallet_charge(cur, user_id, amount, authority, description):
    """Park a Zarinpal authority as an unpaid wallet charge in the caller transaction."""
    authority = str(authority or '').strip()
    if not authority or len(authority) > 100 or authority.startswith('wcard_'):
        raise ValueError('کد درگاه نامعتبر است.')
    amount = checked_amount(amount, minimum=1, label='مبلغ درگاه کیف پول')
    cur.execute(
        'SELECT "Id","Amount","IsPaid","PaymentExpectedAmount" '
        'FROM "WalletTransactions" '
        'WHERE "Authority"=%s AND "Kind"=\'charge\' FOR UPDATE',
        (authority,),
    )
    existing = cur.fetchone()
    if existing:
        tx_id, tx_amount, _is_paid, expected = existing
        if int(tx_amount) != amount or int(expected or tx_amount) != amount:
            raise ValueError('مبلغ لینک درگاه با تراکنش کیف پول موجود یکی نیست.')
        return tx_id
    cur.execute(
        'SELECT "Id" FROM "Wallets" WHERE "UserId"=%s FOR UPDATE',
        (int(user_id),),
    )
    wallet = cur.fetchone()
    if not wallet:
        cur.execute(
            'INSERT INTO "Wallets" ("UserId","Balance","UpdatedAt") '
            'VALUES (%s,0,now()) RETURNING "Id"',
            (int(user_id),),
        )
        wallet = cur.fetchone()
    cur.execute(
        'INSERT INTO "WalletTransactions" '
        '("WalletId","Amount","Kind","Description","Authority","IsPaid",'
        '"PaymentExpectedAmount","CreatedAt") '
        'VALUES (%s,%s,\'charge\',%s,%s,false,%s,now()) RETURNING "Id"',
        (wallet[0], amount, str(description or '')[:200], authority, amount),
    )
    return cur.fetchone()[0]


def _park_zarinpal_authority_for_order(cur, row, order_id, description):
    """Keep a late Zarinpal payment recoverable after the order is closed."""
    authority = str(row[8] or '').strip()
    expected = int(row[9] or 0)
    if row[7] != 'zarinpal' or not authority or expected <= 0:
        return None
    return _ensure_pending_gateway_wallet_charge(
        cur, row[1], expected, authority, description,
    )


def detach_order_authority_to_wallet(order_id, user_db_id):
    """Allow a safe method change while preserving a possible late payment.

    The old authority becomes a pending wallet charge. If the old link is paid
    later, its callback can only credit the wallet and cannot fulfill the order.
    """
    try:
        with get_conn() as conn, conn.cursor() as cur:
            row, _net, payable = _locked_order_financials(cur, order_id)
            if row[6] != 'pending' or row[10]:
                return False, 'سفارش قابل تغییر نیست.'
            if int(row[1]) != int(user_db_id):
                return False, 'سفارش متعلق به این کاربر نیست.'
            authority = str(row[8] or '').strip()
            expected = int(row[9] or 0)
            if not authority or row[7] != 'zarinpal' or expected != payable:
                return False, 'لینک درگاه فعالی برای تغییر پیدا نشد.'
            _park_zarinpal_authority_for_order(
                cur, row, order_id,
                f'لینک کنارگذاشته‌شده سفارش #{int(order_id)}',
            )
            cur.execute(
                'UPDATE "Orders" SET "PaymentMethod"=\'pending\','
                '"PaymentAuthority"=NULL,"PaymentExpectedAmount"=NULL '
                'WHERE "Id"=%s AND "Status"=\'pending\' AND "PaymentAuthority"=%s',
                (int(order_id), authority),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False, 'روش پرداخت هم‌زمان تغییر کرده؛ دوباره بررسی کن.'
            conn.commit()
            return True, None
    except (ValueError, TypeError) as e:
        return False, str(e)


def get_gateway_wallet_charge(authority):
    authority = str(authority or '').strip()
    if not authority:
        return None
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT t."Id",t."Amount",t."IsPaid",w."UserId",u."TelegramId" '
            'FROM "WalletTransactions" t '
            'JOIN "Wallets" w ON w."Id"=t."WalletId" '
            'LEFT JOIN "Users" u ON u."Id"=w."UserId" '
            'WHERE t."Authority"=%s AND t."Kind"=\'charge\'',
            (authority,),
        )
        return cur.fetchone()


def get_order_payment_expected(order_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "PaymentExpectedAmount" FROM "Orders" WHERE "Id"=%s',
            (int(order_id),),
        )
        row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else 0


def is_order_payment_expired(order_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT COALESCE("PaymentExpiresAt"<=now(),false) '
            'FROM "Orders" WHERE "Id"=%s',
            (int(order_id),),
        )
        row = cur.fetchone()
        return bool(row and row[0])


def record_order_payment_verified(order_id, method, expected_amount,
                                  authority=None, ref_id=None):
    """اثبات پرداخت را اتمیک ثبت و سفارش را برای تحویل claim می‌کند."""
    try:
        expected_amount = checked_amount(expected_amount, label='مبلغ تأییدشده')
        with get_conn() as conn, conn.cursor() as cur:
            row, _net, payable = _locked_order_financials(cur, order_id)
            if row[10]:
                if row[7] != method:
                    return False, 'payment method mismatch'
                if payable != expected_amount or int(row[9] or 0) != expected_amount:
                    return False, 'payment amount mismatch'
                if authority and row[8] != authority:
                    return False, 'authority mismatch'
                return True, 'already_verified'
            if row[6] != 'pending':
                return False, f'invalid status: {row[6]}'
            if row[7] != method:
                return False, 'payment method mismatch'
            if payable != expected_amount or int(row[9] or 0) != expected_amount:
                return False, 'payment amount mismatch'
            if method == 'zarinpal' and (
                not authority or row[8] != authority
            ):
                return False, 'authority mismatch'
            if method == 'zarinpal' and not str(ref_id or '').strip():
                return False, 'missing gateway reference'
            cur.execute(
                'UPDATE "Orders" SET "PaymentVerifiedAt"=now(),"PaymentRefId"=%s,'
                '"Status"=\'processing\' WHERE "Id"=%s AND "Status"=\'pending\' '
                'AND "PaymentVerifiedAt" IS NULL',
                (str(ref_id or '')[:100], int(order_id)),
            )
            conn.commit()
            return cur.rowcount == 1, 'verified'
    except ValueError as e:
        return False, str(e)


def get_order(order_id):
    """Id, UserId, TotalAmount, Status, PaymentMethod, PaymentAuthority, TelegramId, WalletPaid"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "UserId", "TotalAmount", "Status", "PaymentMethod", '
            '"PaymentAuthority", "TelegramId", COALESCE("WalletPaid", 0) '
            'FROM "Orders" WHERE "Id"=%s',
            (order_id,),
        )
        return cur.fetchone()


def get_order_payable(order_id):
    ok, _net, payable, _error = validate_order_financials(order_id)
    return payable if ok else 0


def apply_wallet_to_order(user_db_id, order_id):
    """کسر موجودی به اندازه ممکن از مبلغ باقی‌مانده.
    خروجی: (ok, used, remaining, new_balance, error)"""
    try:
        with get_conn() as conn, conn.cursor() as cur:
            row, net_total, remaining = _locked_order_financials(cur, order_id)
            if row[6] != 'pending' or row[10]:
                return False, 0, 0, 0, 'سفارش قابل پرداخت نیست.'
            if row[11]:
                return False, 0, remaining, 0, 'مهلت پرداخت سفارش تمام شده است.'
            if int(row[1]) != int(user_db_id):
                return False, 0, remaining, 0, 'سفارش متعلق به این کاربر نیست.'
            if row[8]:
                return False, 0, remaining, 0, (
                    'برای این سفارش لینک درگاه فعال است؛ ابتدا سفارش را لغو و دوباره ثبت کن.'
                )
            if remaining <= 0:
                return False, 0, 0, 0, 'مبلغی برای پرداخت نمانده.'
            cur.execute(
                'SELECT "Id","Balance" FROM "Wallets" WHERE "UserId"=%s FOR UPDATE',
                (int(user_db_id),),
            )
            wallet = cur.fetchone()
            balance = int(wallet[1] if wallet else 0)
            if not wallet or balance <= 0:
                return False, 0, remaining, balance, 'موجودی کیف پول صفر است.'
            use = min(balance, remaining)
            checked_amount(use, label='مبلغ کسر کیف پول')
            new_balance = balance - use
            new_wallet_paid = int(row[5]) + use
            new_remaining = net_total - new_wallet_paid
            cur.execute(
                'UPDATE "Wallets" SET "Balance"=%s,"UpdatedAt"=now() WHERE "Id"=%s',
                (new_balance, wallet[0]),
            )
            cur.execute(
                'INSERT INTO "WalletTransactions" '
                '("WalletId","Amount","Kind","Description","IsPaid","CreatedAt") '
                'VALUES (%s,%s,\'spend\',%s,true,now())',
                (wallet[0], use, f'پرداخت سفارش #{order_id} (کیف پول)'),
            )
            if new_remaining == 0:
                cur.execute(
                    'UPDATE "Orders" SET "WalletPaid"=%s,"PaymentMethod"=\'wallet\','
                    '"PaymentExpectedAmount"=%s,"PaymentVerifiedAt"=now(),'
                    '"PaymentRefId"=%s,"Status"=\'processing\' WHERE "Id"=%s',
                    (new_wallet_paid, net_total, f'wallet:{order_id}', int(order_id)),
                )
            else:
                cur.execute(
                    'UPDATE "Orders" SET "WalletPaid"=%s,"PaymentMethod"=\'pending\','
                    '"PaymentAuthority"=NULL,"PaymentExpectedAmount"=NULL WHERE "Id"=%s',
                    (new_wallet_paid, int(order_id)),
                )
            conn.commit()
            return True, use, new_remaining, new_balance, None
    except ValueError as e:
        return False, 0, 0, 0, str(e)


def refund_order_wallet(order_id):
    """اگر از کیف پول چیزی کسر شده، برگردان و WalletPaid را صفر کن."""
    raise RuntimeError(
        'Unsafe legacy refund path is disabled; use an atomic order cancellation flow.'
    )


def _release_manual_gem_reservations(cur, order_id):
    """Release only unpaid manual inventory reservations in caller transaction."""
    cur.execute(
        'SELECT "Id","GemPackageId","OrderItemId" FROM "GemOrderInfo" '
        'WHERE "OrderId"=%s AND "G2BulkStatus"=\'MANUAL_RESERVED\' '
        'FOR UPDATE',
        (int(order_id),),
    )
    reservations = cur.fetchall()
    for info_id, package_id, item_id in reservations:
        qty = 1
        if item_id:
            cur.execute(
                'SELECT COALESCE("Quantity",1) FROM "OrderItems" WHERE "Id"=%s',
                (int(item_id),),
            )
            item = cur.fetchone()
            if item:
                qty = max(1, int(item[0] or 1))
        cur.execute(
            'UPDATE "GemPackages" SET "Stock"="Stock"+%s WHERE "Id"=%s',
            (qty, int(package_id)),
        )
        if cur.rowcount != 1:
            raise ValueError('بسته رزروشده برای آزادسازی پیدا نشد.')
        cur.execute(
            'UPDATE "GemOrderInfo" SET "G2BulkStatus"=\'MANUAL_RELEASED\','
            '"CredentialCiphertext"=CASE WHEN "PurchaseType"=\'by_credentials\' '
            'THEN NULL ELSE "CredentialCiphertext" END,'
            '"CredentialStatus"=CASE WHEN "PurchaseType"=\'by_credentials\' '
            'THEN \'deleted\' ELSE "CredentialStatus" END,'
            '"CredentialDeletedAt"=CASE WHEN "PurchaseType"=\'by_credentials\' '
            'THEN now() ELSE "CredentialDeletedAt" END '
            'WHERE "Id"=%s AND "G2BulkStatus"=\'MANUAL_RESERVED\'',
            (int(info_id),),
        )
    return len(reservations)


def cancel_order_and_refund(order_id, telegram_id=None):
    """لغو و بازپرداخت سهم کیف پول در یک تراکنش و فقط پیش از اثبات پرداخت."""
    with get_conn() as conn, conn.cursor() as cur:
        try:
            row, _net, _payable = _locked_order_financials(cur, order_id)
        except ValueError as e:
            return False, 0, str(e)
        if telegram_id is not None and str(row[2] or '') != str(telegram_id):
            return False, 0, 'سفارش متعلق به این کاربر نیست.'
        if row[6] != 'pending' or row[10]:
            return False, 0, 'سفارش پرداخت‌شده یا در حال پردازش قابل لغو نیست.'
        if row[8]:
            return False, 0, (
                'برای سفارش لینک درگاه صادر شده است. برای جلوگیری از گم‌شدن پرداخت، '
                'لغو خودکار ممکن نیست؛ ابتدا وضعیت پرداخت باید بررسی شود.'
            )
        _release_manual_gem_reservations(cur, order_id)
        refunded = int(row[5] or 0)
        if refunded:
            cur.execute(
                'SELECT "Id","Balance" FROM "Wallets" WHERE "UserId"=%s FOR UPDATE',
                (row[1],),
            )
            wallet = cur.fetchone()
            if not wallet:
                return False, 0, 'کیف پول کاربر پیدا نشد.'
            cur.execute(
                'UPDATE "Wallets" SET "Balance"=%s,"UpdatedAt"=now() WHERE "Id"=%s',
                (int(wallet[1]) + refunded, wallet[0]),
            )
            cur.execute(
                'INSERT INTO "WalletTransactions" '
                '("WalletId","Amount","Kind","Description","IsPaid","CreatedAt") '
                'VALUES (%s,%s,\'charge\',%s,true,now())',
                (wallet[0], refunded, f'برگشت کیف پول سفارش #{order_id}'),
            )
        cur.execute(
            'UPDATE "Orders" SET "WalletPaid"=0,"Status"=\'canceled\','
            '"PaymentAuthority"=NULL,"PaymentExpectedAmount"=NULL WHERE "Id"=%s',
            (int(order_id),),
        )
        conn.commit()
        return True, refunded, None


def list_expired_unpaid_orders(limit=50):
    """سفارش منقضی بدون اثبات پرداخت/رسید در انتظار بررسی."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT o."Id",o."PaymentMethod",o."PaymentAuthority",'
            'o."PaymentExpectedAmount",o."TelegramId" '
            'FROM "Orders" o '
            'WHERE o."Status"=\'pending\' AND o."PaymentVerifiedAt" IS NULL '
            'AND o."PaymentExpiresAt" IS NOT NULL AND o."PaymentExpiresAt"<=now() '
            'AND NOT EXISTS (SELECT 1 FROM "PaymentReceipts" r '
            ' WHERE r."OrderId"=o."Id" AND r."Status"=\'pending\' '
            ' AND r."FileId"<>\'\') '
            'ORDER BY o."PaymentExpiresAt" LIMIT %s',
            (max(1, min(int(limit), 100)),),
        )
        return cur.fetchall()


def list_pending_zarinpal_orders(limit=50, user_db_id=None):
    """سفارش زرین‌پال در انتظار که باید بدون منتظر انقضا از بانک پرسیده شود."""
    limit = max(1, min(int(limit), 100))
    sql = (
        'SELECT o."Id",o."PaymentAuthority",o."PaymentExpectedAmount",o."TelegramId" '
        'FROM "Orders" o '
        'WHERE o."Status"=\'pending\' AND o."PaymentVerifiedAt" IS NULL '
        'AND o."PaymentMethod"=\'zarinpal\' '
        'AND o."PaymentAuthority" IS NOT NULL AND o."PaymentAuthority"<>\'\' '
    )
    params = []
    if user_db_id is not None:
        sql += 'AND o."UserId"=%s '
        params.append(int(user_db_id))
    sql += 'ORDER BY o."Id" LIMIT %s'
    params.append(limit)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, tuple(params))
        return cur.fetchall()


def list_pending_zarinpal_wallet_charges(limit=50, user_db_id=None):
    """شارژ زرین‌پال کیف پول که هنوز تأیید نشده."""
    limit = max(1, min(int(limit), 100))
    sql = (
        'SELECT t."Authority",t."Amount",u."TelegramId" '
        'FROM "WalletTransactions" t '
        'JOIN "Wallets" w ON w."Id"=t."WalletId" '
        'LEFT JOIN "Users" u ON u."Id"=w."UserId" '
        'WHERE t."Kind"=\'charge\' AND t."IsPaid"=false '
        'AND t."Authority" IS NOT NULL AND t."Authority"<>\'\' '
        'AND t."Authority" NOT LIKE \'wcard_%%\' '
        'AND t."Authority" NOT LIKE \'rejected_%%\' '
        'AND t."PaymentVerifiedAt" IS NULL '
    )
    params = []
    if user_db_id is not None:
        sql += 'AND w."UserId"=%s '
        params.append(int(user_db_id))
    sql += 'ORDER BY t."Id" LIMIT %s'
    params.append(limit)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, tuple(params))
        return cur.fetchall()


def expire_order_and_refund(order_id):
    """لغو اتمیک فقط اگر هنوز منقضی و پرداخت‌نشده و بدون رسید باشد."""
    with get_conn() as conn, conn.cursor() as cur:
        try:
            row, _net, _payable = _locked_order_financials(cur, order_id)
        except ValueError as exc:
            return False, 0, str(exc)
        if row[6] != 'pending' or row[10]:
            return False, 0, 'سفارش دیگر منقضی‌شدنی نیست.'
        cur.execute(
            'SELECT 1 FROM "Orders" WHERE "Id"=%s '
            'AND "PaymentExpiresAt" IS NOT NULL AND "PaymentExpiresAt"<=now()',
            (int(order_id),),
        )
        if not cur.fetchone():
            return False, 0, 'مهلت سفارش هنوز تمام نشده است.'
        cur.execute(
            'SELECT 1 FROM "PaymentReceipts" WHERE "OrderId"=%s '
            'AND "Status"=\'pending\' AND "FileId"<>\'\' LIMIT 1',
            (int(order_id),),
        )
        if cur.fetchone():
            return False, 0, 'رسید سفارش در انتظار بررسی است.'
        try:
            _park_zarinpal_authority_for_order(
                cur, row, order_id,
                f'پرداخت دیرهنگام سفارش #{int(order_id)}',
            )
        except ValueError as exc:
            conn.rollback()
            return False, 0, str(exc)
        _release_manual_gem_reservations(cur, order_id)
        refunded = int(row[5] or 0)
        if refunded:
            cur.execute(
                'SELECT "Id","Balance" FROM "Wallets" '
                'WHERE "UserId"=%s FOR UPDATE',
                (row[1],),
            )
            wallet = cur.fetchone()
            if not wallet:
                return False, 0, 'کیف پول کاربر پیدا نشد.'
            cur.execute(
                'UPDATE "Wallets" SET "Balance"=%s,"UpdatedAt"=now() '
                'WHERE "Id"=%s',
                (int(wallet[1]) + refunded, wallet[0]),
            )
            cur.execute(
                'INSERT INTO "WalletTransactions" '
                '("WalletId","Amount","Kind","Description","IsPaid","CreatedAt") '
                'VALUES (%s,%s,\'charge\',%s,true,now())',
                (wallet[0], refunded, f'برگشت انقضای سفارش #{order_id}'),
            )
        cur.execute(
            'UPDATE "Orders" SET "WalletPaid"=0,"Status"=\'canceled\','
            '"PaymentAuthority"=NULL,"PaymentExpectedAmount"=NULL,'
            '"PaymentRefId"=\'expired\' WHERE "Id"=%s '
            'AND "Status"=\'pending\' AND "PaymentVerifiedAt" IS NULL',
            (int(order_id),),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False, 0, 'وضعیت سفارش هم‌زمان تغییر کرد.'
        conn.commit()
        return True, refunded, None


def approve_card_order_payment(order_id):
    """تأیید اتمیک کارت‌به‌کارت؛ بدون رسید تصویری، مبلغ سالم و وضعیت pending ممنوع."""
    with get_conn() as conn, conn.cursor() as cur:
        try:
            row, _net, payable = _locked_order_financials(cur, order_id)
        except ValueError as e:
            return False, str(e)
        if row[6] != 'pending' or row[10]:
            return False, 'سفارش قبلاً بررسی یا پردازش شده است.'
        if row[7] != 'card_transfer':
            return False, 'روش پرداخت سفارش کارت‌به‌کارت نیست.'
        if payable <= 0:
            return False, 'مبلغ قابل پرداخت سفارش نامعتبر است.'
        if int(row[9] or 0) != payable:
            return False, 'مبلغ ثابت رسید با مانده سفارش تطابق ندارد.'
        cur.execute(
            'SELECT "Id" FROM "PaymentReceipts" '
            'WHERE "OrderId"=%s AND "Status"=\'pending\' AND "FileId"<>\'\' '
            'ORDER BY "Id" DESC LIMIT 1 FOR UPDATE',
            (int(order_id),),
        )
        receipt = cur.fetchone()
        if not receipt:
            return False, 'رسید تصویری تأییدنشده‌ای برای سفارش وجود ندارد.'
        cur.execute(
            'UPDATE "Orders" SET "PaymentExpectedAmount"=%s,'
            '"PaymentVerifiedAt"=now(),"PaymentRefId"=%s,"Status"=\'processing\' '
            'WHERE "Id"=%s AND "Status"=\'pending\'',
            (payable, f'card-receipt:{receipt[0]}', int(order_id)),
        )
        if cur.rowcount != 1:
            return False, 'سفارش هم‌زمان توسط درخواست دیگری پردازش شد.'
        cur.execute(
            'UPDATE "PaymentReceipts" SET "Status"=\'approved\',"ReviewedAt"=now() '
            'WHERE "OrderId"=%s AND "Status"=\'pending\'',
            (int(order_id),),
        )
        conn.commit()
        return True, 'verified'


def reject_card_order_payment(order_id):
    """رد رسید و بازگشت اتمیک سهم کیف پول در یک تراکنش."""
    with get_conn() as conn, conn.cursor() as cur:
        try:
            row, _net, _payable = _locked_order_financials(cur, order_id)
        except ValueError as e:
            return False, 0, str(e)
        if row[6] != 'pending' or row[10]:
            return False, 0, 'سفارش پرداخت‌شده یا در حال پردازش قابل رد نیست.'
        if row[7] != 'card_transfer':
            return False, 0, 'روش پرداخت سفارش کارت‌به‌کارت نیست.'
        # حتی اگر لینک درگاه هم بوده، رد رسید کارت باید ممکن باشد
        _release_manual_gem_reservations(cur, order_id)
        refunded = int(row[5] or 0)
        if refunded:
            cur.execute(
                'SELECT "Id","Balance" FROM "Wallets" WHERE "UserId"=%s FOR UPDATE',
                (row[1],),
            )
            wallet = cur.fetchone()
            if not wallet:
                cur.execute(
                    'INSERT INTO "Wallets" ("UserId","Balance","UpdatedAt") '
                    'VALUES (%s,0,now()) '
                    'ON CONFLICT ("UserId") DO UPDATE SET "UpdatedAt"=now() '
                    'RETURNING "Id","Balance"',
                    (row[1],),
                )
                wallet = cur.fetchone()
            if not wallet:
                return False, 0, 'کیف پول کاربر پیدا نشد.'
            cur.execute(
                'UPDATE "Wallets" SET "Balance"=%s,"UpdatedAt"=now() WHERE "Id"=%s',
                (int(wallet[1]) + refunded, wallet[0]),
            )
            cur.execute(
                'INSERT INTO "WalletTransactions" '
                '("WalletId","Amount","Kind","Description","IsPaid","CreatedAt") '
                'VALUES (%s,%s,\'charge\',%s,true,now())',
                (wallet[0], refunded, f'برگشت کیف پول سفارش #{order_id}'),
            )
        cur.execute(
            'UPDATE "PaymentReceipts" SET "Status"=\'rejected\',"ReviewedAt"=now() '
            'WHERE "OrderId"=%s AND "Status"=\'pending\'',
            (int(order_id),),
        )
        cur.execute(
            'UPDATE "Orders" SET "WalletPaid"=0,"Status"=\'canceled\','
            '"PaymentAuthority"=NULL,"PaymentExpectedAmount"=NULL WHERE "Id"=%s',
            (int(order_id),),
        )
        conn.commit()
        return True, refunded, None


def add_order_item(order_id, product_name, price, qty=1, product_id=None):
    price = checked_amount(price, label='قیمت قلم سفارش')
    qty = checked_amount(qty, maximum=1_000, label='تعداد قلم سفارش')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "OrderItems" '
            '("OrderId", "ProductId", "ProductName", "Price", "Quantity") '
            'VALUES (%s, %s, %s, %s, %s) RETURNING "Id"',
            (order_id, product_id, product_name, price, qty),
        )
        item_id = cur.fetchone()[0]
        conn.commit()
        return item_id


def add_gem_order_info(order_id, order_item_id, gem_package_id, purchase_type,
                       telegram_id='', game_uid=None, player_name=None,
                       login_method=None, login_email=None,
                       login_password=None, backup_code=None):
    if login_password or backup_code:
        raise ValueError(
            'ذخیره رمز یا کد بازیابی به‌صورت متن ساده ممنوع است؛ از خزانه رمزگذاری استفاده کن.'
        )
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "GemOrderInfo" '
            '("OrderId", "OrderItemId", "GemPackageId", "PurchaseType", "TelegramId", '
            '"GameUID", "PlayerName", "LoginMethod", "LoginEmail") '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING "Id"',
            (
                order_id, order_item_id, gem_package_id, purchase_type, str(telegram_id),
                game_uid, player_name, login_method, login_email,
            ),
        )
        info_id = cur.fetchone()[0]
        conn.commit()
        return info_id


def update_order_status(order_id, status):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('UPDATE "Orders" SET "Status"=%s WHERE "Id"=%s', (status, order_id))
        conn.commit()


def get_user_orders(user_db_id, limit=10):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "TotalAmount", "Status", "CreatedAt" FROM "Orders" '
            'WHERE "UserId"=%s ORDER BY "Id" DESC LIMIT %s',
            (user_db_id, limit),
        )
        return cur.fetchall()


def get_gem_infos_for_order(order_id):
    """Delivery rows including the persisted provider submission state.

    خروجی: (info_id, pkg_id, game_uid, player_name, auto_deliver, catalogue,
    g2_id, amount, g2_status, purchase_type, plan_type)
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT g."Id", g."GemPackageId", g."GameUID", g."PlayerName", '
            'p."AutoDeliver", p."G2BulkCatalogueName", g."G2BulkOrderId", '
            'p."Amount", COALESCE(g."G2BulkStatus",\'\'), '
            'COALESCE(g."PurchaseType",p."PurchaseType"), COALESCE(p."PlanType",\'\') '
            'FROM "GemOrderInfo" g '
            'JOIN "GemPackages" p ON p."Id"=g."GemPackageId" '
            'WHERE g."OrderId"=%s',
            (order_id,),
        )
        return cur.fetchall()


def update_gem_g2bulk(info_id, order_id_g2=None, status=None, player_name=None):
    with get_conn() as conn, conn.cursor() as cur:
        if order_id_g2 is not None:
            cur.execute(
                'UPDATE "GemOrderInfo" SET "G2BulkOrderId"=%s, "G2BulkStatus"=%s WHERE "Id"=%s',
                (str(order_id_g2), status or 'PENDING', info_id),
            )
        elif status is not None:
            cur.execute(
                'UPDATE "GemOrderInfo" SET "G2BulkStatus"=%s WHERE "Id"=%s',
                (status, info_id),
            )
        if player_name:
            cur.execute(
                'UPDATE "GemOrderInfo" SET "PlayerName"=%s '
                'WHERE "Id"=%s AND ("PlayerName" IS NULL OR "PlayerName"=\'\')',
                (player_name, info_id),
            )
        conn.commit()


def apply_g2bulk_webhook(
    local_order_id, info_id, provider_order_id, player_id, status,
    player_name='',
):
    """Apply one authenticated terminal callback without submitting an order."""
    local_order_id = int(local_order_id)
    info_id = int(info_id)
    provider_order_id = str(provider_order_id or '').strip()
    player_id = str(player_id or '').strip()
    status = str(status or '').strip().upper()
    if status == 'CANCELED':
        status = 'FAILED'
    if status not in ('COMPLETED', 'FAILED'):
        return False, 'non-terminal status'
    if not provider_order_id or not player_id:
        return False, 'provider order id and player id are required'

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT g."GameUID",g."G2BulkOrderId",g."G2BulkStatus",'
            'o."PaymentVerifiedAt",o."PaymentRefId",o."Status" '
            'FROM "GemOrderInfo" g JOIN "Orders" o ON o."Id"=g."OrderId" '
            'WHERE g."Id"=%s AND g."OrderId"=%s FOR UPDATE OF g,o',
            (info_id, local_order_id),
        )
        row = cur.fetchone()
        if not row:
            return False, 'local item not found'
        (
            game_uid, stored_provider_id, existing_g2_status,
            verified_at, payment_ref, order_status,
        ) = row
        if str(stored_provider_id or '').strip() != provider_order_id:
            return False, 'provider order id mismatch'
        if str(game_uid or '').strip() != player_id:
            return False, 'player id mismatch'
        if not verified_at or not str(payment_ref or '').strip():
            return False, 'payment is not verified'
        # Terminal success is monotonic: a delayed/reordered FAILED webhook
        # must never downgrade a delivery that was already confirmed.
        if (
            str(existing_g2_status or '').upper() == 'COMPLETED'
            or order_status in ('delivered', 'completed')
        ):
            return True, 'delivered'

        cur.execute(
            'UPDATE "GemOrderInfo" SET "G2BulkStatus"=%s,'
            '"PlayerName"=COALESCE(NULLIF(%s,\'\'),"PlayerName") '
            'WHERE "Id"=%s',
            (status, str(player_name or ''), info_id),
        )
        if status == 'FAILED':
            # اگر همه‌ی اقلام اتوماتیک رد شده‌اند، ریفاند کن
            cur.execute(
                'SELECT '
                'COUNT(*) FILTER (WHERE p."AutoDeliver"=true),'
                'COUNT(*) FILTER (WHERE p."AutoDeliver"=true '
                'AND COALESCE(g."G2BulkStatus",\'\') IN '
                '(\'FAILED\',\'REJECTED\',\'CANCELED\',\'CANCELLED\')),'
                'COUNT(*) FILTER (WHERE p."AutoDeliver"=true '
                'AND COALESCE(g."G2BulkStatus",\'\')=\'COMPLETED\') '
                'FROM "GemOrderInfo" g '
                'JOIN "GemPackages" p ON p."Id"=g."GemPackageId" '
                'WHERE g."OrderId"=%s',
                (local_order_id,),
            )
            total_auto, failed_auto, completed_auto = cur.fetchone()
            conn.commit()
            if (
                total_auto
                and int(failed_auto or 0) == int(total_auto)
                and int(completed_auto or 0) == 0
            ):
                ok_refund, refunded = _refund_failed_order(local_order_id)
                if ok_refund:
                    return True, f'refunded:{int(refunded)}'
            return True, 'failed'

        cur.execute(
            'SELECT '
            'COUNT(*) FILTER (WHERE p."AutoDeliver"=true),'
            'COUNT(*) FILTER (WHERE p."AutoDeliver"=true '
            'AND g."G2BulkStatus"=\'COMPLETED\'),'
            'COUNT(*) FILTER (WHERE p."AutoDeliver"=false) '
            'FROM "GemOrderInfo" g '
            'JOIN "GemPackages" p ON p."Id"=g."GemPackageId" '
            'WHERE g."OrderId"=%s',
            (local_order_id,),
        )
        total_auto, completed_auto, total_manual = cur.fetchone()
        if total_auto and completed_auto == total_auto and not total_manual:
            cur.execute(
                'UPDATE "Orders" SET "Status"=\'delivered\' WHERE "Id"=%s',
                (local_order_id,),
            )
            result = 'delivered'
        elif total_auto and completed_auto == total_auto:
            cur.execute(
                'UPDATE "Orders" SET "Status"=\'paid\' WHERE "Id"=%s',
                (local_order_id,),
            )
            result = 'paid'
        else:
            cur.execute(
                'UPDATE "Orders" SET "Status"=\'processing\' WHERE "Id"=%s '
                'AND "Status" NOT IN (\'delivered\',\'completed\')',
                (local_order_id,),
            )
            result = order_status
        conn.commit()
        return True, result


def record_gem_profit_snapshot(info_id, order_id, supplier_cost_usd, rate_info):
    """هزینه و نرخ همان لحظه را یک‌بار و بدون امکان بازنویسی ذخیره می‌کند."""
    try:
        cost_usd = Decimal(str(supplier_cost_usd))
    except (InvalidOperation, TypeError, ValueError):
        return False
    if cost_usd <= 0:
        return False
    rate_info = rate_info or {}
    rate = rate_info.get('rate') if rate_info.get('ok') else None
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT o."TotalAmount",o."DiscountAmount",oi."Price",oi."Quantity",'
                '(SELECT COALESCE(SUM(x."Price"*x."Quantity"),0) '
                ' FROM "OrderItems" x WHERE x."OrderId"=o."Id") '
                'FROM "GemOrderInfo" g '
                'JOIN "Orders" o ON o."Id"=g."OrderId" '
                'JOIN "OrderItems" oi ON oi."Id"=g."OrderItemId" '
                'WHERE g."Id"=%s AND o."Id"=%s',
                (int(info_id), int(order_id)),
            )
            row = cur.fetchone()
            if not row or int(row[4] or 0) <= 0:
                return False
            net_sale = int(row[0]) - int(row[1] or 0)
            item_subtotal = int(row[2]) * int(row[3])
            sale_amount = profitability.allocate_sale_amount(
                net_sale, item_subtotal, int(row[4])
            )
            supplier_toman = gross_profit = None
            if rate:
                supplier_toman, gross_profit = profitability.calculate_gross_profit(
                    sale_amount, cost_usd, int(rate)
                )
            cur.execute(
                'INSERT INTO "OrderProfitSnapshots" '
                '("OrderId","GemOrderInfoId","SaleAmountToman","SupplierCostUsd",'
                '"UsdTomanRate","SupplierCostToman","GrossProfitToman","FxSource",'
                '"FxObservedMs","CapturedAt") '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,now()) '
                'ON CONFLICT ("GemOrderInfoId") DO NOTHING',
                (
                    int(order_id), int(info_id), sale_amount, cost_usd,
                    int(rate) if rate else None, supplier_toman, gross_profit,
                    str(rate_info.get('source') or 'rate_unavailable')[:80],
                    rate_info.get('observed_ms'),
                ),
            )
            conn.commit()
            return cur.rowcount == 1
    except Exception:
        _LOG.exception(
            "Could not persist profit snapshot for order=%s info=%s",
            order_id,
            info_id,
        )
        return False


def profit_report_stats():
    """سود ناخالص تحقق‌یافته؛ فقط سفارش G2 تکمیل‌شده با snapshot دقیق."""
    with get_conn() as conn, conn.cursor() as cur:
        condition = (
            'g."G2BulkStatus"=\'COMPLETED\' '
            'AND p."GrossProfitToman" IS NOT NULL'
        )
        cur.execute(
            'SELECT COUNT(*),COALESCE(SUM(p."SaleAmountToman"),0),'
            'COALESCE(SUM(p."SupplierCostToman"),0),'
            'COALESCE(SUM(p."GrossProfitToman"),0),'
            'COALESCE(SUM(p."SupplierCostUsd"),0) '
            'FROM "OrderProfitSnapshots" p '
            'JOIN "GemOrderInfo" g ON g."Id"=p."GemOrderInfoId" '
            f'WHERE {condition}'
        )
        all_time = cur.fetchone()
        cur.execute(
            'SELECT COUNT(*),COALESCE(SUM(p."SaleAmountToman"),0),'
            'COALESCE(SUM(p."SupplierCostToman"),0),'
            'COALESCE(SUM(p."GrossProfitToman"),0) '
            'FROM "OrderProfitSnapshots" p '
            'JOIN "GemOrderInfo" g ON g."Id"=p."GemOrderInfoId" '
            f'WHERE {condition} AND p."CapturedAt">=now()-interval \'30 days\''
        )
        month = cur.fetchone()
        cur.execute(
            'SELECT COUNT(*) FROM "GemOrderInfo" g '
            'JOIN "Orders" o ON o."Id"=g."OrderId" '
            'LEFT JOIN "OrderProfitSnapshots" p ON p."GemOrderInfoId"=g."Id" '
            'WHERE g."G2BulkStatus"=\'COMPLETED\' '
            'AND o."PaymentVerifiedAt" IS NOT NULL '
            'AND (p."Id" IS NULL OR p."GrossProfitToman" IS NULL)'
        )
        missing = int(cur.fetchone()[0] or 0)
        return {
            'count': int(all_time[0] or 0),
            'sales': int(all_time[1] or 0),
            'cost': int(all_time[2] or 0),
            'profit': int(all_time[3] or 0),
            'cost_usd': Decimal(str(all_time[4] or 0)),
            'month_count': int(month[0] or 0),
            'month_sales': int(month[1] or 0),
            'month_cost': int(month[2] or 0),
            'month_profit': int(month[3] or 0),
            'missing': missing,
        }


def list_profit_snapshots(limit=20):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT p."OrderId",gp."Amount",p."SaleAmountToman",'
            'p."SupplierCostUsd",p."UsdTomanRate",p."SupplierCostToman",'
            'p."GrossProfitToman",p."FxSource",p."CapturedAt",g."G2BulkStatus" '
            'FROM "OrderProfitSnapshots" p '
            'JOIN "GemOrderInfo" g ON g."Id"=p."GemOrderInfoId" '
            'JOIN "GemPackages" gp ON gp."Id"=g."GemPackageId" '
            'ORDER BY p."Id" DESC LIMIT %s',
            (max(1, min(int(limit), 50)),),
        )
        return cur.fetchall()


def get_order_items(order_id):
    """(Id, ProductName, Price, Quantity, ProductId)"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "ProductName", "Price", "Quantity", "ProductId" '
            'FROM "OrderItems" WHERE "OrderId"=%s',
            (order_id,),
        )
        return cur.fetchall()


def is_sense_order(order_id) -> bool:
    items = get_order_items(order_id)
    return any('پک سنس' in (it[1] or '') for it in items)


def _reserve_manual_gem(info_id, package_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT COALESCE("G2BulkStatus",\'\') FROM "GemOrderInfo" '
            'WHERE "Id"=%s FOR UPDATE',
            (int(info_id),),
        )
        row = cur.fetchone()
        if not row:
            return False
        if row[0] == 'MANUAL_PENDING':
            return True
        if row[0] == 'MANUAL_RESERVED':
            cur.execute(
                'UPDATE "GemOrderInfo" SET "G2BulkStatus"=\'MANUAL_PENDING\','
                '"CredentialStatus"=CASE WHEN "PurchaseType"=\'by_credentials\' '
                'THEN \'ready\' ELSE "CredentialStatus" END '
                'WHERE "Id"=%s AND "G2BulkStatus"=\'MANUAL_RESERVED\'',
                (int(info_id),),
            )
            conn.commit()
            return cur.rowcount == 1
        cur.execute(
            'UPDATE "GemPackages" SET "Stock"="Stock"-1 '
            'WHERE "Id"=%s AND COALESCE("AutoDeliver",false)=false AND "Stock">0',
            (int(package_id),),
        )
        if cur.rowcount != 1:
            return False
        cur.execute(
            'UPDATE "GemOrderInfo" SET "G2BulkStatus"=\'MANUAL_PENDING\','
            '"CredentialStatus"=CASE WHEN "PurchaseType"=\'by_credentials\' '
            'THEN \'ready\' ELSE "CredentialStatus" END WHERE "Id"=%s',
            (int(info_id),),
        )
        conn.commit()
        return True


def _refund_failed_order(order_id):
    """برگرداندن مبلغ سفارش ردشده به کیف پول و لغو امن سفارش.

    خروجی: (ok, refunded_amount)
    - ok=False یعنی سفارش پیدا نشد / قابل ریفاند نبود
    - refunded_amount می‌تواند ۰ باشد اگر قبلاً ریفاند شده بود (idempotent)
    """
    order_id = int(order_id)
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                '''SELECT "Id","UserId","Status","TotalAmount","DiscountAmount",
                      "WalletPaid","PaymentMethod","PaymentExpectedAmount",
                      "PaymentVerifiedAt","TelegramId"
                   FROM "Orders" WHERE "Id"=%s FOR UPDATE''',
                (order_id,),
            )
            order = cur.fetchone()
            if not order:
                return False, 0
            (
                _id, user_db_id, status, _total, _discount, wallet_paid,
                payment_method, expected, verified_at, telegram_id,
            ) = order
            if status in ('delivered', 'completed'):
                return False, 0
            if status in ('cancelled', 'canceled'):
                # قبلاً لغو شده — مبلغ ریفاند قبلی را برگردان (برای پیام‌ها)
                cur.execute(
                    '''SELECT COALESCE(SUM(wt."Amount"),0)
                       FROM "WalletTransactions" wt
                       JOIN "Wallets" wa ON wa."Id"=wt."WalletId"
                       WHERE wa."UserId"=%s AND wt."Kind"='charge'
                         AND (wt."Description"=%s OR wt."Description"=%s)''',
                    (
                        user_db_id,
                        f'برگشت تحویل ناموفق سفارش #{order_id}',
                        f'لغو توسط ادمین سفارش #{order_id}',
                    ),
                )
                return True, int(cur.fetchone()[0] or 0)

            total_paid = int(wallet_paid or 0)
            if payment_method != 'wallet' and expected and verified_at:
                total_paid += int(expected)

            refund_desc = f'برگشت تحویل ناموفق سفارش #{order_id}'
            cur.execute(
                '''SELECT COALESCE(SUM(wt."Amount"),0)
                   FROM "WalletTransactions" wt
                   JOIN "Wallets" wa ON wa."Id"=wt."WalletId"
                   WHERE wa."UserId"=%s AND wt."Kind"='charge'
                     AND (wt."Description"=%s OR wt."Description"=%s)''',
                (
                    user_db_id, refund_desc,
                    f'لغو توسط ادمین سفارش #{order_id}',
                ),
            )
            already = int(cur.fetchone()[0] or 0)
            refunded = 0
            if already > 0:
                refunded = already
            elif total_paid > 0 and user_db_id:
                cur.execute(
                    '''SELECT "Id","Balance" FROM "Wallets"
                       WHERE "UserId"=%s FOR UPDATE''',
                    (user_db_id,),
                )
                wallet = cur.fetchone()
                if not wallet:
                    cur.execute(
                        '''INSERT INTO "Wallets" ("UserId","Balance","UpdatedAt")
                           VALUES (%s,0,now())
                           ON CONFLICT ("UserId") DO UPDATE
                           SET "UpdatedAt"=now()
                           RETURNING "Id","Balance"''',
                        (user_db_id,),
                    )
                    wallet = cur.fetchone()
                if not wallet:
                    conn.rollback()
                    return False, 0
                wallet_id, balance = wallet
                cur.execute(
                    '''UPDATE "Wallets" SET "Balance"=%s,"UpdatedAt"=now()
                       WHERE "Id"=%s''',
                    (int(balance) + total_paid, wallet_id),
                )
                cur.execute(
                    '''INSERT INTO "WalletTransactions"
                       ("WalletId","Amount","Kind","Description","IsPaid","CreatedAt")
                       VALUES (%s,%s,'charge',%s,true,now())''',
                    (wallet_id, total_paid, refund_desc),
                )
                refunded = total_paid

            _release_manual_gem_reservations(cur, order_id)
            cur.execute(
                '''UPDATE "GemOrderInfo"
                   SET "G2BulkStatus"=CASE
                        WHEN COALESCE("G2BulkStatus",'') IN
                             ('COMPLETED','MANUAL_CANCELLED') THEN "G2BulkStatus"
                        WHEN COALESCE("G2BulkStatus",'') IN
                             ('FAILED','REJECTED','CANCELED','CANCELLED')
                             THEN "G2BulkStatus"
                        ELSE 'FAILED'
                   END,
                   "CredentialStatus"=CASE WHEN "PurchaseType"='by_credentials'
                        THEN 'deleted' ELSE "CredentialStatus" END,
                   "CredentialCiphertext"=CASE WHEN "PurchaseType"='by_credentials'
                        THEN NULL ELSE "CredentialCiphertext" END,
                   "CredentialDeletedAt"=CASE WHEN "PurchaseType"='by_credentials'
                        THEN now() ELSE "CredentialDeletedAt" END
                   WHERE "OrderId"=%s''',
                (order_id,),
            )
            cur.execute(
                '''UPDATE "Orders"
                   SET "Status"='cancelled',"WalletPaid"=0,
                       "PaymentAuthority"=NULL,"PaymentExpectedAmount"=NULL,
                       "DeliveryUserNotifiedAt"=NULL,
                       "DeliveryAdminNotifiedAt"=NULL
                   WHERE "Id"=%s''',
                (order_id,),
            )
            conn.commit()
            _LOG.info(
                'Refunded failed order #%s amount=%s telegram=%s',
                order_id, refunded, telegram_id,
            )
            return True, refunded
    except Exception:
        _LOG.exception("Failed to refund failed order %s", order_id)
        return False, 0


def _is_terminal_g2_failure(status):
    return str(status or '').strip().upper() in {
        'FAILED', 'REJECTED', 'CANCELED', 'CANCELLED',
    }


def fulfill_order(order_id):
    """تحویل فقط پس از اثبات پرداخت و با قفل سراسری idempotent برای هر سفارش.

    خروجی: (ok, status)
    statusهای مهم:
      delivered | paid | processing | sense_manual |
      refunded:<amount> | پیام خطا
    """
    order_id = int(order_id)
    lock_namespace = 41827
    with get_conn() as lock_conn, lock_conn.cursor() as lock_cur:
        lock_cur.execute(
            'SELECT pg_try_advisory_lock(%s,%s)',
            (lock_namespace, order_id),
        )
        if not lock_cur.fetchone()[0]:
            return True, 'processing'
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    'SELECT "Status","PaymentVerifiedAt","PaymentMethod",'
                    '"PaymentExpectedAmount","PaymentRefId",COALESCE("WalletPaid",0) '
                    'FROM "Orders" WHERE "Id"=%s',
                    (order_id,),
                )
                payment = cur.fetchone()
            if not payment:
                return False, 'سفارش پیدا نشد.'
            status, verified_at, method, expected, payment_ref, wallet_paid = payment
            if status in ('delivered', 'completed'):
                return True, 'delivered'
            if status in ('cancelled', 'canceled'):
                ok, refunded = _refund_failed_order(order_id)
                if ok:
                    return False, f'refunded:{int(refunded)}'
                return False, 'سفارش لغو شده است.'
            if not verified_at or not payment_ref:
                return False, 'پرداخت سفارش تأیید نشده است.'
            ok, net_total, payable, error = validate_order_financials(order_id)
            if not ok:
                return False, error
            try:
                expected = checked_amount(expected, label='مبلغ تأییدشده سفارش')
            except ValueError as e:
                return False, str(e)
            if method == 'wallet':
                if wallet_paid != net_total or payable != 0 or expected != net_total:
                    return False, 'اثبات پرداخت کیف پول با مبلغ سفارش تطابق ندارد.'
            elif method in ('zarinpal', 'card_transfer'):
                if payable <= 0 or expected != payable:
                    return False, 'اثبات پرداخت با مانده سفارش تطابق ندارد.'
            else:
                return False, 'روش پرداخت تأییدشده معتبر نیست.'
            # احراز هویت بعد از پرداخت: بالای سقفِ چندروزه، تا تایید مدارک
            # هیچ قلمی تحویل نمی‌شود (پول رسیده و سفارش «kyc_hold» می‌ماند).
            if claim_identity_hold(order_id):
                return True, 'kyc_hold'
            update_order_status(order_id, 'processing')

            infos = get_gem_infos_for_order(order_id)
            star = get_star_order(order_id)
            gift = get_gift_card_order(order_id)
            if star and not infos:
                return _fulfill_star_order(order_id, star)
            import games_db
            game_topup = games_db.get_game_topup_order(order_id)
            if game_topup and not infos:
                return games_db.fulfill_game_topup(order_id, game_topup)
            if gift and not infos:
                return _fulfill_gift_card(order_id, gift)
            if not infos and is_sense_order(order_id):
                update_order_status(order_id, 'delivered')
                return True, 'sense_manual'
            if not infos:
                return False, 'سفارش قلم قابل تحویل ندارد.'

            delivered = 0
            total_auto = 0
            processing_auto = 0
            total_manual = 0
            manual_ok = True
            for info in infos:
                (info_id, pkg_id, game_uid, player_name, auto_deliver,
                 catalogue, g2_id, amount, g2_status, purchase_type,
                 plan_type) = (list(info) + ['', ''])[:11]
                if not auto_deliver:
                    total_manual += 1
                    manual_ok = _reserve_manual_gem(info_id, pkg_id) and manual_ok
                    # جم با اطلاعات: سود/نرخ همان لحظهٔ پرداخت قفل شود.
                    if manual_ok and (
                        purchase_type == 'by_credentials'
                        or str(catalogue or '').startswith('itunes_try:')
                    ):
                        supplier_cost = credential_cost_for_package(amount, plan_type)
                        if supplier_cost:
                            record_gem_profit_snapshot(
                                info_id, order_id, supplier_cost,
                                profitability.get_purchase_rate_snapshot(),
                            )
                    continue
                total_auto += 1
                g2_status = str(g2_status or '').strip().upper()
                if g2_id:
                    live = g2bulk.get_game_order_status(g2_id)
                    if live.get('ok'):
                        live_status = str(live.get('status') or '').upper()
                        update_gem_g2bulk(
                            info_id, status=live_status,
                            player_name=live.get('player_name') or player_name,
                        )
                        if live_status == 'COMPLETED':
                            delivered += 1
                        elif live_status in ('PENDING', 'PROCESSING'):
                            processing_auto += 1
                        elif _is_terminal_g2_failure(live_status):
                            pass
                        else:
                            processing_auto += 1
                    else:
                        # وضعیت زنده نامشخص — صبر کن، دوباره تلاش نشود به‌عنوان fail
                        if _is_terminal_g2_failure(g2_status):
                            pass
                        else:
                            processing_auto += 1
                    continue
                if g2_status in ('SUBMITTING', 'SUBMIT_UNKNOWN', 'FAILED'):
                    recovered = g2bulk.find_game_order_by_remark(
                        f'Atomic Bot order #{order_id}'
                    )
                    if recovered.get('found'):
                        recovered_status = str(
                            recovered.get('status') or 'PENDING'
                        ).upper()
                        update_gem_g2bulk(
                            info_id,
                            order_id_g2=recovered['order_id'],
                            status=recovered_status,
                            player_name=(
                                recovered.get('player_name') or player_name
                            ),
                        )
                        if recovered_status == 'COMPLETED':
                            delivered += 1
                        elif recovered_status in ('PENDING', 'PROCESSING'):
                            processing_auto += 1
                        elif _is_terminal_g2_failure(recovered_status):
                            pass
                        else:
                            processing_auto += 1
                    else:
                        # هنوز معلوم نیست سفارش سمت تأمین ثبت شده یا نه
                        processing_auto += 1
                    continue
                if _is_terminal_g2_failure(g2_status):
                    # رد قطعی قبلی — دوباره به G2B نفرست
                    continue
                if not game_uid or not g2bulk.is_supported_catalogue(
                    amount, catalogue or str(amount)
                ):
                    update_gem_g2bulk(info_id, status='FAILED')
                    continue
                if not claim_gem_submission(info_id):
                    processing_auto += 1
                    continue
                purchase_rate = profitability.get_purchase_rate_snapshot()
                result = g2bulk.place_game_order(
                    catalogue_name=catalogue or str(amount),
                    player_id=game_uid,
                    remark=f'Atomic Bot order #{order_id}',
                    idempotency_key=g2bulk.idempotency_key(order_id, info_id),
                    callback_url=g2bulk.build_callback_url(order_id, info_id),
                )
                if result.get('ok') and result.get('order_id'):
                    api_status = str(result.get('status') or 'PENDING').upper()
                    update_gem_g2bulk(
                        info_id,
                        order_id_g2=result['order_id'],
                        status=api_status,
                        player_name=result.get('player_name') or player_name,
                    )
                    supplier_cost = result.get('cost_usd')
                    if not supplier_cost:
                        _available, supplier_cost, _balance, _error = (
                            g2bulk.can_fulfill(
                                amount, catalogue or str(amount), force=False
                            )
                        )
                    if supplier_cost:
                        record_gem_profit_snapshot(
                            info_id, order_id, supplier_cost,
                            purchase_rate,
                        )
                    if api_status == 'COMPLETED':
                        delivered += 1
                    elif _is_terminal_g2_failure(api_status):
                        pass
                    else:
                        processing_auto += 1
                else:
                    if result.get('uncertain'):
                        update_gem_g2bulk(info_id, status='SUBMIT_UNKNOWN')
                        processing_auto += 1
                    else:
                        update_gem_g2bulk(info_id, status='REJECTED')

            if total_auto and delivered == total_auto and manual_ok:
                if total_manual:
                    update_order_status(order_id, 'paid')
                    return True, 'paid'
                update_order_status(order_id, 'delivered')
                return True, 'delivered'
            if total_auto == 0 and manual_ok:
                update_order_status(order_id, 'paid')
                return True, 'paid'
            if delivered or processing_auto or (total_manual and manual_ok):
                update_order_status(order_id, 'processing')
                return True, 'processing'
            # تمام تحویل‌های اتوماتیک ناموفق — مبلغ را به کیف پول برگردان
            ok_refund, refunded = _refund_failed_order(order_id)
            if ok_refund:
                return False, f'refunded:{int(refunded)}'
            return False, 'تحویل خودکار ناموفق بود و بازپرداخت انجام نشد.'
        finally:
            lock_cur.execute(
                'SELECT pg_advisory_unlock(%s,%s)',
                (lock_namespace, order_id),
            )


# ─── Admin manual order management ─────────────────────────────────────────────
def admin_mark_order_delivered(order_id):
    """سفارشی که ادمین دستی تحویل داده را terminal 'delivered' کن.

    Idempotent است: روی سفارش delivered/completed دوباره اجرا شود خطا نمی‌سازد.
    فقط از وضعیت paid/processing به delivered منتقل می‌کند و ردیف‌های GemOrderInfo
    را COMPLETED می‌کند تا از لیست «تحویل ناموفق» حذف شوند. از همان advisory lock
    فلو تحویل استفاده می‌کند تا با reconcile همزمان race نشود.
    خروجی: (ok, status) که status ∈ {'delivered','already','refused'}
    """
    order_id = int(order_id)
    lock_namespace = 41827
    with get_conn() as lock_conn, lock_conn.cursor() as lock_cur:
        lock_cur.execute(
            'SELECT pg_try_advisory_lock(%s,%s)',
            (lock_namespace, order_id),
        )
        if not lock_cur.fetchone()[0]:
            return False, 'busy'
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    'SELECT "Status" FROM "Orders" WHERE "Id"=%s FOR UPDATE',
                    (order_id,),
                )
                row = cur.fetchone()
                if not row:
                    return False, 'not_found'
                status = row[0]
                if status in ('delivered', 'completed'):
                    return True, 'already'
                if status not in ('paid', 'processing'):
                    return False, 'refused'
                cur.execute(
                    'UPDATE "Orders" SET "Status"=\'delivered\' WHERE "Id"=%s',
                    (order_id,),
                )
                cur.execute(
                    'UPDATE "GemOrderInfo" SET "G2BulkStatus"=\'COMPLETED\','
                    '"CredentialStatus"=CASE WHEN "PurchaseType"=\'by_credentials\' '
                    'THEN \'completed\' ELSE "CredentialStatus" END,'
                    '"CredentialCiphertext"=CASE WHEN "PurchaseType"=\'by_credentials\' '
                    'THEN NULL ELSE "CredentialCiphertext" END,'
                    '"CredentialDeletedAt"=CASE WHEN "PurchaseType"=\'by_credentials\' '
                    'THEN now() ELSE "CredentialDeletedAt" END '
                    'WHERE "OrderId"=%s',
                    (order_id,),
                )
                conn.commit()
                return True, 'delivered'
        finally:
            lock_cur.execute(
                'SELECT pg_advisory_unlock(%s,%s)',
                (lock_namespace, order_id),
            )


def admin_cancel_stuck_order(order_id, *, refund=True, allow_kyc_hold=False, note=''):
    """لغو ایمن سفارش گیرکرده و بازپرداخت مبلغ به کیف پول کاربر.

    refund=False: سفارش لغو می‌شود ولی هیچ پولی به کیف پول برنمی‌گردد (ردِ
    سفارشِ منتظرِ احراز به‌خاطر تقلب). allow_kyc_hold: سفارشِ «kyc_hold» هم لغو
    می‌شود؛ note روی سفارش می‌نشیند.

    فقط روی وضعیت pending/paid/processing اجرا می‌شود؛ سفارش نهایی‌شده
    (delivered/completed/cancelled/canceled) را رد می‌کند تا بازپرداخت دوباره
    رخ ندهد. مبلغ بازپرداخت از ستون‌های خود "Orders" محاسبه می‌شود:
      - WalletPaid: سهم کیف پول (همان لحظه کسر می‌شود)
      - PaymentExpectedAmount: سهم درگاه/کارت‌به‌کارت فقط اگر پرداخت تایید شده باشد
    خروجی: (ok, refunded, error)
    """
    order_id = int(order_id)
    lock_namespace = 41827
    with get_conn() as lock_conn, lock_conn.cursor() as lock_cur:
        lock_cur.execute(
            'SELECT pg_try_advisory_lock(%s,%s)',
            (lock_namespace, order_id),
        )
        if not lock_cur.fetchone()[0]:
            return False, 0, 'سفارش در حال پردازش است؛ چند لحظه بعد دوباره تلاش کن.'
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    'SELECT "Id","UserId","Status","PaymentMethod","WalletPaid",'
                    '"PaymentExpectedAmount","PaymentVerifiedAt" '
                    'FROM "Orders" WHERE "Id"=%s FOR UPDATE',
                    (order_id,),
                )
                order = cur.fetchone()
                if not order:
                    return False, 0, 'سفارش پیدا نشد.'
                _oid, user_db_id, status, method, wallet_paid, expected, verified_at = order
                if status in ('delivered', 'completed', 'cancelled', 'canceled'):
                    return False, 0, 'این سفارش قبلاً نهایی شده است.'
                allowed = ('pending', 'paid', 'processing') + (('kyc_hold',) if allow_kyc_hold else ())
                if status not in allowed:
                    return False, 0, 'وضعیت سفارش قابل لغو نیست.'

                # محاسبه مبلغ قابل بازپرداخت.
                # - سهم کیف پول همیشه برمی‌گردد چون همان لحظه کسر شده است.
                # - سهم درگاه/کارت فقط وقتی که پرداخت تایید شده باشد (verified).
                #   برای سفارش wallet خالص، PaymentExpectedAmount=WalletPaid است و
                #   تکرار نمی‌شود (دوبار بازپرداخت نشود).
                total_paid = int(wallet_paid or 0)
                if method != 'wallet' and expected and verified_at:
                    total_paid += int(expected)

                # Idempotency: اگر برای این سفارش از قبل بازپرداختی ثبت شده
                # (برگشت تحویل ناموفق یا لغو ادمین)، دوباره بازپرداخت نکن؛ فقط
                # سفارش را لغو کن تا کاربر دو بار پول نگیرد.
                cur.execute(
                    '''SELECT 1 FROM "WalletTransactions" wt
                       JOIN "Wallets" wa ON wa."Id"=wt."WalletId"
                       WHERE wa."UserId"=%s
                         AND wt."Kind"='charge'
                         AND (wt."Description"=%s OR wt."Description"=%s)
                       LIMIT 1''',
                    (user_db_id,
                     f'برگشت تحویل ناموفق سفارش #{order_id}',
                     f'لغو توسط ادمین سفارش #{order_id}'),
                )
                if cur.fetchone():
                    total_paid = 0
                if not refund:
                    total_paid = 0

                # بازپرداخت به کیف پول
                refunded = 0
                if total_paid > 0:
                    cur.execute(
                        'SELECT "Id","Balance" FROM "Wallets" '
                        'WHERE "UserId"=%s FOR UPDATE',
                        (user_db_id,),
                    )
                    wallet = cur.fetchone()
                    if not wallet:
                        cur.execute(
                            'INSERT INTO "Wallets" ("UserId","Balance","UpdatedAt") '
                            'VALUES (%s,0,now()) '
                            'ON CONFLICT ("UserId") DO UPDATE SET "UpdatedAt"=now() '
                            'RETURNING "Id","Balance"',
                            (user_db_id,),
                        )
                        wallet = cur.fetchone()
                    if not wallet:
                        return False, 0, 'کیف پول کاربر پیدا نشد.'
                    cur.execute(
                        'UPDATE "Wallets" SET "Balance"=%s,"UpdatedAt"=now() '
                        'WHERE "Id"=%s',
                        (int(wallet[1]) + total_paid, wallet[0]),
                    )
                    cur.execute(
                        'INSERT INTO "WalletTransactions" '
                        '("WalletId","Amount","Kind","Description","IsPaid","CreatedAt") '
                        'VALUES (%s,%s,\'charge\',%s,true,now())',
                        (wallet[0], total_paid, f'لغو توسط ادمین سفارش #{order_id}'),
                    )
                    refunded = total_paid

                _release_manual_gem_reservations(cur, order_id)

                cur.execute(
                    'UPDATE "GemOrderInfo" SET "G2BulkStatus"=\'MANUAL_CANCELLED\','
                    '"CredentialStatus"=CASE WHEN "PurchaseType"=\'by_credentials\' '
                    'THEN \'deleted\' ELSE "CredentialStatus" END,'
                    '"CredentialCiphertext"=CASE WHEN "PurchaseType"=\'by_credentials\' '
                    'THEN NULL ELSE "CredentialCiphertext" END,'
                    '"CredentialDeletedAt"=CASE WHEN "PurchaseType"=\'by_credentials\' '
                    'THEN now() ELSE "CredentialDeletedAt" END '
                    'WHERE "OrderId"=%s',
                    (order_id,),
                )
                cur.execute(
                    'UPDATE "Orders" SET "Status"=\'cancelled\',"WalletPaid"=0,'
                    '"PaymentAuthority"=NULL,"PaymentExpectedAmount"=NULL,'
                    '"KycRejectedAt"=CASE WHEN %s THEN now() ELSE "KycRejectedAt" END,'
                    '"KycRejectionNote"=CASE WHEN %s<>\'\' THEN %s ELSE "KycRejectionNote" END '
                    'WHERE "Id"=%s',
                    (status == 'kyc_hold' and not refund, (note or '')[:255], (note or '')[:255],
                     order_id),
                )
                conn.commit()
                return True, refunded, None
        finally:
            lock_cur.execute(
                'SELECT pg_advisory_unlock(%s,%s)',
                (lock_namespace, order_id),
            )


def order_refund_amount(order_id):
    """مبلغی که برای این سفارش قبلاً به کیف پول برگشته (اگر برگشته باشد).

    برای اینکه ادمین وقتی سفارش تحویل‌شده ثبت می‌کند بداند آیا باید موجودی
    کیف پول کاربر را دوباره کم کند (وقتی پول قبلاً برگشت ولی محصول هم تحویل شد).
    """
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                '''SELECT COALESCE(SUM(wt."Amount"),0)
                   FROM "WalletTransactions" wt
                   JOIN "Wallets" wa ON wa."Id"=wt."WalletId"
                   WHERE wa."UserId"=(
                     SELECT "UserId" FROM "Orders" WHERE "Id"=%s
                   )
                     AND wt."Kind"='charge'
                     AND (wt."Description"=%s OR wt."Description"=%s)''',
                (int(order_id),
                 f'برگشت تحویل ناموفق سفارش #{order_id}',
                 f'لغو توسط ادمین سفارش #{order_id}'),
            )
            row = cur.fetchone()
            return int(row[0] or 0) if row else 0
    except Exception:
        return 0


# ─── Wallet ─────────────────────────────────────────────────────────────────────
def get_or_create_wallet(user_db_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT "Id", "Balance" FROM "Wallets" WHERE "UserId"=%s', (user_db_id,))
        row = cur.fetchone()
        if row:
            return row[0], row[1]
        cur.execute(
            'INSERT INTO "Wallets" ("UserId", "Balance", "UpdatedAt") '
            'VALUES (%s, 0, now()) RETURNING "Id", "Balance"',
            (user_db_id,),
        )
        row = cur.fetchone()
        conn.commit()
        return row[0], row[1]


def get_wallet_balance(user_db_id):
    _, balance = get_or_create_wallet(user_db_id)
    return balance


def wallet_charge(user_db_id, amount, desc='', authority=None):
    amount = checked_amount(amount, label='مبلغ شارژ کیف پول')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT "Id", "Balance" FROM "Wallets" WHERE "UserId"=%s FOR UPDATE', (user_db_id,))
        row = cur.fetchone()
        if not row:
            cur.execute(
                'INSERT INTO "Wallets" ("UserId", "Balance", "UpdatedAt") '
                'VALUES (%s, 0, now()) RETURNING "Id", "Balance"',
                (user_db_id,),
            )
            row = cur.fetchone()
        wallet_id, balance = row
        new_bal = balance + amount
        cur.execute(
            'UPDATE "Wallets" SET "Balance"=%s, "UpdatedAt"=now() WHERE "Id"=%s',
            (new_bal, wallet_id),
        )
        cur.execute(
            'INSERT INTO "WalletTransactions" '
            '("WalletId", "Amount", "Kind", "Description", "Authority", "IsPaid", "CreatedAt") '
            'VALUES (%s, %s, %s, %s, %s, true, now())',
            (wallet_id, amount, 'charge', desc or f'شارژ {amount:,} تومان', authority),
        )
        conn.commit()
        return new_bal


def wallet_spend(user_db_id, amount, desc=''):
    amount = checked_amount(amount, label='مبلغ برداشت کیف پول')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT "Id", "Balance" FROM "Wallets" WHERE "UserId"=%s FOR UPDATE', (user_db_id,))
        row = cur.fetchone()
        if not row or row[1] < amount:
            return False, (row[1] if row else 0)
        wallet_id, balance = row
        new_bal = balance - amount
        cur.execute(
            'UPDATE "Wallets" SET "Balance"=%s, "UpdatedAt"=now() WHERE "Id"=%s',
            (new_bal, wallet_id),
        )
        cur.execute(
            'INSERT INTO "WalletTransactions" '
            '("WalletId", "Amount", "Kind", "Description", "IsPaid", "CreatedAt") '
            'VALUES (%s, %s, %s, %s, true, now())',
            (wallet_id, amount, 'spend', desc or f'پرداخت {amount:,} تومان'),
        )
        conn.commit()
        return True, new_bal


def create_wallet_charge_tx(user_db_id, amount, authority):
    """ثبت تراکنش شارژ در انتظار تایید درگاه."""
    amount = checked_amount(amount, label='مبلغ شارژ کیف پول')
    authority = str(authority or '').strip()
    if not authority or len(authority) > 100:
        raise ValueError('کد تراکنش شارژ نامعتبر است.')
    wallet_id, _ = get_or_create_wallet(user_db_id)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "WalletTransactions" '
            '("WalletId", "Amount", "Kind", "Description", "Authority", "IsPaid", '
            '"PaymentExpectedAmount", "CreatedAt") '
            'VALUES (%s, %s, %s, %s, %s, false, %s, now()) RETURNING "Id"',
            (
                wallet_id, amount, 'charge',
                f'شارژ کیف پول {amount:,} تومان', authority, amount,
            ),
        )
        tx_id = cur.fetchone()[0]
        conn.commit()
        return tx_id


def complete_wallet_charge_by_authority(authority, verified_amount=None, ref_id=None):
    """شارژ اتمیک کیف پول فقط با مبلغ و کد پیگیری تأییدشده زرین‌پال."""
    authority = str(authority or '').strip()
    ref_id = str(ref_id or '').strip()
    if not authority or authority.startswith('wcard_') or not ref_id:
        return False, None, 0, 0
    try:
        verified_amount = checked_amount(
            verified_amount, label='مبلغ تأییدشده شارژ کیف پول'
        )
    except ValueError:
        return False, None, 0, 0
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","WalletId","Amount","IsPaid","PaymentExpectedAmount",'
            '"PaymentVerifiedAt","PaymentRefId" FROM "WalletTransactions" '
            'WHERE "Authority"=%s AND "Kind"=\'charge\' FOR UPDATE',
            (authority,),
        )
        row = cur.fetchone()
        if not row:
            return False, None, 0, 0
        tx_id, wallet_id, amount, is_paid, expected, verified_at, stored_ref = row
        try:
            amount = checked_amount(amount, label='مبلغ شارژ کیف پول')
        except ValueError:
            return False, None, 0, 0
        if int(expected or 0) != amount or verified_amount != amount:
            return False, None, 0, 0
        cur.execute(
            'SELECT "UserId","Balance" FROM "Wallets" WHERE "Id"=%s FOR UPDATE',
            (wallet_id,),
        )
        wallet = cur.fetchone()
        if not wallet:
            return False, None, 0, 0
        user_id, balance = wallet
        if is_paid:
            if verified_at and str(stored_ref or '') == ref_id:
                return True, user_id, amount, balance
            return False, None, 0, 0
        new_bal = balance + amount
        cur.execute(
            'UPDATE "Wallets" SET "Balance"=%s, "UpdatedAt"=now() WHERE "Id"=%s',
            (new_bal, wallet_id),
        )
        cur.execute(
            'UPDATE "WalletTransactions" SET "IsPaid"=true,'
            '"PaymentVerifiedAt"=now(),"PaymentRefId"=%s '
            'WHERE "Id"=%s AND "IsPaid"=false',
            (ref_id[:100], tx_id),
        )
        if cur.rowcount != 1:
            return False, None, 0, 0
        conn.commit()
        return True, user_id, amount, new_bal


def credit_verified_gateway_to_wallet(user_db_id, amount, authority, ref_id, description):
    """Idempotent wallet credit for a captured Zarinpal payment that cannot fulfill an order."""
    try:
        amount = checked_amount(amount, minimum=1, label='مبلغ واریز دیرهنگام')
        with get_conn() as conn, conn.cursor() as cur:
            _ensure_pending_gateway_wallet_charge(
                cur, user_db_id, amount, authority, description,
            )
            conn.commit()
    except ValueError:
        return False, None, 0, 0
    return complete_wallet_charge_by_authority(
        authority, verified_amount=amount, ref_id=ref_id,
    )


def approve_wallet_card_charge(tx_id):
    """شارژ کارت‌به‌کارت فقط با رسید تصویری pending و به‌صورت اتمیک."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "WalletId","Amount","Authority","IsPaid" '
            'FROM "WalletTransactions" WHERE "Id"=%s AND "Kind"=\'charge\' FOR UPDATE',
            (int(tx_id),),
        )
        tx = cur.fetchone()
        if not tx:
            return False, None, 0, 0, 'تراکنش پیدا نشد.'
        wallet_id, amount, authority, is_paid = tx
        if is_paid:
            cur.execute(
                'SELECT "UserId","Balance" FROM "Wallets" WHERE "Id"=%s',
                (wallet_id,),
            )
            wallet = cur.fetchone()
            return True, wallet[0], int(amount), int(wallet[1]), 'already_paid'
        if not str(authority or '').startswith('wcard_'):
            return False, None, 0, 0, 'تراکنش کارت‌به‌کارت نیست.'
        try:
            amount = checked_amount(amount, label='مبلغ شارژ کیف پول')
        except ValueError as e:
            return False, None, 0, 0, str(e)
        cur.execute(
            'SELECT "Id" FROM "PaymentReceipts" '
            'WHERE "WalletTransactionId"=%s AND "Status"=\'pending\' AND "FileId"<>\'\' '
            'ORDER BY "Id" DESC LIMIT 1 FOR UPDATE',
            (int(tx_id),),
        )
        receipt = cur.fetchone()
        if not receipt:
            return False, None, 0, 0, 'رسید تصویری تأییدنشده‌ای وجود ندارد.'
        cur.execute(
            'SELECT "UserId","Balance" FROM "Wallets" WHERE "Id"=%s FOR UPDATE',
            (wallet_id,),
        )
        wallet = cur.fetchone()
        if not wallet:
            return False, None, 0, 0, 'کیف پول پیدا نشد.'
        user_id, balance = wallet
        new_balance = int(balance) + amount
        cur.execute(
            'UPDATE "Wallets" SET "Balance"=%s,"UpdatedAt"=now() WHERE "Id"=%s',
            (new_balance, wallet_id),
        )
        cur.execute(
            'UPDATE "WalletTransactions" SET "IsPaid"=true WHERE "Id"=%s',
            (int(tx_id),),
        )
        cur.execute(
            'UPDATE "PaymentReceipts" SET "Status"=\'approved\',"ReviewedAt"=now() '
            'WHERE "WalletTransactionId"=%s AND "Status"=\'pending\'',
            (int(tx_id),),
        )
        conn.commit()
        return True, user_id, amount, new_balance, 'approved'


def reject_wallet_card_charge(tx_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "IsPaid","Authority" FROM "WalletTransactions" '
            'WHERE "Id"=%s AND "Kind"=\'charge\' FOR UPDATE',
            (int(tx_id),),
        )
        row = cur.fetchone()
        if not row:
            return False, 'تراکنش پیدا نشد.'
        if row[0]:
            return False, 'شارژ قبلاً اعمال شده و قابل رد نیست.'
        if not str(row[1] or '').startswith('wcard_'):
            return False, 'تراکنش کارت‌به‌کارت نیست.'
        cur.execute(
            'UPDATE "WalletTransactions" SET '
            '"Description"=COALESCE("Description",\'\') || \' [rejected]\','
            '"Authority"=\'rejected_\' || "Id"::text WHERE "Id"=%s',
            (int(tx_id),),
        )
        cur.execute(
            'UPDATE "PaymentReceipts" SET "Status"=\'rejected\',"ReviewedAt"=now() '
            'WHERE "WalletTransactionId"=%s AND "Status"=\'pending\'',
            (int(tx_id),),
        )
        conn.commit()
        return True, None


def get_order_by_authority(authority):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "UserId", "TotalAmount", "Status", "PaymentMethod", '
            '"PaymentAuthority", "TelegramId" '
            'FROM "Orders" WHERE "PaymentAuthority"=%s',
            (authority,),
        )
        return cur.fetchone()


# ─── Schema patch (ادمین / بلاک / پشتیبانی) ─────────────────────────────────────
def ensure_admin_schema():
    """ستون‌های لازم برای بلاک و پشتیبانی را اگر نبود اضافه کن."""
    stmts = [
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "IsBlocked" BOOLEAN NOT NULL DEFAULT false',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "BlockedReason" VARCHAR(255) NOT NULL DEFAULT \'\'',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "BlockedAt" TIMESTAMPTZ',
        'ALTER TABLE "SupportTickets" ADD COLUMN IF NOT EXISTS "UpdatedAt" TIMESTAMPTZ DEFAULT now()',
        'ALTER TABLE "SupportTickets" ADD COLUMN IF NOT EXISTS "TelegramId" VARCHAR(64)',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "KycStatus" VARCHAR(20) NOT NULL DEFAULT \'none\'',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "KycCode" VARCHAR(32) NOT NULL DEFAULT \'\'',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "KycVerifiedAt" TIMESTAMPTZ',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "KycRejectReason" VARCHAR(255) NOT NULL DEFAULT \'\'',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "TelegramUsername" VARCHAR(150) NOT NULL DEFAULT \'\'',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "IsTelegramPremium" BOOLEAN NOT NULL DEFAULT false',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "WalletPaid" INTEGER NOT NULL DEFAULT 0',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "PaymentExpectedAmount" INTEGER',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "PaymentVerifiedAt" TIMESTAMPTZ',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "PaymentRefId" VARCHAR(100)',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "DeliveryUserNotifiedAt" TIMESTAMPTZ',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "DeliveryAdminNotifiedAt" TIMESTAMPTZ',
        'ALTER TABLE "WalletTransactions" ADD COLUMN IF NOT EXISTS "PaymentExpectedAmount" INTEGER',
        'ALTER TABLE "WalletTransactions" ADD COLUMN IF NOT EXISTS "PaymentVerifiedAt" TIMESTAMPTZ',
        'ALTER TABLE "WalletTransactions" ADD COLUMN IF NOT EXISTS "PaymentRefId" VARCHAR(100)',
        '''UPDATE "WalletTransactions" SET "PaymentExpectedAmount"="Amount"
           WHERE "PaymentExpectedAmount" IS NULL AND "Kind"='charge' ''',
        '''ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "PaymentExpiresAt"
           TIMESTAMPTZ NOT NULL DEFAULT (now()+interval '15 minutes')''',
        '''UPDATE "Orders" SET "PaymentExpiresAt"="CreatedAt"+interval '15 minutes'
           WHERE "PaymentExpiresAt" IS NULL''',
        '''CREATE INDEX IF NOT EXISTS idx_orders_payment_expiry
           ON "Orders" ("PaymentExpiresAt")
           WHERE "Status"='pending' AND "PaymentVerifiedAt" IS NULL''',
        '''CREATE INDEX IF NOT EXISTS idx_orders_processing_verified
           ON "Orders" ("PaymentVerifiedAt")
           WHERE "Status"='processing' AND "PaymentVerifiedAt" IS NOT NULL''',
        """CREATE UNIQUE INDEX IF NOT EXISTS uq_orders_payment_authority
           ON "Orders" ("PaymentAuthority")
           WHERE "PaymentAuthority" IS NOT NULL AND "PaymentAuthority" <> ''""",
        """CREATE UNIQUE INDEX IF NOT EXISTS uq_wallet_transactions_authority
           ON "WalletTransactions" ("Authority")
           WHERE "Authority" IS NOT NULL AND "Authority" <> ''""",
        """CREATE UNIQUE INDEX IF NOT EXISTS uq_wallet_transactions_payment_ref
           ON "WalletTransactions" ("PaymentRefId")
           WHERE "PaymentRefId" IS NOT NULL AND "PaymentRefId" <> ''""",
        '''DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_orders_financials') THEN
                ALTER TABLE "Orders" ADD CONSTRAINT ck_orders_financials
                CHECK ("TotalAmount">0 AND "DiscountAmount">=0
                       AND "DiscountAmount"<"TotalAmount" AND "WalletPaid">=0
                       AND ("PaymentExpectedAmount" IS NULL OR "PaymentExpectedAmount">0))
                NOT VALID;
            END IF;
        END $$''',
        '''DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_order_items_financials') THEN
                ALTER TABLE "OrderItems" ADD CONSTRAINT ck_order_items_financials
                CHECK ("Price">0 AND "Quantity">0) NOT VALID;
            END IF;
        END $$''',
        '''DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_wallet_balance_nonnegative') THEN
                ALTER TABLE "Wallets" ADD CONSTRAINT ck_wallet_balance_nonnegative
                CHECK ("Balance">=0) NOT VALID;
            END IF;
        END $$''',
        '''DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_wallet_tx_amount_positive') THEN
                ALTER TABLE "WalletTransactions" ADD CONSTRAINT ck_wallet_tx_amount_positive
                CHECK ("Amount">0) NOT VALID;
            END IF;
        END $$''',
        '''DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname='ck_gem_package_financials') THEN
                ALTER TABLE "GemPackages" ADD CONSTRAINT ck_gem_package_financials
                CHECK ("Amount">0 AND "Price">0 AND "Stock">=0) NOT VALID;
            END IF;
        END $$''',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "ReferredById" INTEGER REFERENCES "Users"("Id") ON DELETE SET NULL',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "CardNumber" VARCHAR(32) NOT NULL DEFAULT \'\'',
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "CardVerified" BOOLEAN NOT NULL DEFAULT false',
        'ALTER TABLE "GemOrderInfo" ADD COLUMN IF NOT EXISTS "G2BulkSubmittedAt" TIMESTAMPTZ',
        'ALTER TABLE "GemOrderInfo" ADD COLUMN IF NOT EXISTS "CredentialCiphertext" TEXT',
        'ALTER TABLE "GemOrderInfo" ADD COLUMN IF NOT EXISTS "CredentialStatus" VARCHAR(30) NOT NULL DEFAULT \'\'',
        'ALTER TABLE "GemOrderInfo" ADD COLUMN IF NOT EXISTS "CredentialTwoFactorEnabled" BOOLEAN',
        'ALTER TABLE "GemOrderInfo" ADD COLUMN IF NOT EXISTS "CredentialAdminNote" VARCHAR(500) NOT NULL DEFAULT \'\'',
        'ALTER TABLE "GemOrderInfo" ADD COLUMN IF NOT EXISTS "CredentialViewedAt" TIMESTAMPTZ',
        'ALTER TABLE "GemOrderInfo" ADD COLUMN IF NOT EXISTS "CredentialDeletedAt" TIMESTAMPTZ',
        'ALTER TABLE "GemOrderInfo" ADD COLUMN IF NOT EXISTS "CredentialUpdatedAt" TIMESTAMPTZ',
        '''INSERT INTO "GemPackages"
           ("Title","Amount","BonusAmount","Price","OldPrice","PlanType",
            "PurchaseType","AutoDeliver","G2BulkCatalogueName","Stock",
            "IsAvailable","IsActive","SortOrder")
           SELECT seed.title,seed.amount,0,seed.price,NULL,seed.plan_type,
                  'by_credentials',false,seed.catalogue,seed.stock,true,true,seed.sort_order
           FROM (VALUES
             ('📅 عضویت هفتگی فری‌فایر',60,100000,'weekly','itunes_try:60',10,9999),
             ('📆 عضویت ماهانه فری‌فایر',300,500000,'monthly','itunes_try:300',20,9999),
             ('🎁 بویاه پس گیفتی',90004,299000,'gift','Booyah Pass Gift',30,2)
           ) AS seed(title,amount,price,plan_type,catalogue,sort_order,stock)
           WHERE NOT EXISTS (
             SELECT 1 FROM "GemPackages" p
             WHERE p."PurchaseType"='by_credentials'
               AND p."PlanType"=seed.plan_type
           )''',
        'ALTER TABLE "GemPackages" ADD COLUMN IF NOT EXISTS "SortOrder" INTEGER NOT NULL DEFAULT 0',
        '''CREATE TABLE IF NOT EXISTS "BotAdmins" (
            "TelegramId" VARCHAR(64) PRIMARY KEY,
            "Title" VARCHAR(150) NOT NULL DEFAULT '',
            "Role" VARCHAR(20) NOT NULL DEFAULT 'admin',
            "AddedBy" VARCHAR(64),
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE TABLE IF NOT EXISTS "BotSettings" (
            "Key" VARCHAR(100) PRIMARY KEY,
            "Value" TEXT NOT NULL DEFAULT '',
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('credential_support_id','@lookurback',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('gift_support_id','@omid_1797',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('support_id','@omid_1797',now())
           ON CONFLICT ("Key") DO NOTHING''',
        # اجبار یک‌باره آیدی‌های عمومی پشتیبانی
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           SELECT 'support_id','@omid_1797',now()
           WHERE NOT EXISTS (
             SELECT 1 FROM "BotSettings"
             WHERE "Key"='support_ids_public_v1' AND "Value"='1'
           )
           ON CONFLICT ("Key") DO UPDATE
           SET "Value"='@omid_1797',"UpdatedAt"=now()
           WHERE NOT EXISTS (
             SELECT 1 FROM "BotSettings"
             WHERE "Key"='support_ids_public_v1' AND "Value"='1'
           )''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           SELECT 'credential_support_id','@lookurback',now()
           WHERE NOT EXISTS (
             SELECT 1 FROM "BotSettings"
             WHERE "Key"='support_ids_public_v1' AND "Value"='1'
           )
           ON CONFLICT ("Key") DO UPDATE
           SET "Value"='@lookurback',"UpdatedAt"=now()
           WHERE NOT EXISTS (
             SELECT 1 FROM "BotSettings"
             WHERE "Key"='support_ids_public_v1' AND "Value"='1'
           )''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('support_ids_public_v1','1',now())
           ON CONFLICT ("Key") DO UPDATE
           SET "Value"='1',"UpdatedAt"=now()''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('gem_profit_percent','10',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('giftcard_profit_percent','10',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('credential_weekly_cost_usd','1.328',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('credential_monthly_cost_usd','6.64',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           SELECT 'credential_weekly_profit_percent',
                  COALESCE(
                    (SELECT "Value" FROM "BotSettings"
                     WHERE "Key"='credential_profit_percent' LIMIT 1),
                    '40'
                  ),
                  now()
           WHERE NOT EXISTS (
             SELECT 1 FROM "BotSettings"
             WHERE "Key"='credential_weekly_profit_percent'
           )''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           SELECT 'credential_monthly_profit_percent',
                  COALESCE(
                    (SELECT "Value" FROM "BotSettings"
                     WHERE "Key"='credential_profit_percent' LIMIT 1),
                    '40'
                  ),
                  now()
           WHERE NOT EXISTS (
             SELECT 1 FROM "BotSettings"
             WHERE "Key"='credential_monthly_profit_percent'
           )''',
        '''DO $migration$
           BEGIN
             IF NOT EXISTS (
               SELECT 1 FROM "BotSettings"
               WHERE "Key"='delivery_notification_outbox_v1'
             ) THEN
               UPDATE "Orders"
               SET "DeliveryUserNotifiedAt"=COALESCE("DeliveryUserNotifiedAt",now()),
                   "DeliveryAdminNotifiedAt"=COALESCE("DeliveryAdminNotifiedAt",now())
               WHERE "Status" IN ('delivered','completed');

               INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
               VALUES ('delivery_notification_outbox_v1','1',now())
               ON CONFLICT ("Key") DO NOTHING;
             END IF;
           END;
           $migration$''',
        '''DO $migration$
           BEGIN
             IF NOT EXISTS (
               SELECT 1 FROM "BotSettings"
               WHERE "Key"='welcome_text_atomic_shop_v2_applied'
             ) THEN
               INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
               VALUES (
                 'welcome_text',
                 $welcome$✨ به اتومیک شاپ خوش اومدی! ✨

اینجا جاییه که سرعت، امنیت و قیمت مناسب کنار هم جمع شدن تا خرید راحت‌تری داشته باشی 🚀

💎 خرید جم و محصولات بازی
🎯 پک‌های حرفه‌ای سنسیویتی موبایل و PC
💳 پرداخت امن با درگاه یا کارت‌به‌کارت
🎁 کدهای هدیه و تخفیف‌های ویژه
🧑‍💻 پشتیبانی مستقیم و پیگیری سفارش

تمام سفارش‌ها و پرداخت‌های تو از داخل ربات قابل مشاهده و پیگیری هستند.

👇 برای شروع، یکی از گزینه‌های منوی پایین را انتخاب کن.

⚛️ Atomic Shop$welcome$,
                 now()
               )
               ON CONFLICT ("Key") DO UPDATE
               SET "Value"=EXCLUDED."Value", "UpdatedAt"=now();

               INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
               VALUES ('welcome_text_atomic_shop_v2_applied','1',now())
               ON CONFLICT ("Key") DO NOTHING;
             END IF;
           END;
           $migration$''',
        '''CREATE TABLE IF NOT EXISTS "PartnerKeys" (
            "Id" SERIAL PRIMARY KEY,
            "Name" VARCHAR(100) NOT NULL,
            "Key" VARCHAR(100) UNIQUE NOT NULL,
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
            "LastUsedAt" TIMESTAMPTZ,
            "RequestCount" INTEGER NOT NULL DEFAULT 0,
            "CreatedBy" BIGINT
        )''',
        'CREATE INDEX IF NOT EXISTS idx_partnerkeys_key ON "PartnerKeys" ("Key")',
        '''CREATE TABLE IF NOT EXISTS "ForcedJoinChannels" (
            "Id" SERIAL PRIMARY KEY,
            "ChatId" VARCHAR(100) UNIQUE NOT NULL,
            "Title" VARCHAR(150) NOT NULL DEFAULT '',
            "InviteUrl" TEXT NOT NULL,
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''INSERT INTO "ForcedJoinChannels" ("ChatId","Title","InviteUrl")
           SELECT '@Omid_AtomicFF','کانال امید اتومیک',
                  'https://t.me/Omid_AtomicFF'
           WHERE NOT EXISTS (
               SELECT 1 FROM "BotSettings" WHERE "Key"='forced_join_initialized'
           ) AND NOT EXISTS (SELECT 1 FROM "ForcedJoinChannels")''',
        '''UPDATE "ForcedJoinChannels"
           SET "Title"='کانال امید اتومیک'
           WHERE "ChatId"='@Omid_AtomicFF'
             AND "Title"='کانال امید اتمیک' ''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('forced_join_initialized','1',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''CREATE TABLE IF NOT EXISTS "SensePackages" (
            "Id" SERIAL PRIMARY KEY,
            "Title" VARCHAR(255) NOT NULL,
            "Platform" VARCHAR(20) NOT NULL DEFAULT 'pc',
            "Price" INTEGER NOT NULL,
            "Description" TEXT NOT NULL DEFAULT '',
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "SortOrder" INTEGER NOT NULL DEFAULT 0,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE TABLE IF NOT EXISTS "SupportDepartments" (
            "Id" SERIAL PRIMARY KEY,
            "Title" VARCHAR(150) NOT NULL,
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE TABLE IF NOT EXISTS "ProductCategories" (
            "Id" SERIAL PRIMARY KEY,
            "Title" VARCHAR(150) NOT NULL,
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "SortOrder" INTEGER NOT NULL DEFAULT 0,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE TABLE IF NOT EXISTS "StoreProducts" (
            "Id" SERIAL PRIMARY KEY,
            "CategoryId" INTEGER REFERENCES "ProductCategories"("Id") ON DELETE SET NULL,
            "Title" VARCHAR(255) NOT NULL,
            "Price" INTEGER NOT NULL DEFAULT 0,
            "Stock" INTEGER NOT NULL DEFAULT 0,
            "Description" TEXT NOT NULL DEFAULT '',
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "SortOrder" INTEGER NOT NULL DEFAULT 0,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE TABLE IF NOT EXISTS "GiftCardOrders" (
            "Id" SERIAL PRIMARY KEY,
            "OrderId" INTEGER NOT NULL UNIQUE REFERENCES "Orders"("Id") ON DELETE CASCADE,
            "OrderItemId" INTEGER REFERENCES "OrderItems"("Id") ON DELETE SET NULL,
            "Brand" VARCHAR(32) NOT NULL,
            "G2ProductId" INTEGER NOT NULL,
            "ProductTitle" VARCHAR(255) NOT NULL,
            "FaceLabel" VARCHAR(80) NOT NULL DEFAULT '',
            "CostUsd" NUMERIC(18,6) NOT NULL,
            "SaleToman" INTEGER NOT NULL CHECK ("SaleToman" > 0),
            "UsdTomanRate" INTEGER,
            "G2OrderId" VARCHAR(50),
            "G2Status" VARCHAR(30) NOT NULL DEFAULT '',
            "DeliveryCodes" TEXT NOT NULL DEFAULT '',
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE INDEX IF NOT EXISTS idx_giftcard_orders_status
           ON "GiftCardOrders" ("G2Status")''',
        # دلیلِ شکست (یا جوابِ خامِ تامین‌کننده) برای مدیر، و یک‌بار خبرِ «کد نیامد».
        'ALTER TABLE "GiftCardOrders" ADD COLUMN IF NOT EXISTS "LastError" TEXT NOT NULL DEFAULT \'\'',
        'ALTER TABLE "GiftCardOrders" ADD COLUMN IF NOT EXISTS "IssueNotifiedAt" TIMESTAMPTZ',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('giftcard_profit_percent','10',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''CREATE TABLE IF NOT EXISTS "PromoCodes" (
            "Id" SERIAL PRIMARY KEY,
            "Code" VARCHAR(80) UNIQUE NOT NULL,
            "CodeType" VARCHAR(20) NOT NULL,
            "Value" INTEGER NOT NULL DEFAULT 0,
            "MaxUses" INTEGER NOT NULL DEFAULT 1,
            "UsedCount" INTEGER NOT NULL DEFAULT 0,
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''ALTER TABLE "PromoCodes" ADD COLUMN IF NOT EXISTS "MaxUsesPerUser" INTEGER NOT NULL DEFAULT 0''',
        '''ALTER TABLE "PromoCodes" ADD COLUMN IF NOT EXISTS "ExpiresAt" TIMESTAMPTZ''',
        '''UPDATE "PromoCodes" SET "ExpiresAt"=now()+interval '7 days'
           WHERE UPPER("Code")='BARFIM' AND "ExpiresAt" IS NULL''',
        '''CREATE TABLE IF NOT EXISTS "PromoCodeUsages" (
            "Id" SERIAL PRIMARY KEY,
            "PromoCodeId" INTEGER NOT NULL REFERENCES "PromoCodes"("Id") ON DELETE CASCADE,
            "OrderId" INTEGER UNIQUE NOT NULL REFERENCES "Orders"("Id") ON DELETE CASCADE,
            "UserId" INTEGER NOT NULL,
            "TelegramId" VARCHAR(64) NOT NULL DEFAULT '',
            "DiscountAmount" INTEGER NOT NULL DEFAULT 0,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE INDEX IF NOT EXISTS idx_promo_usages_code_user
           ON "PromoCodeUsages" ("PromoCodeId", "UserId")''',
        '''INSERT INTO "PromoCodes" ("Code","CodeType","Value","MaxUses","MaxUsesPerUser","IsActive")
           VALUES ('BARFIM','discount',2,0,5,true)
           ON CONFLICT ("Code") DO NOTHING''',
        '''CREATE TABLE IF NOT EXISTS "PaymentReceipts" (
            "Id" SERIAL PRIMARY KEY,
            "OrderId" INTEGER REFERENCES "Orders"("Id") ON DELETE CASCADE,
            "WalletTransactionId" INTEGER REFERENCES "WalletTransactions"("Id") ON DELETE CASCADE,
            "TelegramId" VARCHAR(64),
            "ReceiptType" VARCHAR(20) NOT NULL DEFAULT 'order',
            "FileId" TEXT NOT NULL DEFAULT '',
            "Text" TEXT NOT NULL DEFAULT '',
            "Status" VARCHAR(20) NOT NULL DEFAULT 'pending',
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
            "ReviewedAt" TIMESTAMPTZ
        )''',
        '''CREATE TABLE IF NOT EXISTS "PaymentAttempts" (
            "Id" BIGSERIAL PRIMARY KEY,
            "OrderId" INTEGER REFERENCES "Orders"("Id") ON DELETE SET NULL,
            "WalletTransactionId" INTEGER REFERENCES "WalletTransactions"("Id") ON DELETE SET NULL,
            "TelegramId" VARCHAR(64),
            "Provider" VARCHAR(30) NOT NULL,
            "Event" VARCHAR(40) NOT NULL,
            "Status" VARCHAR(20) NOT NULL,
            "Amount" INTEGER,
            "Authority" VARCHAR(100),
            "RefId" VARCHAR(100),
            "Message" VARCHAR(500) NOT NULL DEFAULT '',
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE TABLE IF NOT EXISTS "OrderProfitSnapshots" (
            "Id" BIGSERIAL PRIMARY KEY,
            "OrderId" INTEGER NOT NULL REFERENCES "Orders"("Id") ON DELETE CASCADE,
            "GemOrderInfoId" INTEGER UNIQUE NOT NULL
                REFERENCES "GemOrderInfo"("Id") ON DELETE CASCADE,
            "SaleAmountToman" INTEGER NOT NULL CHECK ("SaleAmountToman">0),
            "SupplierCostUsd" NUMERIC(18,6) NOT NULL CHECK ("SupplierCostUsd">0),
            "UsdTomanRate" INTEGER,
            "SupplierCostToman" INTEGER,
            "GrossProfitToman" INTEGER,
            "FxSource" VARCHAR(80) NOT NULL DEFAULT '',
            "FxObservedMs" BIGINT,
            "CapturedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE INDEX IF NOT EXISTS idx_profit_snapshots_captured
           ON "OrderProfitSnapshots" ("CapturedAt" DESC)''',
        '''CREATE TABLE IF NOT EXISTS "CredentialCommissionLedger" (
            "Id" BIGSERIAL PRIMARY KEY,
            "Source" VARCHAR(10) NOT NULL CHECK ("Source" IN ('bot','site')),
            "OrderRef" VARCHAR(64) NOT NULL,
            "OrderLabel" VARCHAR(80) NOT NULL DEFAULT '',
            "Title" VARCHAR(190) NOT NULL DEFAULT '',
            "AdminTelegramId" VARCHAR(64) NOT NULL DEFAULT '',
            "SaleToman" INTEGER NOT NULL CHECK ("SaleToman">0),
            "SupplierCostUsd" NUMERIC(18,6) NOT NULL CHECK ("SupplierCostUsd">0),
            "UsdTomanRate" INTEGER NOT NULL CHECK ("UsdTomanRate">0),
            "GrossProfitToman" INTEGER NOT NULL,
            "SharePercent" INTEGER NOT NULL DEFAULT 40 CHECK ("SharePercent">0 AND "SharePercent"<=100),
            "CommissionToman" INTEGER NOT NULL CHECK ("CommissionToman">=0),
            "Status" VARCHAR(12) NOT NULL DEFAULT 'owed'
                CHECK ("Status" IN ('owed','settled')),
            "SettledAt" TIMESTAMPTZ,
            "SettledBy" VARCHAR(64) NOT NULL DEFAULT '',
            "SettlementNote" VARCHAR(200) NOT NULL DEFAULT '',
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE ("Source", "OrderRef")
        )''',
        '''CREATE INDEX IF NOT EXISTS idx_cred_commission_status
           ON "CredentialCommissionLedger" ("Status", "CreatedAt" DESC)''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('credential_admin_share_percent','40',now())
           ON CONFLICT ("Key") DO NOTHING''',
        # لول‌آپ با ایدی دیگر فروخته نمی‌شود.
        '''UPDATE "GemPackages" SET "IsAvailable"=false, "IsActive"=false
           WHERE "PurchaseType"='by_id'
             AND ("PlanType"='levelup'
               OR COALESCE("G2BulkCatalogueName",'') ILIKE 'Level Up Package%'
               OR "Amount" IN (6,10,15,20,25,30))''',
        '''CREATE INDEX IF NOT EXISTS idx_payment_attempts_status_created
           ON "PaymentAttempts" ("Status", "CreatedAt" DESC)''',
        '''CREATE INDEX IF NOT EXISTS idx_payment_attempts_order
           ON "PaymentAttempts" ("OrderId", "CreatedAt" DESC)''',
        '''CREATE INDEX IF NOT EXISTS idx_payment_receipts_pending
           ON "PaymentReceipts" ("CreatedAt") WHERE "Status"='pending' ''',
        '''CREATE TABLE IF NOT EXISTS "AdminAuditLogs" (
            "Id" BIGSERIAL PRIMARY KEY,
            "AdminTelegramId" VARCHAR(64) NOT NULL,
            "Action" VARCHAR(80) NOT NULL,
            "TargetType" VARCHAR(40) NOT NULL DEFAULT '',
            "TargetId" VARCHAR(100) NOT NULL DEFAULT '',
            "Details" VARCHAR(500) NOT NULL DEFAULT '',
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        'ALTER TABLE "SensePackages" ADD COLUMN IF NOT EXISTS "SortOrder" INTEGER NOT NULL DEFAULT 0',
        'ALTER TABLE "ProductCategories" ADD COLUMN IF NOT EXISTS "SortOrder" INTEGER NOT NULL DEFAULT 0',
        'ALTER TABLE "StoreProducts" ADD COLUMN IF NOT EXISTS "SortOrder" INTEGER NOT NULL DEFAULT 0',
        '''CREATE INDEX IF NOT EXISTS idx_gem_packages_sort
           ON "GemPackages" ("SortOrder","Id")''',
        '''CREATE INDEX IF NOT EXISTS idx_sense_packages_sort
           ON "SensePackages" ("Platform","SortOrder","Id")''',
        '''CREATE TABLE IF NOT EXISTS "OrderStatusHistory" (
            "Id" BIGSERIAL PRIMARY KEY,
            "OrderId" INTEGER NOT NULL REFERENCES "Orders"("Id") ON DELETE CASCADE,
            "OldStatus" VARCHAR(30),
            "NewStatus" VARCHAR(30) NOT NULL,
            "ChangedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE OR REPLACE FUNCTION record_atomic_order_status_transition()
           RETURNS trigger AS $$
           BEGIN
             IF TG_OP='INSERT' THEN
               INSERT INTO "OrderStatusHistory" ("OrderId","OldStatus","NewStatus")
               VALUES (NEW."Id",NULL,NEW."Status");
             ELSIF OLD."Status" IS DISTINCT FROM NEW."Status" THEN
               INSERT INTO "OrderStatusHistory" ("OrderId","OldStatus","NewStatus")
               VALUES (NEW."Id",OLD."Status",NEW."Status");
             END IF;
             RETURN NEW;
           END;
           $$ LANGUAGE plpgsql''',
        'DROP TRIGGER IF EXISTS trg_atomic_order_status_transition ON "Orders"',
        '''CREATE TRIGGER trg_atomic_order_status_transition
           AFTER INSERT OR UPDATE OF "Status" ON "Orders"
           FOR EACH ROW EXECUTE FUNCTION record_atomic_order_status_transition()''',
        '''CREATE INDEX IF NOT EXISTS idx_admin_audit_created
           ON "AdminAuditLogs" ("CreatedAt" DESC)''',
        'ALTER TABLE "BotAdmins" ADD COLUMN IF NOT EXISTS "Role" VARCHAR(20) NOT NULL DEFAULT \'admin\'',
        'ALTER TABLE "BotAdmins" ADD COLUMN IF NOT EXISTS "AddedBy" VARCHAR(64)',
        '''CREATE TABLE IF NOT EXISTS "GiftCardCatalog" (
            "G2ProductId" INTEGER PRIMARY KEY,
            "Brand" VARCHAR(32) NOT NULL,
            "ProductTitle" VARCHAR(255) NOT NULL,
            "FaceLabel" VARCHAR(80) NOT NULL DEFAULT '',
            "FaceAmount" INTEGER,
            "FaceCurrency" VARCHAR(8) NOT NULL DEFAULT '',
            "CostUsd" NUMERIC(18,6) NOT NULL,
            "SaleToman" INTEGER NOT NULL CHECK ("SaleToman" > 0),
            "Stock" INTEGER NOT NULL DEFAULT 0,
            "InStock" BOOLEAN NOT NULL DEFAULT false,
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE INDEX IF NOT EXISTS idx_giftcard_catalog_brand
           ON "GiftCardCatalog" ("Brand","IsActive")''',
        '''CREATE TABLE IF NOT EXISTS "StarPackages" (
            "Id" SERIAL PRIMARY KEY,
            "CatalogueName" VARCHAR(120) NOT NULL UNIQUE,
            "Title" VARCHAR(120) NOT NULL,
            "StarsAmount" INTEGER NOT NULL,
            "CostUsd" NUMERIC(18,6) NOT NULL,
            "Price" INTEGER NOT NULL CHECK ("Price" > 0),
            "IsAvailable" BOOLEAN NOT NULL DEFAULT true,
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "SortOrder" INTEGER NOT NULL DEFAULT 0,
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE TABLE IF NOT EXISTS "StarOrders" (
            "Id" SERIAL PRIMARY KEY,
            "OrderId" INTEGER NOT NULL UNIQUE REFERENCES "Orders"("Id") ON DELETE CASCADE,
            "OrderItemId" INTEGER REFERENCES "OrderItems"("Id") ON DELETE SET NULL,
            "PackageId" INTEGER REFERENCES "StarPackages"("Id") ON DELETE SET NULL,
            "CatalogueName" VARCHAR(120) NOT NULL,
            "StarsAmount" INTEGER NOT NULL,
            "TargetUsername" VARCHAR(64) NOT NULL,
            "PlayerName" VARCHAR(255) NOT NULL DEFAULT '',
            "CostUsd" NUMERIC(18,6) NOT NULL,
            "SaleToman" INTEGER NOT NULL CHECK ("SaleToman" > 0),
            "UsdTomanRate" INTEGER,
            "G2OrderId" VARCHAR(50),
            "G2Status" VARCHAR(30) NOT NULL DEFAULT '',
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE INDEX IF NOT EXISTS idx_star_orders_status
           ON "StarOrders" ("G2Status")''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('stars_profit_percent','10',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('giftcard_profit_percent','10',now())
           ON CONFLICT ("Key") DO NOTHING''',
        '''CREATE TABLE IF NOT EXISTS "Appearance" (
            "Key" VARCHAR(80) PRIMARY KEY,
            "TextValue" TEXT,
            "EmojiId" VARCHAR(64) NOT NULL DEFAULT '',
            "EmojiChar" VARCHAR(16) NOT NULL DEFAULT '',
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''ALTER TABLE "StarPackages" ADD COLUMN IF NOT EXISTS "IsManual" BOOLEAN NOT NULL DEFAULT false''',
        # تلگرام پرمیوم از همان کاتالوگ و همان مسیرِ سفارشِ استارز (با آیدی).
        'ALTER TABLE "StarPackages" ADD COLUMN IF NOT EXISTS "Kind" VARCHAR(10) NOT NULL DEFAULT \'stars\'',
        '''ALTER TABLE "StarPackages" ADD COLUMN IF NOT EXISTS "Months" INTEGER NOT NULL DEFAULT 0''',
        'ALTER TABLE "StarOrders" ADD COLUMN IF NOT EXISTS "LastError" TEXT NOT NULL DEFAULT \'\'',
        '''ALTER TABLE "StarOrders" ADD COLUMN IF NOT EXISTS "IsManual" BOOLEAN NOT NULL DEFAULT false''',
        '''UPDATE "StarPackages" SET "IsManual"=true WHERE "StarsAmount" IN (1500, 2500) OR "CatalogueName" IN ('1.5K Stars', '2.5K Stars')''',
        # شارژ بازی‌ها (پابجی، کالاف و …): فهرست از سایت، بها از تامین‌کننده.
        '''CREATE TABLE IF NOT EXISTS "BotGames" (
            "Id" SERIAL PRIMARY KEY,
            "Code" VARCHAR(64) NOT NULL UNIQUE,
            "TitleFa" VARCHAR(190) NOT NULL,
            "Unit" VARCHAR(60) NOT NULL DEFAULT '',
            "NeedsServer" BOOLEAN NOT NULL DEFAULT false,
            "Servers" TEXT NOT NULL DEFAULT '',
            "Warning" TEXT NOT NULL DEFAULT '',
            "SortOrder" INTEGER NOT NULL DEFAULT 0,
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE TABLE IF NOT EXISTS "GameTopupPackages" (
            "Id" SERIAL PRIMARY KEY,
            "GameId" INTEGER NOT NULL REFERENCES "BotGames"("Id") ON DELETE CASCADE,
            "CatalogueName" VARCHAR(160) NOT NULL,
            "Title" VARCHAR(190) NOT NULL,
            "CostUsd" NUMERIC(18,6) NOT NULL,
            "Price" INTEGER NOT NULL CHECK ("Price" > 0),
            "IsActive" BOOLEAN NOT NULL DEFAULT true,
            "SortOrder" INTEGER NOT NULL DEFAULT 0,
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE ("GameId", "CatalogueName")
        )''',
        '''CREATE TABLE IF NOT EXISTS "GameTopupOrders" (
            "Id" SERIAL PRIMARY KEY,
            "OrderId" INTEGER NOT NULL UNIQUE REFERENCES "Orders"("Id") ON DELETE CASCADE,
            "OrderItemId" INTEGER REFERENCES "OrderItems"("Id") ON DELETE SET NULL,
            "PackageId" INTEGER REFERENCES "GameTopupPackages"("Id") ON DELETE SET NULL,
            "GameCode" VARCHAR(64) NOT NULL,
            "GameTitle" VARCHAR(190) NOT NULL DEFAULT '',
            "CatalogueName" VARCHAR(160) NOT NULL,
            "Title" VARCHAR(190) NOT NULL DEFAULT '',
            "PlayerId" VARCHAR(64) NOT NULL,
            "ServerId" VARCHAR(120) NOT NULL DEFAULT '',
            "PlayerName" VARCHAR(255) NOT NULL DEFAULT '',
            "CostUsd" NUMERIC(18,6) NOT NULL,
            "SaleToman" INTEGER NOT NULL CHECK ("SaleToman" > 0),
            "UsdTomanRate" INTEGER,
            "G2OrderId" VARCHAR(50),
            "G2Status" VARCHAR(30) NOT NULL DEFAULT '',
            "LastError" TEXT NOT NULL DEFAULT '',
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        '''CREATE INDEX IF NOT EXISTS idx_game_topup_orders_status
           ON "GameTopupOrders" ("G2Status")''',
        '''INSERT INTO "BotSettings" ("Key","Value","UpdatedAt")
           VALUES ('game_profit_percent','10',now())
           ON CONFLICT ("Key") DO NOTHING''',
        # گروه‌هایی که ربات عضوشان است و تبلیغ ۱۲ ساعته.
        '''CREATE TABLE IF NOT EXISTS "BotGroups" (
            "ChatId" BIGINT PRIMARY KEY,
            "Title" VARCHAR(255) NOT NULL DEFAULT '',
            "Username" VARCHAR(64) NOT NULL DEFAULT '',
            "ChatType" VARCHAR(20) NOT NULL DEFAULT '',
            "IsMember" BOOLEAN NOT NULL DEFAULT true,
            "AdsEnabled" BOOLEAN NOT NULL DEFAULT true,
            "LastAdMessageId" BIGINT,
            "LastAdAt" TIMESTAMPTZ,
            "LastError" TEXT NOT NULL DEFAULT '',
            "AddedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
            "UpdatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        # احراز کارت بانکی: کارت‌به‌کارت فقط از کارتِ تاییدشده.
        '''CREATE TABLE IF NOT EXISTS "CardVerifications" (
            "Id" SERIAL PRIMARY KEY,
            "TelegramId" VARCHAR(64) NOT NULL,
            "CardNumber" VARCHAR(16) NOT NULL,
            "HolderName" VARCHAR(120) NOT NULL DEFAULT '',
            "Phone" VARCHAR(20) NOT NULL DEFAULT '',
            "PhotoFileId" VARCHAR(255) NOT NULL DEFAULT '',
            "Status" VARCHAR(20) NOT NULL DEFAULT 'pending',
            "RejectReason" VARCHAR(255) NOT NULL DEFAULT '',
            "ResumeCallback" VARCHAR(64) NOT NULL DEFAULT '',
            "ReviewedBy" VARCHAR(120) NOT NULL DEFAULT '',
            "ReviewedAt" TIMESTAMPTZ,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now(),
            UNIQUE ("TelegramId", "CardNumber")
        )''',
        'CREATE INDEX IF NOT EXISTS idx_card_verifications_number ON "CardVerifications" ("CardNumber")',
        # هر لینک درگاه به کارتِ احرازشده‌ای که باید از آن پرداخت شود گره می‌خورد.
        '''CREATE TABLE IF NOT EXISTS "GatewayCardBindings" (
            "Authority" VARCHAR(100) PRIMARY KEY,
            "TelegramId" VARCHAR(64) NOT NULL,
            "CardNumber" VARCHAR(16) NOT NULL,
            "Status" VARCHAR(20) NOT NULL DEFAULT 'bound',
            "PaidCardPan" VARCHAR(32) NOT NULL DEFAULT '',
            "RefId" VARCHAR(64) NOT NULL DEFAULT '',
            "Amount" INTEGER NOT NULL DEFAULT 0,
            "Reversed" BOOLEAN NOT NULL DEFAULT false,
            "Notified" BOOLEAN NOT NULL DEFAULT false,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        # احراز هویت بعد از پرداخت: بالای سقفِ چندروزه، سفارش «kyc_hold» می‌ماند
        # تا کارت بانکی و کارت ملی یا شناسنامه کنار دست‌نوشته تایید شود.
        '''CREATE TABLE IF NOT EXISTS "IdentityVerifications" (
            "Id" SERIAL PRIMARY KEY,
            "TelegramId" VARCHAR(64) NOT NULL UNIQUE,
            "CardNumber" VARCHAR(16) NOT NULL DEFAULT '',
            "Phone" VARCHAR(20) NOT NULL DEFAULT '',
            "CardPhotoFileId" VARCHAR(255) NOT NULL DEFAULT '',
            "NationalCardFileId" VARCHAR(255) NOT NULL DEFAULT '',
            "SelfieFileId" VARCHAR(255) NOT NULL DEFAULT '',
            "Status" VARCHAR(20) NOT NULL DEFAULT 'pending',
            "Source" VARCHAR(20) NOT NULL DEFAULT 'bot',
            "RejectReason" VARCHAR(255) NOT NULL DEFAULT '',
            "ReviewedBy" VARCHAR(120) NOT NULL DEFAULT '',
            "ReviewedAt" TIMESTAMPTZ,
            "CreatedAt" TIMESTAMPTZ NOT NULL DEFAULT now()
        )''',
        'CREATE INDEX IF NOT EXISTS idx_identity_verifications_card ON "IdentityVerifications" ("CardNumber")',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "KycHoldAt" TIMESTAMPTZ',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "KycReleasedAt" TIMESTAMPTZ',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "KycHoldNotifiedAt" TIMESTAMPTZ',
        """CREATE INDEX IF NOT EXISTS idx_orders_kyc_hold
           ON "Orders" ("TelegramId") WHERE "Status"='kyc_hold'""",
        'ALTER TABLE "Users" ADD COLUMN IF NOT EXISTS "TermsAcceptedVersion" INTEGER NOT NULL DEFAULT 0',
        # احراز دو سطحی: ۱ = عکس مدارک، ۲ = عکس مدارک + ویدیو. «ApprovedLevel» سطحی
        # است که تایید شده؛ «Level» سطحِ آخرین ارسال (ممکن است هنوز در صف باشد).
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "KycLevel" SMALLINT',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "KycRejectedAt" TIMESTAMPTZ',
        'ALTER TABLE "Orders" ADD COLUMN IF NOT EXISTS "KycRejectionNote" VARCHAR(255) NOT NULL DEFAULT \'\'',
        'ALTER TABLE "IdentityVerifications" ADD COLUMN IF NOT EXISTS "Level" SMALLINT NOT NULL DEFAULT 1',
        'ALTER TABLE "IdentityVerifications" ADD COLUMN IF NOT EXISTS "ApprovedLevel" SMALLINT NOT NULL DEFAULT 0',
        'ALTER TABLE "IdentityVerifications" ADD COLUMN IF NOT EXISTS "VideoFileId" VARCHAR(255) NOT NULL DEFAULT \'\'',
        # تاییدهای پیش از سطح‌ها همان سطح ۱ (عکس مدارک) بودند.
        'UPDATE "IdentityVerifications" SET "ApprovedLevel"=1 WHERE "Status"=\'approved\' AND "ApprovedLevel"=0',
    ]
    failures = []
    with get_conn() as conn, conn.cursor() as cur:
        for index, sql in enumerate(stmts):
            savepoint = f'schema_patch_{index}'
            cur.execute(f'SAVEPOINT {savepoint}')
            try:
                cur.execute(sql)
            except Exception as e:
                cur.execute(f'ROLLBACK TO SAVEPOINT {savepoint}')
                failures.append((index, type(e).__name__))
                _LOG.exception('Schema migration step %s failed', index)
            finally:
                cur.execute(f'RELEASE SAVEPOINT {savepoint}')
        if failures:
            raise RuntimeError(
                f'{len(failures)} database migration step(s) failed: {failures}'
            )
        conn.commit()
    _apply_giftcard_profit_ten_once()
    # Note: Telegram Premium theming is handled comprehensively by game.emoji_sync;
    # legacy seeder disabled to avoid overwriting curated icons with fallback crowns.


def _apply_giftcard_profit_ten_once():
    if str(get_setting('giftcard_profit_to_10_v1', '') or '') == '1':
        return
    current = str(get_setting('giftcard_profit_percent', '10') or '10').replace('%', '').strip()
    if current in ('', '15'):
        set_setting('giftcard_profit_percent', '10')
    set_setting('giftcard_profit_to_10_v1', '1')


# دکمه‌ها و عنوان بخش‌های کاربری که باید ایموجی پریمیوم داشته باشند.
# انصراف/حذف (b.gem.no و b.stars.no) عمداً این‌جا نیستند.
_PREMIUM_EMOJI_STATIC_KEYS = (
    'b.menu.ff', 'b.menu.wal', 'b.menu.ord', 'b.menu.acc',
    'b.menu.st', 'b.menu.se', 'b.menu.stars', 'b.menu.gc', 'b.menu.su',
    't.welcome', 't.help', 't.home',
    't.ff.hdr', 't.gems.hdr', 't.creds.hdr',
    't.wallet.hdr', 't.account.hdr', 't.orders.hdr', 't.orders.empty',
    't.store.pick', 't.sense.hdr', 't.sense.pc', 't.sense.mob',
    't.support', 't.gc.hdr', 't.stars.hdr',
    'b.gems.id', 'b.gems.cr', 'b.nav.home',
    'b.gem.buy', 'b.gem.ok',
    'b.wal.50', 'b.wal.100', 'b.wal.200', 'b.wal.500', 'b.wal.custom',
    'b.pay.zp', 'b.pay.card', 'b.pay.wal',
    'b.se.pc', 'b.se.mob',
    'b.gc.gplay_us', 'b.gc.itunes_us', 'b.gc.itunes_tr', 'b.gc.gplay_tr',
    'b.stars.buy', 'b.stars.ok',
)


def _telegram_json(method, payload):
    token = (os.getenv('BOT_TOKEN') or '').strip()
    if not token:
        return None
    import urllib.error
    import urllib.request
    request = urllib.request.Request(
        f'https://api.telegram.org/bot{token}/{method}',
        data=json.dumps(payload).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            data = json.loads(response.read().decode('utf-8'))
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        _LOG.warning('telegram method %s failed', method)
        return None
    if not data.get('ok'):
        return None
    return data.get('result')


def _load_premium_emoji_pack(source_id, allow_network=True):
    """کل پکیج ایموجی پریمیوم ثبت‌شده را با انواع یونیکد برمی‌گرداند."""
    import appearance as appearance_mod
    source_id = str(source_id or '').strip()
    if not source_id:
        return {}
    try:
        raw = get_setting('premium_emoji_pack_v1', '') or ''
        cached = json.loads(raw) if raw else {}
        items = cached.get('items') or {}
        if cached.get('source_id') == source_id and items:
            pack = {}
            for char, pair in items.items():
                if not isinstance(pair, (list, tuple)) or len(pair) < 1:
                    continue
                emoji_id = str(pair[0] or '').strip()
                emoji_char = str(pair[1] if len(pair) > 1 else char) or char
                if emoji_id:
                    pack[appearance_mod.normalize_emoji_char(char)] = (
                        emoji_id, emoji_char,
                    )
            if pack:
                return pack
    except Exception:
        _LOG.exception('premium emoji pack cache read failed')
    if not allow_network:
        return {}
    stickers = _telegram_json(
        'getCustomEmojiStickers', {'custom_emoji_ids': [source_id]}
    ) or []
    pack = appearance_mod.index_custom_emoji_stickers(stickers)
    set_name = ''
    if stickers:
        set_name = str((stickers[0] or {}).get('set_name') or '')
    if set_name:
        full = _telegram_json('getStickerSet', {'name': set_name}) or {}
        appearance_mod.index_custom_emoji_stickers(full.get('stickers') or [], pack)
    if pack:
        try:
            set_setting('premium_emoji_pack_v1', json.dumps({
                'source_id': source_id,
                'set_name': set_name,
                'items': {char: [eid, ch] for char, (eid, ch) in pack.items()},
            }, ensure_ascii=False))
        except Exception:
            _LOG.exception('premium emoji pack cache write failed')
    return pack


def _registered_premium_emoji(rows=None, prefer_id='', prefer_char=''):
    """منبع پکیج: ایموجی تازه‌ثبت‌شده، بعد تاج، بعد بسته محصول، بعد اولین مورد."""
    import appearance as appearance_mod
    rows = rows if rows is not None else list_appearance_rows()
    prefer_id = str(prefer_id or '').strip()
    if prefer_id:
        char = str(prefer_char or '')
        for row in (rows or {}).values():
            if str(row.get('emoji_id') or '').strip() == prefer_id:
                char = str(row.get('emoji_char') or char or '👑') or '👑'
                break
        return prefer_id, char or '👑'
    candidates = []
    for key, row in (rows or {}).items():
        emoji_id = str((row or {}).get('emoji_id') or '').strip()
        if not emoji_id:
            continue
        char = str((row or {}).get('emoji_char') or '') or '⭐'
        key = str(key or '')
        is_crown = appearance_mod.normalize_emoji_char(char) == '👑'
        is_product = key.startswith(('st.', 'g.', 'c.', 's.', 'sc.', 'sp.'))
        updated = str((row or {}).get('updated_at') or '')
        candidates.append((is_crown, is_product, updated, emoji_id, char))
    if not candidates:
        return '', ''
    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    _crown, _product, _updated, emoji_id, char = candidates[0]
    return emoji_id, char


def _apply_typed_premium_emoji(keys, *, rows, pack, source_id, source_char):
    import appearance as appearance_mod
    pack_ids = {emoji_id for emoji_id, _char in (pack or {}).values()}
    existing_ids = {
        str((row or {}).get('emoji_id') or '').strip()
        for row in (rows or {}).values()
    }
    existing_ids.discard('')
    replaceable = pack_ids | existing_ids | {str(source_id or '')}
    changed = False
    for key in keys:
        wanted = appearance_mod.wanted_emoji_chars(key)
        emoji_id, emoji_char = appearance_mod.pick_pack_emoji(
            pack, wanted, source_id, source_char,
        )
        if not emoji_id:
            continue
        current = rows.get(key) or {}
        current_id = str(current.get('emoji_id') or '').strip()
        if current_id == emoji_id:
            continue
        if current_id and current_id not in replaceable:
            continue
        try:
            upsert_appearance(key, emoji_id=emoji_id, emoji_char=emoji_char)
            rows[key] = {
                'text': current.get('text'),
                'emoji_id': emoji_id,
                'emoji_char': emoji_char,
            }
            changed = True
        except Exception:
            _LOG.exception('premium emoji seed failed key=%s', key)
    if changed:
        try:
            appearance_mod.invalidate_cache()
        except Exception:
            pass
    return changed


def _pack_for_premium_source(source_id, source_char, *, allow_network):
    """فقط پکیج تلگرام همان ایموجی؛ ردیف‌های Appearance قاطی نمی‌شوند."""
    import appearance as appearance_mod
    pack = {}
    try:
        pack.update(
            _load_premium_emoji_pack(source_id, allow_network=allow_network) or {}
        )
    except Exception:
        _LOG.exception('premium emoji pack load failed')
    if not pack:
        char = str(source_char or '👑') or '👑'
        pack = {appearance_mod.normalize_emoji_char(char): (source_id, char)}
    return pack


def _seed_catalog_premium_emoji(prefer_id='', prefer_char=''):
    """از پکیج ایموجی پریمیوم، نوع مرتبط هر بخش را روی دکمه‌ها بگذار."""
    rows = list_appearance_rows()
    source_id, source_char = _registered_premium_emoji(
        rows, prefer_id=prefer_id, prefer_char=prefer_char,
    )
    if not source_id:
        return
    pack = _pack_for_premium_source(source_id, source_char, allow_network=True)
    keys = list(_PREMIUM_EMOJI_STATIC_KEYS) + _iter_product_appearance_keys()
    _apply_typed_premium_emoji(
        keys,
        rows=rows,
        pack=pack,
        source_id=source_id,
        source_char=source_char,
    )


def seed_premium_from_emoji(source_id, source_char=''):
    """بعد از ثبت ایموجی ادمین، کل پکیج همان ایموجی را روی بخش‌های مرتبط بگذار."""
    source_id = str(source_id or '').strip()
    if not source_id:
        return
    _seed_catalog_premium_emoji(prefer_id=source_id, prefer_char=source_char)


def _copy_premium_emoji_to_product_keys():
    """فقط کلید کالاها را از کش پکیج پر کن؛ به API تلگرام نزن."""
    rows = list_appearance_rows()
    source_id, source_char = _registered_premium_emoji(rows)
    if not source_id:
        return
    pack = _pack_for_premium_source(source_id, source_char, allow_network=False)
    _apply_typed_premium_emoji(
        _iter_product_appearance_keys(),
        rows=rows,
        pack=pack,
        source_id=source_id,
        source_char=source_char,
    )


def _iter_product_appearance_keys():
    keys = []
    try:
        for pkg in list_star_packages() or []:
            keys.append(f'st.{pkg["id"]}')
    except Exception:
        _LOG.exception('star package keys for premium emoji failed')
    try:
        for gem in get_gems_by_id() or []:
            keys.append(f'g.{gem[0]}')
    except Exception:
        _LOG.exception('gem package keys for premium emoji failed')
    try:
        for gem in get_gems_by_credentials() or []:
            keys.append(f'c.{gem[0]}')
    except Exception:
        _LOG.exception('credential package keys for premium emoji failed')
    try:
        for pack in list_sense_packages(active_only=False) or []:
            keys.append(f's.{pack[0]}')
    except Exception:
        _LOG.exception('sense package keys for premium emoji failed')
    try:
        for row in simple_list('ProductCategories', ['Id']) or []:
            keys.append(f'sc.{row[0]}')
        for row in simple_list('StoreProducts', ['Id']) or []:
            keys.append(f'sp.{row[0]}')
    except Exception:
        _LOG.exception('store keys for premium emoji failed')
    return keys


def _copy_premium_emoji_to_star_keys():
    _copy_premium_emoji_to_product_keys()


# ─── تنظیمات و پنل مدیریت توسعه‌یافته ─────────────────────────────────────────
def get_setting(key, default=''):
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute('SELECT "Value" FROM "BotSettings" WHERE "Key"=%s', (str(key),))
            row = cur.fetchone()
            return row[0] if row else default
    except Exception:
        return default


def get_credential_support_contact():
    """آیدی پشتیبان جم با اطلاعات برای نمایش به مشتری.

    اولویت: تنظیم credential_support_id در پنل (پیش‌فرض @lookurback).
    """
    raw = str(get_setting('credential_support_id', '@lookurback') or '@lookurback').strip()
    if not raw:
        raw = '@lookurback'
    if raw.isdigit():
        return {
            'handle': raw,
            'username': '',
            'url': f'https://t.me/user?id={raw}',
            'display': raw,
            'telegram_id': raw,
        }
    if not raw.startswith('@'):
        raw = '@' + raw.lstrip('@')
    username = raw[1:]
    return {
        'handle': raw,
        'username': username,
        'url': f'https://t.me/{username}',
        'display': raw,
        'telegram_id': '',
    }


def get_gift_support_contact():
    """آیدی پشتیبان بویاه پس گیفتی برای نمایش به مشتری (پیش‌فرض @omid_1797)."""
    raw = str(get_setting('gift_support_id', '@omid_1797') or '@omid_1797').strip()
    if not raw:
        raw = '@omid_1797'
    if raw.isdigit():
        return {
            'handle': raw,
            'username': '',
            'url': f'https://t.me/user?id={raw}',
            'display': raw,
            'telegram_id': raw,
        }
    if not raw.startswith('@'):
        raw = '@' + raw.lstrip('@')
    username = raw[1:]
    return {
        'handle': raw,
        'username': username,
        'url': f'https://t.me/{username}',
        'display': raw,
        'telegram_id': '',
    }


def get_support_contact():
    """آیدی پشتیبانی عمومی کل ربات (پیش‌فرض @omid_1797)."""
    raw = str(get_setting('support_id', '@omid_1797') or '@omid_1797').strip()
    if not raw:
        raw = '@omid_1797'
    if raw.isdigit():
        return {
            'handle': raw,
            'username': '',
            'url': f'https://t.me/user?id={raw}',
            'display': raw,
        }
    if not raw.startswith('@'):
        raw = '@' + raw.lstrip('@')
    return {
        'handle': raw,
        'username': raw[1:],
        'url': f'https://t.me/{raw[1:]}',
        'display': raw,
    }


def set_credential_support_from_admin(telegram_id, username=''):
    """با ثبت پشتیبان credential، اگر آیدی عمومی خالی بود پر می‌کند؛ در غیر این صورت دست نمی‌زند."""
    current = str(get_setting('credential_support_id', '') or '').strip()
    if current:
        return current
    tg = str(telegram_id or '').strip()
    uname = str(username or '').lstrip('@').strip()
    if not uname:
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(
                    'SELECT COALESCE(NULLIF("TelegramUsername", \'\'), \'\') '
                    'FROM "Users" WHERE "TelegramId"=%s',
                    (tg,),
                )
                row = cur.fetchone()
                if row and row[0]:
                    uname = str(row[0]).lstrip('@').strip()
        except Exception:
            uname = ''
    value = f'@{uname}' if uname else tg
    if value:
        set_setting('credential_support_id', value)
    return value


def set_setting(key, value):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "BotSettings" ("Key", "Value", "UpdatedAt") VALUES (%s,%s,now()) '
            'ON CONFLICT ("Key") DO UPDATE SET "Value"=EXCLUDED."Value", "UpdatedAt"=now()',
            (str(key), str(value or '')),
        )
        conn.commit()


def list_appearance_rows():
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT "Key","TextValue","EmojiId","EmojiChar","UpdatedAt" FROM "Appearance"'
            )
            return {
                str(row[0]): {
                    'text': row[1],
                    'emoji_id': str(row[2] or ''),
                    'emoji_char': str(row[3] or ''),
                    'updated_at': str(row[4] or ''),
                }
                for row in cur.fetchall()
            }
    except Exception:
        return {}


def upsert_appearance(key, *, text=None, emoji_id=None, emoji_char=None, clear_text=False, clear_emoji=False):
    key = str(key or '').strip()
    if not key:
        raise ValueError('کلید ظاهر نامعتبر است.')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "TextValue","EmojiId","EmojiChar" FROM "Appearance" WHERE "Key"=%s',
            (key,),
        )
        row = cur.fetchone()
        current_text = row[0] if row else None
        current_emoji = str(row[1] or '') if row else ''
        current_char = str(row[2] or '') if row else ''
        if clear_text:
            current_text = None
        elif text is not None:
            current_text = str(text)
        if clear_emoji:
            current_emoji, current_char = '', ''
        elif emoji_id is not None:
            current_emoji = str(emoji_id or '')
            current_char = str(emoji_char or current_char or '⭐')
        if current_text is None and not current_emoji:
            cur.execute('DELETE FROM "Appearance" WHERE "Key"=%s', (key,))
        else:
            cur.execute(
                '''INSERT INTO "Appearance" ("Key","TextValue","EmojiId","EmojiChar","UpdatedAt")
                   VALUES (%s,%s,%s,%s,now())
                   ON CONFLICT ("Key") DO UPDATE SET
                     "TextValue"=EXCLUDED."TextValue",
                     "EmojiId"=EXCLUDED."EmojiId",
                     "EmojiChar"=EXCLUDED."EmojiChar",
                     "UpdatedAt"=now()''',
                (key, current_text, current_emoji, current_char),
            )
        conn.commit()
    return {
        'text': current_text,
        'emoji_id': current_emoji,
        'emoji_char': current_char,
    }


def reset_appearance(key):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('DELETE FROM "Appearance" WHERE "Key"=%s', (str(key),))
        conn.commit()
        return cur.rowcount > 0


def list_forced_join_channels(active_only=True):
    where = 'WHERE "IsActive"=true' if active_only else ''
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","ChatId","Title","InviteUrl","IsActive" '
            f'FROM "ForcedJoinChannels" {where} ORDER BY "Id"'
        )
        return cur.fetchall()


def add_forced_join_channel(chat_id, invite_url, title=''):
    chat_id = str(chat_id or '').strip()
    invite_url = str(invite_url or '').strip()
    title = str(title or '').strip()[:150]
    if not chat_id or len(chat_id) > 100:
        raise ValueError('شناسه کانال نامعتبر است.')
    if not invite_url or len(invite_url) > 500:
        raise ValueError('لینک کانال نامعتبر است.')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "ForcedJoinChannels" '
            '("ChatId","Title","InviteUrl","IsActive") VALUES (%s,%s,%s,true) '
            'ON CONFLICT ("ChatId") DO UPDATE SET '
            '"Title"=EXCLUDED."Title","InviteUrl"=EXCLUDED."InviteUrl",'
            '"IsActive"=true RETURNING "Id"',
            (chat_id, title, invite_url),
        )
        channel_id = cur.fetchone()[0]
        conn.commit()
        return channel_id


def remove_forced_join_channel(channel_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'DELETE FROM "ForcedJoinChannels" WHERE "Id"=%s',
            (int(channel_id),),
        )
        conn.commit()
        return cur.rowcount > 0



import secrets


def list_partner_keys():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "Name", "Key", "IsActive", "CreatedAt", "LastUsedAt", "RequestCount" '
            'FROM "PartnerKeys" ORDER BY "Id" DESC'
        )
        return cur.fetchall()


def get_partner_key(pk=None, key_token=None):
    with get_conn() as conn, conn.cursor() as cur:
        if pk is not None:
            cur.execute(
                'SELECT "Id", "Name", "Key", "IsActive", "CreatedAt", "LastUsedAt", "RequestCount" '
                'FROM "PartnerKeys" WHERE "Id"=%s',
                (int(pk),)
            )
        elif key_token:
            cur.execute(
                'SELECT "Id", "Name", "Key", "IsActive", "CreatedAt", "LastUsedAt", "RequestCount" '
                'FROM "PartnerKeys" WHERE "Key"=%s',
                (str(key_token).strip(),)
            )
        else:
            return None
        return cur.fetchone()


def create_partner_key(name, created_by=None):
    token = "ak_" + secrets.token_urlsafe(28)
    name = str(name or '').strip()[:100] or 'همکار'
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "PartnerKeys" ("Name", "Key", "IsActive", "CreatedBy") '
            'VALUES (%s, %s, true, %s) RETURNING "Id", "Name", "Key", "IsActive"',
            (name, token, created_by)
        )
        row = cur.fetchone()
        conn.commit()
        return row


def toggle_partner_key(pk):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "PartnerKeys" SET "IsActive" = NOT "IsActive" WHERE "Id"=%s RETURNING "IsActive"',
            (int(pk),)
        )
        res = cur.fetchone()
        conn.commit()
        return res[0] if res else None


def rotate_partner_key(pk):
    token = "ak_" + secrets.token_urlsafe(28)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "PartnerKeys" SET "Key"=%s WHERE "Id"=%s RETURNING "Key"',
            (token, int(pk))
        )
        res = cur.fetchone()
        conn.commit()
        return res[0] if res else None


def delete_partner_key(pk):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('DELETE FROM "PartnerKeys" WHERE "Id"=%s', (int(pk),))
        conn.commit()
        return cur.rowcount > 0


def record_partner_key_use(pk):
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'UPDATE "PartnerKeys" SET "LastUsedAt"=now(), "RequestCount"="RequestCount"+1 WHERE "Id"=%s',
                (int(pk),)
            )
            conn.commit()
    except Exception:
        pass


def get_bool_setting(key, default=True):
    value = str(get_setting(key, '1' if default else '0')).strip().lower()
    return value in ('1', 'true', 'yes', 'on', 'بله', 'فعال')


def list_bot_admins():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "TelegramId", "Title", "IsActive", "CreatedAt", '
            'COALESCE("Role",\'admin\') '
            'FROM "BotAdmins" ORDER BY "CreatedAt"'
        )
        return cur.fetchall()


def is_bot_admin(telegram_id):
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT 1 FROM "BotAdmins" WHERE "TelegramId"=%s AND "IsActive"=true '
                'AND COALESCE("Role",\'admin\')=\'admin\'',
                (str(telegram_id),),
            )
            return cur.fetchone() is not None
    except Exception:
        _LOG.warning("Admin role lookup failed for telegram_id=%s", telegram_id, exc_info=True)
        return False


def is_premium_editor(telegram_id):
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT 1 FROM "BotAdmins" a JOIN "Users" u '
                'ON u."TelegramId"=a."TelegramId" '
                'WHERE a."TelegramId"=%s AND a."IsActive"=true '
                'AND a."Role"=\'premium\' AND u."IsTelegramPremium"=true',
                (str(telegram_id),),
            )
            return cur.fetchone() is not None
    except Exception:
        _LOG.warning(
            "Premium editor role lookup failed for telegram_id=%s",
            telegram_id,
            exc_info=True,
        )
        return False


def is_credential_staff(telegram_id):
    """پشتیبان فقط بخش جم با اطلاعات (Role=credential)."""
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT 1 FROM "BotAdmins" WHERE "TelegramId"=%s AND "IsActive"=true '
                'AND COALESCE("Role",\'admin\')=\'credential\'',
                (str(telegram_id),),
            )
            return cur.fetchone() is not None
    except Exception:
        _LOG.warning(
            "Credential staff lookup failed for telegram_id=%s",
            telegram_id,
            exc_info=True,
        )
        return False


def list_credential_admins():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "TelegramId", "Title", "IsActive", "CreatedAt", '
            'COALESCE("Role",\'admin\') '
            'FROM "BotAdmins" '
            'WHERE "IsActive"=true AND COALESCE("Role",\'admin\')=\'credential\' '
            'ORDER BY "CreatedAt"'
        )
        return cur.fetchall()


def add_bot_admin(telegram_id, title='', role='admin', added_by=None):
    telegram_id = str(telegram_id or '').strip()
    if not telegram_id.isdigit() or not 1 <= int(telegram_id) < 2 ** 52:
        raise ValueError('شناسه عددی تلگرام معتبر نیست.')
    role = str(role or '').strip().lower()
    if role not in ('admin', 'premium', 'credential'):
        raise ValueError('نقش مدیر معتبر نیست.')
    with get_conn() as conn, conn.cursor() as cur:
        if role == 'premium':
            cur.execute(
                'SELECT "IsTelegramPremium" FROM "Users" WHERE "TelegramId"=%s',
                (telegram_id,),
            )
            user = cur.fetchone()
            if not user:
                raise ValueError('کاربر باید ابتدا ربات را /start کند.')
            if not user[0]:
                raise ValueError(
                    'این حساب در آخرین مراجعه Telegram Premium نبوده است.'
                )
        cur.execute(
            'INSERT INTO "BotAdmins" ("TelegramId","Title","Role","AddedBy","IsActive") '
            'VALUES (%s,%s,%s,%s,true) ON CONFLICT ("TelegramId") DO UPDATE SET '
            '"Title"=EXCLUDED."Title","Role"=EXCLUDED."Role",'
            '"AddedBy"=EXCLUDED."AddedBy","IsActive"=true',
            (telegram_id, str(title or ''), role, str(added_by or '') or None),
        )
        conn.commit()


def remove_bot_admin(telegram_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('DELETE FROM "BotAdmins" WHERE "TelegramId"=%s', (str(telegram_id),))
        conn.commit()
        return cur.rowcount > 0


def list_users_filtered(kind='all', limit=50):
    """لیست فیلترشده کاربران برای پنل ادمین.

    خروجی: (TelegramId, FirstName, TelegramUsername, Balance, RefCount, CardNumber)
    """
    limit = max(1, min(int(limit or 50), 100))
    where = ''
    order = 'ORDER BY u."Id" DESC'
    if kind == 'balance':
        where = 'WHERE COALESCE(w."Balance",0)>0'
        order = 'ORDER BY COALESCE(w."Balance",0) DESC, u."Id" DESC'
    elif kind == 'referral':
        where = 'WHERE EXISTS (SELECT 1 FROM "Users" r WHERE r."ReferredById"=u."Id")'
    elif kind == 'card':
        where = 'WHERE COALESCE(u."CardVerified",false)=true'
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                'SELECT u."TelegramId", u."FirstName", COALESCE(u."TelegramUsername",\'\'), '
                'COALESCE(w."Balance",0), '
                '(SELECT COUNT(*) FROM "Users" r WHERE r."ReferredById"=u."Id"), '
                'COALESCE(u."CardNumber",\'\') FROM "Users" u '
                'LEFT JOIN "Wallets" w ON w."UserId"=u."Id" ' + where + ' '
                + order + ' LIMIT %s',
                (limit,),
            )
            return cur.fetchall()
        except Exception:
            # اسکیمای ناقص / ستون قدیمی — حداقل موجودی را برگردان
            _LOG.warning(
                'list_users_filtered(%s) failed; using balance fallback',
                kind,
                exc_info=True,
            )
            try:
                cur.execute(
                    'SELECT u."TelegramId", COALESCE(u."FirstName",\'\'), '
                    'COALESCE(u."TelegramUsername", \'\'), '
                    'COALESCE(w."Balance",0), 0, \'\' '
                    'FROM "Users" u '
                    'JOIN "Wallets" w ON w."UserId"=u."Id" '
                    'WHERE COALESCE(w."Balance",0)>0 '
                    'ORDER BY w."Balance" DESC LIMIT %s',
                    (limit,),
                )
            except Exception:
                cur.execute(
                    'SELECT u."TelegramId", COALESCE(u."FirstName",\'\'), '
                    '\'\', COALESCE(w."Balance",0), 0, \'\' '
                    'FROM "Users" u '
                    'JOIN "Wallets" w ON w."UserId"=u."Id" '
                    'WHERE COALESCE(w."Balance",0)>0 '
                    'ORDER BY w."Balance" DESC LIMIT %s',
                    (limit,),
                )
            return cur.fetchall()


def list_all_telegram_ids():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "TelegramId" FROM "Users" WHERE "TelegramId" IS NOT NULL '
            'AND COALESCE("IsBlocked",false)=false'
        )
        return [r[0] for r in cur.fetchall() if r[0]]


def mass_charge_wallets(amount, description='شارژ همگانی'):
    amount = int(amount)
    if amount <= 0:
        raise ValueError('مبلغ باید بیشتر از صفر باشد.')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "Wallets" ("UserId","Balance","UpdatedAt") '
            'SELECT u."Id",0,now() FROM "Users" u '
            'ON CONFLICT ("UserId") DO NOTHING'
        )
        cur.execute(
            'UPDATE "Wallets" SET "Balance"="Balance"+%s,"UpdatedAt"=now() RETURNING "Id"',
            (amount,),
        )
        wallet_ids = [r[0] for r in cur.fetchall()]
        cur.executemany(
            'INSERT INTO "WalletTransactions" '
            '("WalletId","Amount","Kind","Description","IsPaid","CreatedAt") '
            'VALUES (%s,%s,\'charge\',%s,true,now())',
            [(wid, amount, f'[admin] {description}') for wid in wallet_ids],
        )
        conn.commit()
        return len(wallet_ids)


def get_order_admin(order_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT o."Id",o."TelegramId",o."TotalAmount",o."DiscountAmount",'
            'o."PaymentMethod",o."Status",o."CreatedAt",u."FirstName",'
            'COALESCE(u."TelegramUsername",\'\') FROM "Orders" o '
            'LEFT JOIN "Users" u ON u."Id"=o."UserId" WHERE o."Id"=%s',
            (int(order_id),),
        )
        return cur.fetchone()


def _parked_gateway_charge_for_order(user_id, order_id):
    """Unpaid/paid wallet row created when a Zarinpal link was detached or expired."""
    oid = int(order_id)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT t."Id",t."Amount",t."IsPaid",t."Authority" '
            'FROM "WalletTransactions" t '
            'JOIN "Wallets" w ON w."Id"=t."WalletId" '
            'WHERE w."UserId"=%s AND t."Kind"=\'charge\' '
            'AND t."Authority" IS NOT NULL AND t."Authority" NOT LIKE \'wcard_%%\' '
            'AND t."Description" IN (%s, %s) '
            'ORDER BY t."Id" DESC LIMIT 1',
            (
                int(user_id),
                f'پرداخت دیرهنگام سفارش #{oid}',
                f'لینک کنارگذاشته‌شده سفارش #{oid}',
            ),
        )
        return cur.fetchone()


def get_order_admin_detail(order_id):
    """Full admin inquiry card: user, gems UID, payment, attempts."""
    order_id = int(order_id)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT o."Id",o."UserId",o."TelegramId",o."TotalAmount",'
            'o."DiscountAmount",COALESCE(o."WalletPaid",0),o."PaymentMethod",'
            'o."Status",o."CreatedAt",o."PaymentAuthority",'
            'o."PaymentExpectedAmount",o."PaymentVerifiedAt",o."PaymentRefId",'
            'o."PaymentExpiresAt",u."FirstName",'
            'COALESCE(u."TelegramUsername",\'\'),u."LastName",'
            'COALESCE(w."Balance",0) '
            'FROM "Orders" o '
            'LEFT JOIN "Users" u ON u."Id"=o."UserId" '
            'LEFT JOIN "Wallets" w ON w."UserId"=o."UserId" '
            'WHERE o."Id"=%s',
            (order_id,),
        )
        row = cur.fetchone()
    if not row:
        return None
    gems = get_gem_infos_for_order(order_id)
    items = get_order_items(order_id)
    gift = get_gift_card_order(order_id)
    star = get_star_order(order_id)
    attempts = list_payment_attempts_for_order(order_id, 8)
    parked = None
    authority = str(row[9] or '').strip()
    if authority:
        parked = get_gateway_wallet_charge(authority)
    if not parked and row[1] is not None:
        parked_row = _parked_gateway_charge_for_order(row[1], order_id)
        if parked_row:
            parked = (
                parked_row[0], parked_row[1], parked_row[2],
                row[1], row[2],
            )
            if not authority:
                authority = str(parked_row[3] or '').strip()
    last_attempt_authority = ''
    last_attempt_amount = 0
    for _event, _att_status, amount, att_auth, _ref, _msg, _created in attempts:
        if str(att_auth or '').strip():
            last_attempt_authority = str(att_auth).strip()
            last_attempt_amount = int(amount or 0)
            break
    return {
        'id': row[0],
        'user_id': row[1],
        'telegram_id': row[2] or '',
        'total': int(row[3] or 0),
        'discount': int(row[4] or 0),
        'wallet_paid': int(row[5] or 0),
        'method': row[6] or '',
        'status': row[7] or '',
        'created_at': row[8],
        'authority': authority,
        'expected': int(row[10] or 0),
        'verified_at': row[11],
        'ref_id': row[12] or '',
        'expires_at': row[13],
        'first_name': row[14] or '',
        'username': row[15] or '',
        'last_name': row[16] or '',
        'wallet_balance': int(row[17] or 0),
        'items': items,
        'gems': gems,
        'gift': gift,
        'star': star,
        'attempts': attempts,
        'parked': parked,
        'last_attempt_authority': last_attempt_authority,
        'last_attempt_amount': last_attempt_amount,
    }


def resolve_late_zarinpal_recovery(order_id, authority=None):
    """Locate a captured-but-undelivered Zarinpal payment for a closed order."""
    detail = get_order_admin_detail(order_id)
    if not detail:
        return None, 'سفارش پیدا نشد.'
    status = str(detail['status'] or '').lower()
    if status in ('paid', 'delivered', 'completed', 'processing'):
        return None, 'این سفارش قبلاً پرداخت یا تحویل شده است.'
    if status not in ('canceled', 'cancelled'):
        return None, 'فقط سفارش لغو/منقضی‌شده قابل بازیابی کیف پول است.'
    auth = str(authority or detail['authority'] or '').strip()
    if not auth:
        auth = str(detail.get('last_attempt_authority') or '').strip()
    if not auth:
        return None, 'کد درگاه این سفارش پیدا نشد.'
    parked = get_gateway_wallet_charge(auth) or detail.get('parked')
    amount = 0
    if parked:
        amount = int(parked[1] or 0)
        already_paid = bool(parked[2])
        if already_paid:
            return {
                'already': True,
                'user_id': detail['user_id'],
                'telegram_id': detail['telegram_id'],
                'amount': amount,
                'authority': auth,
                'order_id': int(order_id),
            }, None
    if amount <= 0:
        amount = int(detail['expected'] or 0)
    if amount <= 0:
        amount = int(detail.get('last_attempt_amount') or 0)
    if amount <= 0:
        amount = max(0, int(detail['total'] or 0) - int(detail['discount'] or 0))
    if amount <= 0:
        return None, 'مبلغ درگاه برای این سفارش مشخص نیست.'
    if detail['user_id'] is None:
        return None, 'کاربر سفارش پیدا نشد.'
    return {
        'already': False,
        'user_id': int(detail['user_id']),
        'telegram_id': detail['telegram_id'],
        'amount': amount,
        'authority': auth,
        'order_id': int(order_id),
    }, None


def list_recent_orders_admin(limit=20):
    """آخرین سفارش‌ها با اطلاعات کاربر و آیدی بازی — همه وضعیت‌ها."""
    limit = max(1, min(int(limit), 30))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT o."Id",o."TelegramId",o."TotalAmount",o."Status",'
            'o."PaymentMethod",o."CreatedAt",u."FirstName",'
            'COALESCE(u."TelegramUsername",\'\'),'
            '(SELECT g."GameUID" FROM "GemOrderInfo" g '
            ' WHERE g."OrderId"=o."Id" AND COALESCE(g."GameUID",\'\')<>\'\' '
            ' LIMIT 1) '
            'FROM "Orders" o '
            'LEFT JOIN "Users" u ON u."Id"=o."UserId" '
            'ORDER BY o."Id" DESC LIMIT %s',
            (limit,),
        )
        return cur.fetchall()


def list_pending_receipts(limit=30):
    """فقط سفارش‌هایی که رسید تصویری pending دارند."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT o."Id",o."TelegramId",o."TotalAmount",o."CreatedAt",'
            'r."FileId",r."Id" '
            'FROM "Orders" o '
            'JOIN "PaymentReceipts" r ON r."OrderId"=o."Id" '
            'WHERE o."PaymentMethod"=\'card_transfer\' '
            'AND o."Status"=\'pending\' '
            'AND r."Status"=\'pending\' '
            'AND COALESCE(r."FileId",\'\')<>\'\' '
            'ORDER BY r."Id" DESC LIMIT %s',
            (int(limit),),
        )
        return cur.fetchall()


def list_pending_wallet_card_charges(limit=20):
    """فقط شارژهای کارت‌به‌کارت که رسید تصویری pending دارند."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT t."Id", t."Amount", t."Authority", w."UserId", '
            'u."TelegramId", u."FirstName", r."FileId" '
            'FROM "WalletTransactions" t '
            'JOIN "Wallets" w ON w."Id"=t."WalletId" '
            'LEFT JOIN "Users" u ON u."Id"=w."UserId" '
            'JOIN "PaymentReceipts" r ON r."WalletTransactionId"=t."Id" '
            'WHERE t."Kind"=\'charge\' AND t."IsPaid"=false '
            'AND t."Authority" LIKE %s '
            'AND r."Status"=\'pending\' '
            'AND COALESCE(r."FileId",\'\')<>\'\' '
            'ORDER BY t."Id" DESC LIMIT %s',
            ('wcard_%', int(limit)),
        )
        return cur.fetchall()


def save_payment_receipt(order_id=None, wallet_tx_id=None, telegram_id='', file_id='', text=''):
    if (order_id is None) == (wallet_tx_id is None):
        raise ValueError('رسید باید دقیقاً به یک سفارش یا تراکنش متصل باشد.')
    telegram_id = str(telegram_id or '').strip()
    file_id = str(file_id or '').strip()
    if not telegram_id or not file_id:
        raise ValueError('شناسه کاربر و عکس رسید الزامی است.')
    with get_conn() as conn, conn.cursor() as cur:
        if order_id is not None:
            cur.execute(
                'SELECT "Status","PaymentVerifiedAt","PaymentMethod","TelegramId",'
                'COALESCE("PaymentExpiresAt"<=now(),false) '
                'FROM "Orders" WHERE "Id"=%s FOR UPDATE',
                (int(order_id),),
            )
            order = cur.fetchone()
            if not order:
                raise ValueError('سفارش پیدا نشد.')
            if order[0] != 'pending' or order[1]:
                raise ValueError('سفارش دیگر در انتظار پرداخت نیست.')
            if order[2] != 'card_transfer':
                raise ValueError('روش پرداخت سفارش کارت‌به‌کارت نیست.')
            if str(order[3] or '') != telegram_id:
                raise ValueError('سفارش متعلق به این کاربر نیست.')
            if order[4]:
                raise ValueError('مهلت پرداخت سفارش تمام شده است.')
            cur.execute(
                'SELECT 1 FROM "PaymentReceipts" WHERE "OrderId"=%s '
                'AND "Status"=\'pending\' LIMIT 1',
                (int(order_id),),
            )
            if cur.fetchone():
                raise ValueError('برای این سفارش قبلاً رسید در انتظار بررسی ثبت شده است.')
        else:
            cur.execute(
                'SELECT t."IsPaid",t."Authority",u."TelegramId" '
                'FROM "WalletTransactions" t '
                'JOIN "Wallets" w ON w."Id"=t."WalletId" '
                'JOIN "Users" u ON u."Id"=w."UserId" '
                'WHERE t."Id"=%s AND t."Kind"=\'charge\' FOR UPDATE OF t',
                (int(wallet_tx_id),),
            )
            tx = cur.fetchone()
            if not tx:
                raise ValueError('تراکنش شارژ پیدا نشد.')
            if tx[0]:
                raise ValueError('این تراکنش قبلاً پرداخت شده است.')
            if not str(tx[1] or '').startswith('wcard_'):
                raise ValueError('تراکنش مربوط به کارت‌به‌کارت نیست.')
            if str(tx[2] or '') != telegram_id:
                raise ValueError('تراکنش متعلق به این کاربر نیست.')
            cur.execute(
                'SELECT 1 FROM "PaymentReceipts" WHERE "WalletTransactionId"=%s '
                'AND "Status"=\'pending\' LIMIT 1',
                (int(wallet_tx_id),),
            )
            if cur.fetchone():
                raise ValueError('برای این تراکنش قبلاً رسید در انتظار بررسی ثبت شده است.')
        cur.execute(
            'INSERT INTO "PaymentReceipts" '
            '("OrderId","WalletTransactionId","TelegramId","ReceiptType","FileId","Text") '
            'VALUES (%s,%s,%s,%s,%s,%s) RETURNING "Id"',
            (order_id, wallet_tx_id, telegram_id,
             'wallet' if wallet_tx_id else 'order', file_id, text or ''),
        )
        rid = cur.fetchone()[0]
        conn.commit()
        return rid


def log_payment_attempt(*, provider, event, status, amount=None, order_id=None,
                        wallet_tx_id=None, telegram_id='', authority='', ref_id='',
                        message=''):
    """ثبت best-effort رویداد مالی؛ خرابی لاگ نباید مسیر پرداخت را متوقف کند."""
    allowed_statuses = {'pending', 'success', 'failed', 'canceled', 'rejected'}
    status = str(status or '').strip().lower()
    if status not in allowed_statuses:
        status = 'failed'
    safe_amount = None
    if amount not in (None, ''):
        try:
            safe_amount = checked_amount(amount, label='مبلغ رویداد پرداخت')
        except ValueError:
            safe_amount = None
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'INSERT INTO "PaymentAttempts" '
                '("OrderId","WalletTransactionId","TelegramId","Provider","Event",'
                '"Status","Amount","Authority","RefId","Message","CreatedAt") '
                'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,now()) RETURNING "Id"',
                (
                    int(order_id) if order_id is not None else None,
                    int(wallet_tx_id) if wallet_tx_id is not None else None,
                    str(telegram_id or '')[:64],
                    str(provider or 'unknown')[:30],
                    str(event or 'unknown')[:40],
                    status,
                    safe_amount,
                    str(authority or '')[:100] or None,
                    str(ref_id or '')[:100] or None,
                    str(message or '')[:500],
                ),
            )
            attempt_id = cur.fetchone()[0]
            conn.commit()
            return attempt_id
    except Exception:
        _LOG.exception(
            "Could not persist payment attempt provider=%s event=%s order=%s wallet_tx=%s",
            provider,
            event,
            order_id,
            wallet_tx_id,
        )
        return None


def list_payment_attempts(status=None, limit=30):
    limit = max(1, min(int(limit), 100))
    where = ''
    args = []
    if status:
        where = 'WHERE "Status"=%s'
        args.append(str(status))
    args.append(limit)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","OrderId","WalletTransactionId","TelegramId","Provider",'
            '"Event","Status","Amount","Authority","RefId","Message","CreatedAt" '
            'FROM "PaymentAttempts" ' + where +
            ' ORDER BY "Id" DESC LIMIT %s',
            args,
        )
        return cur.fetchall()


def list_payment_attempts_for_order(order_id, limit=10):
    limit = max(1, min(int(limit), 20))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Event","Status","Amount","Authority","RefId","Message","CreatedAt" '
            'FROM "PaymentAttempts" WHERE "OrderId"=%s '
            'ORDER BY "Id" DESC LIMIT %s',
            (int(order_id), limit),
        )
        return cur.fetchall()


def payment_attempt_stats():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Status",COUNT(*) FROM "PaymentAttempts" '
            'WHERE "CreatedAt">=now()-interval \'30 days\' GROUP BY "Status"'
        )
        counts = {row[0]: int(row[1]) for row in cur.fetchall()}
        cur.execute(
            'SELECT COALESCE(SUM("Amount"),0) FROM "PaymentAttempts" '
            'WHERE "Status"=\'success\' AND "Event" IN '
            '(\'verified\',\'card_approved\',\'wallet_verified\',\'wallet_card_approved\') '
            'AND "CreatedAt">=now()-interval \'30 days\''
        )
        return counts, int(cur.fetchone()[0] or 0)


def log_admin_action(admin_telegram_id, action, target_type='', target_id='', details=''):
    """Best-effort audit trail; logging failure must never change the admin action."""
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'INSERT INTO "AdminAuditLogs" '
                '("AdminTelegramId","Action","TargetType","TargetId","Details","CreatedAt") '
                'VALUES (%s,%s,%s,%s,%s,now()) RETURNING "Id"',
                (
                    str(admin_telegram_id or '')[:64],
                    str(action or 'unknown')[:80],
                    str(target_type or '')[:40],
                    str(target_id or '')[:100],
                    str(details or '')[:500],
                ),
            )
            audit_id = cur.fetchone()[0]
            conn.commit()
            return audit_id
    except Exception:
        _LOG.exception(
            "Could not persist admin audit action=%s target_type=%s target_id=%s",
            action,
            target_type,
            target_id,
        )
        return None


def list_admin_actions(limit=30):
    limit = max(1, min(int(limit), 100))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","AdminTelegramId","Action","TargetType","TargetId",'
            '"Details","CreatedAt" FROM "AdminAuditLogs" '
            'ORDER BY "Id" DESC LIMIT %s',
            (limit,),
        )
        return cur.fetchall()


def claim_gem_submission(info_id):
    """Persist the attempt before network I/O so only one caller can submit it."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "GemOrderInfo" SET '
            '"G2BulkStatus"=\'SUBMITTING\',"G2BulkSubmittedAt"=now() '
            'WHERE "Id"=%s AND "G2BulkOrderId" IS NULL '
            'AND COALESCE("G2BulkStatus",\'\')=\'\' '
            'RETURNING "Id"',
            (int(info_id),),
        )
        claimed = bool(cur.fetchone())
        conn.commit()
        return claimed


def reconcile_completed_g2_order(provider_order_id, expected_player_id):
    """Safely attach a confirmed provider order to exactly one paid local order."""
    provider_order_id = str(provider_order_id or '').strip()
    expected_player_id = str(expected_player_id or '').strip()
    if not provider_order_id or not expected_player_id:
        return False, 'شناسه سفارش و Player ID الزامی است.'
    # If the provider id was persisted from the original create response, that
    # exact link is stronger than a paginated history lookup. Verify its live
    # status, then update only the one paid row carrying both ids.
    live = g2bulk.get_game_order_status(provider_order_id)
    if live.get('ok') and live.get('status') == 'COMPLETED':
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT g."Id",g."OrderId",o."Status" '
                'FROM "GemOrderInfo" g '
                'JOIN "Orders" o ON o."Id"=g."OrderId" '
                'WHERE g."G2BulkOrderId"=%s AND g."GameUID"=%s '
                'AND o."PaymentVerifiedAt" IS NOT NULL '
                'AND COALESCE(o."PaymentRefId",\'\')<>\'\' FOR UPDATE',
                (provider_order_id, expected_player_id),
            )
            linked = cur.fetchall()
            if len(linked) != 1:
                conn.rollback()
                return False, (
                    f'تعداد اتصال‌های دقیق محلی {len(linked)} است؛ '
                    'هیچ تغییری انجام نشد.'
                )
            info_id, order_id, order_status = linked[0]
            if order_status in ('delivered', 'completed'):
                conn.rollback()
                return True, (
                    f'سفارش داخلی #{order_id} قبلاً تحویل‌شده ثبت شده است.'
                )
            cur.execute(
                'UPDATE "GemOrderInfo" SET "G2BulkStatus"=\'COMPLETED\','
                '"PlayerName"=COALESCE(NULLIF(%s,\'\'),"PlayerName") '
                'WHERE "Id"=%s',
                (live.get('player_name') or '', info_id),
            )
            cur.execute(
                'UPDATE "Orders" SET "Status"=\'delivered\' WHERE "Id"=%s',
                (order_id,),
            )
            conn.commit()
            return True, (
                f'سفارش داخلی #{order_id} به G2Bulk #{provider_order_id} '
                'متصل و تحویل‌شده ثبت شد.'
            )
    if live.get('ok'):
        return False, f'وضعیت G2Bulk هنوز {live.get("status") or "نامشخص"} است.'

    # Legacy rows without a persisted provider id need the stricter history +
    # player-id match before they may be linked.
    details = g2bulk.get_game_order_details(provider_order_id)
    if not details.get('ok'):
        return False, (
            live.get('error') or details.get('error') or
            'استعلام G2Bulk ناموفق بود.'
        )
    if details.get('status') != 'COMPLETED':
        return False, f'وضعیت G2Bulk هنوز {details.get("status") or "نامشخص"} است.'
    provider_player_id = str(details.get('player_id') or '').strip()
    if provider_player_id != expected_player_id:
        return False, 'Player ID سفارش G2Bulk با مقدار مورد انتظار تطابق ندارد.'

    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT g."Id",g."OrderId",g."G2BulkOrderId",o."Status" '
            'FROM "GemOrderInfo" g '
            'JOIN "Orders" o ON o."Id"=g."OrderId" '
            'WHERE (g."G2BulkOrderId"=%s OR (g."G2BulkOrderId" IS NULL '
            'AND g."GameUID"=%s AND COALESCE(g."G2BulkStatus",\'\') '
            'IN (\'FAILED\',\'SUBMITTING\',\'SUBMIT_UNKNOWN\',\'PENDING\','
            '\'PROCESSING\',\'\'))) '
            'AND o."PaymentVerifiedAt" IS NOT NULL '
            'AND COALESCE(o."PaymentRefId",\'\')<>\'\' '
            'ORDER BY (g."G2BulkOrderId"=%s) DESC,g."Id" DESC FOR UPDATE',
            (provider_order_id, expected_player_id, provider_order_id),
        )
        candidates = cur.fetchall()
        exact = [row for row in candidates if str(row[2] or '') == provider_order_id]
        selected = exact or candidates
        if len(selected) != 1:
            conn.rollback()
            return False, (
                f'تعداد رکوردهای محلی منطبق {len(selected)} است؛ '
                'برای جلوگیری از اتصال اشتباه هیچ تغییری انجام نشد.'
            )
        info_id, order_id, _old_provider_id, order_status = selected[0]
        if order_status in ('delivered', 'completed'):
            conn.rollback()
            return True, f'سفارش داخلی #{order_id} قبلاً تحویل‌شده ثبت شده است.'
        cur.execute(
            'UPDATE "GemOrderInfo" SET "G2BulkOrderId"=%s,'
            '"G2BulkStatus"=\'COMPLETED\',"PlayerName"=COALESCE(NULLIF(%s,\'\'),'
            '"PlayerName") WHERE "Id"=%s',
            (provider_order_id, details.get('player_name') or '', info_id),
        )
        cur.execute(
            'UPDATE "Orders" SET "Status"=\'delivered\' WHERE "Id"=%s',
            (order_id,),
        )
        conn.commit()
        return True, (
            f'سفارش داخلی #{order_id} به G2Bulk #{provider_order_id} '
            'متصل و تحویل‌شده ثبت شد.'
        )


def financial_health_snapshot():
    """Small operational snapshot for spotting stuck or inconsistent money flows."""
    queries = {
        'pending_orders': (
            'SELECT COUNT(*) FROM "Orders" WHERE "Status"=\'pending\''
        ),
        'expired_pending_orders': (
            'SELECT COUNT(*) FROM "Orders" WHERE "Status"=\'pending\' '
            'AND "PaymentExpiresAt" IS NOT NULL AND "PaymentExpiresAt"<now()'
        ),
        'processing_orders': (
            'SELECT COUNT(*) FROM "Orders" WHERE "Status"=\'processing\''
        ),
        'verified_pending_orders': (
            'SELECT COUNT(*) FROM "Orders" WHERE "Status"=\'pending\' '
            'AND "PaymentVerifiedAt" IS NOT NULL'
        ),
        'pending_receipts': (
            'SELECT ('
            ' SELECT COUNT(*) FROM "Orders" o '
            ' JOIN "PaymentReceipts" r ON r."OrderId"=o."Id" '
            ' WHERE o."PaymentMethod"=\'card_transfer\' AND o."Status"=\'pending\' '
            ' AND r."Status"=\'pending\' AND COALESCE(r."FileId",\'\')<>\'\''
            ')+('
            ' SELECT COUNT(*) FROM "WalletTransactions" t '
            ' JOIN "PaymentReceipts" r ON r."WalletTransactionId"=t."Id" '
            ' WHERE t."Kind"=\'charge\' AND COALESCE(t."IsPaid",false)=false '
            ' AND t."Authority" LIKE \'wcard_%%\' '
            ' AND r."Status"=\'pending\' AND COALESCE(r."FileId",\'\')<>\'\''
            ')'
        ),
        'unpaid_wallet_charges': (
            'SELECT COUNT(*) FROM "WalletTransactions" '
            'WHERE "Kind"=\'charge\' AND COALESCE("IsPaid",FALSE)=FALSE'
        ),
        'failed_payments_24h': (
            'SELECT COUNT(*) FROM "PaymentAttempts" WHERE "Status"=\'failed\' '
            'AND "CreatedAt">=now()-interval \'24 hours\''
        ),
        'wallet_mismatches': (
            'SELECT COUNT(*) FROM "Wallets" w WHERE w."Balance" <> COALESCE(('
            'SELECT SUM(CASE WHEN t."Kind"=\'charge\' THEN t."Amount" '
            'WHEN t."Kind"=\'spend\' THEN -t."Amount" ELSE 0 END) '
            'FROM "WalletTransactions" t WHERE t."WalletId"=w."Id" '
            'AND COALESCE(t."IsPaid",false)=true),0)'
        ),
    }
    result = {}
    with get_conn() as conn, conn.cursor() as cur:
        for key, sql in queries.items():
            cur.execute(sql)
            result[key] = int(cur.fetchone()[0] or 0)
    return result


def get_payment_receipt(order_id=None, wallet_tx_id=None, pending_only=True):
    """آخرین رسید ثبت‌شده برای سفارش یا شارژ کیف پول."""
    field = '"OrderId"' if order_id is not None else '"WalletTransactionId"'
    value = order_id if order_id is not None else wallet_tx_id
    if value is None:
        return None
    with get_conn() as conn, conn.cursor() as cur:
        pending_clause = ' AND "Status"=\'pending\'' if pending_only else ''
        cur.execute(
            f'SELECT "Id","TelegramId","FileId","Text","Status","CreatedAt" '
            f'FROM "PaymentReceipts" WHERE {field}=%s'
            f'{pending_clause} '
            f'AND COALESCE("FileId",\'\')<>\'\' '
            f'ORDER BY "Id" DESC LIMIT 1',
            (value,),
        )
        row = cur.fetchone()
        if row or pending_only:
            return row
        cur.execute(
            f'SELECT "Id","TelegramId","FileId","Text","Status","CreatedAt" '
            f'FROM "PaymentReceipts" WHERE {field}=%s '
            f'ORDER BY "Id" DESC LIMIT 1',
            (value,),
        )
        return cur.fetchone()


def mark_receipt_reviewed(order_id=None, wallet_tx_id=None, status='approved'):
    field = '"OrderId"' if order_id is not None else '"WalletTransactionId"'
    value = order_id if order_id is not None else wallet_tx_id
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f'UPDATE "PaymentReceipts" SET "Status"=%s,"ReviewedAt"=now() '
            f'WHERE {field}=%s AND "Status"=\'pending\'',
            (status, value),
        )
        conn.commit()


def get_gem_admin(pk):
    """دریافت بسته جم برای پنل ادمین — حتی اگر IsActive=false باشد."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f'SELECT {_GEM_COLS}, "IsActive" FROM "GemPackages" WHERE "Id"=%s',
            (int(pk),),
        )
        return cur.fetchone()


def admin_stats_full():
    stats = get_admin_stats()
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT COUNT(DISTINCT "UserId") FROM "Orders" '
            'WHERE "Status" IN (\'paid\',\'processing\',\'delivered\',\'completed\')'
        )
        stats['buyers'] = cur.fetchone()[0]
        cur.execute(
            'SELECT COUNT(*),COALESCE(SUM("TotalAmount"-"DiscountAmount"),0) '
            'FROM "Orders" WHERE "Status" IN (\'paid\',\'processing\',\'delivered\',\'completed\')'
        )
        stats['sales_count'], sales_sum = cur.fetchone()
        stats['sales_sum'] = int(sales_sum or 0)
    return stats


def admin_operations_snapshot(low_stock_threshold=5):
    """خلاصه عملیاتی امروز و هشدارهایی که نیاز به اقدام مدیر دارند."""
    threshold = max(0, min(int(low_stock_threshold), 10_000))
    successful = "('paid','processing','delivered','completed')"
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT '
            '(SELECT COUNT(*) FROM "Users" WHERE "DateJoined">=CURRENT_DATE),'
            '(SELECT COUNT(*) FROM "Orders" WHERE "CreatedAt">=CURRENT_DATE),'
            f'(SELECT COUNT(*) FROM "Orders" WHERE "CreatedAt">=CURRENT_DATE '
            f' AND "Status" IN {successful}),'
            f'(SELECT COALESCE(SUM("TotalAmount"-"DiscountAmount"),0) FROM "Orders" '
            f' WHERE "CreatedAt">=CURRENT_DATE AND "Status" IN {successful}),'
            '(SELECT COUNT(*) FROM "Orders" o '
            ' JOIN "PaymentReceipts" r ON r."OrderId"=o."Id" '
            ' WHERE o."PaymentMethod"=\'card_transfer\' AND o."Status"=\'pending\' '
            ' AND r."Status"=\'pending\' AND COALESCE(r."FileId",\'\')<>\'\')'
            '+(SELECT COUNT(*) FROM "WalletTransactions" t '
            ' JOIN "PaymentReceipts" r ON r."WalletTransactionId"=t."Id" '
            ' WHERE t."Kind"=\'charge\' AND COALESCE(t."IsPaid",false)=false '
            ' AND t."Authority" LIKE \'wcard_%%\' '
            ' AND r."Status"=\'pending\' AND COALESCE(r."FileId",\'\')<>\'\'),'
            '(SELECT COUNT(*) FROM "Orders" o WHERE o."Status"=\'processing\' '
            ' AND o."PaymentVerifiedAt" IS NOT NULL '
            ' AND o."PaymentVerifiedAt"<now()-interval \'15 minutes\' '
            ' AND NOT EXISTS ('
            '   SELECT 1 FROM "WalletTransactions" wt '
            '   JOIN "Wallets" wa ON wa."Id"=wt."WalletId" '
            '   WHERE wa."UserId"=o."UserId" AND wt."Kind"=\'charge\' '
            '     AND (wt."Description"=(\'برگشت تحویل ناموفق سفارش #\' || o."Id") '
            '          OR wt."Description"=(\'لغو توسط ادمین سفارش #\' || o."Id"))'
            ' )),'
            '(SELECT COUNT(*) FROM "PaymentAttempts" WHERE "Status"=\'failed\' '
            ' AND "CreatedAt">=now()-interval \'24 hours\'),'
            '(SELECT COUNT(*) FROM "SupportTickets" WHERE "Status"=\'open\'),'
            '(SELECT COUNT(*) FROM "GemPackages" WHERE "IsActive"=true '
            ' AND COALESCE("AutoDeliver",false)=false AND "Stock"<=%s),'
            '(SELECT COUNT(*) FROM "StoreProducts" WHERE "IsActive"=true '
            ' AND "Stock"<=%s),'
            '(SELECT COUNT(DISTINCT o."Id") FROM "Orders" o '
            ' JOIN "WalletTransactions" wt ON wt."Kind"=\'charge\' '
            ' JOIN "Wallets" wa ON wa."Id"=wt."WalletId" AND wa."UserId"=o."UserId" '
            ' WHERE (wt."Description"=(\'برگشت تحویل ناموفق سفارش #\' || o."Id") '
            '     OR wt."Description"=(\'لغو توسط ادمین سفارش #\' || o."Id")) '
            ' AND wt."CreatedAt">=now()-interval \'7 days\')',
            (threshold, threshold),
        )
        row = cur.fetchone()
    keys = (
        'new_users_today', 'orders_today', 'sales_today_count',
        'sales_today_amount', 'pending_receipts', 'stuck_processing',
        'failed_payments_24h', 'open_tickets', 'low_gem_stock',
        'low_store_stock', 'wallet_refunds_7d',
    )
    # Older test doubles and databases mid-rolling-upgrade may not yet
    # expose the final wallet-refund metric. Keep the operational panel
    # available and default only that additive metric to zero.
    if len(row) == len(keys) - 1:
        row = tuple(row) + (0,)
    result = dict(zip(keys, row, strict=True))
    for key in keys:
        result[key] = int(result[key] or 0)
    result['low_stock_threshold'] = threshold
    result.setdefault('wallet_refunds_unseen', 0)
    try:
        result['manual_stars'] = count_pending_manual_star_orders()
    except Exception:
        result['manual_stars'] = 0
    return result


def ops_action_total(ops, extra=0):
    """فقط چیزهایی که مدیر باید الان رسیدگی کند؛ لاگ خطای درگاه داخلش نیست."""
    ops = ops or {}
    return (
        int(ops.get('pending_receipts') or 0)
        + int(ops.get('stuck_processing') or 0)
        + int(ops.get('open_tickets') or 0)
        + int(ops.get('low_gem_stock') or 0)
        + int(ops.get('low_store_stock') or 0)
        + int(ops.get('wallet_refunds_unseen') or 0)
        + int(ops.get('manual_stars') or 0)
        + int(extra or 0)
    )



def list_wallet_refunded_orders(limit=20):
    """سفارش‌هایی که مبلغشان به کیف پول برگشته (G2B fail یا لغو ادمین).

    خروجی هر ردیف:
      id, telegram_id, total_amount, status, payment_method,
      refunded_amount, refund_kind, refunded_at, g2_statuses
    """
    limit = max(1, min(int(limit), 50))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            '''SELECT o."Id", o."TelegramId", o."TotalAmount", o."Status",
                      o."PaymentMethod",
                      SUM(wt."Amount") AS refunded_amount,
                      CASE
                        WHEN bool_or(wt."Description" LIKE 'لغو توسط ادمین%%')
                          THEN 'admin'
                        ELSE 'g2b'
                      END AS refund_kind,
                      MAX(wt."CreatedAt") AS refunded_at,
                      COALESCE(
                        string_agg(DISTINCT COALESCE(g."G2BulkStatus", '-'), ','),
                        '-'
                      ) AS g2_statuses
               FROM "Orders" o
               JOIN "Wallets" wa ON wa."UserId"=o."UserId"
               JOIN "WalletTransactions" wt ON wt."WalletId"=wa."Id"
                 AND wt."Kind"='charge'
                 AND (wt."Description"=('برگشت تحویل ناموفق سفارش #' || o."Id")
                      OR wt."Description"=('لغو توسط ادمین سفارش #' || o."Id"))
               LEFT JOIN "GemOrderInfo" g ON g."OrderId"=o."Id"
               GROUP BY o."Id"
               ORDER BY MAX(wt."CreatedAt") DESC
               LIMIT %s''',
            (limit,),
        )
        return cur.fetchall()


def count_wallet_refunded_orders(days=7):
    days = max(1, min(int(days), 90))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            '''SELECT COUNT(DISTINCT o."Id")
               FROM "Orders" o
               JOIN "Wallets" wa ON wa."UserId"=o."UserId"
               JOIN "WalletTransactions" wt ON wt."WalletId"=wa."Id"
                 AND wt."Kind"='charge'
                 AND (wt."Description"=('برگشت تحویل ناموفق سفارش #' || o."Id")
                      OR wt."Description"=('لغو توسط ادمین سفارش #' || o."Id"))
                 AND wt."CreatedAt">=now()-(%s * interval '1 day')''',
            (days,),
        )
        return int(cur.fetchone()[0] or 0)


def count_unseen_wallet_refunds(days=7):
    """برگشت‌هایی که بعد از آخرین بازدید مدیر آمده‌اند."""
    days = max(1, min(int(days), 90))
    last_seen = str(get_setting('wallet_refunds_last_seen', '') or '').strip()
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                '''SELECT COUNT(DISTINCT o."Id")
                   FROM "Orders" o
                   JOIN "Wallets" wa ON wa."UserId"=o."UserId"
                   JOIN "WalletTransactions" wt ON wt."WalletId"=wa."Id"
                     AND wt."Kind"='charge'
                     AND (wt."Description"=('برگشت تحویل ناموفق سفارش #' || o."Id")
                          OR wt."Description"=('لغو توسط ادمین سفارش #' || o."Id"))
                     AND wt."CreatedAt">=now()-(%s * interval '1 day')
                     AND (%s OR wt."CreatedAt" > %s::timestamptz)''',
                (days, not last_seen, last_seen or '1970-01-01T00:00:00+00:00'),
            )
            return int(cur.fetchone()[0] or 0)
    except Exception:
        _LOG.exception('unseen wallet refund count failed')
        return 0


def mark_wallet_refunds_seen():
    from datetime import datetime, timezone
    set_setting(
        'wallet_refunds_last_seen',
        datetime.now(timezone.utc).isoformat(),
    )


def list_stuck_processing_orders(limit=30, older_minutes=15):
    """سفارش پرداخت‌شده‌ای که بیش از حد در processing مانده است.

    سفارش‌هایی که پولشان به کیف پول برگشته (لغو/ریفاند) اینجا نمی‌آیند.
    """
    limit = max(1, min(int(limit), 100))
    older_minutes = max(5, min(int(older_minutes), 24 * 60))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT o."Id",o."TelegramId",o."TotalAmount",o."PaymentMethod",'
            'o."PaymentVerifiedAt",'
            'COALESCE(string_agg(DISTINCT COALESCE(g."G2BulkStatus",\'-\'),\',\'),\'-\') '
            'FROM "Orders" o '
            'LEFT JOIN "GemOrderInfo" g ON g."OrderId"=o."Id" '
            'WHERE o."Status"=\'processing\' AND o."PaymentVerifiedAt" IS NOT NULL '
            'AND o."PaymentVerifiedAt"<now()-(%s * interval \'1 minute\') '
            'AND NOT EXISTS ('
            '  SELECT 1 FROM "WalletTransactions" wt '
            '  JOIN "Wallets" wa ON wa."Id"=wt."WalletId" '
            '  WHERE wa."UserId"=o."UserId" AND wt."Kind"=\'charge\' '
            '    AND (wt."Description"=(\'برگشت تحویل ناموفق سفارش #\' || o."Id") '
            '         OR wt."Description"=(\'لغو توسط ادمین سفارش #\' || o."Id"))'
            ') '
            'GROUP BY o."Id" ORDER BY o."PaymentVerifiedAt" LIMIT %s',
            (older_minutes, limit),
        )
        return cur.fetchall()


def close_orders_already_refunded(limit=50):
    """اگر پول برگشته ولی وضعیت هنوز paid/processing است، سفارش را لغو کن.

    خروجی: تعداد سفارش‌هایی که وضعیت‌شان اصلاح شد.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            '''UPDATE "Orders" o
               SET "Status"='cancelled',"WalletPaid"=0,
                   "PaymentAuthority"=NULL,"PaymentExpectedAmount"=NULL
               WHERE o."Id" IN (
                 SELECT o2."Id" FROM "Orders" o2
                 WHERE o2."Status" IN ('paid','processing')
                   AND EXISTS (
                     SELECT 1 FROM "WalletTransactions" wt
                     JOIN "Wallets" wa ON wa."Id"=wt."WalletId"
                     WHERE wa."UserId"=o2."UserId" AND wt."Kind"='charge'
                       AND (wt."Description"=('برگشت تحویل ناموفق سفارش #' || o2."Id")
                            OR wt."Description"=('لغو توسط ادمین سفارش #' || o2."Id"))
                   )
                 ORDER BY o2."Id"
                 LIMIT %s
               )
               RETURNING o."Id"''',
            (max(1, min(int(limit), 200)),),
        )
        rows = cur.fetchall()
        conn.commit()
        return [int(r[0]) for r in rows]


def list_low_stock_items(threshold=5, limit=50):
    """موجودی‌های کمِ قابل اقدام؛ بسته‌های خودکار از موجودی G2 جدا هستند."""
    threshold = max(0, min(int(threshold), 10_000))
    limit = max(1, min(int(limit), 100))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT \'gem\',"Id","Title","Stock" FROM "GemPackages" '
            'WHERE "IsActive"=true AND COALESCE("AutoDeliver",false)=false '
            'AND "Stock"<=%s ORDER BY "Stock","Id" LIMIT %s',
            (threshold, limit),
        )
        rows = list(cur.fetchall())
        remaining = max(0, limit - len(rows))
        if remaining:
            cur.execute(
                'SELECT \'product\',"Id","Title","Stock" FROM "StoreProducts" '
                'WHERE "IsActive"=true AND "Stock"<=%s '
                'ORDER BY "Stock","Id" LIMIT %s',
                (threshold, remaining),
            )
            rows.extend(cur.fetchall())
        return rows


def list_sense_packages(platform=None, active_only=False):
    where, args = [], []
    if platform:
        where.append('"Platform"=%s')
        args.append(platform)
    if active_only:
        where.append('"IsActive"=true')
    clause = (' WHERE ' + ' AND '.join(where)) if where else ''
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","Title","Platform","Price","Description","IsActive" '
            'FROM "SensePackages"' + clause + ' ORDER BY "Platform","SortOrder","Id"',
            args,
        )
        return cur.fetchall()


def get_sense_package(package_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","Title","Platform","Price","Description","IsActive" '
            'FROM "SensePackages" WHERE "Id"=%s', (int(package_id),)
        )
        return cur.fetchone()


def add_sense_package(title, platform, price, description=''):
    price = checked_amount(price, label='قیمت بسته')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "SensePackages" '
            '("Title","Platform","Price","Description","SortOrder") '
            'VALUES (%s,%s,%s,%s,(SELECT COALESCE(MAX("SortOrder"),0)+10 '
            'FROM "SensePackages" WHERE "Platform"=%s)) RETURNING "Id"',
            (title, platform, price, description or '', platform),
        )
        value = cur.fetchone()[0]
        conn.commit()
        return value


def update_sense_package(package_id, field, value):
    allowed = {'Title', 'Platform', 'Price', 'Description', 'IsActive', 'SortOrder'}
    if field not in allowed:
        raise ValueError('فیلد نامعتبر')
    if field == 'Price':
        value = checked_amount(value, label='قیمت بسته')
    elif field == 'SortOrder':
        value = max(0, int(value))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(f'UPDATE "SensePackages" SET "{field}"=%s WHERE "Id"=%s',
                    (value, int(package_id)))
        conn.commit()


def add_gem_package(title, amount, price, stock=9999):
    amount = checked_amount(amount, maximum=1_000_000, label='مقدار جم')
    price = checked_amount(price, label='قیمت بسته')
    stock = int(stock)
    if stock < 0:
        raise ValueError('موجودی نمی‌تواند منفی باشد')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "GemPackages" '
            '("Title","Amount","BonusAmount","Price","PlanType","PurchaseType",'
            '"AutoDeliver","G2BulkCatalogueName","Stock","IsAvailable","IsActive","SortOrder") '
            'VALUES (%s,%s,0,%s,\'once\',\'by_id\',true,%s,%s,true,true,'
            '(SELECT COALESCE(MAX("SortOrder"),0)+10 FROM "GemPackages")) RETURNING "Id"',
            (title, amount, price, str(amount), stock),
        )
        value = cur.fetchone()[0]
        conn.commit()
        return value


def update_gem_package(package_id, field, value):
    allowed = {'Title', 'Amount', 'Price', 'Stock', 'IsAvailable', 'IsActive',
               'G2BulkCatalogueName', 'AutoDeliver', 'SortOrder'}
    if field not in allowed:
        raise ValueError('فیلد نامعتبر')
    if field == 'Amount':
        value = checked_amount(value, maximum=1_000_000, label='مقدار جم')
    elif field == 'Price':
        value = checked_amount(value, label='قیمت بسته')
    elif field == 'Stock':
        value = int(value)
        if value < 0:
            raise ValueError('موجودی نمی‌تواند منفی باشد')
    elif field == 'SortOrder':
        value = max(0, int(value))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(f'UPDATE "GemPackages" SET "{field}"=%s WHERE "Id"=%s',
                    (value, int(package_id)))
        conn.commit()


def admin_list_gems():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f'SELECT {_GEM_COLS}, "IsActive" FROM "GemPackages" '
            'WHERE "PurchaseType"=\'by_id\' ORDER BY "SortOrder","Id"'
        )
        return cur.fetchall()


def simple_list(table, columns):
    allowed = {
        'SupportDepartments', 'ProductCategories', 'StoreProducts', 'PromoCodes'
    }
    if table not in allowed:
        raise ValueError('جدول نامعتبر')
    cols = ','.join(f'"{c}"' for c in columns)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(f'SELECT {cols} FROM "{table}" ORDER BY "Id" DESC LIMIT 100')
        return cur.fetchall()


def add_department(title):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('INSERT INTO "SupportDepartments" ("Title") VALUES (%s) RETURNING "Id"',
                    (title,))
        value = cur.fetchone()[0]
        conn.commit()
        return value


def add_category(title):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('INSERT INTO "ProductCategories" ("Title") VALUES (%s) RETURNING "Id"',
                    (title,))
        value = cur.fetchone()[0]
        conn.commit()
        return value


def add_store_product(title, price, stock=0, category_id=None, description=''):
    price = checked_amount(price, label='قیمت محصول')
    stock = int(stock)
    if stock < 0:
        raise ValueError('موجودی نمی‌تواند منفی باشد')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "StoreProducts" '
            '("Title","Price","Stock","CategoryId","Description") VALUES (%s,%s,%s,%s,%s) '
            'RETURNING "Id"',
            (title, price, stock, category_id, description or ''),
        )
        value = cur.fetchone()[0]
        conn.commit()
        return value


def get_store_product(product_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","Title","Price","Stock","Description","IsActive","CategoryId" '
            'FROM "StoreProducts" WHERE "Id"=%s',
            (int(product_id),),
        )
        return cur.fetchone()


def update_store_product(product_id, field, value):
    allowed = {'Title', 'Price', 'Stock', 'Description', 'IsActive', 'CategoryId'}
    if field not in allowed:
        raise ValueError('فیلد نامعتبر')
    if field == 'Price':
        value = checked_amount(value, label='قیمت محصول')
    elif field == 'Stock':
        value = int(value)
        if value < 0:
            raise ValueError('موجودی نمی‌تواند منفی باشد')
    elif field == 'IsActive':
        value = bool(value)
    elif field == 'CategoryId':
        value = None if value in (None, '', '0', '-') else int(value)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f'UPDATE "StoreProducts" SET "{field}"=%s WHERE "Id"=%s',
            (value, int(product_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def get_promo_code(promo_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","Code","CodeType","Value","MaxUses","UsedCount","IsActive" '
            'FROM "PromoCodes" WHERE "Id"=%s',
            (int(promo_id),),
        )
        return cur.fetchone()


def update_promo_code(promo_id, field, value):
    allowed = {'IsActive', 'MaxUses', 'Value'}
    if field not in allowed:
        raise ValueError('فیلد نامعتبر')
    if field == 'IsActive':
        value = bool(value)
    elif field == 'MaxUses':
        value = checked_amount(value, maximum=1_000_000, label='تعداد استفاده')
    elif field == 'Value':
        value = int(value)
        if value < 0:
            raise ValueError('مقدار نامعتبر است')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f'UPDATE "PromoCodes" SET "{field}"=%s WHERE "Id"=%s',
            (value, int(promo_id)),
        )
        conn.commit()
        return cur.rowcount > 0


def add_promo_code(code, code_type, value, max_uses=1):
    code_type = str(code_type or '').strip().lower()
    max_uses = checked_amount(max_uses, maximum=1_000_000, label='تعداد استفاده')
    if code_type == 'discount':
        value = checked_amount(value, maximum=99, label='درصد تخفیف')
    elif code_type == 'gift':
        value = checked_amount(value, label='مبلغ هدیه')
    else:
        raise ValueError('نوع کد معتبر نیست')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "PromoCodes" ("Code","CodeType","Value","MaxUses") '
            'VALUES (%s,%s,%s,%s) RETURNING "Id"',
            (code.strip().upper(), code_type, value, max_uses),
        )
        result = cur.fetchone()[0]
        conn.commit()
        return result


def order_discount_info(order_id):
    """(discount_amount, wallet_paid, has_authority, status) برای سفارش."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT COALESCE("DiscountAmount",0), COALESCE("WalletPaid",0), '
            'COALESCE("PaymentAuthority",\'\'), COALESCE("Status",\'\') '
            'FROM "Orders" WHERE "Id"=%s',
            (int(order_id),),
        )
        row = cur.fetchone()
        if not row:
            return 0, 0, False, ''
        return int(row[0] or 0), int(row[1] or 0), bool(str(row[2] or '').strip()), str(row[3] or '')


def apply_discount_code_to_order(order_id, code_raw, *, user_db_id, telegram_id):
    """اعتبارسنجی و اعمال اتمی کد تخفیف روی سفارش در انتظار پرداخت.

    خروجی: (ok, info_dict_or_none, error_message_or_none)
    """
    code = str(code_raw or '').strip().upper()
    if not code or len(code) > 80:
        return False, None, 'کد تخفیف معتبر نیست.'
    tg_str = str(telegram_id or '').strip()
    try:
        with get_conn() as conn, conn.cursor() as cur:
            row, _net, _payable = _locked_order_financials(cur, order_id)
            if not valid_owner(
                row[1], row[2], user_db_id=user_db_id, telegram_id=telegram_id
            ):
                return False, None, 'این سفارش متعلق به شما نیست.'
            if row[6] != 'pending' or row[10]:
                return False, None, 'این سفارش دیگر قابل ویرایش نیست.'
            if row[11]:
                return False, None, 'مهلت پرداخت این سفارش تمام شده است.'
            if row[8]:
                return False, None, 'برای این سفارش لینک درگاه ساخته شده است؛ ابتدا سفارش جدید ثبت کن.'
            if int(row[5] or 0) > 0:
                return False, None, 'بخشی از این سفارش از کیف پول پرداخت شده؛ کد تخفیف قبل از پرداخت وارد می‌شود.'
            if int(row[4] or 0) > 0:
                return False, None, 'برای این سفارش قبلاً تخفیف اعمال شده است.'

            total = int(row[3])
            cur.execute(
                'SELECT "Id","Code","CodeType","Value","MaxUses","UsedCount",'
                '"IsActive",COALESCE("MaxUsesPerUser",0),'
                'COALESCE("ExpiresAt"<=now(),false) '
                'FROM "PromoCodes" WHERE UPPER("Code")=%s FOR UPDATE',
                (code,),
            )
            promo = cur.fetchone()
            if not promo or not promo[6] or str(promo[2] or '').lower() != 'discount':
                return False, None, 'کد تخفیف معتبر یا فعال نیست.'
            if promo[8]:
                return False, None, 'این کد تخفیف منقضی شده است.'
            promo_id = int(promo[0])
            promo_code = str(promo[1])
            percent = int(promo[3] or 0)
            max_uses = int(promo[4] or 0)
            max_per_user = int(promo[7] or 0)
            if percent <= 0 or percent >= 100:
                return False, None, 'درصد این کد تخفیف معتبر نیست.'

            if max_uses > 0:
                cur.execute(
                    'SELECT COUNT(*) FROM "PromoCodeUsages" u '
                    'JOIN "Orders" o ON o."Id"=u."OrderId" '
                    'WHERE u."PromoCodeId"=%s AND o."Status" NOT IN (\'canceled\',\'expired\')',
                    (promo_id,),
                )
                global_used = int(cur.fetchone()[0] or 0)
                if global_used >= max_uses:
                    return False, None, 'ظرفیت استفاده از این کد تخفیف تکمیل شده است.'

            user_used = 0
            if max_per_user > 0:
                cur.execute(
                    'SELECT COUNT(*) FROM "PromoCodeUsages" u '
                    'JOIN "Orders" o ON o."Id"=u."OrderId" '
                    'WHERE u."PromoCodeId"=%s '
                    'AND (u."UserId"=%s OR (u."TelegramId"<>\'\' AND u."TelegramId"=%s)) '
                    'AND o."Status" NOT IN (\'canceled\',\'expired\')',
                    (promo_id, int(user_db_id), tg_str),
                )
                user_used = int(cur.fetchone()[0] or 0)
                if user_used >= max_per_user:
                    return False, None, (
                        f'سقف استفاده از این کد ({max_per_user} سفارش برای هر کاربر) تکمیل شده است.'
                    )

            discount = int(total * percent // 100)
            if discount <= 0 or discount >= total:
                return False, None, 'تخفیف برای این مبلغ قابل اعمال نیست.'

            cur.execute(
                'UPDATE "Orders" SET "DiscountAmount"=%s WHERE "Id"=%s',
                (discount, int(order_id)),
            )
            cur.execute(
                'INSERT INTO "PromoCodeUsages" '
                '("PromoCodeId","OrderId","UserId","TelegramId","DiscountAmount") '
                'VALUES (%s,%s,%s,%s,%s)',
                (promo_id, int(order_id), int(user_db_id), tg_str, discount),
            )
            cur.execute(
                'UPDATE "PromoCodes" SET "UsedCount"="UsedCount"+1 WHERE "Id"=%s',
                (promo_id,),
            )
            conn.commit()
            remaining_uses = max(0, max_per_user - (user_used + 1)) if max_per_user > 0 else None
            return True, {
                'code': promo_code,
                'percent': percent,
                'discount': discount,
                'total': total,
                'net_total': total - discount,
                'remaining_uses': remaining_uses,
                'max_per_user': max_per_user,
            }, None
    except ValueError as e:
        return False, None, str(e)


def delete_simple_record(table, record_id):
    allowed = {'SupportDepartments', 'ProductCategories', 'StoreProducts', 'PromoCodes'}
    if table not in allowed:
        raise ValueError('جدول نامعتبر')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(f'DELETE FROM "{table}" WHERE "Id"=%s', (int(record_id),))
        conn.commit()
        return cur.rowcount > 0


def disable_levelup_by_id_packages():
    """لول‌آپ با ایدی را از فهرست فروش ربات برمی‌دارد."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "GemPackages" SET "IsAvailable"=false, "IsActive"=false '
            'WHERE "PurchaseType"=\'by_id\' '
            'AND ("PlanType"=\'levelup\' '
            ' OR COALESCE("G2BulkCatalogueName",\'\') ILIKE \'Level Up Package%\' '
            ' OR "Amount" IN (6,10,15,20,25,30))'
        )
        conn.commit()
        return int(cur.rowcount or 0)


def sync_gem_prices():
    """کاتالوگ تاییدشده را یک‌بار همگام کن و سپس قیمت‌های ادمین را حفظ کن."""
    try:
        disable_levelup_by_id_packages()
    except Exception:
        _LOG.exception('disable levelup by_id packages failed')
    # لول‌آپ با ایدی عمداً در کاتالوگ نیست.
    catalogue = (
        ('💎 110 جم', 110, 191_000, '110'),
        ('💎 231 جم', 231, 382_000, '231'),
        ('📅 بسته هفتگی', 90_001, 430_000, 'Weekly Membership'),
        ('🏆 بویاه پس', 90_002, 640_000, 'Booyah Pass'),
        ('💎 583 جم', 583, 956_000, '583'),
        ('💎 1188 جم', 1188, 1_913_000, '1188'),
        ('📆 بسته ماهانه', 90_003, 2_106_000, 'Monthly Membership'),
        ('💎 2420 جم', 2420, 3_824_000, '2420'),
    )
    marker = 'g2bulk_catalogue_14_20260727'
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT 1 FROM "BotSettings" WHERE "Key"=%s', (marker,))
        if not cur.fetchone():
            for title, amount, price, supplier_name in catalogue:
                cur.execute(
                    'UPDATE "GemPackages" SET '
                    '"Title"=%s,"Amount"=%s,"Price"=%s,"PlanType"=\'once\','
                    '"PurchaseType"=\'by_id\',"AutoDeliver"=true,'
                    '"Stock"=9999,"IsAvailable"=true,"IsActive"=true '
                    'WHERE "G2BulkCatalogueName"=%s',
                    (title, amount, price, supplier_name),
                )
                if cur.rowcount:
                    continue
                cur.execute(
                    'INSERT INTO "GemPackages" '
                    '("Title","Amount","BonusAmount","Price","PlanType","PurchaseType",'
                    '"AutoDeliver","G2BulkCatalogueName","Stock","IsAvailable","IsActive") '
                    'VALUES (%s,%s,0,%s,\'once\',\'by_id\',true,%s,9999,true,true)',
                    (title, amount, price, supplier_name),
                )
            cur.execute(
                'INSERT INTO "BotSettings" ("Key","Value","UpdatedAt") '
                'VALUES (%s,\'1\',now()) ON CONFLICT ("Key") DO NOTHING',
                (marker,),
            )
        title_marker = 'g2bulk_catalogue_titles_fa_v2_20260727'
        cur.execute(
            'SELECT 1 FROM "BotSettings" WHERE "Key"=%s', (title_marker,)
        )
        if not cur.fetchone():
            for title, _amount, _price, supplier_name in catalogue:
                cur.execute(
                    'UPDATE "GemPackages" SET "Title"=%s '
                    'WHERE "G2BulkCatalogueName"=%s',
                    (title, supplier_name),
                )
            cur.execute(
                'INSERT INTO "BotSettings" ("Key","Value","UpdatedAt") '
                'VALUES (%s,\'1\',now()) ON CONFLICT ("Key") DO NOTHING',
                (title_marker,),
            )
        package_title_marker = 'g2bulk_package_titles_fa_v3_20260728'
        cur.execute(
            'SELECT 1 FROM "BotSettings" WHERE "Key"=%s',
            (package_title_marker,),
        )
        if not cur.fetchone():
            cur.execute(
                'UPDATE "GemPackages" SET "Title"=%s '
                'WHERE "G2BulkCatalogueName"=%s',
                ('📅 بسته هفتگی', 'Weekly Membership'),
            )
            cur.execute(
                'UPDATE "GemPackages" SET "Title"=%s '
                'WHERE "G2BulkCatalogueName"=%s',
                ('📆 بسته ماهانه', 'Monthly Membership'),
            )
            cur.execute(
                'INSERT INTO "BotSettings" ("Key","Value","UpdatedAt") '
                'VALUES (%s,\'1\',now()) ON CONFLICT ("Key") DO NOTHING',
                (package_title_marker,),
            )
        api_gem_sync_marker = 'g2bulk_catalogue_active_sync_20260918'
        cur.execute('SELECT 1 FROM "BotSettings" WHERE "Key"=%s', (api_gem_sync_marker,))
        if not cur.fetchone():
            cur.execute(
                'UPDATE "GemPackages" SET "IsActive"=false, "IsAvailable"=false '
                'WHERE "PurchaseType"=\'by_id\' AND "G2BulkCatalogueName" NOT IN (\'110\', \'231\', \'583\', \'1188\', \'2420\')'
            )
            cur.execute(
                'INSERT INTO "BotSettings" ("Key","Value","UpdatedAt") '
                'VALUES (%s,\'1\',now()) ON CONFLICT ("Key") DO NOTHING',
                (api_gem_sync_marker,),
            )
        cur.execute('SELECT COUNT(*) FROM "SensePackages"')
        if cur.fetchone()[0] == 0:
            cur.executemany(
                'INSERT INTO "SensePackages" '
                '("Title","Platform","Price","Description","IsActive") VALUES (%s,%s,%s,%s,true)',
                [
                    ('پک سنس PC', 'pc', 1_000_000, 'پک سنس مخصوص سیستم PC'),
                    ('پک سنس PC + خدمات', 'pc', 2_200_000, 'پک سنس PC همراه با خدمات'),
                    ('پک سنس موبایل', 'mobile', 450_000, 'پک سنس مخصوص موبایل'),
                    ('پک سنس موبایل + خدمات', 'mobile', 850_000, 'پک سنس موبایل همراه با خدمات'),
                ],
            )
        # اگر فقط PC وجود دارد، پک موبایل را هم اضافه کن (بدون دست زدن به پک‌های فعلی)
        mobile_seed_marker = 'sense_mobile_seed_v1_20260808'
        cur.execute(
            'SELECT 1 FROM "BotSettings" WHERE "Key"=%s', (mobile_seed_marker,)
        )
        if not cur.fetchone():
            cur.execute(
                'SELECT COUNT(*) FROM "SensePackages" WHERE "Platform"=\'mobile\''
            )
            if cur.fetchone()[0] == 0:
                cur.executemany(
                    'INSERT INTO "SensePackages" '
                    '("Title","Platform","Price","Description","IsActive") '
                    'VALUES (%s,%s,%s,%s,true)',
                    [
                        ('پک سنس موبایل', 'mobile', 450_000, 'پک سنس مخصوص موبایل'),
                        (
                            'پک سنس موبایل + خدمات',
                            'mobile',
                            850_000,
                            'پک سنس موبایل همراه با خدمات',
                        ),
                    ],
                )
            cur.execute(
                'INSERT INTO "BotSettings" ("Key","Value","UpdatedAt") '
                'VALUES (%s,\'1\',now()) ON CONFLICT ("Key") DO NOTHING',
                (mobile_seed_marker,),
            )
        conn.commit()
    try:
        _copy_premium_emoji_to_product_keys()
    except Exception:
        _LOG.exception('product premium emoji copy after gem catalogue seed failed')


def compute_gem_sale_price(cost_usd, usd_toman_rate_value, profit_percent=10):
    """قیمت فروش هر بسته جم با سود مشخص — گرد شده به نزدیک‌ترین هزار تومان."""
    from decimal import Decimal, ROUND_HALF_UP

    cost = Decimal(str(cost_usd))
    rate = Decimal(str(usd_toman_rate_value))
    profit = Decimal(1) + (Decimal(profit_percent) / Decimal(100))
    raw = (cost * rate * profit).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    return (int(raw) // 1000 + (1 if int(raw) % 1000 else 0)) * 1000


CREDENTIAL_COST_USD = {
    60: Decimal('1.328'),
    300: Decimal('6.64'),
}


def get_credential_pricing_config():
    """بهای دلاری و درصد سود هفتگی/ماهانه جم با اطلاعات (قابل تنظیم از پنل)."""
    from decimal import Decimal, InvalidOperation

    legacy_profit = str(get_setting('credential_profit_percent', '40') or '40')

    def _profit(key, default=None):
        def_val = default if default is not None else legacy_profit
        raw = get_setting(key, str(def_val)) or def_val
        try:
            return max(1, min(200, int(str(raw).replace('%', '').replace('٪', ''))))
        except (TypeError, ValueError):
            return int(def_val) if str(def_val).isdigit() else 40

    def _cost(key, default):
        raw = str(get_setting(key, default) or default).replace(',', '').strip()
        try:
            value = Decimal(raw)
        except (InvalidOperation, TypeError, ValueError):
            value = Decimal(default)
        if value < Decimal('0.01') or value > Decimal('1000'):
            value = Decimal(default)
        return value

    return {
        'weekly_cost': _cost('credential_weekly_cost_usd', '1.328'),
        'monthly_cost': _cost('credential_monthly_cost_usd', '6.64'),
        'weekly_lite_cost': _cost('credential_weekly_lite_cost_usd', '0.204'),
        'weekly_profit': _profit('credential_weekly_profit_percent'),
        'monthly_profit': _profit('credential_monthly_profit_percent'),
        'weekly_lite_profit': _profit('credential_weekly_lite_profit_percent', default=30),
    }


def credential_cost_for_package(amount=None, plan_type=None):
    """هزینه دلاری تأمین برای بسته جم با اطلاعات."""
    cfg = get_credential_pricing_config()
    plan = str(plan_type or '').strip().lower()
    try:
        amt = int(amount or 0)
    except (TypeError, ValueError):
        amt = 0
    if plan == CREDENTIAL_UID_GIFT_PLAN or amt == CREDENTIAL_UID_GIFT_AMOUNT:
        return None
    if plan == 'weekly_lite' or amt == 20:
        return cfg.get('weekly_lite_cost') or Decimal('0.204')
    if plan == 'weekly' or amt == 60:
        return cfg['weekly_cost']
    if plan == 'monthly' or amt == 300:
        return cfg['monthly_cost']
    return CREDENTIAL_COST_USD.get(amt)


def credential_profit_for_package(amount=None, plan_type=None):
    """درصد سود فروش برای بسته جم با اطلاعات."""
    cfg = get_credential_pricing_config()
    plan = str(plan_type or '').strip().lower()
    try:
        amt = int(amount or 0)
    except (TypeError, ValueError):
        amt = 0
    if plan == 'weekly_lite' or amt == 20:
        return cfg.get('weekly_lite_profit') or 30
    if plan == 'weekly' or amt == 60:
        return cfg['weekly_profit']
    if plan == 'monthly' or amt == 300:
        return cfg['monthly_profit']
    return cfg['monthly_profit']


def sync_gem_prices_daily(_force=False):
    """همگام‌سازی قیمت با نرخ دلار و درصد سود مستقل هر روش خرید.

    اگر کمتر از ۲۴ ساعت از آخرین اجرا گذشته باشد و _force نباشد، چیزی
    انجام نمی‌دهد. تعداد آیتم‌های به‌روزرسانی‌شده را برمی‌گرداند.
    """
    from datetime import datetime, timezone
    try:
        open_db_pool()
    except Exception:
        _LOG.warning("gem price sync skipped: DB unavailable")
        return 0

    try:
        disable_levelup_by_id_packages()
    except Exception:
        _LOG.exception('disable levelup by_id packages failed')

    # بررسی آخرین اجرا
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT "Value" FROM "BotSettings" WHERE "Key"=%s',
                ("gem_price_last_sync",),
            )
            row = cur.fetchone()
    except Exception:
        _LOG.warning("gem price sync: last-sync check failed", exc_info=True)
        return 0
    if not _force and row and row[0]:
        try:
            last = datetime.fromisoformat(str(row[0]).replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - last).total_seconds() < 24 * 3600:
                return 0
        except (TypeError, ValueError):
            pass

    # دریافت نرخ دلار
    try:
        from profitability import get_usd_toman_rate

        rate_result = get_usd_toman_rate(force=True)
        if not rate_result.get("ok"):
            _LOG.warning("gem price sync: USD rate fetch failed: %s", rate_result.get("error"))
            return 0
        rate_value = int(rate_result["rate"])
    except Exception:
        _LOG.warning("gem price sync: USD rate error", exc_info=True)
        return 0

    # دریافت کاتالوگ G2Bulk (برای جم با آیدی) — شکست آن مانع به‌روز شدن
    # جم با اطلاعات (بهای ثابت پنل) نمی‌شود.
    prices_by_name = {}
    try:
        import g2bulk as g2

        snapshot = g2.get_inventory_snapshot(force=True)
        if not snapshot.get("ok"):
            _LOG.warning("gem price sync: G2Bulk snapshot failed: %s", snapshot.get("error"))
        else:
            prices_by_name = snapshot.get("prices_by_name") or {}
    except Exception:
        _LOG.warning("gem price sync: G2Bulk error", exc_info=True)

    # سود جم با آیدی و سود/بهای هفتگی و ماهانهٔ جم با اطلاعات
    profit_percent = 10
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT "Value" FROM "BotSettings" WHERE "Key"=%s',
                ("gem_profit_percent",),
            )
            row = cur.fetchone()
        if row and row[0]:
            profit_percent = max(1, min(200, int(row[0])))
    except Exception:
        _LOG.warning("gem price sync: profit setting read failed", exc_info=True)

    cred_cfg = get_credential_pricing_config()

    # به‌روزرسانی قیمت در دیتابیس
    updated = 0
    matched = 0
    g2_snapshot_ok = bool(snapshot.get("ok"))
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                """SELECT "Id","Price","G2BulkCatalogueName","PurchaseType",
                          "Amount","PlanType","IsActive","IsAvailable"
                   FROM "GemPackages"
                   WHERE "G2BulkCatalogueName" IS NOT NULL
                   AND "G2BulkCatalogueName"<>''"""
            )
            for (gem_id, current_price, catalogue_name,
                 purchase_type, amount, plan_type,
                 is_active, is_available) in cur.fetchall():
                if purchase_type == 'by_credentials':
                    cost_usd = credential_cost_for_package(amount, plan_type)
                    package_profit_percent = credential_profit_for_package(
                        amount, plan_type
                    )
                else:
                    name_key = g2bulk._normalise_catalogue_name(catalogue_name)
                    cost_usd = prices_by_name.get(name_key)
                    if cost_usd is None and str(amount).isdigit():
                        cost_usd = snapshot.get('prices', {}).get(int(amount))
                    package_profit_percent = profit_percent

                if cost_usd is None:
                    # اگر کاتالوگ زنده API تأمین‌کننده با موفقیت دریافت شد ولی محصول در آن نبود:
                    # در ربات ناموجود است و غیرفعال می‌شود تا نمایش داده نشود.
                    if purchase_type == 'by_id' and g2_snapshot_ok:
                        if is_active or is_available:
                            cur.execute(
                                'UPDATE "GemPackages" SET "IsAvailable"=false, "IsActive"=false WHERE "Id"=%s',
                                (gem_id,),
                            )
                            updated += 1
                    continue

                matched += 1
                new_price = compute_gem_sale_price(
                    cost_usd, rate_value,
                    profit_percent=package_profit_percent,
                )
                # در صورت تغییر قیمت یا نیاز به فعال‌سازی مجدد محصولی که دوباره به کاتالوگ برگشته:
                if int(new_price) != int(current_price) or not is_active or not is_available:
                    cur.execute(
                        'UPDATE "GemPackages" SET "Price"=%s, "IsAvailable"=true, "IsActive"=true WHERE "Id"=%s',
                        (new_price, gem_id),
                    )
                    updated += 1
            cur.execute(
                """INSERT INTO "BotSettings"("Key","Value") VALUES(%s,%s)
                   ON CONFLICT ("Key") DO UPDATE SET "Value"=EXCLUDED.\"Value\"""",
                ("gem_price_last_sync", str(datetime.now(timezone.utc).isoformat())),
            )
            conn.commit()
    except Exception:
        _LOG.warning("gem price sync: update failed", exc_info=True)
        return updated

    _LOG.info(
        "Gem price sync: matched=%d updated=%d rate=%d id_profit=%d%% "
        "weekly_profit=%d%% monthly_profit=%d%% weekly_cost=%s monthly_cost=%s source=%s",
        matched,
        updated,
        rate_value,
        profit_percent,
        cred_cfg['weekly_profit'],
        cred_cfg['monthly_profit'],
        cred_cfg['weekly_cost'],
        cred_cfg['monthly_cost'],
        rate_result.get("source", "unknown"),
    )
    try:
        extra = sync_gift_and_star_catalogs(force=True)
        updated += int(extra or 0)
    except Exception:
        _LOG.warning("gift/star catalog sync after gem prices failed", exc_info=True)
    return updated


def is_user_blocked(telegram_id) -> bool:
    tg = str(telegram_id)
    try:
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute(
                'SELECT COALESCE("IsBlocked", false) FROM "Users" WHERE "TelegramId"=%s',
                (tg,),
            )
            row = cur.fetchone()
            return bool(row and row[0])
    except Exception:
        # Access control must fail closed. An unreadable block state is denied
        # until the database is healthy instead of bypassing an active ban.
        _LOG.warning(
            "Blocked-user lookup failed for telegram_id=%s; denying access",
            tg,
            exc_info=True,
        )
        return True


def set_user_blocked(telegram_id, blocked=True, reason=''):
    tg = str(telegram_id)
    with get_conn() as conn, conn.cursor() as cur:
        if blocked:
            cur.execute(
                'UPDATE "Users" SET "IsBlocked"=true, "BlockedReason"=%s, "BlockedAt"=now() '
                'WHERE "TelegramId"=%s',
                (reason or '', tg),
            )
        else:
            cur.execute(
                'UPDATE "Users" SET "IsBlocked"=false, "BlockedReason"=\'\', "BlockedAt"=NULL '
                'WHERE "TelegramId"=%s',
                (tg,),
            )
        conn.commit()
        return cur.rowcount > 0


def get_user_profile(telegram_id=None, db_id=None):
    """(Id, TelegramId, TelegramUsername, FirstName, LastName, IsBlocked, BlockedReason, Balance, DateJoined)"""
    with get_conn() as conn, conn.cursor() as cur:
        cols = (
            'SELECT u."Id", u."TelegramId", '
            'COALESCE(NULLIF(u."TelegramUsername", \'\'), '
            'CASE WHEN LEFT(u."Username", 3) = \'tg_\' THEN \'\' ELSE u."Username" END, \'\'), '
            'u."FirstName", u."LastName", '
            'COALESCE(u."IsBlocked", false), COALESCE(u."BlockedReason", \'\'), '
            'COALESCE(w."Balance", 0), u."DateJoined" '
            'FROM "Users" u '
            'LEFT JOIN "Wallets" w ON w."UserId"=u."Id" '
        )
        if telegram_id is not None:
            cur.execute(cols + 'WHERE u."TelegramId"=%s', (str(telegram_id),))
        else:
            cur.execute(cols + 'WHERE u."Id"=%s', (db_id,))
        return cur.fetchone()


def find_user_by_username(username):
    """جستجو با @username — خروجی مثل get_user_profile."""
    un = (username or '').lstrip('@').strip()
    if not un:
        return None
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT u."Id", u."TelegramId", '
            'COALESCE(NULLIF(u."TelegramUsername", \'\'), '
            'CASE WHEN LEFT(u."Username", 3) = \'tg_\' THEN \'\' ELSE u."Username" END, \'\'), '
            'u."FirstName", u."LastName", '
            'COALESCE(u."IsBlocked", false), COALESCE(u."BlockedReason", \'\'), '
            'COALESCE(w."Balance", 0), u."DateJoined" '
            'FROM "Users" u '
            'LEFT JOIN "Wallets" w ON w."UserId"=u."Id" '
            'WHERE LOWER(u."TelegramUsername")=%s '
            'OR (LEFT(u."Username", 3) <> \'tg_\' AND LOWER(u."Username")=%s) '
            'LIMIT 1',
            (un.lower(), un.lower()),
        )
        return cur.fetchone()


def list_recent_users(limit=15):
    """(Id, TelegramId, FirstName, TelegramUsername, IsBlocked, Balance) — ساده و پایدار"""
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                'SELECT u."Id", u."TelegramId", u."FirstName", '
                'COALESCE(u."TelegramUsername", \'\'), '
                'COALESCE(u."IsBlocked", false), COALESCE(w."Balance", 0) '
                'FROM "Users" u '
                'LEFT JOIN "Wallets" w ON w."UserId"=u."Id" '
                'ORDER BY u."Id" DESC LIMIT %s',
                (limit,),
            )
        except Exception:
            cur.execute(
                'SELECT u."Id", u."TelegramId", u."FirstName", u."Username", '
                'false, COALESCE(w."Balance", 0) '
                'FROM "Users" u '
                'LEFT JOIN "Wallets" w ON w."UserId"=u."Id" '
                'ORDER BY u."Id" DESC LIMIT %s',
                (limit,),
            )
        return cur.fetchall()


def list_users_with_balance(limit=30):
    """(Id, TelegramId, FirstName, TelegramUsername, IsBlocked, Balance) کاربرانی با موجودی مثبت."""
    with get_conn() as conn, conn.cursor() as cur:
        try:
            cur.execute(
                'SELECT u."Id", u."TelegramId", u."FirstName", '
                'COALESCE(u."TelegramUsername", \'\'), '
                'COALESCE(u."IsBlocked", false), COALESCE(w."Balance", 0) '
                'FROM "Users" u '
                'JOIN "Wallets" w ON w."UserId"=u."Id" '
                'WHERE COALESCE(w."Balance", 0) > 0 '
                'ORDER BY w."Balance" DESC LIMIT %s',
                (limit,),
            )
        except Exception:
            cur.execute(
                'SELECT u."Id", u."TelegramId", u."FirstName", u."Username", '
                'false, COALESCE(w."Balance", 0) '
                'FROM "Users" u '
                'JOIN "Wallets" w ON w."UserId"=u."Id" '
                'WHERE COALESCE(w."Balance", 0) > 0 '
                'ORDER BY w."Balance" DESC LIMIT %s',
                (limit,),
            )
        return cur.fetchall()


def admin_set_wallet_balance(user_db_id, new_balance, desc='تنظیم موجودی توسط ادمین'):
    """موجودی را دقیقاً روی عدد مشخص بگذار. خروجی: (ok, old, new, error)"""
    new_balance = int(new_balance)
    if new_balance < 0:
        return False, 0, 0, 'موجودی منفی مجاز نیست.'
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "Balance" FROM "Wallets" WHERE "UserId"=%s FOR UPDATE',
            (user_db_id,),
        )
        row = cur.fetchone()
        if not row:
            cur.execute(
                'INSERT INTO "Wallets" ("UserId", "Balance", "UpdatedAt") '
                'VALUES (%s, 0, now()) RETURNING "Id", "Balance"',
                (user_db_id,),
            )
            row = cur.fetchone()
        wallet_id, old = row
        delta = new_balance - old
        cur.execute(
            'UPDATE "Wallets" SET "Balance"=%s, "UpdatedAt"=now() WHERE "Id"=%s',
            (new_balance, wallet_id),
        )
        if delta != 0:
            kind = 'charge' if delta > 0 else 'spend'
            cur.execute(
                'INSERT INTO "WalletTransactions" '
                '("WalletId", "Amount", "Kind", "Description", "IsPaid", "CreatedAt") '
                'VALUES (%s, %s, %s, %s, true, now())',
                (wallet_id, abs(delta), kind, f'[admin] {desc}'),
            )
        conn.commit()
        return True, old, new_balance, None


def create_wallet_card_charge(user_db_id, amount):
    """شارژ کارت‌به‌کارت در انتظار تایید ادمین. خروجی: tx_id, authority"""
    import uuid
    amount = checked_amount(amount, label='مبلغ شارژ کیف پول')
    authority = f"wcard_{uuid.uuid4().hex}"
    tx_id = create_wallet_charge_tx(user_db_id, amount, authority)
    return tx_id, authority


def get_wallet_tx(tx_id):
    """Id, Amount, Authority, IsPaid, UserId, TelegramId, Balance"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT t."Id", t."Amount", t."Authority", t."IsPaid", '
            'w."UserId", u."TelegramId", w."Balance" '
            'FROM "WalletTransactions" t '
            'JOIN "Wallets" w ON w."Id"=t."WalletId" '
            'LEFT JOIN "Users" u ON u."Id"=w."UserId" '
            'WHERE t."Id"=%s',
            (tx_id,),
        )
        return cur.fetchone()


def mark_wallet_tx_rejected(tx_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "WalletTransactions" '
            'SET "Description"=COALESCE("Description", \'\') || \' [rejected]\' '
            'WHERE "Id"=%s AND "IsPaid"=false',
            (tx_id,),
        )
        # Authority را عوض کن تا دوباره complete نشود
        cur.execute(
            'UPDATE "WalletTransactions" '
            'SET "Authority"=\'rejected_\' || "Id"::text '
            'WHERE "Id"=%s AND "IsPaid"=false',
            (tx_id,),
        )
        conn.commit()


def get_admin_stats():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT COUNT(*) FROM "Users"')
        users = cur.fetchone()[0]
        cur.execute('SELECT COUNT(*) FROM "Users" WHERE COALESCE("IsBlocked", false)=true')
        blocked = cur.fetchone()[0]
        cur.execute('SELECT COUNT(*) FROM "Orders"')
        orders = cur.fetchone()[0]
        cur.execute(
            'SELECT COUNT(*) FROM "Orders" WHERE "Status" IN (\'pending\', \'processing\', \'paid\')'
        )
        open_orders = cur.fetchone()[0]
        cur.execute(
            'SELECT COUNT(DISTINCT o."Id") FROM "Orders" o '
            'JOIN "GemOrderInfo" g ON g."OrderId"=o."Id" '
            'WHERE o."Status" IN (\'paid\',\'processing\') '
            'AND COALESCE(g."G2BulkStatus",\'\') '
            'IN (\'FAILED\',\'REJECTED\')'
        )
        failed_g2 = cur.fetchone()[0]
        cur.execute(
            'SELECT COUNT(*) FROM "SupportTickets" WHERE "Status"=\'open\''
        )
        open_tickets = cur.fetchone()[0]
        cur.execute('SELECT COALESCE(SUM("Balance"), 0) FROM "Wallets"')
        wallet_sum = cur.fetchone()[0]
        return {
            'users': users,
            'blocked': blocked,
            'orders': orders,
            'open_orders': open_orders,
            'failed_g2': failed_g2,
            'open_tickets': open_tickets,
            'wallet_sum': int(wallet_sum or 0),
        }


def list_failed_deliveries(limit=20):
    """سفارش‌های پرداخت‌شده که تحویل G2Bulk شکست خورده (نه لغو/تحویل‌شده)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT DISTINCT o."Id", o."TelegramId", o."TotalAmount", o."Status", '
            'o."PaymentMethod", g."GameUID", g."G2BulkStatus" '
            'FROM "Orders" o '
            'JOIN "GemOrderInfo" g ON g."OrderId"=o."Id" '
            'WHERE o."Status" IN (\'paid\',\'processing\') '
            'AND COALESCE(g."G2BulkStatus",\'\') '
            'IN (\'FAILED\',\'REJECTED\',\'SUBMIT_UNKNOWN\') '
            'UNION '
            'SELECT DISTINCT o."Id", o."TelegramId", o."TotalAmount", o."Status", '
            'o."PaymentMethod", s."TargetUsername", s."G2Status" '
            'FROM "Orders" o '
            'JOIN "StarOrders" s ON s."OrderId"=o."Id" '
            'WHERE o."Status" IN (\'paid\',\'processing\') '
            'AND COALESCE(s."G2Status",\'\') '
            'IN (\'FAILED\',\'REJECTED\',\'SUBMIT_UNKNOWN\') '
            'UNION '
            'SELECT DISTINCT o."Id", o."TelegramId", o."TotalAmount", o."Status", '
            'o."PaymentMethod", g."Brand", g."G2Status" '
            'FROM "Orders" o '
            'JOIN "GiftCardOrders" g ON g."OrderId"=o."Id" '
            'WHERE o."Status" IN (\'paid\',\'processing\') '
            'AND COALESCE(g."G2Status",\'\') '
            'IN (\'FAILED\',\'REJECTED\',\'SUBMIT_UNKNOWN\') '
            'ORDER BY 1 DESC LIMIT %s',
            (limit,),
        )
        return cur.fetchall()


def list_processing_auto_orders(limit=50):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT DISTINCT o."Id" FROM "Orders" o '
            'JOIN "GemOrderInfo" g ON g."OrderId"=o."Id" '
            'JOIN "GemPackages" p ON p."Id"=g."GemPackageId" '
            'WHERE o."Status"=\'processing\' AND o."PaymentVerifiedAt" IS NOT NULL '
            'AND p."AutoDeliver"=true AND (g."G2BulkOrderId" IS NOT NULL '
            'OR COALESCE(g."G2BulkStatus",\'\') '
            'IN (\'SUBMITTING\',\'SUBMIT_UNKNOWN\',\'FAILED\',\'REJECTED\')) '
            'UNION '
            'SELECT DISTINCT o."Id" FROM "Orders" o '
            'JOIN "GiftCardOrders" g ON g."OrderId"=o."Id" '
            'WHERE o."Status"=\'processing\' AND o."PaymentVerifiedAt" IS NOT NULL '
            'UNION '
            'SELECT DISTINCT o."Id" FROM "Orders" o '
            'JOIN "StarOrders" s ON s."OrderId"=o."Id" '
            'WHERE o."Status"=\'processing\' AND o."PaymentVerifiedAt" IS NOT NULL '
            'UNION '
            'SELECT DISTINCT o."Id" FROM "Orders" o '
            'JOIN "GameTopupOrders" t ON t."OrderId"=o."Id" '
            'WHERE o."Status"=\'processing\' AND o."PaymentVerifiedAt" IS NOT NULL '
            'ORDER BY 1 LIMIT %s',
            (max(1, min(int(limit), 100)),),
        )
        return [int(row[0]) for row in cur.fetchall()]


def list_unnotified_refunds(limit=50):
    """سفارش‌های لغو+ریفاندشده که هنوز به کاربر/ادمین اعلام نشده‌اند."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            '''SELECT DISTINCT o."Id", o."TelegramId",
                      (o."DeliveryUserNotifiedAt" IS NOT NULL),
                      (o."DeliveryAdminNotifiedAt" IS NOT NULL),
                      COALESCE((
                          SELECT SUM(wt."Amount") FROM "WalletTransactions" wt
                          JOIN "Wallets" wa ON wa."Id"=wt."WalletId"
                          WHERE wa."UserId"=o."UserId" AND wt."Kind"='charge'
                            AND (wt."Description"=('برگشت تحویل ناموفق سفارش #' || o."Id")
                                 OR wt."Description"=('لغو توسط ادمین سفارش #' || o."Id"))
                      ),0)
               FROM "Orders" o
               WHERE o."Status" IN ('cancelled','canceled')
                 AND (
                      o."PaymentVerifiedAt" IS NOT NULL
                      OR COALESCE(o."WalletPaid",0) > 0
                      OR EXISTS (
                          SELECT 1 FROM "WalletTransactions" wt
                          JOIN "Wallets" wa ON wa."Id"=wt."WalletId"
                          WHERE wa."UserId"=o."UserId" AND wt."Kind"='charge'
                            AND (wt."Description"=('برگشت تحویل ناموفق سفارش #' || o."Id")
                                 OR wt."Description"=('لغو توسط ادمین سفارش #' || o."Id"))
                      )
                 )
                 AND (o."DeliveryUserNotifiedAt" IS NULL
                      OR o."DeliveryAdminNotifiedAt" IS NULL)
               ORDER BY o."Id" DESC LIMIT %s''',
            (max(1, min(int(limit), 100)),),
        )
        return cur.fetchall()


def list_unnotified_auto_deliveries(limit=50):
    """Return completed supplier orders whose durable notification is pending."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT DISTINCT o."Id",o."TelegramId",'
            '(o."DeliveryUserNotifiedAt" IS NOT NULL),'
            '(o."DeliveryAdminNotifiedAt" IS NOT NULL) '
            'FROM "Orders" o '
            'JOIN "GemOrderInfo" g ON g."OrderId"=o."Id" '
            'WHERE o."Status" IN (\'delivered\',\'completed\') '
            'AND o."PaymentVerifiedAt" IS NOT NULL '
            'AND g."G2BulkOrderId" IS NOT NULL '
            'AND g."G2BulkStatus"=\'COMPLETED\' '
            'AND (o."DeliveryUserNotifiedAt" IS NULL '
            'OR o."DeliveryAdminNotifiedAt" IS NULL) '
            'UNION '
            'SELECT DISTINCT o."Id",o."TelegramId",'
            '(o."DeliveryUserNotifiedAt" IS NOT NULL),'
            '(o."DeliveryAdminNotifiedAt" IS NOT NULL) '
            'FROM "Orders" o '
            'JOIN "GiftCardOrders" g ON g."OrderId"=o."Id" '
            'WHERE o."Status" IN (\'delivered\',\'completed\') '
            'AND o."PaymentVerifiedAt" IS NOT NULL '
            'AND g."G2Status"=\'COMPLETED\' '
            'AND COALESCE(g."DeliveryCodes",\'\') <> \'\' '
            'AND (o."DeliveryUserNotifiedAt" IS NULL '
            'OR o."DeliveryAdminNotifiedAt" IS NULL) '
            'UNION '
            'SELECT DISTINCT o."Id",o."TelegramId",'
            '(o."DeliveryUserNotifiedAt" IS NOT NULL),'
            '(o."DeliveryAdminNotifiedAt" IS NOT NULL) '
            'FROM "Orders" o '
            'JOIN "StarOrders" s ON s."OrderId"=o."Id" '
            'WHERE o."Status" IN (\'delivered\',\'completed\') '
            'AND o."PaymentVerifiedAt" IS NOT NULL '
            'AND s."G2Status"=\'COMPLETED\' '
            'AND (o."DeliveryUserNotifiedAt" IS NULL '
            'OR o."DeliveryAdminNotifiedAt" IS NULL) '
            'UNION '
            'SELECT DISTINCT o."Id",o."TelegramId",'
            '(o."DeliveryUserNotifiedAt" IS NOT NULL),'
            '(o."DeliveryAdminNotifiedAt" IS NOT NULL) '
            'FROM "Orders" o '
            'JOIN "GameTopupOrders" t ON t."OrderId"=o."Id" '
            'WHERE o."Status" IN (\'delivered\',\'completed\') '
            'AND o."PaymentVerifiedAt" IS NOT NULL '
            'AND t."G2Status"=\'COMPLETED\' '
            'AND (o."DeliveryUserNotifiedAt" IS NULL '
            'OR o."DeliveryAdminNotifiedAt" IS NULL) '
            'ORDER BY 1 LIMIT %s',
            (max(1, min(int(limit), 100)),),
        )
        return cur.fetchall()


def move_catalogue_item(kind, item_id, direction):
    """Move a gem or sensitivity pack and compact stable sort ranks."""
    if kind not in {'gem', 'sense'}:
        raise ValueError('نوع فهرست نامعتبر است.')
    direction = str(direction or '').strip().lower()
    if direction not in {'up', 'down', 'first', 'last'}:
        raise ValueError('جهت مرتب‌سازی نامعتبر است.')
    table = 'GemPackages' if kind == 'gem' else 'SensePackages'
    with get_conn() as conn, conn.cursor() as cur:
        if kind == 'gem':
            # هر نوع خرید (با آیدی، با اطلاعات، …) فهرستِ جدای خودش را دارد؛ قبلاً
            # فقط «با آیدی» دیده می‌شد و جابه‌جاییِ بقیه خطای «پیدا نشد» می‌داد.
            cur.execute('SELECT "PurchaseType" FROM "GemPackages" WHERE "Id"=%s FOR UPDATE',
                        (int(item_id),))
            selected = cur.fetchone()
            if not selected:
                raise ValueError('بستهٔ جم پیدا نشد.')
            cur.execute(
                'SELECT "Id" FROM "GemPackages" WHERE "PurchaseType"=%s '
                'ORDER BY "SortOrder","Id" FOR UPDATE',
                (selected[0],),
            )
        else:
            cur.execute(
                'SELECT "Platform" FROM "SensePackages" WHERE "Id"=%s FOR UPDATE',
                (int(item_id),),
            )
            selected = cur.fetchone()
            if not selected:
                raise ValueError('پک سنس پیدا نشد.')
            cur.execute(
                'SELECT "Id" FROM "SensePackages" WHERE "Platform"=%s '
                'ORDER BY "SortOrder","Id" FOR UPDATE',
                (selected[0],),
            )
        identifiers = [int(row[0]) for row in cur.fetchall()]
        item_id = int(item_id)
        if item_id not in identifiers:
            raise ValueError('آیتم برای مرتب‌سازی پیدا نشد.')
        old_index = identifiers.index(item_id)
        new_index = {
            'up': max(0, old_index - 1),
            'down': min(len(identifiers) - 1, old_index + 1),
            'first': 0,
            'last': len(identifiers) - 1,
        }[direction]
        identifiers.pop(old_index)
        identifiers.insert(new_index, item_id)
        cur.executemany(
            f'UPDATE "{table}" SET "SortOrder"=%s WHERE "Id"=%s',
            [(rank * 10, identifier) for rank, identifier in enumerate(identifiers, 1)],
        )
        conn.commit()
        return old_index != new_index


def mark_delivery_notified(order_id, target):
    """Atomically persist one successful notification delivery.

    برای سفارش‌های delivered/completed (موفق) و cancelled/canceled (ریفاند ناموفق)
    فلگ نوتیف را می‌زند تا حلقه reconcile اسپم نکند.
    """
    column = {
        'user': '"DeliveryUserNotifiedAt"',
        'admin': '"DeliveryAdminNotifiedAt"',
    }.get(str(target or '').strip().lower())
    if not column:
        raise ValueError('notification target is invalid')
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            f'UPDATE "Orders" SET {column}=COALESCE({column},now()) '
            'WHERE "Id"=%s AND "Status" IN '
            '(\'delivered\',\'completed\',\'cancelled\',\'canceled\') '
            f'RETURNING {column}',
            (int(order_id),),
        )
        updated = bool(cur.fetchone())
        conn.commit()
        return updated


def silence_refund_notifications(order_id=None):
    """برای توقف فوری اسپم: فلگ نوتیف سفارش‌های لغو‌شده را بزن."""
    with get_conn() as conn, conn.cursor() as cur:
        if order_id is not None:
            cur.execute(
                'UPDATE "Orders" SET '
                '"DeliveryUserNotifiedAt"=COALESCE("DeliveryUserNotifiedAt",now()),'
                '"DeliveryAdminNotifiedAt"=COALESCE("DeliveryAdminNotifiedAt",now()) '
                'WHERE "Id"=%s AND "Status" IN (\'cancelled\',\'canceled\')',
                (int(order_id),),
            )
        else:
            cur.execute(
                'UPDATE "Orders" SET '
                '"DeliveryUserNotifiedAt"=COALESCE("DeliveryUserNotifiedAt",now()),'
                '"DeliveryAdminNotifiedAt"=COALESCE("DeliveryAdminNotifiedAt",now()) '
                'WHERE "Status" IN (\'cancelled\',\'canceled\') '
                'AND ("DeliveryUserNotifiedAt" IS NULL '
                'OR "DeliveryAdminNotifiedAt" IS NULL)'
            )
        count = cur.rowcount
        conn.commit()
        return count


def list_open_orders(limit=20):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "TelegramId", "TotalAmount", "Status", "PaymentMethod", "CreatedAt" '
            'FROM "Orders" '
            'WHERE "Status" IN (\'pending\', \'paid\', \'processing\') '
            'ORDER BY "Id" DESC LIMIT %s',
            (limit,),
        )
        return cur.fetchall()


def admin_adjust_wallet(user_db_id, amount, desc='تنظیم ادمین'):
    """amount مثبت = شارژ، منفی = کسر. موجودی منفی نمی‌شود. خروجی: (ok, new_balance, error)"""
    amount = int(amount)
    if amount == 0:
        return False, 0, 'مبلغ صفر است.'
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "Balance" FROM "Wallets" WHERE "UserId"=%s FOR UPDATE',
            (user_db_id,),
        )
        row = cur.fetchone()
        if not row:
            cur.execute(
                'INSERT INTO "Wallets" ("UserId", "Balance", "UpdatedAt") '
                'VALUES (%s, 0, now()) RETURNING "Id", "Balance"',
                (user_db_id,),
            )
            row = cur.fetchone()
        wallet_id, balance = row
        new_bal = balance + amount
        if new_bal < 0:
            return False, balance, 'موجودی کافی نیست.'
        kind = 'charge' if amount > 0 else 'spend'
        cur.execute(
            'UPDATE "Wallets" SET "Balance"=%s, "UpdatedAt"=now() WHERE "Id"=%s',
            (new_bal, wallet_id),
        )
        cur.execute(
            'INSERT INTO "WalletTransactions" '
            '("WalletId", "Amount", "Kind", "Description", "IsPaid", "CreatedAt") '
            'VALUES (%s, %s, %s, %s, true, now())',
            (wallet_id, abs(amount), kind, f'[admin] {desc}'),
        )
        conn.commit()
        return True, new_bal, None


def list_wallet_txs(user_db_id, limit=10):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT t."Amount", t."Kind", t."Description", t."IsPaid", t."CreatedAt" '
            'FROM "WalletTransactions" t '
            'JOIN "Wallets" w ON w."Id"=t."WalletId" '
            'WHERE w."UserId"=%s ORDER BY t."Id" DESC LIMIT %s',
            (user_db_id, limit),
        )
        return cur.fetchall()


# ─── Support ────────────────────────────────────────────────────────────────────
def create_ticket(user_db_id, subject, message, category='other', telegram_id=''):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "SupportTickets" '
            '("UserId", "Subject", "Category", "Priority", "Message", "Status", '
            '"CreatedAt", "UpdatedAt", "TelegramId") '
            "VALUES (%s, %s, %s, 'normal', %s, 'open', now(), now(), %s) RETURNING \"Id\"",
            (user_db_id, subject[:255], category, message, str(telegram_id or '')),
        )
        ticket_id = cur.fetchone()[0]
        cur.execute(
            'INSERT INTO "TicketMessages" ("TicketId", "Sender", "Text", "CreatedAt") '
            "VALUES (%s, 'user', %s, now())",
            (ticket_id, message),
        )
        conn.commit()
        return ticket_id


def add_ticket_message(ticket_id, sender, text):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "TicketMessages" ("TicketId", "Sender", "Text", "CreatedAt") '
            'VALUES (%s, %s, %s, now())',
            (ticket_id, sender, text),
        )
        cur.execute(
            'UPDATE "SupportTickets" SET "UpdatedAt"=now() WHERE "Id"=%s',
            (ticket_id,),
        )
        conn.commit()


def get_ticket(ticket_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT t."Id", t."UserId", t."Subject", t."Message", t."Status", '
            't."TelegramId", u."TelegramId", u."FirstName", '
            'COALESCE(t."Category", \'other\') '
            'FROM "SupportTickets" t '
            'LEFT JOIN "Users" u ON u."Id"=t."UserId" '
            'WHERE t."Id"=%s',
            (ticket_id,),
        )
        return cur.fetchone()


def list_open_tickets(limit=20, category=None):
    with get_conn() as conn, conn.cursor() as cur:
        params = []
        where = 'WHERE t."Status"=\'open\' '
        if category:
            where += 'AND COALESCE(t."Category", \'other\')=%s '
            params.append(str(category))
        params.append(limit)
        cur.execute(
            'SELECT t."Id", t."Subject", t."Status", t."CreatedAt", '
            'COALESCE(t."TelegramId", u."TelegramId"), u."FirstName", '
            'COALESCE(t."Category", \'other\') '
            'FROM "SupportTickets" t '
            'LEFT JOIN "Users" u ON u."Id"=t."UserId" '
            + where +
            'ORDER BY t."UpdatedAt" DESC NULLS LAST, t."Id" DESC LIMIT %s',
            tuple(params),
        )
        return cur.fetchall()


def count_open_tickets(category=None):
    with get_conn() as conn, conn.cursor() as cur:
        if category:
            cur.execute(
                'SELECT COUNT(*) FROM "SupportTickets" '
                'WHERE "Status"=\'open\' AND COALESCE("Category", \'other\')=%s',
                (str(category),),
            )
        else:
            cur.execute(
                'SELECT COUNT(*) FROM "SupportTickets" WHERE "Status"=\'open\''
            )
        return int(cur.fetchone()[0] or 0)


def close_ticket(ticket_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "SupportTickets" SET "Status"=\'closed\', "UpdatedAt"=now() WHERE "Id"=%s',
            (ticket_id,),
        )
        conn.commit()


def get_active_ticket_for_user(user_db_id, category=None):
    with get_conn() as conn, conn.cursor() as cur:
        if category:
            cur.execute(
                'SELECT "Id" FROM "SupportTickets" '
                'WHERE "UserId"=%s AND "Status"=\'open\' '
                'AND COALESCE("Category", \'other\')=%s '
                'ORDER BY "Id" DESC LIMIT 1',
                (user_db_id, str(category)),
            )
        else:
            cur.execute(
                'SELECT "Id" FROM "SupportTickets" '
                'WHERE "UserId"=%s AND "Status"=\'open\' ORDER BY "Id" DESC LIMIT 1',
                (user_db_id,),
            )
        row = cur.fetchone()
        return row[0] if row else None


# ─── KYC (احراز برای بسته‌های گران — فقط درگاه) ────────────────────────────────
# احرازِ پیش از پرداختِ بسته‌های بزرگ جای خودش را به احراز هویتِ بعد از پرداخت
# (claim_identity_hold) داده است؛ احرازهای تاییدشدهٔ قبلی هنوز معتبرند.
KYC_REQUIRED_AMOUNTS = ()


def get_order_gem_amount(order_id):
    """مقدار جم سفارش (Amount بسته)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT p."Amount" FROM "GemOrderInfo" g '
            'JOIN "GemPackages" p ON p."Id"=g."GemPackageId" '
            'WHERE g."OrderId"=%s LIMIT 1',
            (order_id,),
        )
        row = cur.fetchone()
        return int(row[0]) if row else None


def order_requires_kyc(order_id) -> bool:
    amount = get_order_gem_amount(order_id)
    return amount in KYC_REQUIRED_AMOUNTS


def get_kyc_status(telegram_id=None, user_db_id=None) -> str:
    """none | pending | approved | rejected"""
    with get_conn() as conn, conn.cursor() as cur:
        if telegram_id is not None:
            cur.execute(
                'SELECT COALESCE("KycStatus", \'none\') FROM "Users" WHERE "TelegramId"=%s',
                (str(telegram_id),),
            )
        else:
            cur.execute(
                'SELECT COALESCE("KycStatus", \'none\') FROM "Users" WHERE "Id"=%s',
                (user_db_id,),
            )
        row = cur.fetchone()
        return (row[0] if row else 'none') or 'none'


def is_kyc_approved(telegram_id) -> bool:
    return get_kyc_status(telegram_id=telegram_id) == 'approved'


def set_kyc_status(telegram_id, status, code=None, reject_reason=''):
    tg = str(telegram_id)
    with get_conn() as conn, conn.cursor() as cur:
        if status == 'approved':
            cur.execute(
                'UPDATE "Users" SET "KycStatus"=\'approved\', "KycVerifiedAt"=now(), '
                '"KycRejectReason"=\'\' WHERE "TelegramId"=%s',
                (tg,),
            )
        elif status == 'pending':
            cur.execute(
                'UPDATE "Users" SET "KycStatus"=\'pending\', "KycCode"=%s, '
                '"KycRejectReason"=\'\' WHERE "TelegramId"=%s',
                (code or '', tg),
            )
        elif status == 'rejected':
            cur.execute(
                'UPDATE "Users" SET "KycStatus"=\'rejected\', "KycRejectReason"=%s, '
                '"KycVerifiedAt"=NULL WHERE "TelegramId"=%s',
                (reject_reason or '', tg),
            )
        else:
            cur.execute(
                'UPDATE "Users" SET "KycStatus"=\'none\', "KycCode"=\'\', '
                '"KycRejectReason"=\'\', "KycVerifiedAt"=NULL WHERE "TelegramId"=%s',
                (tg,),
            )
        conn.commit()


def set_kyc_code(telegram_id, code):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "Users" SET "KycCode"=%s WHERE "TelegramId"=%s',
            (code or '', str(telegram_id)),
        )
        conn.commit()


def get_kyc_code(telegram_id) -> str:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT COALESCE("KycCode", \'\') FROM "Users" WHERE "TelegramId"=%s',
            (str(telegram_id),),
        )
        row = cur.fetchone()
        return (row[0] if row else '') or ''


# ─── Free Fire orders fulfilled with temporary account access ────────────────
def count_ready_credential_orders():
    """تعداد سفارش‌های اطلاعاتی آماده‌ی بررسی ادمین."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            '''SELECT COUNT(*) FROM "GemOrderInfo" g
               JOIN "Orders" o ON o."Id"=g."OrderId"
               WHERE g."PurchaseType"='by_credentials'
                 AND g."CredentialStatus"='ready'
                 AND o."Status" IN ('paid','processing')'''
        )
        return int(cur.fetchone()[0] or 0)


def list_credential_orders(limit=30, *, paid_only=False):
    with get_conn() as conn, conn.cursor() as cur:
        paid_filter = ''
        if paid_only:
            paid_filter = (
                " AND o.\"Status\" IN ('paid','processing') "
                " AND COALESCE(g.\"CredentialStatus\",'') "
                " NOT IN ('awaiting_payment','deleted') "
            )
        cur.execute(
            '''SELECT o."Id",o."TelegramId",o."TotalAmount",o."Status",
                      p."Title",g."LoginMethod",g."CredentialStatus",
                      g."CredentialTwoFactorEnabled",u."TelegramUsername",
                      o."CreatedAt",COALESCE(oi."Quantity",1)
               FROM "GemOrderInfo" g
               JOIN "Orders" o ON o."Id"=g."OrderId"
               JOIN "GemPackages" p ON p."Id"=g."GemPackageId"
               LEFT JOIN "OrderItems" oi ON oi."Id"=g."OrderItemId"
               LEFT JOIN "Users" u ON u."Id"=o."UserId"
               WHERE g."PurchaseType"='by_credentials'
               ''' + paid_filter + '''
               ORDER BY CASE g."CredentialStatus"
                          WHEN 'ready' THEN 0 WHEN 'needs_info' THEN 1
                          WHEN 'awaiting_payment' THEN 2 ELSE 3 END,
                        o."Id" DESC LIMIT %s''',
            (max(1, min(int(limit), 100)),),
        )
        return cur.fetchall()


def get_credential_order(order_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            '''SELECT o."Id",o."TelegramId",o."TotalAmount",o."Status",
                      p."Title",p."PlanType",g."LoginMethod",
                      g."CredentialCiphertext",g."CredentialStatus",
                      g."CredentialTwoFactorEnabled",g."CredentialAdminNote",
                      g."CredentialViewedAt",g."CredentialDeletedAt",
                      u."TelegramUsername",u."FirstName",u."LastName",g."Id",
                      COALESCE(oi."Quantity",1),g."GameUID"
               FROM "GemOrderInfo" g
               JOIN "Orders" o ON o."Id"=g."OrderId"
               JOIN "GemPackages" p ON p."Id"=g."GemPackageId"
               LEFT JOIN "OrderItems" oi ON oi."Id"=g."OrderItemId"
               LEFT JOIN "Users" u ON u."Id"=o."UserId"
               WHERE o."Id"=%s AND g."PurchaseType"='by_credentials' ''',
            (int(order_id),),
        )
        return cur.fetchone()


def mark_credential_viewed(order_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "GemOrderInfo" SET "CredentialViewedAt"=now() '
            'WHERE "OrderId"=%s AND "PurchaseType"=\'by_credentials\' '
            'AND "CredentialCiphertext" IS NOT NULL',
            (int(order_id),),
        )
        conn.commit()
        return cur.rowcount == 1


def admin_complete_credential_order(order_id, admin_note=''):
    """Complete a paid manual order and irreversibly erase its login secret."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            '''SELECT o."Status",o."TelegramId",g."CredentialStatus"
               FROM "Orders" o JOIN "GemOrderInfo" g ON g."OrderId"=o."Id"
               WHERE o."Id"=%s AND g."PurchaseType"='by_credentials'
               FOR UPDATE OF o,g''',
            (int(order_id),),
        )
        row = cur.fetchone()
        if not row:
            return False, None, 'سفارش اطلاعاتی پیدا نشد.'
        if row[0] in ('delivered', 'completed') and row[2] == 'completed':
            return True, row[1], 'already'
        if row[0] not in ('paid', 'processing'):
            return False, row[1], 'فقط سفارش پرداخت‌شده قابل تکمیل است.'
        cur.execute(
            '''UPDATE "GemOrderInfo" SET "CredentialStatus"='completed',
                      "CredentialAdminNote"=%s,"CredentialCiphertext"=NULL,
                      "CredentialDeletedAt"=now(),"CredentialUpdatedAt"=now(),
                      "G2BulkStatus"='COMPLETED'
               WHERE "OrderId"=%s AND "PurchaseType"='by_credentials' ''',
            (str(admin_note or '')[:500], int(order_id)),
        )
        cur.execute(
            'UPDATE "Orders" SET "Status"=\'delivered\' WHERE "Id"=%s',
            (int(order_id),),
        )
        conn.commit()
        return True, row[1], 'completed'


def admin_reject_credential_info(order_id, admin_note=''):
    """Mark access data as incomplete but keep ciphertext until delivery/refund.

    Admin may still need the same login details while coordinating with the buyer.
    Secrets are wiped only on successful delivery or wallet refund/cancel.
    """
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            '''SELECT o."Status",o."TelegramId"
               FROM "Orders" o JOIN "GemOrderInfo" g ON g."OrderId"=o."Id"
               WHERE o."Id"=%s AND g."PurchaseType"='by_credentials'
               FOR UPDATE OF o,g''',
            (int(order_id),),
        )
        row = cur.fetchone()
        if not row:
            return False, None, 'سفارش اطلاعاتی پیدا نشد.'
        if row[0] not in ('paid', 'processing'):
            return False, row[1], 'فقط سفارش پرداخت‌شده قابل بررسی است.'
        cur.execute(
            '''UPDATE "GemOrderInfo" SET "CredentialStatus"='needs_info',
                      "CredentialAdminNote"=%s,"CredentialUpdatedAt"=now()
               WHERE "OrderId"=%s AND "PurchaseType"='by_credentials' ''',
            (str(admin_note or 'اطلاعات ورود صحیح یا کامل نیست.')[:500], int(order_id)),
        )
        cur.execute(
            'UPDATE "Orders" SET "Status"=\'processing\' WHERE "Id"=%s',
            (int(order_id),),
        )
        conn.commit()
        return True, row[1], 'needs_info'


# ─── سهم ادمین جم با اطلاعات (۴۰٪ سود بسته) ───────────────────────────────


def credential_admin_share_percent() -> int:
    raw = str(get_setting('credential_admin_share_percent', '40') or '40')
    try:
        return max(1, min(100, int(raw.replace('%', '').replace('٪', ''))))
    except (TypeError, ValueError):
        return 40


def _credential_profit_inputs_for_bot_info(info_id, order_id):
    """(sale, cost_usd, rate, title) از snapshot پرداخت؛ وگرنه بازسازی محافظه‌کارانه."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT p."SaleAmountToman",p."SupplierCostUsd",p."UsdTomanRate",'
            'gp."Title",gp."Amount",gp."PlanType",'
            'oi."Price",oi."Quantity",o."TotalAmount",o."DiscountAmount" '
            'FROM "GemOrderInfo" g '
            'JOIN "Orders" o ON o."Id"=g."OrderId" '
            'JOIN "GemPackages" gp ON gp."Id"=g."GemPackageId" '
            'LEFT JOIN "OrderItems" oi ON oi."Id"=g."OrderItemId" '
            'LEFT JOIN "OrderProfitSnapshots" p ON p."GemOrderInfoId"=g."Id" '
            'WHERE g."Id"=%s AND g."OrderId"=%s AND g."PurchaseType"=\'by_credentials\'',
            (int(info_id), int(order_id)),
        )
        row = cur.fetchone()
    if not row:
        return None
    title = row[3] or 'جم با اطلاعات'
    if row[0] and row[1] and row[2]:
        return int(row[0]), Decimal(str(row[1])), int(row[2]), title
    # بدون snapshot: فروش از قلم سفارش؛ هزینه از تنظیم بسته؛ نرخ از فرمول قیمت.
    unit = int(row[6] or 0)
    qty = max(1, int(row[7] or 1))
    sale = unit * qty
    if sale <= 0:
        sale = max(0, int(row[8] or 0) - int(row[9] or 0))
    cost = credential_cost_for_package(row[4], row[5])
    if not cost or sale <= 0:
        return None
    profit_pct = credential_profit_for_package(row[4], row[5])
    # sale ≈ round_1000(cost * rate * (1+p/100)) → نرخ تقریبی لحظهٔ قیمت‌گذاری
    factor = Decimal(1) + (Decimal(profit_pct) / Decimal(100))
    from decimal import ROUND_HALF_UP
    rate = int((Decimal(sale) / (Decimal(cost) * factor))
               .quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    if rate <= 0:
        snap = profitability.get_purchase_rate_snapshot()
        rate = int(snap.get('rate') or 0) if snap.get('ok') else 0
    if rate <= 0:
        return None
    return sale, Decimal(cost), rate, title


def record_credential_commission_bot(order_id, *, admin_tg='', already=False):
    """بعد از «انجام شد» ربات: برای هر قلم اطلاعاتی یک ردیف طلب بساز.

    خروجی: لیست dictهای ساخته‌شده/موجود (خالی اگر چیزی برای ثبت نبود).
    """
    if already:
        # اگر قبلاً تکمیل شده، فقط ردیف‌های موجود را برگردان.
        return list_credential_commissions_for_ref('bot', str(int(order_id)))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT g."Id" FROM "GemOrderInfo" g '
            'WHERE g."OrderId"=%s AND g."PurchaseType"=\'by_credentials\'',
            (int(order_id),),
        )
        info_ids = [int(r[0]) for r in cur.fetchall()]
    created = []
    for info_id in info_ids:
        inputs = _credential_profit_inputs_for_bot_info(info_id, order_id)
        if not inputs:
            _LOG.warning('credential commission skipped bot order=%s info=%s (no inputs)',
                         order_id, info_id)
            continue
        sale, cost_usd, rate, title = inputs
        row = _insert_credential_commission(
            source='bot',
            order_ref=f'{int(order_id)}:{int(info_id)}',
            order_label=f'ربات #{int(order_id)}',
            title=title,
            admin_tg=admin_tg,
            sale_toman=sale,
            cost_usd=cost_usd,
            usd_rate=rate,
        )
        if row:
            created.append(row)
    return created


def record_credential_commission_site(
    *, info_id, order_id, sale_toman, cost_usd, title='', admin_tg='',
    plan_type='', amount=0, tracking='', already=False,
):
    """بعد از تکمیل سفارش سایت در ربات."""
    ref = f'site:{int(info_id)}'
    if already:
        existing = list_credential_commissions_for_ref('site', ref)
        if existing:
            return existing
    sale = int(sale_toman or 0)
    try:
        cost = Decimal(str(cost_usd)) if cost_usd not in (None, '') else None
    except (InvalidOperation, TypeError, ValueError):
        cost = None
    if cost is None or cost <= 0:
        cost = credential_cost_for_package(amount, plan_type)
    if not cost or sale <= 0:
        _LOG.warning('credential commission skipped site info=%s (sale=%s cost=%s)',
                     info_id, sale, cost)
        return []
    from decimal import ROUND_HALF_UP
    profit_pct = credential_profit_for_package(amount, plan_type)
    factor = Decimal(1) + (Decimal(profit_pct) / Decimal(100))
    rate = int((Decimal(sale) / (Decimal(cost) * factor))
               .quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    if rate <= 0:
        snap = profitability.get_purchase_rate_snapshot()
        rate = int(snap.get('rate') or 0) if snap.get('ok') else 0
    if rate <= 0:
        return []
    label = f'سایت {tracking or ("#" + str(int(order_id)))}'
    row = _insert_credential_commission(
        source='site',
        order_ref=ref,
        order_label=label,
        title=title or 'جم با اطلاعات سایت',
        admin_tg=admin_tg,
        sale_toman=sale,
        cost_usd=cost,
        usd_rate=rate,
    )
    return [row] if row else []


def _insert_credential_commission(
    *, source, order_ref, order_label, title, admin_tg, sale_toman, cost_usd, usd_rate,
):
    share = credential_admin_share_percent()
    try:
        supplier_toman, gross = profitability.calculate_gross_profit(
            sale_toman, cost_usd, usd_rate)
    except ValueError:
        return None
    commission = max(0, int(gross) * share // 100)
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "CredentialCommissionLedger" '
            '("Source","OrderRef","OrderLabel","Title","AdminTelegramId",'
            '"SaleToman","SupplierCostUsd","UsdTomanRate","GrossProfitToman",'
            '"SharePercent","CommissionToman","Status") '
            'VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,\'owed\') '
            'ON CONFLICT ("Source","OrderRef") DO NOTHING '
            'RETURNING "Id","Source","OrderRef","OrderLabel","Title",'
            '"AdminTelegramId","SaleToman","SupplierCostUsd","UsdTomanRate",'
            '"GrossProfitToman","SharePercent","CommissionToman","Status",'
            '"SettledAt","CreatedAt"',
            (
                source, str(order_ref)[:64], str(order_label)[:80],
                str(title or '')[:190], str(admin_tg or '')[:64],
                int(sale_toman), Decimal(str(cost_usd)), int(usd_rate),
                int(gross), share, commission,
            ),
        )
        row = cur.fetchone()
        if not row:
            cur.execute(
                'SELECT "Id","Source","OrderRef","OrderLabel","Title",'
                '"AdminTelegramId","SaleToman","SupplierCostUsd","UsdTomanRate",'
                '"GrossProfitToman","SharePercent","CommissionToman","Status",'
                '"SettledAt","CreatedAt" '
                'FROM "CredentialCommissionLedger" '
                'WHERE "Source"=%s AND "OrderRef"=%s',
                (source, str(order_ref)[:64]),
            )
            row = cur.fetchone()
        conn.commit()
    return _commission_row_dict(row) if row else None


def _commission_row_dict(row):
    if not row:
        return None
    return {
        'id': int(row[0]),
        'source': row[1],
        'order_ref': row[2],
        'order_label': row[3],
        'title': row[4],
        'admin_tg': row[5],
        'sale': int(row[6] or 0),
        'cost_usd': Decimal(str(row[7] or 0)),
        'usd_rate': int(row[8] or 0),
        'gross_profit': int(row[9] or 0),
        'share_percent': int(row[10] or 40),
        'commission': int(row[11] or 0),
        'status': row[12],
        'settled_at': row[13],
        'created_at': row[14],
    }


def list_credential_commissions_for_ref(source, order_ref_prefix):
    """ردیف‌های یک سفارش (ربات ممکن است چند قلم داشته باشد)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","Source","OrderRef","OrderLabel","Title",'
            '"AdminTelegramId","SaleToman","SupplierCostUsd","UsdTomanRate",'
            '"GrossProfitToman","SharePercent","CommissionToman","Status",'
            '"SettledAt","CreatedAt" '
            'FROM "CredentialCommissionLedger" '
            'WHERE "Source"=%s AND ("OrderRef"=%s OR "OrderRef" LIKE %s) '
            'ORDER BY "Id"',
            (source, str(order_ref_prefix), str(order_ref_prefix) + ':%'),
        )
        return [_commission_row_dict(r) for r in cur.fetchall()]


def credential_commission_summary():
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT '
            'COUNT(*) FILTER (WHERE "Status"=\'owed\'),'
            'COALESCE(SUM("CommissionToman") FILTER (WHERE "Status"=\'owed\'),0),'
            'COUNT(*) FILTER (WHERE "Status"=\'settled\'),'
            'COALESCE(SUM("CommissionToman") FILTER (WHERE "Status"=\'settled\'),0) '
            'FROM "CredentialCommissionLedger"'
        )
        owed_n, owed_sum, settled_n, settled_sum = cur.fetchone()
    return {
        'owed_count': int(owed_n or 0),
        'owed_sum': int(owed_sum or 0),
        'settled_count': int(settled_n or 0),
        'settled_sum': int(settled_sum or 0),
    }


def list_credential_commissions(*, status='owed', limit=20):
    status = str(status or 'owed')
    if status not in ('owed', 'settled', 'all'):
        status = 'owed'
    with get_conn() as conn, conn.cursor() as cur:
        if status == 'all':
            cur.execute(
                'SELECT "Id","Source","OrderRef","OrderLabel","Title",'
                '"AdminTelegramId","SaleToman","SupplierCostUsd","UsdTomanRate",'
                '"GrossProfitToman","SharePercent","CommissionToman","Status",'
                '"SettledAt","CreatedAt" '
                'FROM "CredentialCommissionLedger" ORDER BY "Id" DESC LIMIT %s',
                (max(1, min(int(limit), 50)),),
            )
        else:
            cur.execute(
                'SELECT "Id","Source","OrderRef","OrderLabel","Title",'
                '"AdminTelegramId","SaleToman","SupplierCostUsd","UsdTomanRate",'
                '"GrossProfitToman","SharePercent","CommissionToman","Status",'
                '"SettledAt","CreatedAt" '
                'FROM "CredentialCommissionLedger" WHERE "Status"=%s '
                'ORDER BY "Id" DESC LIMIT %s',
                (status, max(1, min(int(limit), 50))),
            )
        return [_commission_row_dict(r) for r in cur.fetchall()]


def get_credential_commission(commission_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","Source","OrderRef","OrderLabel","Title",'
            '"AdminTelegramId","SaleToman","SupplierCostUsd","UsdTomanRate",'
            '"GrossProfitToman","SharePercent","CommissionToman","Status",'
            '"SettledAt","CreatedAt" '
            'FROM "CredentialCommissionLedger" WHERE "Id"=%s',
            (int(commission_id),),
        )
        return _commission_row_dict(cur.fetchone())


def settle_credential_commissions(ids, *, settled_by='', note=''):
    """تسویهٔ چند ردیف طلب. خروجی: (ok, settled_rows, total, error)."""
    ids = [int(i) for i in (ids or []) if str(i).isdigit() or isinstance(i, int)]
    if not ids:
        return False, [], 0, 'ردیفی انتخاب نشده.'
    who = str(settled_by or '')[:64]
    note = str(note or '')[:200]
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "CredentialCommissionLedger" '
            'SET "Status"=\'settled\',"SettledAt"=now(),"SettledBy"=%s,'
            '"SettlementNote"=%s '
            'WHERE "Id"=ANY(%s) AND "Status"=\'owed\' '
            'RETURNING "Id","Source","OrderRef","OrderLabel","Title",'
            '"AdminTelegramId","SaleToman","SupplierCostUsd","UsdTomanRate",'
            '"GrossProfitToman","SharePercent","CommissionToman","Status",'
            '"SettledAt","CreatedAt"',
            (who, note, ids),
        )
        rows = [_commission_row_dict(r) for r in cur.fetchall()]
        conn.commit()
    total = sum(int(r['commission']) for r in rows)
    if not rows:
        return False, [], 0, 'چیزی برای تسویه نبود (شاید قبلاً تسویه شده).'
    return True, rows, total, ''


def settle_all_owed_credential_commissions(*, settled_by='', note=''):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id" FROM "CredentialCommissionLedger" WHERE "Status"=\'owed\' '
            'ORDER BY "Id"'
        )
        ids = [int(r[0]) for r in cur.fetchall()]
    return settle_credential_commissions(ids, settled_by=settled_by, note=note)



# ─── Bank card verification (one-time, before card-to-card) ────────────────
# هر کارت یک‌بار با عکس و شمارهٔ موبایلِ خودِ حساب تلگرام ثبت و تایید می‌شود.
# کارت‌به‌کارت فقط از کارتِ تاییدشده؛ بدون این، کارتِ دزدی پول می‌ریخت و
# حسابِ بانکیِ فروشگاه با شکایتِ صاحب کارت مسدود می‌شد.

def card_kyc_state(telegram_id) -> str:
    """approved | pending | rejected | none"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Status" FROM "CardVerifications" WHERE "TelegramId"=%s',
            (str(telegram_id),),
        )
        states = {row[0] for row in cur.fetchall()}
    for state in ('approved', 'pending', 'rejected'):
        if state in states:
            return state
    return 'none'


def approved_cards(telegram_id):
    """[(Id, CardNumber, HolderName)] — جدیدترین اول."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "CardNumber", "HolderName" FROM "CardVerifications" '
            'WHERE "TelegramId"=%s AND "Status"=\'approved\' '
            'ORDER BY "ReviewedAt" DESC NULLS LAST, "Id" DESC',
            (str(telegram_id),),
        )
        return cur.fetchall()


def card_owned_by_other(telegram_id, card_number) -> bool:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT 1 FROM "CardVerifications" WHERE "CardNumber"=%s AND "TelegramId"<>%s '
            'AND "Status" IN (\'pending\', \'approved\') LIMIT 1',
            (card_number, str(telegram_id)),
        )
        return cur.fetchone() is not None


def submit_card_verification(telegram_id, card_number, holder_name, phone, photo_file_id,
                             resume_callback=''):
    """ثبت یا ارسالِ دوبارهٔ کارتِ ردشده. خروجی: (Id, Status)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "CardVerifications" ("TelegramId", "CardNumber", "HolderName", '
            '"Phone", "PhotoFileId", "Status", "ResumeCallback") '
            'VALUES (%s,%s,%s,%s,%s,\'pending\',%s) '
            'ON CONFLICT ("TelegramId", "CardNumber") DO UPDATE SET '
            '"HolderName"=EXCLUDED."HolderName", "Phone"=EXCLUDED."Phone", '
            '"PhotoFileId"=EXCLUDED."PhotoFileId", "ResumeCallback"=EXCLUDED."ResumeCallback", '
            '"Status"=CASE WHEN "CardVerifications"."Status"=\'approved\' THEN \'approved\' '
            'ELSE \'pending\' END, "RejectReason"=\'\', '
            '"CreatedAt"=CASE WHEN "CardVerifications"."Status"=\'approved\' '
            'THEN "CardVerifications"."CreatedAt" ELSE now() END '
            'RETURNING "Id", "Status"',
            (str(telegram_id), card_number, (holder_name or '')[:120], (phone or '')[:20],
             (photo_file_id or '')[:255], (resume_callback or '')[:64]),
        )
        row = cur.fetchone()
        conn.commit()
        return int(row[0]), row[1]


def get_card_verification(card_id):
    """(Id, TelegramId, CardNumber, HolderName, Phone, PhotoFileId, Status, ResumeCallback, ReviewedBy)"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "TelegramId", "CardNumber", "HolderName", "Phone", "PhotoFileId", '
            '"Status", "ResumeCallback", "ReviewedBy" FROM "CardVerifications" WHERE "Id"=%s',
            (int(card_id),),
        )
        return cur.fetchone()


def review_card_verification(card_id, *, approve, reviewer='', reason=''):
    """فقط یک‌بار از pending خارج می‌شود. خروجی: True اگر همین فراخوان تصمیم گرفت."""
    status = 'approved' if approve else 'rejected'
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "CardVerifications" SET "Status"=%s, "RejectReason"=%s, '
            '"ReviewedBy"=%s, "ReviewedAt"=now() '
            'WHERE "Id"=%s AND "Status"=\'pending\' RETURNING "TelegramId", "CardNumber"',
            (status, (reason or '')[:255], (reviewer or '')[:120], int(card_id)),
        )
        row = cur.fetchone()
        if row and approve:
            # همان ستون‌هایی که فهرست «کاربران کارت‌دار» پنل ادمین می‌خواند.
            cur.execute(
                'UPDATE "Users" SET "CardVerified"=true, "CardNumber"=%s WHERE "TelegramId"=%s',
                (row[1], row[0]),
            )
        conn.commit()
        return row is not None


def get_order_for_tracking(order_id):
    """(Id, UserId, TelegramId, TotalAmount, Status, PaymentMethod, CreatedAt, WalletPaid)"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id", "UserId", "TelegramId", "TotalAmount", "Status", "PaymentMethod", '
            '"CreatedAt", COALESCE("WalletPaid", 0) FROM "Orders" WHERE "Id"=%s',
            (int(order_id),),
        )
        return cur.fetchone()



# ─── Gateway ↔ verified card ─────────────────────────────────────────────────

def bind_gateway_card(authority, telegram_id, card_number):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "GatewayCardBindings" ("Authority", "TelegramId", "CardNumber") '
            'VALUES (%s,%s,%s) ON CONFLICT ("Authority") DO NOTHING',
            (str(authority)[:100], str(telegram_id), str(card_number)[:16]),
        )
        conn.commit()


def get_gateway_card_binding(authority):
    """(Authority, TelegramId, CardNumber, Status) یا None"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Authority", "TelegramId", "CardNumber", "Status" '
            'FROM "GatewayCardBindings" WHERE "Authority"=%s',
            (str(authority or '')[:100],),
        )
        return cur.fetchone()


def mark_gateway_mismatch(authority, paid_card_pan, ref_id, amount, reversed_ok):
    """True اگر همین فراخوان وضعیت را mismatch کرد (یک‌بار برای هر لینک)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "GatewayCardBindings" SET "Status"=\'mismatch\', "PaidCardPan"=%s, '
            '"RefId"=%s, "Amount"=%s, "Reversed"=%s '
            'WHERE "Authority"=%s AND "Status"=\'bound\' RETURNING 1',
            (str(paid_card_pan or '')[:32], str(ref_id or '')[:64], int(amount or 0),
             bool(reversed_ok), str(authority)[:100]),
        )
        changed = cur.fetchone() is not None
        conn.commit()
        return changed


def list_unnotified_gateway_mismatches(limit=20):
    """[(Authority, TelegramId, CardNumber, PaidCardPan, RefId, Amount, Reversed)]"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Authority", "TelegramId", "CardNumber", "PaidCardPan", "RefId", "Amount", '
            '"Reversed" FROM "GatewayCardBindings" WHERE "Status"=\'mismatch\' '
            'AND NOT "Notified" ORDER BY "CreatedAt" LIMIT %s',
            (int(limit),),
        )
        return cur.fetchall()


def mark_gateway_mismatch_notified(authority):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('UPDATE "GatewayCardBindings" SET "Notified"=true WHERE "Authority"=%s',
                    (str(authority)[:100],))
        conn.commit()


def import_site_verified_card(telegram_id, card_number, holder_name, phone):
    """کارتی که سایت برای همین شماره تایید کرده، در ربات هم تاییدشده ثبت می‌شود.

    خروجی False یعنی کارت روی حساب تلگرامِ دیگری ثبت است و وارد نشد.
    """
    if card_owned_by_other(telegram_id, card_number):
        return False
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "CardVerifications" ("TelegramId", "CardNumber", "HolderName", "Phone", '
            '"Status", "ReviewedBy", "ReviewedAt") VALUES (%s,%s,%s,%s,\'approved\','
            '\'احراز سایت\', now()) ON CONFLICT ("TelegramId", "CardNumber") DO UPDATE SET '
            '"Status"=\'approved\', "ReviewedBy"=\'احراز سایت\', "ReviewedAt"=now(), '
            '"HolderName"=EXCLUDED."HolderName", "Phone"=EXCLUDED."Phone"',
            (str(telegram_id), card_number, (holder_name or '')[:120], (phone or '')[:20]),
        )
        cur.execute('UPDATE "Users" SET "CardVerified"=true, "CardNumber"=%s WHERE "TelegramId"=%s',
                    (card_number, str(telegram_id)))
        conn.commit()
        return True


# ─── احراز هویت بعد از پرداخت ───────────────────────────────────────────────
# پیش از پرداخت هیچ مدرکی خواسته نمی‌شود. اگر جمع خریدهای پرداخت‌شدهٔ یک
# خریدارِ احرازنشده در چند روز اخیر (با همین سفارش) به سقف برسد، سفارش
# «kyc_hold» می‌ماند و تحویل نمی‌شود تا شماره و عکس کارت بانکی، و کارت ملی یا
# شناسنامه کنار دست‌نوشته را بفرستد و ادمین تایید کند. همان قاعدهٔ سایت
# (account/identity.py). وضعیتِ جدا یعنی حلقهٔ پیگیری تحویل، هشدارِ سفارشِ
# گیرکرده و ریفاندِ خودکار سراغش نمی‌روند.

# اگر متن قوانین یا قاعدهٔ احراز عوض شد، این عدد را بالا ببر تا همه دوباره بپذیرند.
TERMS_VERSION = 1
_IDENTITY_LOCK_NS = 41829
# سفارش‌هایی که پولشان رسیده و برنگشته — «خرید» در قاعدهٔ سقف.
_IDENTITY_SPENT_STATUSES = ['processing', 'paid', 'delivered', 'completed', 'kyc_hold']


def identity_threshold_toman():
    raw = get_setting('identity_threshold_toman', '') or os.getenv('IDENTITY_THRESHOLD_TOMAN', '')
    try:
        return max(0, int(str(raw or '1000000').replace(',', '').strip()))
    except ValueError:
        return 1_000_000


def identity_window_days():
    raw = get_setting('identity_window_days', '') or os.getenv('IDENTITY_WINDOW_DAYS', '')
    try:
        return max(1, int(str(raw or '4').strip()))
    except ValueError:
        return 4


LEVEL_PHOTOS = 1
LEVEL_VIDEO = 2


def identity_video_threshold_toman():
    """از این مبلغِ در خطر، ویدیوی احراز هم لازم است (هیچ‌وقت پایین‌تر از سطح ۱)."""
    raw = (get_setting('identity_video_threshold_toman', '')
           or os.getenv('IDENTITY_VIDEO_THRESHOLD_TOMAN', ''))
    try:
        value = int(str(raw or '3000000').replace(',', '').strip())
    except ValueError:
        value = 3_000_000
    return max(identity_threshold_toman(), value)


def identity_topup_window_days():
    raw = get_setting('identity_topup_window_days', '') or os.getenv('IDENTITY_TOPUP_WINDOW_DAYS', '')
    try:
        return max(1, int(str(raw or '30').strip()))
    except ValueError:
        return 30


def identity_level_for_amount(amount):
    amount = int(amount or 0)
    if amount >= identity_video_threshold_toman():
        return LEVEL_VIDEO
    if amount >= identity_threshold_toman():
        return LEVEL_PHOTOS
    return 0


def _identity_level_cur(cur, tg):
    """سطحِ تاییدشدهٔ خریدار: ۰، ۱ (عکس) یا ۲ (عکس + ویدیو)."""
    cur.execute('SELECT "ApprovedLevel","Status" FROM "IdentityVerifications" WHERE "TelegramId"=%s',
                (tg,))
    row = cur.fetchone()
    level = 0
    if row:
        level = int(row[0] or 0) or (LEVEL_PHOTOS if row[1] == 'approved' else 0)
    if level:
        return level
    # احرازِ قدیمیِ درگاه (کارت ملی + کارت بانکی + دست‌نوشته) هم سطح ۱ است.
    cur.execute('SELECT 1 FROM "Users" WHERE "TelegramId"=%s AND "KycStatus"=\'approved\' LIMIT 1',
                (tg,))
    return LEVEL_PHOTOS if cur.fetchone() else 0


def _identity_approved_cur(cur, tg):
    return _identity_level_cur(cur, tg) >= LEVEL_PHOTOS


def _identity_topups_cur(cur, tg, days):
    """شارژهای پرداخت‌شدهٔ کیف پول که خودِ خریدار آورده (درگاه یا کارت‌به‌کارت).

    فقط ردیف‌هایی که مبلغِ مورد انتظارِ پرداخت دارند؛ برگشتِ سفارش و شارژِ دستیِ
    ادمین این ستون را ندارند.
    """
    cur.execute(
        'SELECT COALESCE(SUM(wt."Amount"),0) FROM "WalletTransactions" wt '
        'JOIN "Wallets" w ON w."Id"=wt."WalletId" JOIN "Users" u ON u."Id"=w."UserId" '
        'WHERE u."TelegramId"=%s AND wt."Kind"=\'charge\' AND wt."IsPaid" '
        'AND wt."PaymentExpectedAmount" IS NOT NULL '
        'AND wt."CreatedAt">=now()-make_interval(days => %s)',
        (tg, int(days)),
    )
    return int(cur.fetchone()[0] or 0)


def _identity_spent_cur(cur, tg, days, exclude_order_id=None):
    cur.execute(
        'SELECT COALESCE(SUM("TotalAmount"-COALESCE("DiscountAmount",0)),0) FROM "Orders" '
        'WHERE "TelegramId"=%s AND "PaymentVerifiedAt" IS NOT NULL AND "Status"=ANY(%s) '
        'AND "CreatedAt">=now()-make_interval(days => %s) AND "Id"<>%s',
        (tg, _IDENTITY_SPENT_STATUSES, int(days), int(exclude_order_id or 0)),
    )
    return int(cur.fetchone()[0] or 0)


def identity_needed_level(telegram_id) -> int:
    """سطحی که سفارش‌های منتظرِ این خریدار می‌خواهند (۰ اگر سفارشی منتظر نیست)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT MAX(COALESCE("KycLevel",1)) FROM "Orders" '
                    'WHERE "TelegramId"=%s AND "Status"=\'kyc_hold\'', (str(telegram_id),))
        row = cur.fetchone()
    return int(row[0] or 0) if row else 0


def identity_level(telegram_id) -> int:
    with get_conn() as conn, conn.cursor() as cur:
        return _identity_level_cur(cur, str(telegram_id))


def identity_state(telegram_id) -> str:
    """approved | pending | rejected | none — دربارهٔ سطحی که *الان* لازم است.

    کسی که سطح ۱ دارد ولی سفارشی منتظرِ سطح ۲ دارد «تاییدشده» نیست؛ ویدیو از
    او خواسته می‌شود.
    """
    tg = str(telegram_id)
    need = identity_needed_level(tg)
    with get_conn() as conn, conn.cursor() as cur:
        have = _identity_level_cur(cur, tg)
        if have and have >= max(need, LEVEL_PHOTOS):
            return 'approved'
        cur.execute('SELECT "Status","Level","ApprovedLevel" FROM "IdentityVerifications" '
                    'WHERE "TelegramId"=%s', (tg,))
        row = cur.fetchone()
    if not row:
        return 'none'
    status, level, approved_level = row[0], int(row[1] or 1), int(row[2] or 0)
    if status == 'pending':
        return 'pending'
    if status == 'rejected':
        return 'rejected'
    return 'none'


def identity_what_to_ask(telegram_id) -> dict:
    """چه چیزی از خریدار خواسته شود: {'photos', 'video', 'level'} — بدون حرفی از مبلغ."""
    need = identity_needed_level(telegram_id)
    have = identity_level(telegram_id)
    return {'photos': have < LEVEL_PHOTOS, 'video': need >= LEVEL_VIDEO and have < LEVEL_VIDEO,
            'level': max(need, LEVEL_PHOTOS)}


def is_identity_verified(telegram_id) -> bool:
    return identity_state(telegram_id) == 'approved'


def identity_recent_spend(telegram_id, *, exclude_order_id=None):
    days = identity_window_days()
    with get_conn() as conn, conn.cursor() as cur:
        return _identity_spent_cur(cur, str(telegram_id), days, exclude_order_id)


def claim_identity_hold(order_id) -> bool:
    """سفارشِ پرداخت‌شده تا احراز هویت صبر کند؟ True یعنی حالا «kyc_hold» است.

    تصمیم زیر قفلِ همان خریدار است تا دو پرداختِ هم‌زمان هر کدام جمعِ دیگری را
    ببینند. سفارشی که یک‌بار آزاد شده (KycReleasedAt) دوباره نگه داشته نمی‌شود.
    """
    days = identity_window_days()
    topup_days = identity_topup_window_days()
    with get_conn() as conn, conn.cursor() as cur:
        try:
            row, net_total, _payable = _locked_order_financials(cur, order_id)
        except ValueError:
            conn.rollback()
            return False
        tg, status = str(row[2] or '').strip(), row[6]
        if status == 'kyc_hold':
            conn.rollback()
            return True
        cur.execute('SELECT "KycReleasedAt" FROM "Orders" WHERE "Id"=%s', (int(order_id),))
        if cur.fetchone()[0] is not None or not tg:
            conn.rollback()
            return False
        cur.execute('SELECT pg_advisory_xact_lock(%s, hashtext(%s))', (_IDENTITY_LOCK_NS, tg))
        spent = _identity_spent_cur(cur, tg, days, exclude_order_id=order_id)
        # «مبلغِ در خطر»: خریدهای چند روز با همین سفارش، یا شارژهای کیف پولِ اخیر —
        # هر کدام بیشتر است. سه میلیون شارژ و بعد خریدِ کوچک، همان ویدیو را می‌خواهد.
        topups = _identity_topups_cur(cur, tg, topup_days)
        level = identity_level_for_amount(max(spent + int(net_total or 0), topups))
        if not level or _identity_level_cur(cur, tg) >= level:
            conn.rollback()
            return False
        cur.execute('UPDATE "Orders" SET "Status"=\'kyc_hold\', "KycHoldAt"=now(), "KycLevel"=%s '
                    'WHERE "Id"=%s', (int(level), int(order_id)))
        conn.commit()
        _LOG.warning('order %s held for identity level %s (tg=%s, spent=%s, order=%s, topups=%s)',
                     order_id, level, tg, spent, net_total, topups)
        return True


def claim_identity_hold_notice(order_id) -> bool:
    """فقط یک‌بار برای هر سفارش: «منتظر احراز هویت» به خریدار و ادمین."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('UPDATE "Orders" SET "KycHoldNotifiedAt"=now() WHERE "Id"=%s '
                    'AND "Status"=\'kyc_hold\' AND "KycHoldNotifiedAt" IS NULL RETURNING 1',
                    (int(order_id),))
        claimed = cur.fetchone() is not None
        conn.commit()
        return claimed


def list_identity_held_orders(telegram_id=None, limit=50):
    """[(Id, TelegramId, TotalAmount, DiscountAmount, PaymentMethod, KycHoldAt, KycLevel)]"""
    sql = ('SELECT "Id","TelegramId","TotalAmount",COALESCE("DiscountAmount",0),'
           '"PaymentMethod","KycHoldAt",COALESCE("KycLevel",1) FROM "Orders" '
           'WHERE "Status"=\'kyc_hold\'')
    params = []
    if telegram_id is not None:
        sql += ' AND "TelegramId"=%s'
        params.append(str(telegram_id))
    sql += ' ORDER BY "KycHoldAt" NULLS LAST, "Id" LIMIT %s'
    params.append(int(limit))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def release_identity_holds(telegram_id):
    """سفارش‌های منتظرِ این خریدار تا سطحِ تاییدشده‌اش به صف تحویل برمی‌گردند.

    سفارشی که ویدیو می‌خواهد و خریدار فقط سطح ۱ دارد، منتظر می‌ماند.
    خروجی: [order_id].
    """
    tg = str(telegram_id)
    with get_conn() as conn, conn.cursor() as cur:
        level = _identity_level_cur(cur, tg)
        cur.execute(
            'UPDATE "Orders" SET "Status"=\'processing\', "KycHoldAt"=NULL, "KycReleasedAt"=now() '
            'WHERE "TelegramId"=%s AND "Status"=\'kyc_hold\' AND COALESCE("KycLevel",1)<=%s '
            'RETURNING "Id"',
            (tg, int(level)),
        )
        ids = sorted(int(row[0]) for row in cur.fetchall())
        conn.commit()
        return ids


def reject_identity_hold_order(order_id, *, refund, reason='', reviewer=''):
    """ردِ سفارشِ منتظرِ احرازِ ربات. خروجی: (ok, refunded, error).

    refund=True همان «لغو + برگشت به کیف پول»؛ refund=False لغو بدون برگشتِ پول
    (کارتِ دزدی یا تقلب) که روی سفارش ثبت می‌شود.
    """
    who = (reviewer or 'ادمین')[:80]
    reason = ' '.join(str(reason or '').split())[:150]
    note = (('رد در احراز + برگشت به کیف پول' if refund else 'رد بدون بازگشت وجه')
            + f' ({who})' + (f': {reason}' if reason else ''))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT "Status" FROM "Orders" WHERE "Id"=%s', (int(order_id),))
        row = cur.fetchone()
    if not row or row[0] != 'kyc_hold':
        return False, 0, 'این سفارش دیگر منتظر احراز نیست.'
    return admin_cancel_stuck_order(order_id, refund=refund, allow_kyc_hold=True, note=note)


def release_identity_hold_order(order_id) -> bool:
    """آزادکردنِ یک سفارش بدون احراز — فقط به دستور ادمین."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "Orders" SET "Status"=\'processing\', "KycHoldAt"=NULL, "KycReleasedAt"=now() '
            'WHERE "Id"=%s AND "Status"=\'kyc_hold\' RETURNING 1',
            (int(order_id),),
        )
        freed = cur.fetchone() is not None
        conn.commit()
        return freed


def identity_card_owned_by_other(telegram_id, card_number) -> bool:
    """یک کارت، یک صاحب: کارتِ احرازشده یا در صفِ حسابِ تلگرامِ دیگر."""
    if card_owned_by_other(telegram_id, card_number):
        return True
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT 1 FROM "IdentityVerifications" WHERE "CardNumber"=%s AND "TelegramId"<>%s '
            'AND "Status" IN (\'pending\', \'approved\') LIMIT 1',
            (card_number, str(telegram_id)),
        )
        return cur.fetchone() is not None


def submit_identity_verification(telegram_id, card_number, phone, card_file_id,
                                 national_file_id, selfie_file_id='', video_file_id='', level=None):
    """ثبت یا جایگزینیِ مدارک. خروجی: (Id, Status).

    مدارکی که سطحش از قبل تایید شده تایید می‌ماند؛ ارسالِ سطحِ بالاتر (ویدیو) دوباره
    در صف می‌رود ولی سطحِ تاییدشدهٔ قبلی (ApprovedLevel) از دست نمی‌رود.
    سلفی دیگر خواسته نمی‌شود (خالی)؛ فقط مدارکِ قدیمی آن را دارند.
    """
    level = int(level or (LEVEL_VIDEO if video_file_id else LEVEL_PHOTOS))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "IdentityVerifications" ("TelegramId","CardNumber","Phone",'
            '"CardPhotoFileId","NationalCardFileId","SelfieFileId","VideoFileId","Level",'
            '"Status","Source") VALUES (%s,%s,%s,%s,%s,%s,%s,%s,\'pending\',\'bot\') '
            'ON CONFLICT ("TelegramId") DO UPDATE SET '
            '"CardNumber"=CASE WHEN "IdentityVerifications"."ApprovedLevel">=EXCLUDED."Level" '
            'THEN "IdentityVerifications"."CardNumber" ELSE EXCLUDED."CardNumber" END, '
            '"Phone"=EXCLUDED."Phone", '
            '"CardPhotoFileId"=COALESCE(NULLIF(EXCLUDED."CardPhotoFileId",\'\'),'
            '"IdentityVerifications"."CardPhotoFileId"), '
            '"NationalCardFileId"=COALESCE(NULLIF(EXCLUDED."NationalCardFileId",\'\'),'
            '"IdentityVerifications"."NationalCardFileId"), '
            '"SelfieFileId"=EXCLUDED."SelfieFileId", '
            '"VideoFileId"=COALESCE(NULLIF(EXCLUDED."VideoFileId",\'\'),'
            '"IdentityVerifications"."VideoFileId"), '
            '"Level"=GREATEST(EXCLUDED."Level","IdentityVerifications"."Level"*'
            '(CASE WHEN "IdentityVerifications"."Status"=\'pending\' THEN 1 ELSE 0 END)), '
            '"Source"=\'bot\', '
            '"Status"=CASE WHEN "IdentityVerifications"."ApprovedLevel">=EXCLUDED."Level" '
            'THEN \'approved\' ELSE \'pending\' END, "RejectReason"=\'\', '
            '"CreatedAt"=CASE WHEN "IdentityVerifications"."ApprovedLevel">=EXCLUDED."Level" '
            'THEN "IdentityVerifications"."CreatedAt" ELSE now() END '
            'RETURNING "Id","Status"',
            (str(telegram_id), str(card_number or '')[:16], (phone or '')[:20],
             (card_file_id or '')[:255], (national_file_id or '')[:255], (selfie_file_id or '')[:255],
             (video_file_id or '')[:255], level),
        )
        row = cur.fetchone()
        conn.commit()
        return int(row[0]), row[1]


def get_identity_verification(verification_id):
    """(Id, TelegramId, CardNumber, Phone, CardPhotoFileId, NationalCardFileId,
    SelfieFileId, Status, Source, RejectReason, ReviewedBy, ReviewedAt, CreatedAt,
    Level, ApprovedLevel, VideoFileId)"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","TelegramId","CardNumber","Phone","CardPhotoFileId","NationalCardFileId",'
            '"SelfieFileId","Status","Source","RejectReason","ReviewedBy","ReviewedAt","CreatedAt",'
            '"Level","ApprovedLevel","VideoFileId" '
            'FROM "IdentityVerifications" WHERE "Id"=%s',
            (int(verification_id),),
        )
        return cur.fetchone()


def get_identity_verification_by_tg(telegram_id):
    """همان ستون‌های get_identity_verification، برای مدارکِ یک خریدار (یا None)."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT "Id" FROM "IdentityVerifications" WHERE "TelegramId"=%s',
                    (str(telegram_id),))
        row = cur.fetchone()
    return get_identity_verification(row[0]) if row else None


def list_pending_identity_verifications(limit=20):
    """[(Id, TelegramId, CardNumber, Phone, CreatedAt, Level)] — قدیمی‌ترین اول."""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'SELECT "Id","TelegramId","CardNumber","Phone","CreatedAt","Level" '
            'FROM "IdentityVerifications" '
            'WHERE "Status"=\'pending\' ORDER BY "CreatedAt" LIMIT %s',
            (int(limit),),
        )
        return cur.fetchall()


def count_identity_queue():
    """(مدارکِ منتظرِ بررسی، سفارشِ منتظرِ احراز)"""
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT COUNT(*) FROM "IdentityVerifications" WHERE "Status"=\'pending\'')
        pending = int(cur.fetchone()[0] or 0)
        cur.execute('SELECT COUNT(*) FROM "Orders" WHERE "Status"=\'kyc_hold\'')
        held = int(cur.fetchone()[0] or 0)
        return pending, held


def review_identity_verification(verification_id, *, approve, reviewer='', reason=''):
    """فقط یک‌بار از pending خارج می‌شود. خروجی: (TelegramId, CardNumber) یا None.

    با تایید، کارتِ همین مدارک «احرازشده» هم ثبت می‌شود (درگاه برای صاحبش به
    همین کارت محدود می‌ماند) و KycStatus قدیمی هم تایید می‌شود.
    """
    status = 'approved' if approve else 'rejected'
    with get_conn() as conn, conn.cursor() as cur:
        # تایید سطحِ همین ارسال را می‌دهد؛ رد، سطحِ تاییدشدهٔ قبلی را نمی‌گیرد.
        cur.execute(
            'UPDATE "IdentityVerifications" SET "Status"=%s, "RejectReason"=%s, "ReviewedBy"=%s, '
            '"ReviewedAt"=now(), "ApprovedLevel"=CASE WHEN %s THEN GREATEST("ApprovedLevel","Level") '
            'ELSE "ApprovedLevel" END WHERE "Id"=%s AND "Status"=\'pending\' '
            'RETURNING "TelegramId","CardNumber","Phone"',
            (status, (reason or '')[:255], (reviewer or '')[:120], bool(approve),
             int(verification_id)),
        )
        row = cur.fetchone()
        if row and approve:
            tg, number, phone = row
            if number:
                cur.execute(
                    'INSERT INTO "CardVerifications" ("TelegramId","CardNumber","HolderName","Phone",'
                    '"Status","ReviewedBy","ReviewedAt") VALUES (%s,%s,\'احراز هویت\',%s,\'approved\','
                    '%s,now()) ON CONFLICT ("TelegramId","CardNumber") DO UPDATE SET '
                    '"Status"=\'approved\', "ReviewedBy"=EXCLUDED."ReviewedBy", "ReviewedAt"=now()',
                    (tg, number, (phone or '')[:20], (reviewer or '')[:120]),
                )
                cur.execute('UPDATE "Users" SET "CardVerified"=true, "CardNumber"=%s '
                            'WHERE "TelegramId"=%s', (number, tg))
            cur.execute('UPDATE "Users" SET "KycStatus"=\'approved\', "KycVerifiedAt"=now(), '
                        '"KycRejectReason"=\'\' WHERE "TelegramId"=%s', (tg,))
        conn.commit()
        return (row[0], row[1]) if row else None


def import_site_identity(telegram_id, card_number, phone, level=1):
    """احرازِ تاییدشدهٔ سایت برای همین شماره، در ربات هم با همان سطح ثبت می‌شود.

    خروجی False یعنی کارت روی حساب تلگرامِ دیگری است و وارد نشد.
    """
    number = ''.join(ch for ch in str(card_number or '') if ch.isdigit())[:16]
    if number and identity_card_owned_by_other(telegram_id, number):
        return False
    level = max(LEVEL_PHOTOS, min(LEVEL_VIDEO, int(level or 1)))
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'INSERT INTO "IdentityVerifications" ("TelegramId","CardNumber","Phone","Status",'
            '"Source","ReviewedBy","ReviewedAt","Level","ApprovedLevel") VALUES '
            '(%s,%s,%s,\'approved\',\'site\',\'احراز سایت\',now(),%s,%s) '
            'ON CONFLICT ("TelegramId") DO UPDATE SET '
            '"Status"=\'approved\', "Source"=\'site\', "ReviewedBy"=\'احراز سایت\', '
            '"ReviewedAt"=now(), "CardNumber"=EXCLUDED."CardNumber", "Phone"=EXCLUDED."Phone", '
            '"Level"=GREATEST("IdentityVerifications"."Level",EXCLUDED."Level"), '
            '"ApprovedLevel"=GREATEST("IdentityVerifications"."ApprovedLevel",EXCLUDED."ApprovedLevel")',
            (str(telegram_id), number, (phone or '')[:20], level, level),
        )
        cur.execute('UPDATE "Users" SET "KycStatus"=\'approved\', "KycVerifiedAt"=now() '
                    'WHERE "TelegramId"=%s', (str(telegram_id),))
        conn.commit()
    if number:
        import_site_verified_card(telegram_id, number, 'احراز سایت', phone)
    return True


def grant_identity_level(telegram_id, level, *, reviewer='', note=''):
    """تایید دائمی سطح ۱ یا ۲ بدون مدارک صف (مثلاً مدارک پی‌وی).

    سطح فعلی را فقط بالا می‌برد. خروجی: (ok, message, approved_level).
    بعد از این، release_identity_holds را صدا بزن تا سفارش‌های تا همان سطح آزاد شوند.
    """
    tg = str(telegram_id or '').strip()
    if not tg:
        return False, 'آیدی تلگرام خالی است.', 0
    try:
        level = int(level)
    except (TypeError, ValueError):
        return False, 'سطح نامعتبر است.', 0
    if level not in (LEVEL_PHOTOS, LEVEL_VIDEO):
        return False, 'سطح باید ۱ یا ۲ باشد.', 0
    who = (reviewer or 'ادمین')[:120]
    note = ' '.join(str(note or f'تایید دستی ادمین — سطح {level}').split())[:255]
    with get_conn() as conn, conn.cursor() as cur:
        have = _identity_level_cur(cur, tg)
        if have >= level:
            conn.rollback()
            return True, f'این کاربر از قبل سطح {have} را دارد.', have
        cur.execute(
            'INSERT INTO "IdentityVerifications" ("TelegramId","CardNumber","Phone","Status",'
            '"Source","ReviewedBy","ReviewedAt","Level","ApprovedLevel","RejectReason") VALUES '
            '(%s,\'\',\'\',\'approved\',\'admin\',%s,now(),%s,%s,%s) '
            'ON CONFLICT ("TelegramId") DO UPDATE SET '
            '"Status"=\'approved\', "Source"=\'admin\', "ReviewedBy"=EXCLUDED."ReviewedBy", '
            '"ReviewedAt"=now(), "RejectReason"=EXCLUDED."RejectReason", '
            '"Level"=GREATEST("IdentityVerifications"."Level",EXCLUDED."Level"), '
            '"ApprovedLevel"=GREATEST("IdentityVerifications"."ApprovedLevel",EXCLUDED."ApprovedLevel") '
            'RETURNING "ApprovedLevel"',
            (tg, who, level, level, note),
        )
        approved = int(cur.fetchone()[0] or level)
        cur.execute('UPDATE "Users" SET "KycStatus"=\'approved\', "KycVerifiedAt"=now(), '
                    '"KycRejectReason"=\'\' WHERE "TelegramId"=%s', (tg,))
        conn.commit()
    _LOG.warning('identity level %s granted manually to tg=%s by %r', level, tg, who)
    label = 'عکس مدارک' if level == LEVEL_PHOTOS else 'عکس + ویدیو'
    return True, f'سطح {level} ({label}) برای همیشه تایید شد.', approved


def revoke_identity(telegram_id, *, reviewer='', note=''):
    """بستن احراز تاییدشدهٔ کاربر ربات؛ سطح به صفر برمی‌گردد.

    خروجی: (ok, message). سفارش‌های منتظر سر جایشان می‌مانند.
    """
    tg = str(telegram_id or '').strip()
    if not tg:
        return False, 'آیدی تلگرام خالی است.'
    who = (reviewer or 'ادمین')[:120]
    note = ' '.join(str(note or 'بسته شدن احراز توسط ادمین').split())[:255]
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(
            'UPDATE "IdentityVerifications" SET "Status"=\'rejected\', "ApprovedLevel"=0, '
            '"RejectReason"=%s, "ReviewedBy"=%s, "ReviewedAt"=now() '
            'WHERE "TelegramId"=%s AND ("Status" IN (\'approved\', \'pending\') OR "ApprovedLevel">0) '
            'RETURNING 1',
            (note, who, tg),
        )
        closed = cur.fetchone() is not None
        cur.execute('UPDATE "Users" SET "KycStatus"=\'rejected\', "KycRejectReason"=%s '
                    'WHERE "TelegramId"=%s', (note[:200], tg))
        conn.commit()
    _LOG.warning('identity revoked for tg=%s by %r closed=%s', tg, who, closed)
    if not closed:
        return True, 'این کاربر احراز فعالی نداشت.'
    return True, 'احراز بسته شد؛ سطح کاربر صفر شد.'


def terms_accepted(telegram_id) -> bool:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('SELECT COALESCE("TermsAcceptedVersion",0) FROM "Users" WHERE "TelegramId"=%s',
                    (str(telegram_id),))
        row = cur.fetchone()
    return bool(row and int(row[0] or 0) >= TERMS_VERSION)


def accept_terms(telegram_id):
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute('UPDATE "Users" SET "TermsAcceptedVersion"=%s WHERE "TelegramId"=%s',
                    (TERMS_VERSION, str(telegram_id)))
        conn.commit()
