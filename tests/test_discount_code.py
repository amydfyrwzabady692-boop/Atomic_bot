"""تست‌های کد تخفیف ربات (کد Barfim — ۲٪ — ۵ سفارش برای هر کاربر)."""
import pathlib
import unittest

import keyboards


class BotDiscountWiringTests(unittest.TestCase):
    def test_pay_method_keyboard_has_discount_button_by_default(self):
        kb = keyboards.pay_method_keyboard(42, can_wallet=True, wallet_balance=0, remaining=100_000)
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertIn('pay_disc_42', callbacks)

    def test_pay_method_keyboard_hides_discount_when_already_applied(self):
        kb = keyboards.pay_method_keyboard(
            42, can_wallet=True, wallet_balance=0, remaining=98_000, show_discount=False,
        )
        callbacks = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertNotIn('pay_disc_42', callbacks)

    def test_barfim_seed_and_handlers_wired(self):
        root = pathlib.Path(__file__).resolve().parent.parent
        db_src = (root / 'db.py').read_text(encoding='utf-8')
        bot_src = (root / 'bot.py').read_text(encoding='utf-8')
        self.assertIn("'BARFIM','discount',2,0,5,true", db_src)
        self.assertIn('def apply_discount_code_to_order', db_src)
        self.assertIn('ADD COLUMN IF NOT EXISTS "ExpiresAt" TIMESTAMPTZ', db_src)
        self.assertIn("interval '7 days'", db_src)
        self.assertIn('COALESCE("ExpiresAt"<=now(),false)', db_src)
        self.assertIn('این کد تخفیف منقضی شده است.', db_src)
        self.assertIn('pay_disc_\\d+', bot_src)
        self.assertIn('discount_code_text', bot_src)


if __name__ == '__main__':
    unittest.main()
