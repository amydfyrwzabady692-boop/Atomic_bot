"""پرداخت سفارش جم: زرین‌پال، کارت‌به‌کارت، کیف پول + تایید ادمین."""
from html import escape
import asyncio
import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    ContextTypes, ConversationHandler, MessageHandler,
    CallbackQueryHandler, filters,
)

from keyboards import (
    zarinpal_pay_keyboard, card_payment_keyboard, receipt_skip_keyboard,
    admin_card_keyboard, admin_card_confirm_keyboard, main_menu,
    pay_method_keyboard, admin_failed_order_keyboard,
    credential_post_pay_support_keyboard,
)
from db import (
    get_order, fulfill_order, get_or_create_user,
    get_order_items, get_gem_infos_for_order, terms_accepted,
    get_order_payable, apply_wallet_to_order, get_wallet_balance,
    get_setting, get_bool_setting, save_payment_receipt,
    validate_order_financials, order_belongs_to, bind_order_authority,
    get_order_payment_expected, record_order_payment_verified,
    is_order_payment_expired,
    prepare_card_order_payment, cancel_order_and_refund,
    expire_order_and_refund,
    approve_card_order_payment, reject_card_order_payment,
    log_payment_attempt, log_admin_action, detach_order_authority_to_wallet,
    get_gateway_wallet_charge, complete_wallet_charge_by_authority,
    get_credential_order,
    get_gift_card_order, get_star_order, auto_delivery_user_text,
    resolve_late_zarinpal_recovery, credit_verified_gateway_to_wallet,
    list_pending_zarinpal_orders, list_pending_zarinpal_wallet_charges,
    apply_discount_code_to_order, order_discount_info,
)
from payments import request_payment, verify_payment, verify_payment_detailed
from admin_notify import notify_admin, notify_credential_admins, is_admin
from credential_vault import decrypt_credentials
from review_broadcast import admin_display_name, broadcast_reviewed, remember_notices
import time
import g2bulk

log = logging.getLogger(__name__)

try:
    _ttl_minutes = int(os.getenv('ORDER_PAYMENT_TTL_MINUTES', '15'))
except ValueError:
    _ttl_minutes = 15
ZP_TTL_SEC = max(5, min(_ttl_minutes, 120)) * 60
ZP_MAX_CHECKS = 10
_FULFILLMENT_SLOTS = asyncio.Semaphore(4)

load_dotenv(dotenv_path=Path(__file__).parent.parent / '.env')

CARD_NUMBER = (
    os.getenv('CARD_TRANSFER_NUMBER')
    or os.getenv('CARD_NUMBER')
    or ''
).strip()
CARD_HOLDER = (
    os.getenv('CARD_TRANSFER_HOLDER')
    or os.getenv('CARD_HOLDER')
    or ''
).strip()
CARD_BANK = (
    os.getenv('CARD_TRANSFER_BANK')
    or os.getenv('CARD_BANK')
    or ''
).strip()
ADMIN_CHAT_ID = os.getenv('ADMIN_CHAT_ID', '').strip()
_cb = (os.getenv('PAYMENT_CALLBACK_BASE') or '').strip().rstrip('/')
if not _cb:
    _domain = (os.getenv('BOT_DOMAIN') or 'botatomic.atomicshop.ir').strip()
    _cb = _domain if _domain.startswith('http') else f'https://{_domain}'
CALLBACK_BASE = _cb.rstrip('/')

WAIT_RECEIPT = 0

VPN_WARNING = (
    "⚠️ تلگرام فیلتر است؛ اول لینک را *کپی* کن، بعد VPN را خاموش کن و لینک را در مرورگر باز کن.\n"
)


async def fulfill_order_async(order_id):
    """Bound supplier work so concurrent checkouts cannot exhaust DB/API slots."""
    async with _FULFILLMENT_SLOTS:
        return await asyncio.to_thread(fulfill_order, order_id)


def _receipt_admin_caption(order_id, pending, user, receipt_text=''):
    """کپشن کوتاه و امن برای کارت بررسی رسید ادمین."""
    order = get_order(order_id)
    items = get_order_items(order_id)
    shop = get_setting('shop_name', 'Atomic Shop') or 'Atomic Shop'
    item_lines = []
    for item in items[:5]:
        qty = int(item[3] or 1)
        item_lines.append(
            f"• {escape(str(item[1] or 'محصول')[:70])}"
            + (f" × {qty}" if qty > 1 else "")
        )
    if len(items) > 5:
        item_lines.append(f"• و {len(items) - 5} مورد دیگر")
    products = '\n'.join(item_lines) or '• محصول ثبت‌شده در سفارش'
    game_lines = []
    try:
        for info in get_gem_infos_for_order(order_id)[:3]:
            game_uid = info[2] or '—'
            player = info[3] or 'در انتظار دریافت'
            game_lines.append(
                f"🎮 آیدی بازی: <code>{escape(str(game_uid)[:50])}</code>\n"
                f"🏷 نام داخل بازی: {escape(str(player)[:80])}"
            )
    except Exception:
        # سفارش‌های فروشگاه و پک سنس طبیعتاً اطلاعات بازی ندارند.
        pass
    game_info = ('\n' + '\n'.join(game_lines)) if game_lines else ''
    username = f"@{user.username}" if user.username else "ندارد"
    total = int(order[2] if order else pending.get('total', 0))
    wallet_paid = int(order[7] if order else 0)
    card_paid = int(pending.get('total', max(0, total - wallet_paid)))
    note = (receipt_text or '').strip()
    note_line = f"\n📝 توضیح رسید: {escape(note[:180])}" if note else ''
    return (
        f"🧾 <b>بررسی پرداخت {escape(shop)}</b>\n"
        f"━━━━━━━━━━━━━━━\n"
        f"🛍 <b>سفارش #{order_id}</b>\n"
        f"{products}\n\n"
        f"💳 مبلغ واریزی: <b>{card_paid:,} تومان</b>\n"
        f"💰 مبلغ کل: {total:,} تومان\n"
        + (f"👛 کسر از کیف پول: {wallet_paid:,} تومان\n" if wallet_paid else "")
        + f"🔖 روش پرداخت: کارت‌به‌کارت\n"
        f"━━━━━━━━━━━━━━━\n"
        f"👤 کاربر: {escape(user.full_name or '—')}\n"
        f"🔗 نام کاربری: {escape(username)}\n"
        f"🆔 شناسه تلگرام: <code>{user.id}</code>"
        f"{game_info}"
        f"{note_line}\n\n"
        f"پس از تطبیق عکس رسید و مبلغ، پرداخت را تأیید یا رد کنید."
    )


async def _edit_review_message(query, text, reply_markup=None, parse_mode=None):
    """نتیجه بررسی را روی پیام متنی، عکس یا فایل رسید ثبت می‌کند."""
    if query.message and (query.message.photo or query.message.document):
        await query.edit_message_caption(
            caption=text, parse_mode=parse_mode, reply_markup=reply_markup
        )
    else:
        await query.edit_message_text(
            text=text, parse_mode=parse_mode, reply_markup=reply_markup
        )


def _order_pay_keyboard(order_id, db_id=None):
    order = get_order(order_id)
    if not order:
        return pay_method_keyboard(order_id, can_wallet=False, show_discount=False)
    remaining = get_order_payable(order_id)
    # همیشه از صاحب سفارش بخوان تا db_id کهنه باعث مخفی شدن دکمه نشود
    owner_id = db_id or order[1]
    bal = int(get_wallet_balance(owner_id) or 0)
    disc, wpaid, has_auth, status = order_discount_info(order_id)
    can_disc = (status == 'pending' and disc == 0 and wpaid == 0 and not has_auth and remaining > 0)
    return pay_method_keyboard(
        order_id,
        can_wallet=remaining > 0,
        wallet_balance=bal,
        remaining=remaining,
        show_discount=can_disc,
    )


async def _order_for_user(update, ctx, order_id):
    """سفارش را فقط به مالک واقعی تلگرام برمی‌گرداند."""
    user = update.effective_user
    db_id, _ = await asyncio.to_thread(
        get_or_create_user,
        user.id, user.first_name or '', user.last_name or '', user.username or '',
    )
    ctx.user_data['db_id'] = db_id
    order, belongs = await asyncio.gather(
        asyncio.to_thread(get_order, order_id),
        asyncio.to_thread(
            order_belongs_to,
            order_id,
            user_db_id=db_id,
            telegram_id=user.id,
        ),
    )
    if not order or not belongs:
        return None, db_id
    return order, db_id


def _delivery_preflight(order_id, force=True):
    """پیش از دریافت پول، موجودی سرویس تحویل خودکار را بررسی می‌کند."""
    gift = get_gift_card_order(order_id)
    if gift:
        available, cost, balance, error = g2bulk.can_fulfill_gift_card(
            gift['product_id'], force=force
        )
        if not available:
            return False, error or 'موجودی گیفت‌کارت کافی نیست.', cost, balance
        return True, None, cost, balance
    star = get_star_order(order_id)
    if star:
        available, cost, balance, error = g2bulk.can_fulfill_stars(
            star['catalogue'], force=force
        )
        if not available:
            return False, error or 'موجودی استارز کافی نیست.', cost, balance
        return True, None, cost, balance
    import games_db
    game_topup = games_db.get_game_topup_order(order_id)
    if game_topup:
        available, cost, balance, error = g2bulk.can_fulfill_game(
            game_topup['game_code'], game_topup['catalogue'], force=force
        )
        if not available:
            return False, error or 'موجودی این بسته کافی نیست.', cost, balance
        return True, None, cost, balance
    for info in get_gem_infos_for_order(order_id):
        # info_id, pkg_id, uid, name, auto_deliver, catalogue, g2_id, amount,
        # g2_status[, purchase_type, plan_type]
        auto_deliver = info[4]
        catalogue = info[5]
        amount = info[7]
        if not auto_deliver:
            continue
        available, cost, balance, error = g2bulk.can_fulfill(
            amount, catalogue or str(amount), force=force
        )
        if not available:
            return False, error or 'موجودی این بسته در حال حاضر کافی نیست.', cost, balance
        force = False
    return True, None, None, None


async def _alert_fulfill_issue(bot, order_id, status, payment_hint='', refunded=None):
    if status == 'processing':
        return
    order = get_order(order_id)
    if not order:
        return
    tg = order[6] or '—'
    refund_line = ''
    if refunded is not None:
        refund_line = f"\n💰 مبلغ برگشتی به کیف پول: *{int(refunded):,}* ت"
    elif str(status).startswith('refunded:'):
        try:
            amt = int(str(status).split(':', 1)[1])
            refund_line = f"\n💰 مبلغ برگشتی به کیف پول: *{amt:,}* ت"
        except (TypeError, ValueError):
            refund_line = '\n💰 مبلغ به کیف پول کاربر برگشت.'
    reason = _failure_reason(order_id, status)
    await notify_admin(
        bot,
        (
            f"⚠️ مشکل تحویل سفارش #{order_id}\n"
            f"━━━━━━━━━━━━━━━\n"
            f"وضعیت: {status}\n"
            f"پرداخت: {payment_hint or order[4]}\n"
            f"مبلغ سفارش: {order[2]:,} ت"
            f"{refund_line.replace('*', '')}\n"
            f"کاربر: {tg}"
            + (f"\n\nدلیل: {reason}" if reason else '')
            + "\n\nاگر ریفاند انجام شده، کاربر مطلع شده است."
        ),
        reply_markup=admin_failed_order_keyboard(order_id, str(tg) if tg != '—' else ''),
        parse_mode=None,
    )


def _failure_reason(order_id, status=''):
    """دلیلِ واقعی (همان که تامین‌کننده گفت) — قبلاً پیام فقط «refunded:…» داشت."""
    try:
        from db import get_gift_card_order

        gift = get_gift_card_order(order_id)
    except Exception:  # noqa: BLE001
        gift = None
    if gift and gift.get('last_error'):
        return str(gift['last_error'])[:900]
    try:
        from db import star_order_error

        star_error = star_order_error(order_id)
    except Exception:  # noqa: BLE001
        star_error = ''
    if star_error:
        return str(star_error)[:900]
    try:
        import games_db

        game_error = games_db.game_order_error(order_id)
    except Exception:  # noqa: BLE001
        game_error = ''
    if game_error:
        return str(game_error)[:900]
    text = str(status or '')
    if text and not text.startswith(('refunded:', 'partial_refunded:')) and text not in (
            'failed', 'processing'):
        return text[:900]
    return ''


async def _notify_gift_no_code(bot, order_id):
    """خرید شد ولی کدی نیامد: یک‌بار به مدیر، با جوابِ خامِ تامین‌کننده."""
    from db import claim_gift_issue_notice, get_gift_card_order
    from g2bulk import GIFT_NO_CODE

    gift = await asyncio.to_thread(get_gift_card_order, order_id)
    if not gift or gift.get('g2_status') != GIFT_NO_CODE:
        return
    if not await asyncio.to_thread(claim_gift_issue_notice, order_id):
        return
    await notify_admin(bot, (
        f'⚠️ گیفت‌کارت سفارش #{order_id} خریده شد ولی کدی نیامد\n'
        f'{gift.get("brand_title") or ""} — {gift.get("face_label") or ""}\n'
        f'سفارش تامین‌کننده: {gift.get("g2_order_id") or "—"}\n'
        'ریفاند نشد (پولش از کیف پول تامین‌کننده رفته). کد یا فایل را از پنل تامین‌کننده '
        'بردار و برای خریدار بفرست.\n\n'
        f'{str(gift.get("last_error") or "")[:900]}'), parse_mode=None)


async def _notify_sense_sale(bot, order_id):
    """بعد از خرید پک سنس — آیدی کاربر را برای ارسال در پیوی به ادمین بفرست."""
    order = get_order(order_id)
    if not order:
        return
    items = get_order_items(order_id)
    titles = '، '.join(it[1] for it in items) if items else 'پک سنس'
    tg = order[6] or '—'
    uname = '—'
    name = '—'
    try:
        from db import get_user_profile
        p = get_user_profile(telegram_id=tg)
        if p:
            name = f"{p[3] or ''} {p[4] or ''}".strip() or '—'
            un = (p[2] or '').strip()
            uname = f"@{un}" if un else '—'
    except Exception:
        log.warning(
            "Could not load profile for sensitivity order=%s telegram_id=%s",
            order_id,
            tg,
            exc_info=True,
        )
    text = (
        f"🎯 *خرید پک سنس — سفارش #{order_id}*\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"پک: *{titles}*\n"
        f"مبلغ: *{order[2]:,}* تومان\n"
        f"پرداخت: `{order[4]}`\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"نام: {name}\n"
        f"آیدی: *{uname}*\n"
        f"شناسه عددی:\n`{tg}`\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"برو پیوی این کاربر و پک را بفرست.\n"
        f"_(روی شناسه بزن تا کپی شود)_"
    )
    await notify_admin(bot, text)


async def _notify_manual_star_sale(bot, order_id, payment_hint=''):
    """اعلان سفارش استارز دستی برای واریز ادمین."""
    order = await asyncio.to_thread(get_order, order_id)
    if not order:
        return
    star = await asyncio.to_thread(get_star_order, order_id)
    if not star:
        log.warning('manual star notify skipped; star order %s not found', order_id)
        return
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup, CopyTextButton
    tg = order[6] or '—'
    target_un = (star.get('target_username') or '—').strip().lstrip('@')
    stars_amt = int(star.get('stars_amount') or 0)
    title = star.get('title') or f"{stars_amt:,} استارز"
    amount = int(star.get('sale_toman') or order[2])
    name = '—'
    uname = '—'
    try:
        from db import get_user_profile
        p = await asyncio.to_thread(get_user_profile, telegram_id=tg)
        if p:
            name = f"{p[3] or ''} {p[4] or ''}".strip() or '—'
            un = (p[2] or '').strip()
            uname = f"@{un}" if un else '—'
    except Exception:
        pass

    text = (
        f"⭐ *سفارش استارز دستی — #{order_id}*\n"
        f"━━━━━━━━━━━━━━━\n"
        f"بسته: *{title}*\n"
        f"تعداد استارز: *{stars_amt:,}* ⭐\n"
        f"مبلغ: *{amount:,}* تومان\n"
        f"پرداخت: `{payment_hint or order[4]}`\n"
        f"━━━━━━━━━━━━━━━\n"
        f"خریدار: {name} ({uname})\n"
        f"شناسه خریدار: `{tg}`\n\n"
        f"🎯 *آیدی مقصد واریز استارز:*\n"
        f"`@{target_un}`\n\n"
        f"_(روی آیدی بزن کپی می‌شود؛ استارز را برای این آیدی گیفت کن و دکمه «انجام شد» را بزن)_"
    )
    copy_un = f"@{target_un}" if target_un != '—' else ''
    row1 = []
    if copy_un:
        row1.append(InlineKeyboardButton('📋 کپی آیدی مقصد', copy_text=CopyTextButton(text=copy_un)))
    row1.append(InlineKeyboardButton('✅ انجام شد (تحویل)', callback_data=f'admx_stardone_{order_id}'))

    markup = InlineKeyboardMarkup([
        row1,
        [InlineKeyboardButton(f'🔍 جزئیات سفارش #{order_id}', callback_data=f'admx_orddetail_{order_id}')],
    ])
    await notify_admin(bot, text, reply_markup=markup, parse_mode='Markdown')


async def _notify_credential_sale(bot, order_id, *, event='paid'):
    """اعلان ادمین برای سفارش جم با اطلاعات.

    event:
      created — سفارش ساخته شد، هنوز پرداخت نشده
      paid — پرداخت تأیید شد؛ ادمین باید تحویل دهد
    """
    row = await asyncio.to_thread(get_credential_order, order_id)
    if not row:
        log.warning('credential notify skipped; order %s not found', order_id)
        return False
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    method = row[6]
    method_label = {
        'google': 'Gmail/Google', 'facebook': 'Facebook', 'vk': 'VK',
        'uid': 'آیدی بازی',
    }.get(method, method or '—')
    plan_type = str(row[5] or '')
    game_uid = str(row[18] or '').strip() if len(row) > 18 else ''
    is_gift = plan_type == 'gift' or method == 'uid'
    has_backup = False
    if row[7] and not is_gift:
        try:
            secret = decrypt_credentials(row[7])
            has_backup = bool(str(secret.get('backup_code') or '').strip())
        except Exception:
            has_backup = False
    title = str(row[4] or '—')
    amount = int(row[2] or 0)
    tg = row[1] or '—'
    qty = int(row[17] or 1) if len(row) > 17 else 1
    if event == 'created':
        extra = (
            f'آیدی بازی: {game_uid or "—"}\n'
            if is_gift else
            f'روش ورود: {method_label}\n'
            f'کد بک‌آپ: {"ثبت شده" if has_backup else "ثبت نشده"}\n'
        )
        text = (
            f'🆕 درخواست جم با اطلاعات — #{order_id}\n'
            f'محصول: {title}\n'
            f'تعداد: {qty} عدد\n'
            f'مبلغ: {amount:,} تومان\n'
            f'{extra}'
            f'کاربر: {tg}\n'
            f'وضعیت: در انتظار پرداخت کاربر\n\n'
            'بعد از پرداخت دوباره خبر می‌دهیم تا تحویل بدهی.'
        )
    else:
        extra = (
            f'آیدی بازی: {game_uid or "—"}\n'
            if is_gift else
            f'روش ورود: {method_label}\n'
            f'کد بک‌آپ: {"ثبت شده ✅" if has_backup else "ثبت نشده ⚠️"}\n'
        )
        text = (
            f'💰 پرداخت شد — جم با اطلاعات #{order_id}\n'
            f'محصول: {title}\n'
            f'تعداد: {qty} عدد از این بسته\n'
            f'مبلغ: {amount:,} تومان\n'
            f'{extra}'
            f'کاربر: {tg}\n\n'
            + (
                'گیفتی است؛ با آیدی بازی تحویل بده و «انجام شد» بزن.'
                if is_gift else
                'الان اطلاعات را باز کن، وارد اکانت شو و «انجام شد» بزن.'
            )
        )
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(
            '🔐 باز کردن سفارش', callback_data=f'admx_credential_{order_id}'
        )
    ]])
    if event == 'created':
        # فقط ادمین کامل / owner — پشتیبان credential تا پرداخت خبر نگیرد
        ok = await notify_admin(
            bot, text, reply_markup=markup, parse_mode=None,
        )
    else:
        ok = await notify_credential_admins(
            bot, text, reply_markup=markup, parse_mode=None,
        )
    if not ok:
        log.error('credential admin notify failed for order %s event=%s', order_id, event)
    return ok


def _parse_refunded_amount(status):
    text = str(status or '')
    if text.startswith('refunded:'):
        try:
            return int(text.split(':', 1)[1])
        except (TypeError, ValueError):
            return 0
    return None


def _success_user_text(order_id, status, ref_id=None):
    auto_text = auto_delivery_user_text(order_id)
    if auto_text and status in ('delivered', 'processing', 'paid', 'manual_star'):
        return auto_text
    if status == 'sense_manual':
        msg = (
            f"✅ *پرداخت موفق — سفارش #{order_id}*\n"
        )
        if ref_id:
            msg += f"کد پیگیری: `{ref_id}`\n"
        msg += (
            "پک سنس ثبت شد.\n"
            "به‌زودی در *پیوی تلگرام* برات ارسال می‌شود."
        )
        return msg
    credential_order = get_credential_order(order_id)
    msg = f"✅ *پرداخت موفق — سفارش #{order_id}*\n"
    if ref_id:
        msg += f"کد پیگیری: `{ref_id}`\n"
    if status == 'delivered':
        msg += "💎 جم به‌صورت خودکار به اکانتت واریز شد."
    elif status == 'paid' and credential_order:
        from db import get_credential_support_contact, get_gift_support_contact
        plan_type = str(credential_order[5] or '')
        method = str(credential_order[6] or '')
        is_gift = plan_type == 'gift' or method == 'uid'
        support = (
            get_gift_support_contact() if is_gift else get_credential_support_contact()
        )
        if is_gift:
            msg += (
                'سفارش بویاه پس گیفتی ثبت شد.\n\n'
                f'حالا برو پیوی ادمین ({support["handle"]}) و بنویس:\n'
                f'`سفارش #{order_id}`\n'
                'از دکمه زیر مستقیم پیوی ادمین باز می‌شود.'
            )
        else:
            msg += (
                'سفارش جم با اطلاعات برای بررسی ادمین ثبت شد.\n\n'
                '🆘 اگر بک‌آپ بلد نبودی، پیدا نکردی، یا کد کار نکرد:\n'
                f'به پشتیبانی ({support["handle"]}) پیام بده و بنویس:\n'
                f'`سفارش #{order_id}`\n'
                'از دکمه زیر هم می‌توانی مستقیم پیوی پشتیبانی را باز کنی.'
            )
    elif status == 'paid':
        msg += "سفارش ثبت شد."
    else:
        msg += "سفارش ثبت شد و در حال پردازش است.\nنتیجه نهایی به‌صورت خودکار برایت ارسال می‌شود."
    return msg


def _fail_refund_user_text(order_id, refunded):
    amount = int(refunded or 0)
    msg = f"❌ *سفارش #{order_id} انجام نشد.*\n"
    if amount > 0:
        msg += (
            f"💰 مبلغ *{amount:,}* تومان به کیف پولت برگشت.\n"
            "می‌توانی دوباره خرید کنی یا موجودی را در حسابت نگه داری."
        )
    else:
        msg += "مبلغ پرداختی توسط پشتیبانی بررسی و پیگیری می‌شود."
    return msg


async def _notify_admin_delivery_success(bot, order_id, payment_hint=''):
    order = get_order(order_id)
    if not order:
        return
    tg = order[6] or '—'
    await notify_admin(
        bot,
        (
            f"✅ سفارش #{order_id} با موفقیت در G2Bulk تکمیل شد.\n"
            f"پرداخت: {payment_hint or order[4]}\n"
            f"مبلغ: {order[2]:,} ت\n"
            f"کاربر: `{tg}`"
        ),
        parse_mode='Markdown',
    )


async def _handle_fulfill_result(
    bot, order_id, success, status, *, tg_id=None, payment_hint='',
    ref_id=None, edit_message=None, reply_markup=None,
):
    """پیام‌های کاربر/ادمین برای نتیجه تحویل بعد از پرداخت موفق."""
    from db import mark_delivery_notified

    if success and status == 'kyc_hold':
        # پول رسیده؛ تحویل تا تایید احراز هویت صبر می‌کند (handlers/identity.py).
        from handlers.identity import announce_identity_hold

        await announce_identity_hold(bot, order_id, tg_id=tg_id, edit_message=edit_message)
        return 'kyc_hold'

    refunded = _parse_refunded_amount(status)
    gift_text = None
    if success and status in ('delivered', 'processing', 'paid', 'manual_star'):
        gift_text = auto_delivery_user_text(order_id)
    if success and status == 'delivered':
        text = gift_text or _success_user_text(order_id, status, ref_id)
        if gift_text:
            if edit_message:
                try:
                    await edit_message(
                        f"✅ سفارش #{order_id} تحویل شد.\nکد گیفت‌کارت در پیام بعدی است."
                    )
                except Exception:
                    pass
            if tg_id:
                await _notify_user(bot, tg_id, gift_text, parse_mode=None)
        elif edit_message:
            await edit_message(text)
        elif tg_id:
            await _notify_user(bot, tg_id, text)
        await _notify_admin_delivery_success(bot, order_id, payment_hint)
        await asyncio.to_thread(mark_delivery_notified, order_id, 'user')
        await asyncio.to_thread(mark_delivery_notified, order_id, 'admin')
        return 'delivered'

    if success and status in ('paid', 'processing', 'sense_manual', 'manual_star'):
        if status == 'processing':
            try:
                await _notify_gift_no_code(bot, order_id)
            except Exception:  # noqa: BLE001 — خبرِ مدیر نباید پیامِ خریدار را بخواباند
                log.exception('gift no-code notice failed order=%s', order_id)
        if status == 'sense_manual':
            await _notify_sense_sale(bot, order_id)
        elif status == 'manual_star':
            await _notify_manual_star_sale(bot, order_id, payment_hint)
        elif await asyncio.to_thread(get_credential_order, order_id):
            try:
                await _notify_credential_sale(bot, order_id, event='paid')
            except Exception:
                log.exception(
                    'credential paid notify crashed for order %s', order_id
                )
        text = _success_user_text(order_id, status, ref_id)
        is_cred = (
            status not in ('sense_manual', 'manual_star')
            and await asyncio.to_thread(get_credential_order, order_id)
        )
        if edit_message:
            await edit_message(text)
        elif tg_id:
            await _notify_user(bot, tg_id, text)
        if is_cred and tg_id:
            await _send_credential_post_pay_support(bot, tg_id, order_id)
        return status

    # ناموفق / ریفاند
    await _alert_fulfill_issue(
        bot, order_id, status, payment_hint, refunded=refunded,
    )
    text = _fail_refund_user_text(order_id, refunded if refunded is not None else 0)
    if edit_message:
        await edit_message(text)
    elif tg_id:
        await _notify_user(bot, tg_id, text)
    if refunded is not None:
        await asyncio.to_thread(mark_delivery_notified, order_id, 'user')
        await asyncio.to_thread(mark_delivery_notified, order_id, 'admin')
    return 'failed'


def _zarinpal_link_text(order_id, total, pay_url):
    return (
        f"✦ *پرداخت زرین‌پال*\n"
        f"سفارش `#{order_id}`\n"
        f"مبلغ: *{total:,}* تومان\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"*راهنما*\n"
        f"۱ · لینک را لمس کن و *کپی* کن\n"
        f"۲ · *VPN را خاموش* کن\n"
        f"۳ · لینک را در مرورگر باز کن و پرداخت کن\n"
        f"۴ · بعد از پرداخت موفق، تأیید خودکار است؛ به ربات برگرد\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"🔗 *لینک پرداخت*\n"
        f"`{pay_url}`"
    )


def _card_pretty(num):
    return ' '.join(num[i:i + 4] for i in range(0, len(num), 4)) if num else '—'


def _pending(ctx, order_id=None):
    p = ctx.user_data.get('pending_order') or {}
    if order_id and p.get('order_id') != order_id:
        order = get_order(order_id)
        if not order:
            return None
        p = {
            'order_id': order[0],
            'total': order[2],
            'tg_id': int(order[6]) if order[6] else None,
        }
        ctx.user_data['pending_order'] = p
    return p


async def _notify_user(bot, tg_id, text, reply_markup=None, parse_mode='Markdown'):
    if not tg_id:
        return
    try:
        await bot.send_message(
            chat_id=int(tg_id),
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup if reply_markup is not None else main_menu(),
        )
    except Exception:
        log.exception('Could not notify Telegram user %s', tg_id)


async def _send_credential_post_pay_support(bot, tg_id, order_id):
    """بعد از پرداخت موفق: گزینه پیام به پشتیبانی با شماره سفارش."""
    if not tg_id or not order_id:
        return
    from db import (
        get_credential_support_contact, get_credential_order, get_gift_support_contact,
    )
    row = await asyncio.to_thread(get_credential_order, order_id)
    is_gift = bool(row) and (
        str(row[5] or '') == 'gift' or str(row[6] or '') == 'uid'
    )
    support = await asyncio.to_thread(
        get_gift_support_contact if is_gift else get_credential_support_contact
    )
    handle_line = (
        f'\n\n🎧 آیدی پشتیبان:\n`{support["handle"]}`'
        if support.get('handle')
        else ''
    )
    if is_gift:
        text = (
            f'✅ *پرداخت سفارش #{order_id} ثبت شد*\n'
            '━━━━━━━━━━━━━━━\n'
            'حالا برو *پیوی ادمین* و همین شماره سفارش را بفرست.'
            f'{handle_line}'
        )
    else:
        text = (
            f'✅ *پرداخت سفارش #{order_id} ثبت شد*\n'
            '━━━━━━━━━━━━━━━\n'
            'حالا دسترسی به آیدی پشتیبان باز شد.\n'
            'اگر بک‌آپ بلد نیستی یا کار نمی‌کند، به پشتیبان پیام بده '
            'و حتماً شماره سفارش را بنویس.'
            f'{handle_line}'
        )
    try:
        await bot.send_message(
            chat_id=int(tg_id),
            text=text,
            parse_mode='Markdown',
            reply_markup=credential_post_pay_support_keyboard(
                order_id,
                support.get('handle') or support.get('username') or 'پشتیبانی',
                support.get('url'),
                mode='gift' if is_gift else 'credentials',
            ),
        )
    except Exception:
        log.exception(
            'Could not send credential post-pay support for order %s', order_id
        )


async def start_zarinpal(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not get_bool_setting('payments_enabled', True):
        await query.edit_message_text("⛔ پرداخت جدید موقتاً توسط مدیریت متوقف شده است.")
        return
    order_id = int(query.data.split('_')[-1])
    pending = _pending(ctx, order_id) or {
        'order_id': order_id,
        'tg_id': update.effective_user.id,
    }
    order, db_id = await _order_for_user(update, ctx, order_id)
    if not order or order[3] not in ('pending',):
        await query.edit_message_text("❌ سفارش پیدا نشد، متعلق به شما نیست یا قابل پرداخت نیست.")
        return
    if not get_bool_setting('zarinpal_enabled', True):
        await query.edit_message_text(
            "❌ درگاه زرین‌پال موقتاً غیرفعال است.",
            reply_markup=_order_pay_keyboard(order_id, ctx.user_data.get('db_id')),
        )
        return

    # پیش از پرداخت فقط «بازگشت وجه نداریم»؛ احراز هویت بعد از پرداخت و فقط
    # بالای سقف (db.claim_identity_hold).
    from handlers.identity import terms_gate
    if not await terms_gate(query, update.effective_user.id, order_id):
        return

    valid, _net_total, payable, financial_error = validate_order_financials(order_id)
    if not valid or payable <= 0:
        await query.edit_message_text(
            f"❌ اطلاعات مالی سفارش امن نیست: {financial_error or 'مبلغ قابل پرداخت صفر است.'}"
        )
        return
    available, availability_error, _cost, _balance = await asyncio.to_thread(
        _delivery_preflight, order_id
    )
    if not available:
        log_payment_attempt(
            provider='g2bulk', event='preflight', status='failed',
            amount=payable, order_id=order_id,
            telegram_id=update.effective_user.id,
            message=availability_error,
        )
        await query.edit_message_text(
            "❌ موجودی این بسته در حال حاضر کافی نیست؛ "
            "برای جلوگیری از کسر پول، پرداخت باز نشد."
        )
        return

    total = order[2]
    wallet_paid = int(order[7] or 0)
    pending['total'] = payable
    callback_base = get_setting('payment_callback_base', CALLBACK_BASE).rstrip('/')
    if not callback_base:
        await query.edit_message_text(
            "❌ آدرس callback درگاه تنظیم نشده.\n"
            "ادمین باید `PAYMENT_CALLBACK_BASE` را در سرور ست کند."
        )
        return

    from payments import _merchant
    if not _merchant():
        await query.edit_message_text(
            "❌ مرچنت زرین‌پال تنظیم نشده. فعلاً از کارت‌به‌کارت استفاده کن."
        )
        return

    if order[5]:
        expected = get_order_payment_expected(order_id)
        if expected != payable:
            await query.edit_message_text(
                "❌ مبلغ لینک قبلی با سفارش تطابق ندارد. سفارش را لغو و دوباره ثبت کن."
            )
            return
        pay_url = f"https://payment.zarinpal.com/pg/StartPay/{order[5]}"
        await query.edit_message_text(
            _zarinpal_link_text(order_id, payable, pay_url),
            parse_mode='Markdown',
            reply_markup=zarinpal_pay_keyboard(order_id, pay_url),
        )
        return

    callback_url = f"{callback_base}/payment/callback?order={order_id}"
    # صاحبِ کارتِ احرازشده فقط از همان کارت؛ بقیه از هر کارتی.
    from db import approved_cards, bind_gateway_card
    cards = await asyncio.to_thread(approved_cards, update.effective_user.id)
    pay_card = cards[0][1] if cards else ''
    authority, pay_url, err = await asyncio.to_thread(
        request_payment,
        payable,
        f"Atomic Bot — سفارش #{order_id}",
        callback_url,
        card_pan=pay_card,
    )
    if authority and pay_card:
        await asyncio.to_thread(bind_gateway_card, authority, update.effective_user.id, pay_card)
    if not authority or not pay_url:
        log_payment_attempt(
            provider='zarinpal', event='request', status='failed',
            amount=payable, order_id=order_id,
            telegram_id=update.effective_user.id, message=err,
        )
        await query.edit_message_text(
            "❌ ساخت لینک زرین‌پال ممکن نشد.\n"
            f"علت: `{err or 'نامشخص'}`\n\n"
            "فعلاً از *کارت‌به‌کارت* استفاده کن یا چند دقیقه بعد دوباره تلاش کن.",
            parse_mode='Markdown',
            reply_markup=_order_pay_keyboard(order_id, ctx.user_data.get('db_id')),
        )
        return

    bound, bind_error = bind_order_authority(
        order_id, authority, payable, user_db_id=db_id
    )
    if not bound:
        log_payment_attempt(
            provider='zarinpal', event='bind', status='failed',
            amount=payable, order_id=order_id, authority=authority,
            telegram_id=update.effective_user.id, message=bind_error,
        )
        await query.edit_message_text(
            f"❌ لینک ساخته شد اما به سفارش متصل نشد: {bind_error or 'خطای هم‌زمانی'}\n"
            "برای امنیت پرداخت از این لینک استفاده نکن و سفارش را دوباره بررسی کن."
        )
        return
    log_payment_attempt(
        provider='zarinpal', event='request', status='pending',
        amount=payable, order_id=order_id, authority=authority,
        telegram_id=update.effective_user.id,
    )
    pending['authority'] = authority
    pending['order_id'] = order_id
    pending['payable'] = payable
    ctx.user_data['pending_order'] = pending
    ctx.user_data.setdefault('zp_meta', {})[str(order_id)] = {
        'started': time.time(),
        'checks': 0,
        'payable': payable,
    }

    note = ""
    if wallet_paid > 0:
        note = f"از کیف پول کسر شد: *{wallet_paid:,}* ت\nباقی‌مانده: *{payable:,}* ت\n"
    text = (
        f"✦ *پرداخت زرین‌پال*\n"
        f"سفارش `#{order_id}`\n"
        f"مبلغ کل: *{total:,}* تومان\n"
        f"{note}"
        f"مبلغ درگاه: *{payable:,}* تومان\n"
        f"💳 فقط از کارت `{pay_card[:4]}-{pay_card[4:6]}**-****-{pay_card[12:]}`\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"*راهنما*\n"
        f"۱ · لینک را لمس کن و *کپی* کن\n"
        f"۲ · *VPN را خاموش* کن\n"
        f"۳ · در مرورگر باز کن و پرداخت کن\n"
        f"۴ · بعد از پرداخت موفق، تأیید خودکار است؛ به ربات برگرد\n"
        f"⏱ مهلت حدود ۱۵ دقیقه\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"🔗 *لینک پرداخت*\n"
        f"`{pay_url}`"
    )
    await query.edit_message_text(
        text, parse_mode='Markdown', reply_markup=zarinpal_pay_keyboard(order_id, pay_url)
    )


async def check_zarinpal(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("در حال بررسی…")
    order_id = int(query.data.split('_')[-1])
    order, _db_id = await _order_for_user(update, ctx, order_id)
    if not order:
        await query.edit_message_text("❌ سفارش پیدا نشد یا متعلق به شما نیست.")
        return
    if order[3] in ('paid', 'delivered', 'completed', 'processing'):
        await query.edit_message_text(
            f"✅ سفارش #{order_id} قبلاً پرداخت/تحویل شده است.\nوضعیت: `{order[3]}`",
            parse_mode='Markdown',
        )
        return
    if str(order[3] or '') in ('canceled', 'cancelled'):
        ok, detail = await recover_late_zarinpal(
            ctx.bot, order_id, authority=order[5], notify_user=False
        )
        if ok:
            await query.edit_message_text(
                f"✅ پرداخت دیرهنگام سفارش `#{order_id}` پیدا شد.\n"
                f"چون مهلت سفارش تمام شده بود، مبلغ به کیف پول واریز شد "
                f"و جم خودکار ارسال نشد.\n"
                f"جزئیات: {detail}",
                parse_mode='Markdown',
                reply_markup=main_menu(),
            )
        else:
            await query.edit_message_text(
                f"❌ سفارش `#{order_id}` لغو شده است و پرداخت تأیید نشد.\n"
                f"{detail}\n"
                "اگر پول از حسابت کم شده، شماره سفارش را برای پشتیبانی بفرست.",
                parse_mode='Markdown',
            )
        return

    authority = order[5]
    if not authority:
        await query.edit_message_text("❌ کد درگاه برای این سفارش ثبت نشده.")
        return

    meta = (ctx.user_data.get('zp_meta') or {}).get(str(order_id)) or {}
    started = float(meta.get('started') or time.time())
    checks = int(meta.get('checks') or 0) + 1
    payable = get_order_payment_expected(order_id)
    if payable <= 0:
        await query.edit_message_text(
            "❌ مبلغ ثابت درگاه برای این سفارش ثبت نشده؛ پرداخت تأیید نمی‌شود."
        )
        return
    meta.update({'started': started, 'checks': checks, 'payable': payable})
    ctx.user_data.setdefault('zp_meta', {})[str(order_id)] = meta
    elapsed = time.time() - started
    left = max(0, int(ZP_TTL_SEC - elapsed))

    verify_status, ref_id = await asyncio.to_thread(
        verify_payment_detailed, payable, authority
    )
    ok = verify_status == 'verified'
    if not ok:
        expired = is_order_payment_expired(order_id)
        log_payment_attempt(
            provider='zarinpal', event='verify',
            status='failed' if expired and verify_status == 'not_paid' else 'pending',
            amount=payable, order_id=order_id, authority=authority,
            telegram_id=update.effective_user.id,
            message=f'gateway status={verify_status}',
        )
        kb = zarinpal_pay_keyboard(
            order_id,
            f"https://payment.zarinpal.com/pg/StartPay/{authority}",
        )
        if expired and verify_status == 'not_paid':
            canceled, refunded, _expire_error = expire_order_and_refund(order_id)
            refund_text = (
                f"\n💰 {refunded:,} تومان به کیف پولت برگشت."
                if canceled and refunded else ''
            )
            await query.edit_message_text(
                f"⌛ *مهلت پرداخت تمام شد*\n"
                f"سفارش `#{order_id}`\n"
                f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
                f"پرداختی در درگاه ثبت نشده و سفارش لغو شد."
                f"{refund_text}",
                parse_mode='Markdown',
            )
            ctx.user_data.pop('pending_order', None)
            (ctx.user_data.get('zp_meta') or {}).pop(str(order_id), None)
        else:
            mins = max(1, (left + 59) // 60)
            unavailable = (
                "\n⚠️ ارتباط با درگاه موقتاً برقرار نشد؛ برای جلوگیری از لغو "
                "اشتباه، سفارش دوباره بررسی می‌شود."
                if verify_status == 'unavailable' else ''
            )
            await query.edit_message_text(
                f"⏳ هنوز پرداخت تایید نشده (بررسی {checks}/{ZP_MAX_CHECKS}).\n"
                f"اگر پرداخت کردی چند لحظه صبر کن و دوباره بزن.\n"
                f"⏱ حدود *{mins}* دقیقه از مهلت مانده.\n"
                f"اگر لینک را باز نکردی / پرداخت نکردی، صبر کن تا مهلت تمام شود یا روش دیگر را انتخاب کن.\n"
                f"{unavailable}\n"
                f"{VPN_WARNING}",
                parse_mode='Markdown',
                reply_markup=kb,
            )
        return

    recorded, record_status = record_order_payment_verified(
        order_id, 'zarinpal', payable, authority=authority, ref_id=ref_id
    )
    if not recorded:
        await _alert_fulfill_issue(
            ctx.bot, order_id, f'payment proof rejected: {record_status}', 'zarinpal'
        )
        await query.edit_message_text(
            "⚠️ بانک پرداخت را گزارش کرد اما تطبیق امنیتی سفارش ناموفق بود.\n"
            "هیچ جمی ارسال نشد؛ پشتیبانی تراکنش را بررسی می‌کند."
        )
        return
    if record_status == 'verified':
        log_payment_attempt(
            provider='zarinpal', event='verified', status='success',
            amount=payable, order_id=order_id, authority=authority,
            ref_id=ref_id, telegram_id=update.effective_user.id,
        )

    success, status = await fulfill_order_async(order_id)
    ctx.user_data.pop('pending_order', None)
    (ctx.user_data.get('zp_meta') or {}).pop(str(order_id), None)

    async def _edit(text):
        try:
            await query.edit_message_text(text, parse_mode='Markdown')
        except Exception:
            try:
                await query.edit_message_text(text)
            except Exception:
                pass

    await _handle_fulfill_result(
        ctx.bot, order_id, success, status,
        tg_id=update.effective_user.id,
        payment_hint='zarinpal',
        ref_id=ref_id,
        edit_message=_edit,
    )
    if success:
        await query.message.reply_text("چه کاری برات بکنم؟", reply_markup=main_menu())


async def start_card(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if not get_bool_setting('payments_enabled', True):
        await query.edit_message_text("⛔ پرداخت جدید موقتاً توسط مدیریت متوقف شده است.")
        return
    order_id = int(query.data.split('_')[-1])
    order, db_id = await _order_for_user(update, ctx, order_id)
    if not order or order[3] != 'pending':
        await query.edit_message_text("❌ سفارش متعلق به شما نیست یا قابل پرداخت نیست.")
        return
    if not get_bool_setting('card_transfer_enabled', True):
        await query.edit_message_text(
            "❌ کارت‌به‌کارت موقتاً غیرفعال است.",
            reply_markup=_order_pay_keyboard(order_id, ctx.user_data.get('db_id')),
        )
        return
    # احراز کارت پیش از پرداخت دیگر لازم نیست؛ فقط قوانین یک‌بار.
    from handlers.identity import terms_gate
    if not await terms_gate(query, update.effective_user.id, order_id):
        return
    available, _availability_error, _cost, _balance = await asyncio.to_thread(
        _delivery_preflight, order_id
    )
    if not available:
        await query.edit_message_text(
            "❌ موجودی این بسته در حال حاضر کافی نیست؛ کارت‌به‌کارت باز نشد."
        )
        return

    prepared, payable, prepare_error = prepare_card_order_payment(order_id, db_id)
    if not prepared:
        await query.edit_message_text(f"❌ {prepare_error or 'کارت‌به‌کارت فعال نشد.'}")
        return

    total = order[2]
    wallet_paid = int(order[7] or 0)
    card_number = get_setting('card_number', CARD_NUMBER)
    card_holder = get_setting('card_holder', CARD_HOLDER)
    card_bank = get_setting('card_bank', CARD_BANK)
    if not card_number:
        await query.edit_message_text("❌ شماره کارت هنوز توسط مدیر تنظیم نشده است.")
        return
    bank = f"بانک: *{card_bank}*\n" if card_bank else ""
    note = f"کسر کیف پول: *{wallet_paid:,}* ت\n" if wallet_paid else ""
    text = (
        f"✦ *کارت‌به‌کارت*\n"
        f"سفارش `#{order_id}`\n"
        f"مبلغ کل: *{total:,}* تومان\n"
        f"{note}"
        f"مبلغ واریزی: *{payable:,}* تومان\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"شماره کارت\n"
        f"`{_card_pretty(card_number)}`\n"
        f"به نام *{card_holder or '—'}*\n"
        f"{bank}"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"۱ · مبلغ *{payable:,}* را دقیق واریز کن\n"
        f"۲ · «پرداخت کردم» را بزن و عکس رسید بفرست\n"
        f"۳ · بعد از تایید ادمین، سفارشت انجام می‌شود\n"
        f"\n_روی شماره کارت بزن تا کپی شود_"
    )
    ctx.user_data['pending_order'] = {
        'order_id': order_id,
        'total': payable,
        'tg_id': update.effective_user.id,
    }
    await query.edit_message_text(
        text, parse_mode='Markdown', reply_markup=card_payment_keyboard(order_id)
    )


async def change_payment_method(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    order_id = int(query.data.split('_')[-1])
    order, db_id = await _order_for_user(update, ctx, order_id)
    if not order or order[3] != 'pending':
        await query.edit_message_text("❌ این سفارش قابل تغییر نیست.")
        return
    changed, error = detach_order_authority_to_wallet(order_id, db_id)
    if not changed:
        await query.edit_message_text(
            f"❌ {error or 'تغییر روش پرداخت ممکن نشد.'}",
            reply_markup=_order_pay_keyboard(order_id, db_id),
        )
        return
    await query.edit_message_text(
        "✅ حالا روش جدید را انتخاب کن.\n\n"
        "لینک قبلی را دیگر استفاده نکن؛ اگر بعداً از همان لینک پرداخت شود، "
        "مبلغ فقط به کیف پولت اضافه می‌شود و سفارش دوباره تحویل نمی‌شود.",
        reply_markup=_order_pay_keyboard(order_id, db_id),
    )


async def pay_wallet(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not get_bool_setting('payments_enabled', True):
        await query.answer("پرداخت جدید موقتاً متوقف شده است.", show_alert=True)
        return
    order_id = int(query.data.split('_')[-1])
    order = get_order(order_id)
    if not order or order[3] != 'pending':
        await query.answer("❌ این سفارش قابل پرداخت نیست.", show_alert=True)
        return

    user = update.effective_user
    # همیشه کاربر را از تلگرام تازه بگیر (db_id کهنه = موجودی اشتباه)
    db_id, _ = get_or_create_user(
        user.id, user.first_name or '', user.last_name or '', user.username or ''
    )
    ctx.user_data['db_id'] = db_id

    # اگر سفارش مال کاربر دیگری است، اجازه نده
    if int(order[1]) != int(db_id):
        await query.answer("این سفارش متعلق به شما نیست.", show_alert=True)
        return
    if not await asyncio.to_thread(terms_accepted, user.id):
        await query.answer()
        from handlers.identity import terms_gate
        await terms_gate(query, user.id, order_id)
        return

    bal = int(get_wallet_balance(db_id) or 0)
    if bal <= 0:
        await query.answer(
            "موجودی کیف پول صفر است. اول از منوی کیف پول شارژ کن.",
            show_alert=True,
        )
        await query.edit_message_text(
            f"❌ موجودی کیف پول صفر است.\n"
            f"سفارش #{order_id} هنوز باز است — اول شارژ کن، بعد دوباره پرداخت کن.",
            reply_markup=_order_pay_keyboard(order_id, db_id),
        )
        return

    await query.answer()
    available, _availability_error, _cost, _balance = await asyncio.to_thread(
        _delivery_preflight, order_id
    )
    if not available:
        await query.edit_message_text(
            "❌ موجودی این بسته در حال حاضر کافی نیست؛ "
            "هیچ مبلغی از کیف پول کم نشد."
        )
        return
    ok, used, remaining, new_bal, err = apply_wallet_to_order(db_id, order_id)
    if not ok:
        await query.edit_message_text(
            f"❌ {err or 'استفاده از کیف پول ممکن نشد.'}",
            reply_markup=_order_pay_keyboard(order_id, db_id),
        )
        return

    if remaining <= 0:
        success, status = await fulfill_order_async(order_id)
        ctx.user_data.pop('pending_order', None)

        async def _edit(text):
            extra = f"\nکسر از کیف پول: *{used:,}* ت\nموجودی بعد از کسر: *{new_bal:,}* ت"
            try:
                await query.edit_message_text(text + extra, parse_mode='Markdown')
            except Exception:
                try:
                    await query.edit_message_text(text + extra)
                except Exception:
                    pass

        await _handle_fulfill_result(
            ctx.bot, order_id, success, status,
            tg_id=update.effective_user.id,
            payment_hint='wallet',
            edit_message=_edit,
        )
        await query.message.reply_text("چه کاری برات بکنم؟", reply_markup=main_menu())
        return

    await query.edit_message_text(
        f"✅ *{used:,}* تومان از کیف پول کسر شد.\n"
        f"موجودی جدید: *{new_bal:,}* ت\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"باقی‌مانده سفارش: *{remaining:,}* تومان\n"
        f"روش پرداخت باقی‌مانده را انتخاب کن:",
        parse_mode='Markdown',
        reply_markup=_order_pay_keyboard(order_id, db_id),
    )


async def paid_claim_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    order_id = int(query.data.split('_')[-1])
    order, _db_id = await _order_for_user(update, ctx, order_id)
    payable = get_order_payment_expected(order_id) if order else 0
    if (
        not order or order[3] != 'pending'
        or order[4] != 'card_transfer' or payable <= 0
    ):
        await query.edit_message_text("❌ سفارشی برای ارسال رسید پیدا نشد.")
        return ConversationHandler.END
    ctx.user_data['pending_order'] = {
        'order_id': order_id,
        'total': payable,
        'tg_id': update.effective_user.id,
    }
    await query.edit_message_text(
        "🧾 *ارسال رسید پرداخت*\n"
        "━━━━━━━━━━━━━━━\n"
        "لطفاً *عکس رسید* را همین‌جا بفرست.\n"
        "در صورت نیاز می‌توانی کد پیگیری را در کپشن عکس بنویسی.",
        parse_mode='Markdown',
        reply_markup=receipt_skip_keyboard(order_id),
    )
    return WAIT_RECEIPT


async def _finalize_card(update, ctx, receipt_msg=None, via_query=None):
    pending = ctx.user_data.get('pending_order')
    if not pending:
        return ConversationHandler.END
    order_id = pending['order_id']
    user = update.effective_user
    order = get_order(order_id)
    expected = get_order_payment_expected(order_id)
    if (
        not order or order[3] != 'pending' or order[4] != 'card_transfer'
        or expected <= 0 or int(pending.get('total') or 0) != expected
        or not order_belongs_to(order_id, telegram_id=user.id)
    ):
        await update.message.reply_text(
            "❌ سفارش یا مبلغ رسید با حساب شما تطابق ندارد؛ رسید ثبت نشد.",
            reply_markup=main_menu(),
        )
        return ConversationHandler.END
    file_id = ''
    receipt_text = ''
    if receipt_msg:
        receipt_text = receipt_msg.text or receipt_msg.caption or ''
        if receipt_msg.photo:
            file_id = receipt_msg.photo[-1].file_id
        elif receipt_msg.document:
            file_id = receipt_msg.document.file_id
    try:
        save_payment_receipt(
            order_id=order_id, telegram_id=user.id, file_id=file_id, text=receipt_text
        )
        log_payment_attempt(
            provider='card_transfer', event='receipt_submitted', status='pending',
            amount=expected, order_id=order_id, telegram_id=user.id,
        )
    except ValueError as e:
        ctx.user_data.pop('pending_order', None)
        error_text = str(e)
        if 'مهلت پرداخت' in error_text:
            _canceled, refunded, _expire_error = expire_order_and_refund(order_id)
            text = "⏳ مهلت پرداخت تمام شده و سفارش لغو شد."
            if refunded:
                text += f"\n💰 {refunded:,} تومان به کیف پولت برگشت."
        else:
            text = f"❌ رسید ثبت نشد: {error_text}"
        if via_query:
            await via_query.edit_message_text(text)
            await via_query.message.reply_text(
                "چه کاری برات بکنم؟", reply_markup=main_menu()
            )
        else:
            await update.message.reply_text(text, reply_markup=main_menu())
        return ConversationHandler.END
    except Exception as e:
        print(f'[CARD] receipt persistence failed: {e}')
        ctx.user_data.pop('pending_order', None)
        target = via_query.message if via_query else update.message
        await target.reply_text(
            "❌ ذخیره رسید انجام نشد. لطفاً دوباره تلاش کن.",
            reply_markup=main_menu(),
        )
        return ConversationHandler.END

    admin_ok = False
    from admin_notify import admin_ids
    recipients = admin_ids()
    if recipients:
        try:
            caption = _receipt_admin_caption(
                order_id, pending, user, receipt_text=receipt_text
            )
            from handlers.card_verify import payer_cards_line
            payer_line = await payer_cards_line(user.id)
            if payer_line:
                caption = f"{caption}\n\n{escape(payer_line)}"[:1024]
            notices = []
            for aid in recipients:
                try:
                    if receipt_msg and receipt_msg.photo:
                        sent = await ctx.bot.send_photo(
                            chat_id=aid,
                            photo=receipt_msg.photo[-1].file_id,
                            caption=caption,
                            parse_mode='HTML',
                            reply_markup=admin_card_keyboard(order_id),
                        )
                    elif receipt_msg and receipt_msg.document:
                        sent = await ctx.bot.send_document(
                            chat_id=aid,
                            document=receipt_msg.document.file_id,
                            caption=caption,
                            parse_mode='HTML',
                            reply_markup=admin_card_keyboard(order_id),
                        )
                    else:
                        sent = await ctx.bot.send_message(
                            chat_id=aid,
                            text=caption,
                            parse_mode='HTML',
                            reply_markup=admin_card_keyboard(order_id),
                        )
                    notices.append({'chat_id': aid, 'message_id': sent.message_id})
                    admin_ok = True
                except Exception as send_err:
                    log.warning('card receipt notify failed chat=%s: %s', aid, send_err)
            remember_notices('order', order_id, notices)
        except Exception as e:
            print(f'[CARD] admin notify failed: {e}')

    if admin_ok:
        text = (
            "✅ *رسید دریافت شد*\n"
            "━━━━━━━━━━━━━━━\n"
            f"سفارش #{order_id} برای ادمین ارسال شد.\n"
            "بعد از تایید ادمین، سفارشت انجام می‌شود و همین‌جا خبر می‌دهیم."
        )
    else:
        text = (
            "⚠️ *رسید ذخیره شد ولی به ادمین نرسید*\n"
            "━━━━━━━━━━━━━━━\n"
            f"سفارش #{order_id}\n"
            "ادمین باید `/myid` بزند و `ADMIN_CHAT_ID` را در سرور تنظیم کند.\n"
            "تا آن زمان تایید خودکار از پنل ادمین ممکن نیست."
        )
    if via_query:
        await via_query.edit_message_text(text, parse_mode='Markdown')
        await via_query.message.reply_text("چه کاری برات بکنم؟", reply_markup=main_menu())
    else:
        await update.message.reply_text(text, parse_mode='Markdown', reply_markup=main_menu())
    return ConversationHandler.END


async def receive_receipt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    return await _finalize_card(update, ctx, receipt_msg=update.message)


async def receipt_photo_required(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "📷 برای بررسی پرداخت، ارسال *عکس رسید* الزامی است.\n"
        "لطفاً رسید را به‌صورت عکس یا فایل تصویری بفرست.",
        parse_mode='Markdown',
    )
    return WAIT_RECEIPT


async def cancel_order(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer("انصراف")
    parts = query.data.split('_')
    order_id = int(parts[-1]) if parts[-1].isdigit() else None
    pending = ctx.user_data.pop('pending_order', None)
    oid = order_id or (pending or {}).get('order_id')
    if oid:
        canceled, refunded, cancel_error = cancel_order_and_refund(
            oid, telegram_id=update.effective_user.id
        )
        if canceled:
            msg = "❌ پرداخت لغو شد."
            if refunded:
                msg += f"\n💰 {refunded:,} تومان به کیف پول برگشت."
            await query.edit_message_text(msg)
            await query.message.reply_text("چه کاری برات بکنم؟", reply_markup=main_menu())
            return ConversationHandler.END
    await query.edit_message_text(
        f"❌ لغو انجام نشد: {cancel_error if oid else 'سفارش پیدا نشد.'}"
    )
    await query.message.reply_text("چه کاری برات بکنم؟", reply_markup=main_menu())
    return ConversationHandler.END


async def admin_approve(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("دسترسی نداری", show_alert=True)
        return
    order_id = int(query.data.split('_')[-1])
    review = ctx.user_data.pop('admin_order_review', None) or {}
    if (
        review.get('action') != 'ok' or review.get('order_id') != order_id
        or time.time() - float(review.get('armed_at') or 0) > 120
    ):
        await query.answer(
            "ابتدا دکمه «بررسی برای تأیید» را بزن؛ تأیید نهایی ۲ دقیقه اعتبار دارد.",
            show_alert=True,
        )
        return
    await query.answer()
    order = get_order(order_id)
    if not order:
        await _edit_review_message(query, "❌ سفارش پیدا نشد.")
        return
    if order[3] in ('delivered', 'completed'):
        await _edit_review_message(query, f"سفارش #{order_id} قبلاً تحویل شده.")
        return

    approved, approve_error = approve_card_order_payment(order_id)
    if not approved:
        await _edit_review_message(
            query, f"❌ تأیید امن انجام نشد: {approve_error}"
        )
        return
    reviewer = admin_display_name(update.effective_user)
    await broadcast_reviewed(
        ctx.bot, 'order', order_id,
        approved=True,
        reviewer_name=reviewer,
        result_text=f'✅ سفارش #{order_id} تایید شد.',
    )
    log_payment_attempt(
        provider='card_transfer', event='card_approved', status='success',
        amount=get_order_payment_expected(order_id), order_id=order_id,
        telegram_id=order[6], message=f'approved by {update.effective_user.id}',
    )
    log_admin_action(
        update.effective_user.id, 'card_order_approved', 'order', order_id,
        f'amount={get_order_payment_expected(order_id)}',
    )

    success, status = await fulfill_order_async(order_id)
    tg_id = order[6]
    refunded = _parse_refunded_amount(status)
    if success and status == 'kyc_hold':
        await _edit_review_message(
            query,
            f"✅ رسید سفارش #{order_id} تایید شد؛ سفارش تا احراز هویت خریدار تحویل نمی‌شود.",
        )
        from handlers.identity import announce_identity_hold
        await announce_identity_hold(ctx.bot, order_id, tg_id=tg_id)
    elif success and status == 'sense_manual':
        await _notify_sense_sale(ctx.bot, order_id)
        await _edit_review_message(
            query,
            f"✅ سفارش #{order_id} تایید شد (پک سنس).\nآیدی کاربر برایت ارسال شد."
        )
        await _notify_user(
            ctx.bot,
            tg_id,
            f"✅ سفارش #{order_id} تایید شد.\nپک سنس به‌زودی در پیوی برات ارسال می‌شود.",
        )
    elif success and status == 'manual_star':
        await _notify_manual_star_sale(ctx.bot, order_id, 'card_transfer')
        await _edit_review_message(
            query,
            f"✅ سفارش #{order_id} تایید شد (استارز دستی).\nاطلاعات مقصد برای واریز ارسال شد."
        )
        auto_text = auto_delivery_user_text(order_id)
        await _notify_user(
            ctx.bot,
            tg_id,
            auto_text or f"✅ سفارش #{order_id} تایید شد و استارز در حال واریز است.",
        )
    elif success and status == 'delivered':
        await _edit_review_message(
            query, f"✅ سفارش #{order_id} تایید و جم تحویل شد."
        )
        await _notify_user(
            ctx.bot,
            tg_id,
            f"✅ سفارش #{order_id} تایید شد.\n💎 جم به اکانتت واریز شد.",
        )
        await _notify_admin_delivery_success(ctx.bot, order_id, 'card_transfer')
        from db import mark_delivery_notified
        await asyncio.to_thread(mark_delivery_notified, order_id, 'user')
        await asyncio.to_thread(mark_delivery_notified, order_id, 'admin')
    elif success and status == 'paid':
        is_cred = await asyncio.to_thread(get_credential_order, order_id)
        if is_cred:
            try:
                await _notify_credential_sale(ctx.bot, order_id, event='paid')
            except Exception:
                log.exception(
                    'credential paid notify crashed for card order %s', order_id
                )
            await _edit_review_message(
                query,
                f"✅ سفارش #{order_id} تایید شد (جم با اطلاعات).\n"
                "اعلان تحویل برای ادمین ارسال شد.",
            )
            paid_text = _success_user_text(order_id, 'paid')
            await _notify_user(ctx.bot, tg_id, paid_text)
            await _send_credential_post_pay_support(ctx.bot, tg_id, order_id)
        else:
            await _edit_review_message(
                query, f"✅ سفارش #{order_id} تایید و پردازش شد ({status})."
            )
            await _notify_user(
                ctx.bot,
                tg_id,
                f"✅ سفارش #{order_id} تایید شد.\nسفارش ثبت شد.",
            )
    elif success and status == 'processing':
        is_cred = await asyncio.to_thread(get_credential_order, order_id)
        if is_cred:
            try:
                await _notify_credential_sale(ctx.bot, order_id, event='paid')
            except Exception:
                log.exception(
                    'credential processing notify crashed for card order %s',
                    order_id,
                )
            await _edit_review_message(
                query,
                f"✅ سفارش #{order_id} تایید شد (جم با اطلاعات).\n"
                "اعلان تحویل برای ادمین ارسال شد.",
            )
            paid_text = _success_user_text(order_id, 'paid')
            await _notify_user(ctx.bot, tg_id, paid_text)
            await _send_credential_post_pay_support(ctx.bot, tg_id, order_id)
        else:
            await _edit_review_message(
                query,
                f"⏳ سفارش #{order_id} به G2Bulk ارسال شد و در حال انجام است.\n"
                "نتیجه نهایی به‌صورت خودکار بررسی و برای کاربر ارسال می‌شود.",
            )
            await _notify_user(
                ctx.bot,
                tg_id,
                f"⏳ سفارش #{order_id} در حال انجام است.\n"
                "پس از تکمیل، نتیجه خودکار برایت ارسال می‌شود.",
            )
    else:
        await _alert_fulfill_issue(
            ctx.bot, order_id, status, 'card_transfer', refunded=refunded,
        )
        refund_note = (
            f"\n💰 مبلغ {int(refunded):,} ت به کیف پول کاربر برگشت."
            if refunded is not None else ''
        )
        await _edit_review_message(
            query,
            f"⚠️ تایید شد ولی تحویل کامل نشد: `{status}`{refund_note}",
            parse_mode='Markdown',
            reply_markup=admin_failed_order_keyboard(order_id, str(tg_id or '')),
        )
        await _notify_user(
            ctx.bot,
            tg_id,
            _fail_refund_user_text(order_id, refunded if refunded is not None else 0),
        )
        if refunded is not None:
            from db import mark_delivery_notified
            await asyncio.to_thread(mark_delivery_notified, order_id, 'user')
            await asyncio.to_thread(mark_delivery_notified, order_id, 'admin')


async def admin_review_order_prompt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """مرحله اول بررسی رسید؛ عملیات مالی فقط با کلیک دوم انجام می‌شود."""
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("دسترسی نداری", show_alert=True)
        return
    parts = query.data.split('_')
    action = parts[2]
    order_id = int(parts[3])
    order = get_order(order_id)
    if not order or order[3] != 'pending' or order[4] != 'card_transfer':
        await query.answer("سفارش دیگر قابل بررسی نیست.", show_alert=True)
        return
    expected = get_order_payment_expected(order_id)
    label = (
        f"تأیید نهایی پرداخت {expected:,} تومان و شروع تحویل؟"
        if action == 'ok'
        else f"رد نهایی رسید سفارش #{order_id} و لغو سفارش؟"
    )
    ctx.user_data['admin_order_review'] = {
        'action': action, 'order_id': order_id, 'armed_at': time.time(),
    }
    await query.answer(label, show_alert=True)
    if action == 'no':
        from handlers.receipt_reasons import reasons_keyboard

        # رد فقط با دلیل؛ همان دلیل برای خریدار می‌رود.
        keyboard = reasons_keyboard('o', order_id)
    else:
        keyboard = admin_card_confirm_keyboard(order_id, action)
    await query.edit_message_reply_markup(reply_markup=keyboard)


async def admin_review_order_back(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("دسترسی نداری", show_alert=True)
        return
    order_id = int(query.data.rsplit('_', 1)[1])
    ctx.user_data.pop('admin_order_review', None)
    await query.answer("بازگشت")
    await query.edit_message_reply_markup(
        reply_markup=admin_card_keyboard(order_id)
    )


async def admin_reject(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not is_admin(update.effective_user.id):
        await query.answer("دسترسی نداری", show_alert=True)
        return
    from handlers.receipt_reasons import parse_reject

    order_id, reason = parse_reject(query.data)
    review = ctx.user_data.pop('admin_order_review', None) or {}
    if (
        review.get('action') != 'no' or review.get('order_id') != order_id
        or time.time() - float(review.get('armed_at') or 0) > 120
    ):
        await query.answer(
            "ابتدا دکمه «بررسی برای رد» را بزن؛ تأیید نهایی ۲ دقیقه اعتبار دارد.",
            show_alert=True,
        )
        return
    await query.answer()
    await reject_order_receipt(ctx.bot, update.effective_user, order_id, reason, query)


async def reject_order_receipt(bot, admin_user, order_id, reason, query):
    """ردِ رسیدِ سفارشِ ربات با دلیل؛ از دکمهٔ دلیل یا دلیلِ نوشته‌شده."""
    from handlers.receipt_reasons import reason_line

    order = get_order(order_id)
    if not order:
        await _edit_review_message(query, "❌ سفارش پیدا نشد.")
        return
    expected_amount = get_order_payment_expected(order_id)
    rejected, refunded, reject_error = reject_card_order_payment(order_id)
    if not rejected:
        await _edit_review_message(query, f"❌ رد امن انجام نشد: {reject_error}")
        return
    reviewer = admin_display_name(admin_user)
    await broadcast_reviewed(
        bot, 'order', order_id,
        approved=False,
        reviewer_name=reviewer,
        result_text=f'❌ سفارش #{order_id} رد شد.{reason_line(reason)}',
    )
    log_payment_attempt(
        provider='card_transfer', event='card_rejected', status='rejected',
        amount=expected_amount or order[2],
        order_id=order_id, telegram_id=order[6],
        message=f'rejected by {admin_user.id}: {reason}'[:250],
    )
    log_admin_action(
        admin_user.id, 'card_order_rejected', 'order', order_id,
        f'amount={expected_amount or order[2]} refunded={refunded} reason={reason}',
    )
    await _edit_review_message(query, f"❌ سفارش #{order_id} رد شد.{reason_line(reason)}")
    if order and order[6]:
        extra = f"\n💰 {refunded:,} تومان به کیف پول برگشت." if refunded else ""
        await _notify_user(
            bot,
            order[6],
            f"❌ رسید سفارش #{order_id} تایید نشد و سفارش رد شد.{reason_line(reason)}{extra}\n"
            f"اگر مبلغی واریز کردی با پشتیبانی در ارتباط باش.",
        )


def payment_conversation_handler():
    return ConversationHandler(
        entry_points=[CallbackQueryHandler(paid_claim_start, pattern=r'^paid_done_\d+$')],
        states={
            WAIT_RECEIPT: [
                MessageHandler(
                    (filters.PHOTO | filters.Document.IMAGE),
                    receive_receipt,
                ),
                MessageHandler(
                    (filters.TEXT & ~filters.COMMAND) | filters.Document.ALL,
                    receipt_photo_required,
                ),
                CallbackQueryHandler(cancel_order, pattern=r'^cancel_order_\d+$'),
            ],
        },
        fallbacks=[CallbackQueryHandler(cancel_order, pattern=r'^cancel_order_\d+$')],
        per_message=False,
        allow_reentry=True,
    )


async def recover_late_zarinpal(
    bot, order_id, authority=None, *, notify_user=True, notify_admin=True,
):
    """Credit wallet when Zarinpal was paid after the order expired/canceled."""
    info, error = await asyncio.to_thread(
        resolve_late_zarinpal_recovery, order_id, authority,
    )
    if error:
        return False, error
    if info.get('already'):
        return True, 'کیف پول قبلاً با این پرداخت شارژ شده است'
    verify_status, ref_id = await asyncio.to_thread(
        verify_payment_detailed, info['amount'], info['authority']
    )
    if verify_status != 'verified':
        return False, f'وضعیت درگاه: {verify_status}'
    done, _uid, credited, new_balance = await asyncio.to_thread(
        credit_verified_gateway_to_wallet,
        info['user_id'], info['amount'], info['authority'], ref_id,
        f'پرداخت دیرهنگام سفارش #{int(order_id)}',
    )
    if not done:
        return False, 'واریز به کیف پول انجام نشد'
    log_payment_attempt(
        provider='zarinpal', event='late_wallet_verified', status='success',
        amount=credited, order_id=order_id, authority=info['authority'],
        ref_id=ref_id, telegram_id=info.get('telegram_id'),
        message='expired order credited to wallet',
    )
    if notify_user:
        await _notify_user(
            bot,
            info.get('telegram_id'),
            f"✅ پرداخت سفارش #{order_id} بعد از تمام شدن مهلت تأیید شد.\n"
            f"چون سفارش لغو شده بود، مبلغ به کیف پولت واریز شد "
            f"و جم خودکار ارسال نشد.\n"
            f"مبلغ: {credited:,} تومان\n"
            f"موجودی: {new_balance:,} تومان\n"
            f"کد پیگیری: {ref_id}\n\n"
            "از کیف پول دوباره جم سفارش بده یا به پشتیبانی پیام بده.",
        )
    if notify_admin:
        await notify_admin(
            bot,
            f"💳 پرداخت دیرهنگام سفارش `#{order_id}` به کیف پول واریز شد.\n"
            f"کاربر `{info.get('telegram_id') or '—'}`\n"
            f"مبلغ: *{credited:,}* تومان\nپیگیری: `{ref_id}`",
        )
    return True, f'{credited:,} تومان به کیف پول واریز شد'


# برای callback HTTP زرین‌پال
async def process_zarinpal_callback(bot, order_id, authority, status_ok):
    order = get_order(order_id)
    if not order:
        return False, 'order not found'
    if not status_ok:
        log_payment_attempt(
            provider='zarinpal', event='callback', status='canceled',
            order_id=order_id, authority=authority,
            telegram_id=order[6], message='user canceled',
        )
        return False, 'user canceled'
    if (
        order[4] != 'zarinpal'
        or not authority
        or not order[5]
        or order[5] != authority
    ):
        detached = get_gateway_wallet_charge(authority)
        if detached and status_ok:
            tx_id, amount, is_paid, _user_id, telegram_id = detached
            if is_paid:
                return True, 'wallet already credited'
            ok, ref_id = await asyncio.to_thread(verify_payment, amount, authority)
            if not ok:
                return False, 'detached gateway verify failed'
            done, _uid, credited, new_balance = await asyncio.to_thread(
                complete_wallet_charge_by_authority,
                authority,
                verified_amount=amount,
                ref_id=ref_id,
            )
            if not done:
                return False, 'detached gateway wallet credit failed'
            log_payment_attempt(
                provider='zarinpal', event='detached_wallet_verified', status='success',
                amount=credited, wallet_tx_id=tx_id, authority=authority,
                ref_id=ref_id, telegram_id=telegram_id,
            )
            await _notify_user(
                bot,
                telegram_id,
                f"✅ مبلغ لینک قبلی به کیف پولت اضافه شد.\n"
                f"مبلغ: {credited:,} تومان\nموجودی: {new_balance:,} تومان\n"
                f"کد پیگیری: {ref_id}",
            )
            return True, 'detached gateway credited to wallet'
        if str(order[3] or '') in ('canceled', 'cancelled'):
            ok, detail = await recover_late_zarinpal(bot, order_id, authority)
            return ok, detail
        log_payment_attempt(
            provider='zarinpal', event='callback', status='failed',
            order_id=order_id, authority=authority,
            telegram_id=order[6], message='authority mismatch',
        )
        return False, 'authority mismatch'
    if order[3] in ('paid', 'delivered', 'completed', 'processing'):
        return True, 'already processed'
    auth = authority
    payable = get_order_payment_expected(order_id)
    if payable <= 0:
        return False, 'missing expected amount'
    ok, ref_id = await asyncio.to_thread(verify_payment, payable, auth)
    if not ok:
        log_payment_attempt(
            provider='zarinpal', event='verify', status='failed',
            amount=payable, order_id=order_id, authority=auth,
            telegram_id=order[6], message='verify failed',
        )
        return False, 'verify failed'
    recorded, record_status = record_order_payment_verified(
        order_id, 'zarinpal', payable, authority=auth, ref_id=ref_id
    )
    if not recorded:
        return False, f'payment proof rejected: {record_status}'
    if record_status == 'verified':
        log_payment_attempt(
            provider='zarinpal', event='verified', status='success',
            amount=payable, order_id=order_id, authority=auth,
            ref_id=ref_id, telegram_id=order[6],
        )
    success, st = await fulfill_order_async(order_id)
    tg_id = order[6]
    await _handle_fulfill_result(
        bot, order_id, success, st,
        tg_id=tg_id,
        payment_hint='zarinpal',
        ref_id=ref_id,
    )
    return success, st


async def process_zarinpal_wallet_callback(bot, authority, status_ok):
    """تأیید شارژ کیف پول زرین‌پال از callback یا بررسی خودکار."""
    authority = str(authority or '').strip()
    if not authority:
        return False, 'missing authority'
    row = await asyncio.to_thread(get_gateway_wallet_charge, authority)
    if not row:
        return False, 'wallet charge not found'
    tx_id, amount, is_paid, _user_id, telegram_id = row
    if not status_ok:
        log_payment_attempt(
            provider='zarinpal', event='wallet_callback', status='canceled',
            amount=amount, wallet_tx_id=tx_id, telegram_id=telegram_id,
            authority=authority, message='user canceled',
        )
        return False, 'user canceled'
    if is_paid:
        return True, 'already credited'
    ok, ref_id = await asyncio.to_thread(verify_payment, amount, authority)
    if not ok:
        log_payment_attempt(
            provider='zarinpal', event='wallet_callback', status='failed',
            amount=amount, wallet_tx_id=tx_id, telegram_id=telegram_id,
            authority=authority, message='verify failed',
        )
        return False, 'verify failed'
    done, _uid, credited, new_balance = await asyncio.to_thread(
        complete_wallet_charge_by_authority,
        authority,
        verified_amount=amount,
        ref_id=ref_id,
    )
    if not done:
        log.warning('wallet verified but completion failed authority=%s', authority)
        return False, 'wallet credit failed'
    log_payment_attempt(
        provider='zarinpal', event='wallet_verified', status='success',
        amount=credited, wallet_tx_id=tx_id, telegram_id=telegram_id,
        authority=authority, ref_id=ref_id,
    )
    await _notify_user(
        bot,
        telegram_id,
        f"✅ کیف پول شارژ شد!\n"
        f"مبلغ: {credited:,} تومان\n"
        f"موجودی: {new_balance:,} تومان\n"
        f"پیگیری: {ref_id}",
        parse_mode=None,
    )
    return True, 'wallet credited'


async def sweep_pending_zarinpal(bot, limit=50):
    """هر پرداخت زرین‌پال معلق را بدون منتظر انقضا از بانک تأیید کن."""
    orders = await asyncio.to_thread(list_pending_zarinpal_orders, limit)
    for order_id, authority, _expected, _telegram_id in orders:
        try:
            await process_zarinpal_callback(bot, order_id, authority, True)
        except Exception:
            log.exception('pending zarinpal sweep failed order=%s', order_id)
    charges = await asyncio.to_thread(list_pending_zarinpal_wallet_charges, limit)
    for authority, _amount, _telegram_id in charges:
        try:
            await process_zarinpal_wallet_callback(bot, authority, True)
        except Exception:
            log.exception('pending wallet sweep failed authority=%s', authority)


def _discount_prompt_keyboard(order_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton('↩️ بازگشت به انتخاب پرداخت', callback_data=f'pay_disc_back_{order_id}')],
    ])


async def start_discount_code(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """دکمه «🏷 کد تخفیف» در صفحه انتخاب روش پرداخت."""
    query = update.callback_query
    order_id = int(query.data.rsplit('_', 1)[-1])
    db_id, order = await _order_for_user(update, ctx, order_id)
    if not order:
        await query.answer()
        await query.edit_message_text('❌ این سفارش پیدا نشد یا متعلق به شما نیست.')
        return
    disc, wpaid, has_auth, status = await asyncio.to_thread(order_discount_info, order_id)
    if status != 'pending':
        await query.answer()
        await query.edit_message_text('❌ این سفارش دیگر در انتظار پرداخت نیست.')
        return
    if disc > 0:
        await query.answer('برای این سفارش قبلاً تخفیف اعمال شده است.', show_alert=True)
        return
    if wpaid > 0 or has_auth:
        await query.answer('کد تخفیف باید قبل از شروع پرداخت وارد شود.', show_alert=True)
        return

    await query.answer()
    ctx.user_data['await_discount_order'] = order_id
    await query.edit_message_text(
        f"🏷 *کد تخفیف — سفارش `#{order_id}`*\n"
        f"━━━━━━━━━━━━━━━\n"
        f"کد تخفیف خودت را ارسال کن:\n"
        f"_(مثلاً `Barfim`)_",
        parse_mode='Markdown',
        reply_markup=_discount_prompt_keyboard(order_id),
    )


async def discount_code_back(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """بازگشت از ورودی کد تخفیف به انتخاب روش پرداخت."""
    query = update.callback_query
    await query.answer()
    ctx.user_data.pop('await_discount_order', None)
    order_id = int(query.data.rsplit('_', 1)[-1])
    db_id, order = await _order_for_user(update, ctx, order_id)
    if not order:
        await query.edit_message_text('❌ سفارش پیدا نشد.')
        return
    remaining = await asyncio.to_thread(get_order_payable, order_id)
    bal = await asyncio.to_thread(get_wallet_balance, db_id)
    kb = await asyncio.to_thread(_order_pay_keyboard, order_id, db_id)
    await query.edit_message_text(
        f"✦ *انتخاب روش پرداخت*\n"
        f"سفارش `#{order_id}`\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"مبلغ قابل پرداخت: *{remaining:,}* تومان\n"
        f"موجودی کیف پول: *{int(bal or 0):,}* ت\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"روش را انتخاب کن:",
        parse_mode='Markdown',
        reply_markup=kb,
    )


async def discount_code_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> bool:
    """دریافت متن کد تخفیف از text_router وقتی کاربر در مرحله پرداخت دکمه کد تخفیف را زده."""
    order_id = ctx.user_data.get('await_discount_order')
    if not order_id:
        return False
    message = update.message
    user = update.effective_user
    if not message or not user:
        return False
    code_raw = (message.text or '').strip()
    if not code_raw:
        return False

    db_id, _ = await asyncio.to_thread(
        get_or_create_user,
        user.id, user.first_name or '', user.last_name or '', user.username or '',
    )
    ok, info, err = await asyncio.to_thread(
        apply_discount_code_to_order,
        order_id, code_raw, user_db_id=db_id, telegram_id=user.id,
    )
    if not ok or not info:
        await message.reply_text(
            f"❌ {err or 'کد تخفیف معتبر نیست.'}\n"
            f"اگر کد دیگری داری بفرست یا به انتخاب پرداخت برگرد:",
            reply_markup=_discount_prompt_keyboard(order_id),
        )
        return True

    ctx.user_data.pop('await_discount_order', None)
    pending = ctx.user_data.get('pending_order')
    if isinstance(pending, dict) and pending.get('order_id') == order_id:
        pending['total'] = info['net_total']

    bal = int(await asyncio.to_thread(get_wallet_balance, db_id) or 0)
    kb = await asyncio.to_thread(_order_pay_keyboard, order_id, db_id)
    rem_line = ''
    if info.get('remaining_uses') is not None:
        rem_line = f"🔢 باقیمانده استفاده از این کد برای شما: *{info['remaining_uses']}* سفارش\n"
    await message.reply_text(
        f"✅ *کد تخفیف `{info['code']}` ({info['percent']}٪) اعمال شد!*\n"
        f"━━━━━━━━━━━━━━━\n"
        f"سفارش `#{order_id}`\n"
        f"مبلغ قبل از تخفیف: {info['total']:,} تومان\n"
        f"🏷 تخفیف: *-{info['discount']:,} تومان*\n"
        f"💰 مبلغ قابل پرداخت: *{info['net_total']:,} تومان*\n"
        f"{rem_line}"
        f"موجودی کیف پول: *{bal:,}* ت\n"
        f"┄┄┄┄┄┄┄┄┄┄┄┄┄┄\n"
        f"حالا روش پرداخت را انتخاب کن:",
        parse_mode='Markdown',
        reply_markup=kb,
    )
    return True
