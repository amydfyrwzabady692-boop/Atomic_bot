import logging
log = logging.getLogger(__name__)
import os
import asyncio
import html as _html_module
import re
import weakref
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(dotenv_path=Path(__file__).parent / '.env')

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'atomic_bot.settings')
import django
django.setup()

import button_style  # noqa: F401 — قبل از ساخت دکمه‌ها
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatType
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    BaseUpdateProcessor, CallbackQueryHandler, ChatMemberHandler, InlineQueryHandler, TypeHandler, filters,
    ExtBot,
)
from game import emoji, button_emoji
from game.emoji import premiumize_html
from handlers.theme_admin import theme_cmd, theme_router, handle_theme_input

from handlers.start import start_handler, help_handler, home_callback, myid_handler
from handlers.store import store_menu, show_category, show_product
from handlers.gems import gems_by_id_menu, show_gem, gem_conversation_handler
from handlers.gem_credentials import (
    credential_conversation_handler, credential_multi_select_menu,
    credential_multi_toggle, credential_products_menu,
    freefire_products_menu, show_credential_product,
)
from handlers.sensitivity import sens_menu, sens_pc_menu, sens_mobile_menu, sens_buy
from handlers.cart import show_cart
from handlers.giftcards import giftcard_menu, giftcard_brand, giftcard_show, giftcard_buy
from handlers.group_ads import group_ads_handlers
from handlers.games import (
    games_callback_handlers, games_conversation_handler, games_menu,
)
from handlers.stars import (
    premium_menu, stars_menu, show_star, stars_conversation_handler,
)
from handlers.payment import (
    payment_conversation_handler, start_zarinpal, check_zarinpal,
    start_card, pay_wallet, cancel_order, change_payment_method,
    admin_approve, admin_reject,
    admin_review_order_prompt, admin_review_order_back,
    sweep_pending_zarinpal,
    start_discount_code, discount_code_back, discount_code_text,
)
from handlers.wallet import (
    wallet_menu, wallet_charge_preset, wallet_check, wallet_conversation_handler,
    wallet_pay_zarinpal, wallet_pay_card, admin_wallet_card_ok, admin_wallet_card_no,
    admin_wallet_review_prompt, admin_wallet_review_back,
)
from handlers.account import my_account, my_orders
from handlers.support import support_conversation_handler
from handlers.kyc import (
    kyc_conversation_handler, admin_kyc_approve, admin_kyc_reject, pay_back_methods,
)
from handlers.admin import (
    admin_cmd, admin_home_cb, admin_users, admin_users_with_balance,
    admin_user_card, admin_user_cmd, admin_block_toggle, admin_failed,
    admin_open_orders, admin_retry, admin_tickets, admin_ticket_close,
    admin_user_orders, admin_conversation_handler, admin_wallet_empty,
    admin_mark_done, admin_stuck_cancel, admin_credential_tickets,
)
from handlers.admin_extended import (
    admin_ext_router, admin_extended_conversation_handler, credadmin_cmd,
    admin_order_cmd, admin_order_search_start, admin_order_text_lookup,
    on_bot_chat_member_updated,
)
from handlers.premium_admin import (
    premium_admin_conversation_handler, studio_cmd, studio_router,
)
from handlers.appearance import appearance_conversation_handler, appear_router
from handlers.forced_join import force_join_guard
from handlers.site_receipts import (
    site_approve, site_reject, site_review_back, site_review_prompt,
    site_receipt_router, receipt_reason_handler,
)
from handlers.site_panel import site_panel_router
from handlers.site_outbox import site_card_review, site_outbox_loop, site_status_command
from handlers.card_verify import card_verify_conversation_handler, cverify_review
from handlers.identity import (
    identity_admin_handlers, identity_conversation_handler, identity_manual_tg_handler,
    identity_reason_handler,
)
from handlers.site_finance import site_finance_handlers, site_finance_text_handler
from handlers.cred_commission import cred_commission_handlers
from handlers.order_track import track_button, track_command, track_text
from handlers import game_events
from handlers.referral import (
    ADMIN_ROUTER_PATTERN as REFERRAL_ADMIN_PATTERN,
    referral_admin_conversation_handler, referral_admin_router,
    referral_inline_query, referral_menu, referral_user_router,
)
from admin_notify import is_admin, notify_admin
from refund_notify import notify_g2_refund
from db import (
    is_user_blocked, ensure_admin_schema, list_processing_auto_orders,
    fulfill_order, list_unnotified_auto_deliveries, mark_delivery_notified,
    list_unnotified_refunds, close_orders_already_refunded,
    list_expired_unpaid_orders,
    expire_order_and_refund, record_order_payment_verified,
    log_payment_attempt,
    admin_operations_snapshot, get_bool_setting, get_setting,
    ops_action_total, count_unseen_wallet_refunds,
    open_db_pool, close_db_pool, auto_delivery_user_text,
)
from payments import verify_payment_detailed
from webapp import start_web_server
from keyboards import main_menu
import appearance

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO,
)
# httpx آدرس کامل Telegram Bot API را لاگ می‌کند و آن URL شامل توکن است.
logging.getLogger('httpx').setLevel(logging.WARNING)

ADMIN_ALERT_INTERVAL_SECONDS = 8 * 60 * 60

MENU_ACTIONS = {
    'ff': freefire_products_menu,
    'wallet': wallet_menu,
    'orders': my_orders,
    'account': my_account,
    'store': store_menu,
    'sense': sens_menu,
    'stars': stars_menu,
    'premium': premium_menu,
    'games': games_menu,
    'giftcards': giftcard_menu,
    'cart': show_cart,
    'referral': referral_menu,
}


class PerUserUpdateProcessor(BaseUpdateProcessor):
    """Run different users concurrently while keeping each user's flow ordered."""

    def __init__(self, max_concurrent_updates=32):
        super().__init__(max_concurrent_updates)
        self._locks = weakref.WeakValueDictionary()

    async def initialize(self):
        return None

    async def shutdown(self):
        self._locks.clear()

    async def do_process_update(self, update, coroutine):
        user = getattr(update, 'effective_user', None)
        chat = getattr(update, 'effective_chat', None)
        key = (
            ('user', int(user.id)) if user is not None
            else ('chat', int(chat.id)) if chat is not None
            else ('update', id(update))
        )
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        async with lock:
            await coroutine


async def text_router(update, ctx):
    # MessageHandler also sees channel posts/edited messages through
    # effective_message. The customer menu is strictly a private-chat flow.
    message = update.message
    user = update.effective_user
    chat = update.effective_chat
    if (
        message is None or user is None or chat is None
        or chat.type != ChatType.PRIVATE or not isinstance(message.text, str)
    ):
        return
    blocked, admin = await asyncio.gather(
        asyncio.to_thread(is_user_blocked, user.id),
        asyncio.to_thread(is_admin, user.id),
    )
    if blocked and not admin:
        await message.reply_text(
            "🚫 حساب شما بلاک شده است.\nبرای پیگیری از طریق پشتیبانی سایت اقدام کن."
        )
        return
    if admin and await admin_order_text_lookup(update, ctx):
        return
    if admin and await handle_theme_input(update, ctx):
        return

    # اگر ادمین در حالت پاسخ/جستجو نیست، منوی عادی
    action = appearance.menu_action(message.text)
    if action:
        # دکمهٔ منو همیشه برنده است، حتی اگر منتظر کد پیگیری یا کد تخفیف بودیم.
        ctx.user_data.pop('await_track', None)
        ctx.user_data.pop('await_discount_order', None)
    elif await discount_code_text(update, ctx):
        return
    elif await track_text(update, ctx):
        return
    handler = MENU_ACTIONS.get(action) if action else None
    if handler:
        await handler(update, ctx)
    else:
        await message.reply_text("❓ متوجه نشدم. از منوی پایین انتخاب کن 👇")


async def error_handler(update, ctx):
    """Log unexpected failures and leave the user with a usable response."""
    log = logging.getLogger(__name__)
    error = ctx.error
    # خطاهای امن تلگرام: دکمه/کوئری منقضی یا ویرایش همان متن قبلی.
    # خرید و تحویل قبلاً انجام شده؛ اعلان «خطای داکر» نباید برای این‌ها برود.
    err_text = str(
        getattr(error, 'message', '')
        or getattr(error, 'description', '')
        or error
    )
    err_l = err_text.lower()
    if (
        'message is not modified' in err_l
        or 'query is too old' in err_l
        or 'query id is invalid' in err_l
        or 'message to edit not found' in err_l
        or 'message can\'t be edited' in err_l
        or 'bot was blocked by the user' in err_l
        or 'user is deactivated' in err_l
        or 'chat not found' in err_l
        or 'timed out' in err_l
        or 'timeout' in err_l
        or 'httpx' in err_l
        or 'network' in err_l
        or 'temporarily unavailable' in err_l
        or 'conflict: terminated by other getupdates' in err_l
    ):
        log.debug('Benign Telegram callback/edit error ignored: %s', err_text)
        return
    log.error(
        'Unhandled update error',
        exc_info=(type(error), error, error.__traceback__),
    )
    try:
        message = getattr(update, 'effective_message', None)
        chat = getattr(update, 'effective_chat', None)
        if message and chat and chat.type == ChatType.PRIVATE:
            await message.reply_text(
                "⚠️ خطای موقتی رخ داد. دوباره تلاش کن؛ اگر تکرار شد با پشتیبانی تماس بگیر.",
                reply_markup=main_menu(),
            )
    except Exception:
        log.exception('Could not send user-facing error message')
    # اعلان تلگرامی «خطای داکر» برای ادمین عمداً ارسال نمی‌شود؛
    # جزئیات فقط در لاگ کانتینر می‌ماند تا پنل پر از هشدار نشود.


async def post_init(app):
    # Database and schema readiness are mandatory.  A bot that accepts money
    # with a partially migrated schema is less safe than a visible startup
    # failure, so these exceptions must stop startup.
    await asyncio.to_thread(open_db_pool)
    await asyncio.to_thread(ensure_admin_schema)
    try:
        from referral_db import ensure_referral_schema
        await asyncio.to_thread(ensure_referral_schema)
    except Exception as e:
        # بخش دعوت اختیاری است؛ خطای آن نباید فروش را متوقف کند.
        logging.getLogger(__name__).warning('Referral schema setup failed: %s', e)
    try:
        from events_db import ensure_events_schema
        await asyncio.to_thread(ensure_events_schema)
    except Exception as e:
        # بخش رویداد اختیاری است؛ خطای آن نباید فروش را متوقف کند.
        logging.getLogger(__name__).warning('Game events schema setup failed: %s', e)
    from db import sync_gem_prices, sync_gift_and_star_catalogs
    try:
        await asyncio.to_thread(sync_gem_prices)
    except Exception as e:
        logging.getLogger(__name__).warning('Gem price synchronization failed: %s', e)
    try:
        await asyncio.to_thread(sync_gift_and_star_catalogs, True)
    except Exception as e:
        logging.getLogger(__name__).warning('Gift/star catalog sync failed: %s', e)
    await start_web_server(app)
    app.bot_data['_g2_reconcile_task'] = asyncio.create_task(
        _g2_reconcile_loop(app), name='g2bulk-reconcile'
    )
    app.bot_data['_payment_expiry_task'] = asyncio.create_task(
        _payment_expiry_loop(app), name='payment-expiry'
    )
    app.bot_data['_admin_alert_task'] = asyncio.create_task(
        _admin_alert_loop(app), name='admin-alerts'
    )
    app.bot_data['_price_sync_task'] = asyncio.create_task(
        _price_sync_loop(app), name='gem-price-sync'
    )
    # رسید، احراز کارت و سفارش جمِ سایت: سرور سایت به تلگرام نمی‌رسد.
    app.bot_data['_site_outbox_task'] = asyncio.create_task(
        site_outbox_loop(app), name='site-outbox'
    )
    import group_ads
    app.bot_data['_group_ads_task'] = asyncio.create_task(
        group_ads.group_ads_loop(app), name='group-ads'
    )
    _log_startup_checks()


async def post_shutdown(app):
    for key in (
        '_g2_reconcile_task', '_payment_expiry_task', '_admin_alert_task',
        '_price_sync_task', '_site_outbox_task', '_group_ads_task',
    ):
        task = app.bot_data.pop(key, None)
        if not task:
            continue
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    await asyncio.to_thread(close_db_pool)


async def _g2_reconcile_loop(app):
    """سفارش‌های PENDING سرویس تأمین را بدون ثبت سفارش دوباره پیگیری می‌کند."""
    while True:
        try:
            closed = await asyncio.to_thread(close_orders_already_refunded, 50)
            if closed:
                logging.getLogger(__name__).info(
                    'Closed already-refunded open orders: %s', closed,
                )

            order_ids = await asyncio.to_thread(list_processing_auto_orders, 50)
            for order_id in order_ids:
                success, status = await asyncio.to_thread(fulfill_order, order_id)
                if (not success) and str(status).startswith('refunded:'):
                    try:
                        amount = int(str(status).split(':', 1)[1])
                    except (TypeError, ValueError):
                        amount = 0
                    logging.getLogger(__name__).info(
                        'Order %s auto-refunded during reconcile: %s',
                        order_id, status,
                    )
                    await notify_g2_refund(app.bot, order_id, amount=amount)

            pending_notifications = await asyncio.to_thread(
                list_unnotified_auto_deliveries, 50
            )
            for order_id, telegram_id, user_done, admin_done in pending_notifications:
                if not user_done:
                    if telegram_id:
                        try:
                            gift_text = await asyncio.to_thread(
                                auto_delivery_user_text, order_id
                            )
                            await app.bot.send_message(
                                chat_id=int(telegram_id),
                                text=(
                                    gift_text or (
                                        f"✅ سفارش #{order_id} با موفقیت انجام شد.\n"
                                        "💎 جم به اکانتت واریز شد."
                                    )
                                ),
                            )
                            await asyncio.to_thread(
                                mark_delivery_notified, order_id, 'user'
                            )
                        except Exception:
                            logging.getLogger(__name__).exception(
                                'Could not notify user for completed G2Bulk order %s',
                                order_id,
                            )
                    else:
                        await asyncio.to_thread(
                            mark_delivery_notified, order_id, 'user'
                        )
                if not admin_done:
                    try:
                        admin_sent = await notify_admin(
                            app.bot,
                            (
                                f"✅ سفارش #{order_id} در G2Bulk تکمیل و در ربات "
                                "تحویل‌شده ثبت شد."
                            ),
                            parse_mode=None,
                        )
                        if admin_sent:
                            await asyncio.to_thread(
                                mark_delivery_notified, order_id, 'admin'
                            )
                    except Exception:
                        logging.getLogger(__name__).exception(
                            'Could not notify admin for completed G2Bulk order %s',
                            order_id,
                        )

            pending_refunds = await asyncio.to_thread(list_unnotified_refunds, 50)
            for order_id, telegram_id, user_done, admin_done, refunded in pending_refunds:
                if not user_done or not admin_done:
                    await notify_g2_refund(
                        app.bot,
                        order_id,
                        telegram_id=telegram_id,
                        amount=int(refunded or 0),
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception('G2Bulk reconciliation failed')
        await asyncio.sleep(5)


async def _admin_alert_loop(app):
    """هشدار دوره‌ای و ضداسپم برای مواردی که مدیر باید سریع ببیند."""
    last_signature = None
    await asyncio.sleep(60)
    while True:
        try:
            if get_bool_setting('admin_alerts_enabled', True):
                try:
                    threshold = max(
                        0, min(int(get_setting('low_stock_threshold', '5') or 5), 10_000)
                    )
                except (TypeError, ValueError):
                    threshold = 5
                ops = await asyncio.to_thread(admin_operations_snapshot, threshold)
                try:
                    ops['wallet_refunds_unseen'] = await asyncio.to_thread(
                        count_unseen_wallet_refunds
                    )
                except Exception:
                    ops['wallet_refunds_unseen'] = 0
                signature = (
                    ops['pending_receipts'], ops['stuck_processing'],
                    ops['open_tickets'],
                    ops['low_gem_stock'], ops['low_store_stock'],
                    ops.get('wallet_refunds_unseen', 0),
                )
                alert_total = ops_action_total(ops)
                if alert_total and signature != last_signature:
                    await notify_admin(
                        app.bot,
                        (
                            '🚨 *هشدار مرکز عملیات*\n'
                            '━━━━━━━━━━━━━━━\n'
                            f'رسید منتظر: *{ops["pending_receipts"]:,}*\n'
                            f'سفارش گیرکرده: *{ops["stuck_processing"]:,}*\n'
                            f'تیکت باز: *{ops["open_tickets"]:,}*\n'
                            f'موجودی کم: *{ops["low_gem_stock"] + ops["low_store_stock"]:,}*\n'
                            f'برگشت دیده‌نشده: *{ops.get("wallet_refunds_unseen", 0):,}*'
                        ),
                        reply_markup=InlineKeyboardMarkup([[
                            InlineKeyboardButton(
                                '🚨 باز کردن مرکز عملیات', callback_data='admx_ops'
                            )
                        ]]),
                    )
                last_signature = signature
            else:
                last_signature = None
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception('Admin alert loop failed')
        await asyncio.sleep(ADMIN_ALERT_INTERVAL_SECONDS)


async def _payment_expiry_loop(app):
    """تأیید پرداخت زرین‌پال معلق، سپس لغو سفارش منقضی."""
    while True:
        try:
            await sweep_pending_zarinpal(app.bot, 50)
            rows = await asyncio.to_thread(list_expired_unpaid_orders, 50)
            for order_id, method, authority, expected, telegram_id in rows:
                if method == 'zarinpal' and authority and expected:
                    verify_status, ref_id = await asyncio.to_thread(
                        verify_payment_detailed, expected, authority
                    )
                    if verify_status == 'unavailable':
                        continue
                    if verify_status == 'verified':
                        recorded, record_status = await asyncio.to_thread(
                            record_order_payment_verified,
                            order_id, 'zarinpal', expected,
                            authority, ref_id,
                        )
                        if recorded:
                            if record_status == 'verified':
                                await asyncio.to_thread(
                                    log_payment_attempt,
                                    provider='zarinpal', event='expiry_verified',
                                    status='success', amount=expected,
                                    order_id=order_id, authority=authority,
                                    ref_id=ref_id, telegram_id=telegram_id,
                                )
                            success, delivery = await asyncio.to_thread(
                                fulfill_order, order_id
                            )
                            if success and delivery == 'kyc_hold':
                                from handlers.identity import announce_identity_hold
                                await announce_identity_hold(app.bot, order_id,
                                                             tg_id=telegram_id)
                            elif telegram_id:
                                text = (
                                    f'✅ پرداخت سفارش #{order_id} در بررسی نهایی '
                                    f'تأیید شد. وضعیت تحویل: {delivery}'
                                    if success else
                                    f'⚠️ پرداخت سفارش #{order_id} تأیید شد؛ '
                                    'پشتیبانی تحویل را پیگیری می‌کند.'
                                )
                                try:
                                    await app.bot.send_message(
                                        chat_id=int(telegram_id), text=text
                                    )
                                except Exception:
                                    logging.getLogger(__name__).exception(
                                        'Could not notify user about expiry verification order=%s',
                                        order_id,
                                    )
                        continue
                    if verify_status != 'not_paid':
                        continue
                canceled, refunded, _error = await asyncio.to_thread(
                    expire_order_and_refund, order_id
                )
                if not canceled:
                    continue
                await asyncio.to_thread(
                    log_payment_attempt,
                    provider=method or 'none', event='order_expired',
                    status='canceled', amount=expected,
                    order_id=order_id, authority=authority,
                    telegram_id=telegram_id,
                    message=f'payment timeout; wallet refund={refunded}',
                )
                if telegram_id:
                    refund_text = (
                        f'\n💰 {refunded:,} تومان به کیف پول برگشت.'
                        if refunded else ''
                    )
                    try:
                        await app.bot.send_message(
                            chat_id=int(telegram_id),
                            text=(
                                f'⌛ مهلت پرداخت سفارش #{order_id} تمام شد و '
                                f'سفارش خودکار لغو شد.{refund_text}'
                            ),
                        )
                    except Exception:
                        logging.getLogger(__name__).exception(
                            'Could not notify user about expired order=%s', order_id
                        )
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception('Payment expiry sweep failed')
        await asyncio.sleep(30)


async def _price_sync_loop(app):
    """به‌روزرسانی خودکار قیمت جم، گیفت‌کارت و استارز هر ۲۴ ساعت."""
    log = logging.getLogger(__name__)
    # استارت همین الان کاتالوگ را همگام کرده؛ دوباره G2B نزن مگر ۲۴ ساعت گذشته باشد.
    try:
        from db import sync_gem_prices_daily
        updated = await asyncio.to_thread(sync_gem_prices_daily, False)
        if updated:
            log.info('Gem price sync: %d products updated', updated)
    except Exception:
        log.exception('Gem price sync (initial) failed')
    while True:
        try:
            await asyncio.sleep(24 * 3600)
            updated = await asyncio.to_thread(sync_gem_prices_daily, True)
            if updated:
                log.info('Gem price sync: %d products updated', updated)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('Gem price sync failed')
            await asyncio.sleep(5 * 60)


def _log_startup_checks():
    log = logging.getLogger(__name__)
    ok = True
    if not os.getenv('BOT_TOKEN'):
        log.error('BOT_TOKEN missing')
        ok = False
    merchant = os.getenv('ZARINPAL_MERCHANT_ID') or os.getenv('ZARINPAL_MERCHANT')
    if not merchant:
        log.error('ZARINPAL_MERCHANT_ID missing — درگاه کار نمی‌کند')
        ok = False
    else:
        log.info('Zarinpal merchant configured')
    if not os.getenv('G2BULK_API_KEY'):
        log.error('G2BULK_API_KEY missing — تایید آیدی/تحویل کار نمی‌کند')
        ok = False
    else:
        log.info('G2Bulk configured')
    try:
        from credential_vault import is_configured as credential_vault_configured
        if credential_vault_configured():
            if (os.getenv('ACCOUNT_CREDENTIALS_KEY') or '').strip():
                log.info('Account credentials: available (optional encryption key set)')
            else:
                log.info('Account credentials: available (plain storage)')
    except Exception as exc:
        log.error('Credential vault check failed: %s', exc)
        ok = False
    cb = os.getenv('PAYMENT_CALLBACK_BASE') or ''
    log.info('Payment callback base: %s', cb or '(empty)')
    if not os.getenv('ADMIN_CHAT_ID'):
        log.warning('ADMIN_CHAT_ID empty — اعلان ادمین کار نمی‌کند. /myid بزن')
    else:
        log.info('ADMIN_CHAT_ID configured')
    try:
        from db import get_conn, get_gems_by_id
        with get_conn() as conn, conn.cursor() as cur:
            cur.execute('SELECT 1')
        gems = get_gems_by_id()
        log.info('DB OK — %s gem packages loaded', len(gems))
    except Exception as e:
        log.error('DB connection FAILED: %s — روی وی‌پی‌اس DB_HOST را درست بگذار', e)
        ok = False
    if ok:
        log.info('Startup checks passed')
    else:
        log.warning('Startup checks found problems — see errors above')


def _markdown_to_html_safe(text: str) -> str:
    """Converts basic Telegram Markdown (bold, italic, code, pre, links) to safe Telegram HTML."""
    if not text:
        return ""
    placeholders = []

    def _stash_pre(m):
        code_content = _html_module.escape(m.group(1))
        idx = len(placeholders)
        placeholders.append(f"<pre>{code_content}</pre>")
        return f"\x00PRE_{idx}\x00"

    def _stash_code(m):
        code_content = _html_module.escape(m.group(1))
        idx = len(placeholders)
        placeholders.append(f"<code>{code_content}</code>")
        return f"\x00CODE_{idx}\x00"

    # Stash pre blocks and inline code
    s = re.sub(r'```([\s\S]*?)```', _stash_pre, text)
    s = re.sub(r'`([^`\n]+)`', _stash_code, s)

    # Escape HTML special chars in surrounding text
    s = _html_module.escape(s)

    # Convert links, bold, italic
    s = re.sub(r'\[([^\]]+)\]\(((?:https?://|tg://)[^\)\s]+)\)', r'<a href="\2">\1</a>', s)
    s = re.sub(r'(?<!\*)\*(\S(?:.*?\S)?)\*(?!\*)', r'<b>\1</b>', s)
    s = re.sub(r'(?<![_a-zA-Z0-9\u0600-\u06FF])_(\S(?:.*?\S)?)_(?![_a-zA-Z0-9\u0600-\u06FF])', r'<i>\1</i>', s)

    # Restore placeholders
    for idx, repl in enumerate(placeholders):
        s = s.replace(f"\x00PRE_{idx}\x00", repl)
        s = s.replace(f"\x00CODE_{idx}\x00", repl)

    return s


def _transform_message_content(text: str, parse_mode: str | None) -> tuple[str, str | None, bool]:
    """Inspects text and converts it to HTML with custom emojis if needed.
    Returns (new_text, new_parse_mode, was_transformed)."""
    if not text or not isinstance(text, str):
        return text, parse_mode, False

    # Check if text contains any emoji in glyph map or already has <tg-emoji>
    gm = emoji._glyph_map
    has_custom = '<tg-emoji' in text
    has_glyph = bool(gm and emoji._glyph_re and emoji._glyph_re.search(text))

    if not has_custom and not has_glyph:
        return text, parse_mode, False

    pm_str = str(parse_mode).lower() if parse_mode else ""
    is_html = "html" in pm_str or bool(re.search(r'<(?:b|i|u|s|a|code|pre|tg-emoji)\b', text, re.IGNORECASE))

    if is_html:
        new_text = premiumize_html(text)
        return new_text, "HTML", (new_text != text or pm_str != "html")
    elif "markdown" in pm_str:
        html_text = _markdown_to_html_safe(text)
        new_text = premiumize_html(html_text)
        return new_text, "HTML", True
    else:
        # parse_mode is None or plain text
        escaped = _html_module.escape(text)
        new_text = premiumize_html(escaped)
        if '<tg-emoji' in new_text:
            return new_text, "HTML", True
        return text, parse_mode, False


_MD_ESCAPED = re.compile(r'\\([_*`\[\\])')
_HTML_TAG = re.compile(r'<[^>]+>')


def _as_plain(text, parse_mode):
    """همان متن بی‌قالب: برای وقتی تلگرام Markdown/HTMLِ پیام را نپذیرفت."""
    mode = str(parse_mode or '').lower()
    if 'html' in mode:
        return _html_module.unescape(_HTML_TAG.sub('', text))
    if 'markdown' in mode:
        return _MD_ESCAPED.sub(r'\1', text)
    return text


def _plain_text_fallback(func, field, position):
    """اگر قالبِ پیام parse نشد، همان پیام بی‌قالب فرستاده شود.

    نام، یوزرنیم یا موضوعی با «_» یا «*» کلِ پیامِ Markdown را رد می‌کرد و دکمهٔ
    پنل «هیچ کاری نمی‌کرد». این تورِ ایمنی است؛ خودِ متن‌ها هم escape می‌شوند.
    """
    async def inner(self, *args, **kwargs):
        try:
            return await func(self, *args, **kwargs)
        except Exception as err:
            if 'parse entities' not in str(err).lower():
                raise
            if isinstance(kwargs.get(field), str):
                kwargs[field] = _as_plain(kwargs[field], kwargs.get('parse_mode'))
            elif position is not None and len(args) > position and isinstance(args[position], str):
                args = list(args)
                args[position] = _as_plain(args[position], kwargs.get('parse_mode'))
                args = tuple(args)
            else:
                raise
            kwargs['parse_mode'] = None
            log.warning('message markup did not parse (%s); sent as plain text instead', err)
            return await func(self, *args, **kwargs)

    return inner


async def stale_button(update: Update, ctx):
    """هر دکمه‌ای که هیچ مسیری نگرفت (گفتگوی منقضی، پیامِ قدیمی بعد از ری‌استارت).

    قبلاً چرخ‌دندهٔ تلگرام بی‌پایان می‌چرخید و به نظر می‌رسید دکمه خراب است.
    """
    query = update.callback_query
    log.info('unhandled callback %r from %s', getattr(query, 'data', ''),
             getattr(update.effective_user, 'id', '?'))
    try:
        await query.answer('این دکمه قدیمی است؛ از منو دوباره شروع کن (ادمین: /admin).',
                           show_alert=False)
    except Exception:  # noqa: BLE001 — کوئریِ خیلی قدیمی
        pass


def _install_premium_glyph_hook(application=None) -> None:
    if getattr(ExtBot, "_premium_glyph_hooked", False):
        return

    orig_send = ExtBot.send_message
    orig_edit = ExtBot.edit_message_text
    orig_send_photo = ExtBot.send_photo
    orig_send_doc = ExtBot.send_document
    orig_edit_caption = ExtBot.edit_message_caption

    async def wrapped_send(self, *args, **kwargs):
        if kwargs.get("entities") or (len(args) > 4 and args[4]):
            return await orig_send(self, *args, **kwargs)
        orig_args = args
        orig_kwargs = dict(kwargs)
        transformed = False
        try:
            text = None
            is_kw = False
            if "text" in kwargs and isinstance(kwargs["text"], str):
                text = kwargs["text"]
                is_kw = True
            elif len(args) > 1 and isinstance(args[1], str):
                text = args[1]

            if text:
                new_text, new_pm, transformed = _transform_message_content(text, kwargs.get("parse_mode"))
                if transformed:
                    if is_kw:
                        kwargs["text"] = new_text
                    else:
                        args_list = list(args)
                        args_list[1] = new_text
                        args = tuple(args_list)
                    kwargs["parse_mode"] = new_pm
            return await orig_send(self, *args, **kwargs)
        except Exception as err:
            if transformed:
                log.warning("Universal premium emoji hook send_message fallback: %s", err)
                return await orig_send(self, *orig_args, **orig_kwargs)
            raise

    async def wrapped_edit(self, *args, **kwargs):
        if kwargs.get("entities") or (len(args) > 5 and args[5]):
            try:
                return await orig_edit(self, *args, **kwargs)
            except Exception as err:
                if 'not modified' in str(err).lower():
                    return None
                raise
        orig_args = args
        orig_kwargs = dict(kwargs)
        transformed = False
        try:
            text = None
            is_kw = False
            if "text" in kwargs and isinstance(kwargs["text"], str):
                text = kwargs["text"]
                is_kw = True
            elif len(args) > 0 and isinstance(args[0], str):
                text = args[0]

            if text:
                new_text, new_pm, transformed = _transform_message_content(text, kwargs.get("parse_mode"))
                if transformed:
                    if is_kw:
                        kwargs["text"] = new_text
                    else:
                        args_list = list(args)
                        args_list[0] = new_text
                        args = tuple(args_list)
                    kwargs["parse_mode"] = new_pm
            return await orig_edit(self, *args, **kwargs)
        except Exception as err:
            if 'not modified' in str(err).lower():
                return None
            if transformed:
                log.warning("Universal premium emoji hook edit_message_text fallback: %s", err)
                try:
                    return await orig_edit(self, *orig_args, **orig_kwargs)
                except Exception as fallback_err:
                    if 'not modified' in str(fallback_err).lower():
                        return None
                    raise
            raise

    async def wrapped_send_photo(self, *args, **kwargs):
        if kwargs.get("caption_entities"):
            return await orig_send_photo(self, *args, **kwargs)
        orig_args = args
        orig_kwargs = dict(kwargs)
        transformed = False
        try:
            caption = None
            is_kw = False
            if "caption" in kwargs and isinstance(kwargs["caption"], str):
                caption = kwargs["caption"]
                is_kw = True
            elif len(args) > 2 and isinstance(args[2], str):
                caption = args[2]

            if caption:
                new_cap, new_pm, transformed = _transform_message_content(caption, kwargs.get("parse_mode"))
                if transformed:
                    if is_kw:
                        kwargs["caption"] = new_cap
                    else:
                        args_list = list(args)
                        args_list[2] = new_cap
                        args = tuple(args_list)
                    kwargs["parse_mode"] = new_pm
            return await orig_send_photo(self, *args, **kwargs)
        except Exception as err:
            if transformed:
                log.warning("Universal premium emoji hook send_photo fallback: %s", err)
                return await orig_send_photo(self, *orig_args, **orig_kwargs)
            raise

    async def wrapped_send_doc(self, *args, **kwargs):
        if kwargs.get("caption_entities"):
            return await orig_send_doc(self, *args, **kwargs)
        orig_args = args
        orig_kwargs = dict(kwargs)
        transformed = False
        try:
            caption = None
            is_kw = False
            if "caption" in kwargs and isinstance(kwargs["caption"], str):
                caption = kwargs["caption"]
                is_kw = True
            elif len(args) > 2 and isinstance(args[2], str):
                caption = args[2]

            if caption:
                new_cap, new_pm, transformed = _transform_message_content(caption, kwargs.get("parse_mode"))
                if transformed:
                    if is_kw:
                        kwargs["caption"] = new_cap
                    else:
                        args_list = list(args)
                        args_list[2] = new_cap
                        args = tuple(args_list)
                    kwargs["parse_mode"] = new_pm
            return await orig_send_doc(self, *args, **kwargs)
        except Exception as err:
            if transformed:
                log.warning("Universal premium emoji hook send_document fallback: %s", err)
                return await orig_send_doc(self, *orig_args, **orig_kwargs)
            raise

    async def wrapped_edit_caption(self, *args, **kwargs):
        if kwargs.get("caption_entities"):
            try:
                return await orig_edit_caption(self, *args, **kwargs)
            except Exception as err:
                if 'not modified' in str(err).lower():
                    return None
                raise
        orig_args = args
        orig_kwargs = dict(kwargs)
        transformed = False
        try:
            caption = None
            is_kw = False
            if "caption" in kwargs and isinstance(kwargs["caption"], str):
                caption = kwargs["caption"]
                is_kw = True
            elif len(args) > 0 and isinstance(args[0], str):
                caption = args[0]

            if caption:
                new_cap, new_pm, transformed = _transform_message_content(caption, kwargs.get("parse_mode"))
                if transformed:
                    if is_kw:
                        kwargs["caption"] = new_cap
                    else:
                        args_list = list(args)
                        args_list[0] = new_cap
                        args = tuple(args_list)
                    kwargs["parse_mode"] = new_pm
            return await orig_edit_caption(self, *args, **kwargs)
        except Exception as err:
            if 'not modified' in str(err).lower():
                return None
            if transformed:
                log.warning("Universal premium emoji hook edit_message_caption fallback: %s", err)
                try:
                    return await orig_edit_caption(self, *orig_args, **orig_kwargs)
                except Exception as fallback_err:
                    if 'not modified' in str(fallback_err).lower():
                        return None
                    raise
            raise

    ExtBot.send_message = _plain_text_fallback(wrapped_send, 'text', 1)
    ExtBot.edit_message_text = _plain_text_fallback(wrapped_edit, 'text', 0)
    ExtBot.send_photo = _plain_text_fallback(wrapped_send_photo, 'caption', 2)
    ExtBot.send_document = _plain_text_fallback(wrapped_send_doc, 'caption', 2)
    ExtBot.edit_message_caption = _plain_text_fallback(wrapped_edit_caption, 'caption', None)
    ExtBot._premium_glyph_hooked = True


def ensure_theme_tables():
    """جدول‌های «تم ایموجی پریمیوم» را اگر نیستند بساز (مایگریشنِ اپ game).

    Dockerfile فقط bot.py را اجرا می‌کند و هیچ‌جا manage.py migrate صدا زده
    نمی‌شد؛ روی سرورِ تازه جدولِ emoji_overrides وجود نداشت، کش‌ها بی‌صدا خالی
    می‌ماندند و دکمه‌های «حذف و بازگشت به پیش‌فرض» و «ست خودکار پک‌ها» خطا
    می‌دادند. fake_initial: اگر کسی قبلاً جدول را دستی ساخته، فقط ثبت می‌شود.
    """
    try:
        from django.core.management import call_command

        call_command('migrate', 'game', fake_initial=True, interactive=False, verbosity=0)
    except Exception:  # noqa: BLE001 — تم اختیاری است؛ فروش نباید بخوابد
        log.exception('theme tables could not be prepared; premium emoji theme stays off')


def main():
    token = os.getenv('BOT_TOKEN')
    if not token or token in ('YOUR_TOKEN_HERE', 'YOUR_TELEGRAM_BOT_TOKEN'):
        raise RuntimeError("توکن ربات را در .env تنظیم کن: BOT_TOKEN=...")

    ensure_theme_tables()
    # warm caches BEFORE building the app (sync context) — never lazily in async handlers
    emoji.refresh_cache()
    button_emoji.refresh_cache()
    _install_premium_glyph_hook()

    app = (
        ApplicationBuilder()
        .token(token)
        .connection_pool_size(32)
        .get_updates_connection_pool_size(4)
        .pool_timeout(10)
        .concurrent_updates(PerUserUpdateProcessor(32))
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.add_error_handler(error_handler)

    # پیش از همهٔ مسیرها، عضویت کاربران عادی در کانال‌های اجباری بررسی می‌شود.
    # دلیلِ نوشته‌شدهٔ ادمین برای ردِ احراز: پیش از قفلِ عضویت و همهٔ گفتگوها.
    app.add_handler(identity_reason_handler(), group=-2)
    app.add_handler(identity_manual_tg_handler(), group=-2)
    app.add_handler(site_finance_text_handler(), group=-2)
    app.add_handler(receipt_reason_handler(), group=-2)
    # دلیلِ نوشته‌شده برای ردِ رسید (و دکمهٔ «نوشتن دلیل دیگر»).
    from handlers.receipt_reasons import receipt_reason_handlers

    for handler, group in receipt_reason_handlers():
        app.add_handler(handler, group=group)
    app.add_handler(TypeHandler(Update, force_join_guard), group=-1)
    # گروه‌هایی که ربات عضوشان است + پنل تبلیغ ۱۲ ساعته.
    for handler, group in group_ads_handlers():
        app.add_handler(handler, group=group)

    # دکمه «خرید جم» پست‌های رویداد (/start evgem_<id>) — باید قبل از /start عمومی باشد.
    app.add_handler(game_events.start_link_handler())
    app.add_handler(CommandHandler('start', start_handler))
    app.add_handler(CommandHandler('help', help_handler))
    app.add_handler(CommandHandler('myid', myid_handler))
    app.add_handler(CommandHandler('track', track_command))
    app.add_handler(CommandHandler('sitestatus', site_status_command))
    app.add_handler(CommandHandler('invite', referral_menu))
    app.add_handler(CommandHandler('admin', admin_cmd))
    app.add_handler(CommandHandler('order', admin_order_cmd))
    app.add_handler(CommandHandler('credadmin', credadmin_cmd))
    app.add_handler(CommandHandler('studio', studio_cmd))
    app.add_handler(CommandHandler(['theme', 'emojis'], theme_cmd))
    app.add_handler(MessageHandler(filters.Regex(r'^/u_\d+$'), admin_user_cmd))
    app.add_handler(MessageHandler(filters.Regex(r'^/o_\d+$'), admin_order_cmd))
    app.add_handler(CallbackQueryHandler(
        admin_order_search_start, pattern=r'^admi_ordersearch$'
    ))

    app.add_handler(gem_conversation_handler())
    app.add_handler(stars_conversation_handler())
    app.add_handler(games_conversation_handler())
    app.add_handler(credential_conversation_handler())
    app.add_handler(payment_conversation_handler())
    app.add_handler(identity_conversation_handler())
    app.add_handler(wallet_conversation_handler())
    app.add_handler(support_conversation_handler())
    app.add_handler(kyc_conversation_handler())
    app.add_handler(card_verify_conversation_handler())
    app.add_handler(admin_conversation_handler())
    app.add_handler(admin_extended_conversation_handler())
    app.add_handler(premium_admin_conversation_handler())
    app.add_handler(appearance_conversation_handler())
    app.add_handler(referral_admin_conversation_handler())
    app.add_handler(ChatMemberHandler(on_bot_chat_member_updated, ChatMemberHandler.MY_CHAT_MEMBER))

    app.add_handler(CallbackQueryHandler(home_callback, pattern='^home$'))
    app.add_handler(CallbackQueryHandler(freefire_products_menu, pattern=r'^gems$'))
    app.add_handler(CallbackQueryHandler(
        gems_by_id_menu, pattern=r'^(?:gems_by_id|gems_page_\d+)$'
    ))
    app.add_handler(CallbackQueryHandler(
        credential_products_menu, pattern=r'^gems_credentials$'
    ))
    app.add_handler(CallbackQueryHandler(
        show_credential_product, pattern=r'^cred_product_\d+$'
    ))
    app.add_handler(CallbackQueryHandler(
        credential_multi_select_menu, pattern=r'^cred_multi_select$'
    ))
    app.add_handler(CallbackQueryHandler(
        credential_multi_toggle, pattern=r'^cred_toggle_(?:\d+|all)$'
    ))
    app.add_handler(CallbackQueryHandler(
        lambda u, c: u.callback_query.answer('لطفاً حداقل یک پک انتخاب کنید.', show_alert=True),
        pattern=r'^cred_multi_noop$'
    ))
    app.add_handler(CallbackQueryHandler(show_gem, pattern=r'^gem_\d+$'))
    app.add_handler(CallbackQueryHandler(show_gem, pattern='^noop$'))
    app.add_handler(CallbackQueryHandler(stars_menu, pattern=r'^(?:st_home|st_page_\d+)$'))
    app.add_handler(CallbackQueryHandler(show_star, pattern=r'^st_\d+$'))
    app.add_handler(CallbackQueryHandler(premium_menu, pattern=r'^pr_home$'))
    for handler in games_callback_handlers():
        app.add_handler(handler)
    app.add_handler(CallbackQueryHandler(giftcard_menu, pattern=r'^gc_home$'))
    app.add_handler(CallbackQueryHandler(giftcard_brand, pattern=r'^gc_b_(?:gplay_us|itunes_us|itunes_tr|gplay_tr)$'))
    app.add_handler(CallbackQueryHandler(giftcard_show, pattern=r'^gc_p_\d+$'))
    app.add_handler(CallbackQueryHandler(giftcard_buy, pattern=r'^gc_buy_\d+$'))

    app.add_handler(CallbackQueryHandler(start_zarinpal, pattern=r'^pay_zp_\d+$'))
    app.add_handler(CallbackQueryHandler(check_zarinpal, pattern=r'^zp_check_\d+$'))
    app.add_handler(CallbackQueryHandler(start_card, pattern=r'^pay_card_\d+$'))
    app.add_handler(CallbackQueryHandler(pay_wallet, pattern=r'^pay_wallet_\d+$'))
    app.add_handler(CallbackQueryHandler(start_discount_code, pattern=r'^pay_disc_\d+$'))
    app.add_handler(CallbackQueryHandler(discount_code_back, pattern=r'^pay_disc_back_\d+$'))
    app.add_handler(CallbackQueryHandler(change_payment_method, pattern=r'^change_pay_\d+$'))
    app.add_handler(CallbackQueryHandler(cancel_order, pattern=r'^cancel_order_\d+$'))
    app.add_handler(CallbackQueryHandler(admin_approve, pattern=r'^admin_ok_\d+$'))
    app.add_handler(CallbackQueryHandler(admin_reject, pattern=r'^admin_no_\d+(?:_[a-z]+)?$'))
    app.add_handler(CallbackQueryHandler(
        admin_review_order_prompt, pattern=r'^admin_review_(?:ok|no)_\d+$'
    ))
    app.add_handler(CallbackQueryHandler(
        admin_review_order_back, pattern=r'^admin_review_back_\d+$'
    ))
    app.add_handler(CallbackQueryHandler(
        site_review_prompt, pattern=r'^site_review_(?:ok|no)_\d+$'
    ))
    app.add_handler(CallbackQueryHandler(
        site_review_back, pattern=r'^site_review_back_\d+$'
    ))
    app.add_handler(CallbackQueryHandler(
        site_receipt_router, pattern=r'^site_rcpt_'
    ))
    app.add_handler(CallbackQueryHandler(site_card_review, pattern=r'^site_card_(?:ok|no)_\d+$'))
    app.add_handler(CallbackQueryHandler(cverify_review, pattern=r'^cverify_(?:ok|no)_\d+$'))
    for handler in identity_admin_handlers():
        app.add_handler(handler)
    for handler in site_finance_handlers():
        app.add_handler(handler)
    for handler in cred_commission_handlers():
        app.add_handler(handler)
    app.add_handler(CallbackQueryHandler(site_approve, pattern=r'^site_ok_\d+$'))
    app.add_handler(CallbackQueryHandler(site_reject, pattern=r'^site_no_\d+(?:_[a-z]+)?$'))

    app.add_handler(CallbackQueryHandler(wallet_menu, pattern='^wallet$'))
    app.add_handler(CallbackQueryHandler(wallet_charge_preset, pattern=r'^wchg_\d+$'))
    app.add_handler(CallbackQueryHandler(wallet_pay_zarinpal, pattern=r'^wpay_zp_\d+$'))
    app.add_handler(CallbackQueryHandler(wallet_pay_card, pattern=r'^wpay_card_\d+$'))
    app.add_handler(CallbackQueryHandler(wallet_check, pattern=r'^wchk_'))
    app.add_handler(CallbackQueryHandler(admin_wallet_card_ok, pattern=r'^wadmin_ok_\d+$'))
    app.add_handler(CallbackQueryHandler(admin_wallet_card_no, pattern=r'^wadmin_no_\d+(?:_[a-z]+)?$'))
    app.add_handler(CallbackQueryHandler(
        admin_wallet_review_prompt, pattern=r'^wadmin_review_(?:ok|no)_\d+$'
    ))
    app.add_handler(CallbackQueryHandler(
        admin_wallet_review_back, pattern=r'^wadmin_review_back_\d+$'
    ))

    app.add_handler(CallbackQueryHandler(store_menu, pattern='^store$'))
    app.add_handler(CallbackQueryHandler(show_category, pattern=r'^storecat_\d+$'))
    app.add_handler(CallbackQueryHandler(show_product, pattern=r'^storeprod_\d+$'))
    app.add_handler(CallbackQueryHandler(sens_menu, pattern='^sens$'))
    app.add_handler(CallbackQueryHandler(sens_pc_menu, pattern='^sens_pc$'))
    app.add_handler(CallbackQueryHandler(sens_mobile_menu, pattern='^sens_mobile$'))
    app.add_handler(CallbackQueryHandler(sens_buy, pattern=r'^sens_buy_\d+$'))
    app.add_handler(CallbackQueryHandler(my_orders, pattern='^my_orders$'))
    app.add_handler(CallbackQueryHandler(track_button, pattern='^track_order$'))
    app.add_handler(CallbackQueryHandler(my_account, pattern='^my_account$'))

    # پنل ادمین
    app.add_handler(CallbackQueryHandler(admin_home_cb, pattern='^adm_home$'))
    app.add_handler(CallbackQueryHandler(admin_users, pattern='^adm_users$'))
    app.add_handler(CallbackQueryHandler(
        admin_users_with_balance, pattern='^adm_users_balance$'
    ))
    app.add_handler(CallbackQueryHandler(admin_user_card, pattern=r'^adm_user_\d+$'))
    app.add_handler(CallbackQueryHandler(admin_block_toggle, pattern=r'^adm_block_[01]_\d+$'))
    app.add_handler(CallbackQueryHandler(admin_user_orders, pattern=r'^adm_ords_\d+$'))
    app.add_handler(CallbackQueryHandler(
        admin_wallet_empty, pattern=r'^adm_wempty_(?:confirm_)?\d+$'
    ))
    app.add_handler(CallbackQueryHandler(admin_failed, pattern='^adm_failed$'))
    app.add_handler(CallbackQueryHandler(admin_open_orders, pattern='^adm_open$'))
    app.add_handler(CallbackQueryHandler(admin_retry, pattern=r'^adm_retry_\d+$'))
    app.add_handler(CallbackQueryHandler(admin_mark_done, pattern=r'^adm_done_\d+$'))
    app.add_handler(CallbackQueryHandler(admin_stuck_cancel, pattern=r'^adm_cancel_\d+$'))
    app.add_handler(CallbackQueryHandler(admin_tickets, pattern='^adm_tickets$'))
    app.add_handler(CallbackQueryHandler(
        admin_credential_tickets, pattern='^adm_cred_tickets$'
    ))
    app.add_handler(CallbackQueryHandler(admin_ticket_close, pattern=r'^adm_tclose_\d+$'))
    app.add_handler(CallbackQueryHandler(
        site_panel_router, pattern=r'^admx_site(?:cred|receipt)'
    ))
    app.add_handler(CallbackQueryHandler(admin_ext_router, pattern=r'^admx_'))
    app.add_handler(
        CallbackQueryHandler(
            studio_router, pattern=r'^studio_(?:home|g2|payments)$'
        )
    )
    app.add_handler(CallbackQueryHandler(
        appear_router, pattern=r'^ap_(?:home$|h:|c:|i:|cle:|rst:)'
    ))
    app.add_handler(CallbackQueryHandler(
        theme_router, pattern=r'^th_'
    ))

    # دعوت دوستان و مسابقه (رفرال)
    app.add_handler(CallbackQueryHandler(referral_user_router, pattern=r'^refu_'))
    app.add_handler(CallbackQueryHandler(
        referral_admin_router, pattern=REFERRAL_ADMIN_PATTERN
    ))
    app.add_handler(InlineQueryHandler(referral_inline_query))

    # رویداد جدید بازی (اعلام آیتم تازه در چنل‌ها)
    game_events.register(app)

    app.add_handler(CallbackQueryHandler(admin_kyc_approve, pattern=r'^kyc_ok_\d+_\d+$'))
    app.add_handler(CallbackQueryHandler(admin_kyc_reject, pattern=r'^kyc_no_\d+_\d+$'))
    app.add_handler(CallbackQueryHandler(pay_back_methods, pattern=r'^pay_back_\d+$'))

    # آخرین مسیرِ گروه صفر: فقط دکمه‌ای که هیچ مسیرِ دیگری نگرفت.
    app.add_handler(CallbackQueryHandler(stale_button))

    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
        text_router,
    ))

    logging.info("Atomic Bot started")
    app.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == '__main__':
    main()
