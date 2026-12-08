import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from database import repository as repo
from telegram_bot.handlers import admin, menu
from telegram_bot.keyboards import premium


WISH_EMOJI_ID = "5427118703835625983"


class WishMoneySettingsTests(unittest.TestCase):
    def test_method_is_registered_as_an_editable_payment_address(self):
        self.assertIn("wish_usd", repo.PAYMENT_METHOD_LABELS)
        self.assertEqual(repo.PAYMENT_METHOD_LABELS["wish_usd"], "💸 Wish Money USD")

    def test_feature_defaults_to_disabled_when_database_setting_is_missing(self):
        with patch.object(repo, "get_bot_settings", return_value={}):
            self.assertFalse(repo.get_wish_money_enabled())

    def test_enabling_requires_an_address(self):
        with (
            patch.object(repo, "get_payment_address", return_value=""),
            patch.object(repo.DatabaseManager, "execute_query") as execute,
        ):
            self.assertFalse(repo.set_wish_money_enabled(True))
        execute.assert_not_called()

    def test_toggle_persists_and_invalidates_settings_cache(self):
        with (
            patch.object(repo, "get_payment_address", return_value="wish-account-123"),
            patch.object(repo.DatabaseManager, "execute_query") as execute,
            patch.object(repo.DatabaseManager, "invalidate_settings_cache") as invalidate,
        ):
            self.assertTrue(repo.set_wish_money_enabled(True))
        execute.assert_called_once_with(
            "UPDATE bot_settings SET wish_money_enabled = %s WHERE id = 1", (True,)
        )
        invalidate.assert_called_once_with()

    def test_wish_money_uses_the_supplied_custom_emoji(self):
        self.assertEqual(premium.PREMIUM_EMOJI["wish_money"], WISH_EMOJI_ID)
        self.assertEqual(premium._icon_for_text("💸 Wish Money (USD)"), WISH_EMOJI_ID)
        with (
            patch.object(premium, "get_button_override", return_value={}),
            patch.object(premium, "register_button"),
            patch.object(premium, "CUSTOM_EMOJI_BUTTONS_ENABLED", True),
        ):
            button = premium.premium_button(
                text="💸 Wish Money (USD)",
                callback_data="dep_gate_wish_usd",
                icon_custom_emoji_id=WISH_EMOJI_ID,
            )
        self.assertEqual(button.icon_custom_emoji_id, WISH_EMOJI_ID)


class WishMoneyDepositFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_usd_gateway_menu_shows_wish_only_when_enabled(self):
        callback = SimpleNamespace(
            data="dep_curr_usd",
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        with patch.object(menu.repo, "get_wish_money_enabled", return_value=True):
            await menu.process_deposit_currency(callback, state)
        keyboard = callback.message.edit_text.await_args.kwargs["reply_markup"]
        buttons = [button for row in keyboard.inline_keyboard for button in row]
        wish = next(button for button in buttons if button.callback_data == "dep_gate_wish_usd")
        self.assertEqual(wish.icon_custom_emoji_id, WISH_EMOJI_ID)

    async def test_wish_money_rejects_text_when_screenshot_is_required(self):
        state = SimpleNamespace(get_data=AsyncMock(return_value={"deposit_gateway": "wish_usd"}))
        state.update_data = AsyncMock()
        message = SimpleNamespace(
            from_user=SimpleNamespace(username="customer", first_name="Customer"),
            text="123456",
            photo=None,
            reply=AsyncMock(),
        )
        await menu.process_deposit_proof(message, state)
        self.assertIn("لقطة الشاشة مطلوبة", message.reply.await_args.args[0])
        state.update_data.assert_not_awaited()

    async def test_wish_money_accepts_photo_and_attaches_it_to_confirmation(self):
        state_data = {
            "deposit_gateway": "wish_usd",
            "deposit_currency": "usd",
            "deposit_amount": 25.0,
            "deposit_amount_in_syp": 350000,
        }
        state = SimpleNamespace(
            get_data=AsyncMock(return_value=state_data),
            update_data=AsyncMock(),
        )
        message = SimpleNamespace(
            from_user=SimpleNamespace(username="customer", first_name="Customer"),
            photo=[SimpleNamespace(file_id="wish-proof-file-id")],
            text=None,
            reply=AsyncMock(),
            answer_photo=AsyncMock(),
        )
        await menu.process_deposit_proof(message, state)
        state.update_data.assert_awaited_once()
        self.assertEqual(state.update_data.await_args.kwargs["photo_id"], "wish-proof-file-id")
        self.assertEqual(state.update_data.await_args.kwargs["transfer_number"], "إثبات بصورة Wish Money")
        caption = message.answer_photo.await_args.kwargs["caption"]
        self.assertIn("Wish Money (USD)", caption)
        self.assertIn("صورة مرفقة", caption)


class WishMoneyWithdrawalFlowTests(unittest.IsolatedAsyncioTestCase):
    def test_usd_payout_uses_the_configured_sell_rate_and_cent_rounding(self):
        gross, fee, payout = menu.calculate_usd_withdrawal_breakdown(300000, 15000, 5)
        self.assertEqual(str(gross), "20.00")
        self.assertEqual(str(fee), "1.00")
        self.assertEqual(str(payout), "19.00")

    async def test_usd_withdrawal_menu_shows_wish_money_with_matching_custom_icon(self):
        callback = SimpleNamespace(
            data="wit_curr_usd",
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        await menu.process_withdraw_currency(callback, state)
        keyboard = callback.message.edit_text.await_args.kwargs["reply_markup"]
        buttons = [button for row in keyboard.inline_keyboard for button in row]
        wish = next(button for button in buttons if button.callback_data == "wit_gate_wish_usd")
        self.assertEqual(wish.icon_custom_emoji_id, WISH_EMOJI_ID)

    async def test_user_without_usd_deposit_sees_wish_money_on_initial_withdrawal_screen(self):
        target = SimpleNamespace(answer=AsyncMock())
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        with (
            patch.object(menu, "_ensure_service_gate", new=AsyncMock(return_value=True)),
            patch.object(menu.repo, "get_user", return_value={"bot_balance": 2000, "player_id": "player-1"}),
            patch.object(menu, "safe_balance", return_value=2000),
            patch.object(menu, "has_pending_transaction", return_value=False),
            patch.object(menu, "has_usd_deposits_approved", return_value=False),
        ):
            self.assertTrue(await menu.start_withdraw_flow(target, 501, state))

        self.assertIn("Wish Money بالدولار", target.answer.await_args.args[0])
        buttons = [
            button
            for row in target.answer.await_args.kwargs["reply_markup"].inline_keyboard
            for button in row
        ]
        wish = next(button for button in buttons if button.callback_data == "wit_gate_wish_usd")
        self.assertEqual(wish.icon_custom_emoji_id, WISH_EMOJI_ID)

    async def test_wish_withdrawal_requests_recipient_and_explains_manual_review(self):
        callback = SimpleNamespace(
            data="wit_gate_wish_usd",
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        await menu.process_withdraw_gateway(callback, state)
        state.update_data.assert_awaited_once_with(
            withdraw_gateway="wish_usd", withdraw_currency="usd"
        )
        prompt = callback.message.edit_text.await_args.args[0]
        self.assertIn("Wish Money", prompt)
        self.assertIn("تحويل يدوي", prompt)
        self.assertIn("لن يتم إرسال أي مبلغ تلقائياً", prompt)
        self.assertTrue(menu.validate_recipient_by_gateway("wish_usd", "wish-account-123")[0])
        self.assertFalse(menu.validate_recipient_by_gateway("wish_usd", "x")[0])

    async def test_admin_withdrawal_summary_labels_wish_as_manual_usd(self):
        text = menu.format_withdraw_admin_message(
            tx_id=91, telegram_id="1001", username="player", entered_syp=30000,
            gateway="wish_usd", recipient="wish-account-123", gross_label="10.00 USD",
            commission_label="0.50 USD", net_label="9.50 USD", user_balance_before=0,
            rate_display="1 USD = 3,000.00 ل.س جديدة",
        )
        self.assertIn("Wish Money • دولار (تحويل يدوي)", text)
        self.assertIn("سعر الصرف المعتمد", text)
        self.assertIn("1 USD = 3,000.00", text)
        self.assertIn("30,000 ل.س جديدة", text)
        self.assertIn("10.00 USD", text)
        self.assertIn("0.50 USD", text)
        self.assertIn("الصافي الواجب تحويله للمستخدم", text)
        self.assertIn("9.50 USD", text)
        self.assertIn("غير متاح لهذه الوسيلة", text)

    async def test_review_target_is_dedicated_and_does_not_fall_through_to_general_deposits(self):
        with (
            patch.object(menu.settings, "WISH_MONEY_REVIEW_GROUP_ID", "-100wish-review"),
            patch.object(menu.settings, "DEPOSIT_GROUP_ID", "-100general-deposits"),
        ):
            self.assertEqual(
                menu.get_deposit_review_target("wish_usd", provider_review_channel="-100shamcash"),
                "-100wish-review",
            )
            with patch.object(menu.settings, "WISH_MONEY_REVIEW_GROUP_ID", None):
                self.assertIsNone(menu.get_deposit_review_target("wish_usd", "-100shamcash"))
            self.assertEqual(
                menu.get_deposit_review_target("sham_usd", "-100shamcash"),
                "-100shamcash",
            )

    async def test_review_alert_sends_the_receipt_photo_with_actions_to_group(self):
        bot = SimpleNamespace(send_photo=AsyncMock())
        keyboard = object()
        await menu._send_deposit_review_alert(
            bot, "-100wish-review", "pending deposit", keyboard, "wish-proof-file-id"
        )
        bot.send_photo.assert_awaited_once_with(
            chat_id="-100wish-review",
            photo="wish-proof-file-id",
            caption="pending deposit",
            reply_markup=keyboard,
            parse_mode="HTML",
        )

    async def test_admin_approval_uses_standard_deposit_review_and_notifies_wish_user(self):
        tx = {
            "id": 501, "status": "pending", "payment_method": "wish_usd",
            "amount": 500, "user_telegram_id": "1001", "external_ref": None,
        }
        callback = SimpleNamespace(
            data="approve_dep_501",
            from_user=SimpleNamespace(id=8312300160),
            message=SimpleNamespace(html_text="Wish Money request"),
            bot=SimpleNamespace(),
        )

        async def consume(operation, label):
            return await operation

        with (
            patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)),
            patch.object(admin.repo, "get_transaction_by_id", return_value=tx),
            patch.object(admin.repo, "calculate_best_deposit_bonus", return_value={"bonus_amount": 0}),
            patch.object(admin.repo, "get_vip_settings", return_value={"vip_enabled": False, "tiers": []}),
            patch.object(admin.repo, "approve_deposit_atomic", return_value={"ok": True, "new_balance": 500}) as approve_atomic,
            patch.object(admin.repo, "get_bot_settings", return_value={"withdraw_commission": 0}),
            patch.object(admin.repo, "are_referrals_enabled", return_value=False),
            patch.object(admin, "safe_answer_callback", new=AsyncMock()),
            patch.object(admin, "safe_edit_status_message", new=AsyncMock()),
            patch.object(admin, "notify_user_about_transaction", new=AsyncMock()) as notify_approval,
            patch.object(admin, "send_log_message", new=AsyncMock()),
            patch.object(admin, "_send_with_retry", new=AsyncMock(side_effect=consume)),
        ):
            await admin.approve_dep_callback(callback)

        approve_atomic.assert_called_once()
        notify_approval.assert_awaited_once()
        self.assertIn("تم قبول طلب الإيداع", notify_approval.await_args.args[2])

    async def test_admin_rejection_notifies_wish_user_with_reason(self):
        tx = {"id": 502, "status": "pending", "payment_method": "wish_usd", "user_telegram_id": "1002"}
        callback = SimpleNamespace(
            data="dep_reject_reason|not_clear|502",
            from_user=SimpleNamespace(id=8312300160),
            message=SimpleNamespace(chat=SimpleNamespace(id="-100wish"), message_id=77),
            bot=SimpleNamespace(),
        )

        async def consume(operation, label):
            return await operation

        with (
            patch.object(admin, "ensure_admin_callback", new=AsyncMock(return_value=True)),
            patch.object(admin.repo, "get_transaction_by_id", return_value=tx),
            patch.object(admin.repo, "update_transaction_status") as update_status,
            patch.object(admin.repo, "update_transaction_rejection_reason") as update_reason,
            patch.object(admin, "map_reason_code", return_value="الصورة غير واضحة"),
            patch.object(admin, "safe_answer_callback", new=AsyncMock()),
            patch.object(admin, "safe_edit_text", new=AsyncMock()),
            patch.object(admin, "notify_user_about_transaction", new=AsyncMock()) as notify_rejection,
            patch.object(admin, "send_log_message", new=AsyncMock()),
            patch.object(admin, "_send_with_retry", new=AsyncMock(side_effect=consume)),
        ):
            await admin.dep_reject_reason_callback(callback, SimpleNamespace())

        update_status.assert_called_once_with(502, "rejected", reviewed_by=8312300160)
        update_reason.assert_called_once_with(502, "الصورة غير واضحة")
        notify_rejection.assert_awaited_once()
        self.assertIn("الصورة غير واضحة", notify_rejection.await_args.args[2])


if __name__ == "__main__":
    unittest.main()
