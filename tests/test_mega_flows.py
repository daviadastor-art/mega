import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from database import repository as repo
from telegram_bot.deposit_notice import deposit_notice, mark_deposit_prompt
from telegram_bot.handlers import menu, start
from telegram_bot.keyboards.inline import get_main_menu_keyboard, get_deposit_followup_keyboard


class MegaFlows(unittest.IsolatedAsyncioTestCase):
    def test_keyboard_and_shortcuts(self):
        with patch.object(repo, "get_button_link", return_value="https://example.com"):
            rows = get_main_menu_keyboard().inline_keyboard
        self.assertEqual([len(row) for row in rows], [1, 2, 2, 1, 1, 2, 2, 1, 2])
        self.assertEqual(rows[0][0].text, "مساعد Mega")
        self.assertEqual(rows[4][0].text, "MegaSpin")
        self.assertEqual([b.style for b in rows[1]], ["danger", "success"])
        follow = get_deposit_followup_keyboard().inline_keyboard
        self.assertEqual([r[0].style for r in follow], ["success", "danger"])
        for row in rows + follow:
            for button in row:
                self.assertTrue(button.icon_custom_emoji_id, button.text)
        for text, action in [("شحن", "deposit_bot"), ("سحب", "withdraw_bot"),
                             ("شحن ايشانسي", "deposit_game_acc"), ("كود", "gift_redeem")]:
            self.assertEqual(start.get_ai_action_keyboard(text).inline_keyboard[0][0].callback_data, action)

    def test_withdrawal_review(self):
        summary = dict(deposits_count=3, deposits_total=6000, game_count=4,
                       game_total=5500, codes_count=12, codes_total=7200)
        text = menu.format_withdraw_admin_message(
            1, "22", "test", 500, "syriatel", "098", "500", "0", "500", 200,
            summary=summary)
        for value in ("6,000", "5,500", "7,200", "الأكواد المستردة:</b> 12", "شحنات iChancy:</b> 4"):
            self.assertIn(value, text)

    def test_gifts(self):
        with patch.object(repo, "DatabaseManager") as db:
            self.assertFalse(repo.create_gift(1, 499, "X")[0])
            db.get_connection.assert_not_called()
            conn = db.get_connection.return_value
            cur = conn.cursor.return_value
            cur.fetchone.side_effect = [(900,), (1,), (400,), (900,), (2,)]
            self.assertTrue(repo.create_gift(1, 500, "A")[0])
            self.assertEqual(cur.execute.call_args.args[1][-1], 450)
            self.assertEqual(cur.execute.call_args_list[-2].args[1][0], 500)
            self.assertFalse(repo.create_gift(1, 500, "B")[0])
            conn.commit.assert_called_once()
            conn.rollback.assert_called_once()

    def test_tiers(self):
        for count, percent in [(0, 7), (4, 7), (5, 10), (14, 10), (15, 12), (50, 12)]:
            self.assertEqual(repo.get_affiliate_percent_by_active_count(count), percent)

    async def test_receipt_and_confirmation(self):
        text = deposit_notice(dict(deposit_added=1000, bonus_added=100, new_balance=1100), "#10")
        for part in ("1,000", "10%", "1,100", "iChancy"):
            self.assertIn(part, text)
        bot = Bot("12345:dummy")
        bot.deposit_fsm = Dispatcher().fsm
        state = bot.deposit_fsm.get_context(bot=bot, chat_id=7, user_id=7)
        await mark_deposit_prompt(bot, "7")
        self.assertTrue(await menu._pending_deposit_amount(None, state))
        with patch.object(menu, "_ensure_service_gate", AsyncMock(return_value=True)), \
             patch.object(repo, "get_user", return_value=dict(bot_balance=1100, player_id=2)), \
             patch.object(repo, "get_bot_settings", return_value=dict(game_min_deposit_syp=500)), \
             patch.object(repo, "calculate_game_bonus_for_deposit", return_value=0), \
             patch.object(repo, "get_user_game_balance", return_value=0):
            for amount in (700, None):
                await menu._prepare_game_deposit(SimpleNamespace(answer=AsyncMock()), state, 7, amount)
                self.assertEqual((await state.get_data())["game_deposit_syp"], amount or 1100)
                self.assertEqual(await state.get_state(), menu.BotStates.confirming_game_deposit.state)
                await mark_deposit_prompt(bot, 7)
                self.assertFalse(await menu._pending_deposit_amount(None, state))
                await state.clear()
