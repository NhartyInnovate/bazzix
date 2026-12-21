import json
import unittest
import asyncio
from unittest.mock import patch

from app.models.ai_request import RequestStatus, UsageSource, AIRequestLog
from app.services.chat import build_server_timing_header, process_chat
from app.models.conversation import Conversation
from app.models.user import User
from app.models.wallet import Wallet
from app.models.ledger import LedgerTransaction, TransactionType
from app.services.credit_manager import InsufficientCreditsError
from app.services.ai_request import DuplicateRequestError

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from app.db.database import Base

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class TestProcessChat(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(bind=engine)
        self.db = TestingSessionLocal()

        self.user = User(first_name="Test", last_name="User", email="test_chat@example.com", hashed_password="pw")
        self.db.add(self.user)
        self.db.commit()

        self.wallet = Wallet(user_id=self.user.id, subscription_balance=1000, purchased_balance=500)
        self.db.add(self.wallet)

        self.conv = Conversation(user_id=self.user.id, title="Test Chat Conv")
        self.db.add(self.conv)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    @patch("app.services.chat.get_conversation_messages")
    @patch("app.services.chat.save_message")
    @patch("app.services.chat.structured_chat")
    async def test_process_chat_success(self, mock_chat, mock_save, mock_history):
        mock_history.return_value = []
        mock_chat.return_value = (
            "This is the synchronous AI response.",
            {
                "provider_request_id": "req-sync-1",
                "prompt_tokens": 20,
                "completion_tokens": 10,
                "cached_tokens": 0,
            }
        )

        initial_available = self.wallet.available_credits
        client_req_id = "test_sync_client_req_1"

        response = await process_chat(
            db=self.db,
            user_id=self.user.id,
            conversation_id=self.conv.id,
            user_message="Hello AI",
            client_request_id=client_req_id,
        )

        self.assertEqual(response, "This is the synchronous AI response.")

        # Check AIRequestLog
        log = self.db.query(AIRequestLog).filter_by(client_request_id=client_req_id).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.status, RequestStatus.COMPLETED)
        self.assertEqual(log.provider_request_id, "req-sync-1")
        self.assertEqual(log.prompt_tokens, 20)
        self.assertEqual(log.completion_tokens, 10)
        self.assertEqual(log.usage_source, UsageSource.PROVIDER)

        # Check that reservation was released and credits were settled/charged
        self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.reserved_balance, 0)
        self.assertLess(self.wallet.available_credits, initial_available)

        # Check ledger entries: should have RESERVATION, RESERVATION_RELEASE, and CHARGE
        transactions = self.db.query(LedgerTransaction).filter_by(reference_id=str(log.id)).all()
        tx_types = [t.transaction_type for t in transactions]
        self.assertIn(TransactionType.RESERVATION, tx_types)
        self.assertIn(TransactionType.RESERVATION_RELEASE, tx_types)
        self.assertIn(TransactionType.CHARGE, tx_types)

    @patch("app.services.chat.get_conversation_messages")
    @patch("app.services.chat.save_message")
    async def test_process_chat_insufficient_credits(self, mock_save, mock_history):
        mock_history.return_value = []

        # Empty the wallet balances
        self.wallet.subscription_balance = 0
        self.wallet.purchased_balance = 0
        self.wallet.reserved_balance = 0
        self.db.commit()

        client_req_id = "test_sync_client_req_no_credits"

        with self.assertRaises(InsufficientCreditsError):
            await process_chat(
                db=self.db,
                user_id=self.user.id,
                conversation_id=self.conv.id,
                user_message="Hello without credits",
                client_request_id=client_req_id,
            )

        # AIRequestLog must be marked FAILED so it does not linger as PENDING
        log = self.db.query(AIRequestLog).filter_by(client_request_id=client_req_id).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.status, RequestStatus.FAILED)

        # Wallet balances should remain zero, no reserved credits
        self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.reserved_balance, 0)
        self.assertEqual(self.wallet.available_credits, 0)

    @patch("app.services.chat.get_conversation_messages")
    @patch("app.services.chat.save_message")
    async def test_process_chat_duplicate_request_id(self, mock_save, mock_history):
        mock_history.return_value = []

        client_req_id = "test_sync_client_req_duplicate"
        # Pre-create AIRequestLog
        existing_log = AIRequestLog(
            client_request_id=client_req_id,
            user_id=self.user.id,
            conversation_id=self.conv.id,
            model="gpt-4.1-mini",
        )
        self.db.add(existing_log)
        self.db.commit()

        with self.assertRaises(DuplicateRequestError):
            await process_chat(
                db=self.db,
                user_id=self.user.id,
                conversation_id=self.conv.id,
                user_message="Duplicate message",
                client_request_id=client_req_id,
            )

    @patch("app.services.chat.get_conversation_messages")
    @patch("app.services.chat.save_message")
    @patch("app.services.chat.structured_chat")
    async def test_process_chat_provider_failure_releases_credits(self, mock_chat, mock_save, mock_history):
        mock_history.return_value = []
        mock_chat.side_effect = RuntimeError("OpenAI API Error: 500 Service Unavailable")

        initial_available = self.wallet.available_credits
        client_req_id = "test_sync_client_req_provider_failure"

        with self.assertRaises(RuntimeError):
            await process_chat(
                db=self.db,
                user_id=self.user.id,
                conversation_id=self.conv.id,
                user_message="Failing request",
                client_request_id=client_req_id,
            )

        # Check AIRequestLog: must be FAILED
        log = self.db.query(AIRequestLog).filter_by(client_request_id=client_req_id).first()
        self.assertIsNotNone(log)
        self.assertEqual(log.status, RequestStatus.FAILED)

        # Wallet: reserved balance must be reset to 0, available credits restored
        self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.reserved_balance, 0)
        self.assertEqual(self.wallet.available_credits, initial_available)

        # Ledger: must have RESERVATION and RESERVATION_RELEASE, but NO CHARGE
        transactions = self.db.query(LedgerTransaction).filter_by(reference_id=str(log.id)).all()
        tx_types = [t.transaction_type for t in transactions]
        self.assertIn(TransactionType.RESERVATION, tx_types)
        self.assertIn(TransactionType.RESERVATION_RELEASE, tx_types)
        self.assertNotIn(TransactionType.CHARGE, tx_types)

    async def test_process_chat_conversation_not_found(self):
        with self.assertRaises(ValueError) as ctx:
            await process_chat(
                db=self.db,
                user_id=self.user.id,
                conversation_id=999999,
                user_message="Hello",
            )
        self.assertIn("Conversation not found", str(ctx.exception))

    @patch("app.services.title_generator.dispatch_background_title")
    @patch("app.services.chat.structured_chat")
    async def test_process_chat_db_backed_title_trigger_and_bounded_context(self, mock_chat, mock_title):
        from datetime import datetime, timedelta, timezone
        from app.models.message import Message
        from app.services.context_manager import ContextManager
        from app.services.prompt_builder import SYSTEM_PROMPT

        mock_chat.return_value = (
            "Assistant reply 1",
            {
                "provider_request_id": "req-db-1",
                "prompt_tokens": 25,
                "completion_tokens": 5,
                "cached_tokens": 0,
            },
        )

        # 1st message in empty conversation -> must trigger background title
        await process_chat(
            db=self.db,
            user_id=self.user.id,
            conversation_id=self.conv.id,
            user_message="First user message",
            client_request_id="req_db_first",
        )
        mock_title.assert_called_once_with(self.conv.id, "First user message")
        mock_title.reset_mock()

        # Seed additional messages so older messages overflow a tight token budget
        base = datetime.now(timezone.utc) - timedelta(minutes=10)
        for idx in range(10):
            self.db.add(
                Message(
                    conversation_id=self.conv.id,
                    role="user" if idx % 2 == 0 else "assistant",
                    content=f"Historical turn {idx} " + ("detail " * 15),
                    created_at=base + timedelta(seconds=idx),
                )
            )
        self.db.commit()

        with patch("app.core.config.settings.MAX_INPUT_TOKENS", 260):
            await process_chat(
                db=self.db,
                user_id=self.user.id,
                conversation_id=self.conv.id,
                user_message="Follow-up question",
                client_request_id="req_db_bounded",
            )

        # Must NOT trigger background title on subsequent messages
        mock_title.assert_not_called()

        # Verify the contents passed to structured_chat match the legacy full-history calculation
        sent_contents = mock_chat.call_args[0][0]
        all_msgs = (
            self.db.query(Message)
            .filter(Message.conversation_id == self.conv.id)
            .order_by(Message.created_at.asc(), Message.id.asc())
            .all()
        )
        # Exclude the assistant reply saved after structured_chat and the current user message
        prior_before_reply = all_msgs[:-2]
        raw_prior = [{"role": m.role, "content": m.content} for m in prior_before_reply]
        expected_ctx = ContextManager(max_input_tokens=260).build_context(
            SYSTEM_PROMPT, raw_prior, "Follow-up question"
        )
        expected_contents = expected_ctx["bounded_history"] + [
            {"role": "user", "content": "Follow-up question"}
        ]
        self.assertEqual(sent_contents, expected_contents)
        self.assertLess(len(expected_ctx["bounded_history"]), len(raw_prior))

    @patch("app.services.title_generator.dispatch_background_title")
    @patch("app.services.chat.structured_chat")
    async def test_stage_1a_sync_timing_instrumentation_and_privacy(self, mock_chat, mock_title):
        secret_user_prompt = "PRIVATE_USER_MESSAGE_DO_NOT_LOG_98765"
        secret_assistant_reply = "PRIVATE_ASSISTANT_REPLY_DO_NOT_LOG_54321"
        mock_chat.return_value = (
            secret_assistant_reply,
            {
                "provider_request_id": "req-timing-sync-1",
                "prompt_tokens": 18,
                "completion_tokens": 9,
                "cached_tokens": 0,
            },
        )

        timing_out: dict = {}
        with self.assertLogs("app.services.chat", level="INFO") as captured_logs:
            await process_chat(
                db=self.db,
                user_id=self.user.id,
                conversation_id=self.conv.id,
                user_message=secret_user_prompt,
                client_request_id="req_timing_sync_ok",
                timing_out=timing_out,
            )

        raw_log_text = "\n".join(captured_logs.output)
        self.assertNotIn(secret_user_prompt, raw_log_text)
        self.assertNotIn(secret_assistant_reply, raw_log_text)

        payload_str = captured_logs.records[-1].getMessage().split("chat_timing ", 1)[1]
        payload = json.loads(payload_str)
        self.assertEqual(payload["event"], "chat_timing")
        self.assertEqual(payload["endpoint"], "/chat")
        self.assertEqual(payload["client_request_id"], "req_timing_sync_ok")
        self.assertEqual(payload["conversation_id"], self.conv.id)
        self.assertEqual(payload["user_id"], self.user.id)
        self.assertEqual(payload["status"], "COMPLETED")
        self.assertIsNone(payload["error_category"])
        self.assertIsNotNone(payload["ai_request_id"])

        for key in (
            "auth_setup_ms",
            "user_message_save_ms",
            "history_db_ms",
            "tokenization_ms",
            "context_load_ms",
            "credit_reservation_ms",
            "openai_request_start_ms",
            "provider_first_chunk_ms",
            "provider_stream_completion_ms",
            "assistant_message_save_ms",
            "credit_settlement_ms",
            "settlement_total_ms",
            "total_request_ms",
        ):
            self.assertIsInstance(payload[key], (int, float), f"{key} should be numeric")
            self.assertGreaterEqual(payload[key], 0.0)

        header = build_server_timing_header(timing_out)
        for expected_metric in (
            "setup;dur=",
            "user_msg;dur=",
            "history_db;dur=",
            "tokenize;dur=",
            "context;dur=",
            "reserve;dur=",
            "pre_stream_total;dur=",
            "provider;dur=",
            "assistant_msg;dur=",
            "settle;dur=",
            "total;dur=",
        ):
            self.assertIn(expected_metric, header)

        # Verify safe error category on provider failure without leaking exception message or prompt
        mock_chat.side_effect = RuntimeError("Upstream secret token sk-secret-999 failed")
        with self.assertLogs("app.services.chat", level="INFO") as error_logs:
            with self.assertRaises(RuntimeError):
                await process_chat(
                    db=self.db,
                    user_id=self.user.id,
                    conversation_id=self.conv.id,
                    user_message=secret_user_prompt,
                    client_request_id="req_timing_sync_fail",
                )

        err_log_text = "\n".join(error_logs.output)
        self.assertNotIn(secret_user_prompt, err_log_text)
        self.assertNotIn("sk-secret-999", err_log_text)
        err_payload = json.loads(error_logs.records[-1].getMessage().split("chat_timing ", 1)[1])
        self.assertEqual(err_payload["status"], "FAILED")
        self.assertEqual(err_payload["error_category"], "RuntimeError")

    @patch("app.services.title_generator.dispatch_background_title")
    @patch("app.services.chat.structured_chat")
    async def test_stage_1b_no_lazy_load_select_after_user_message_commit(self, mock_chat, mock_title):
        mock_chat.return_value = (
            "Stage 1B reply",
            {
                "provider_request_id": "req-1b-sync",
                "prompt_tokens": 12,
                "completion_tokens": 4,
                "cached_tokens": 0,
            },
        )

        executed_sql: list[str] = []

        def _capture_sql(conn, cursor, statement, parameters, context, executemany):
            executed_sql.append(" ".join(statement.strip().split()))

        event.listen(engine, "before_cursor_execute", _capture_sql)
        try:
            await process_chat(
                db=self.db,
                user_id=self.user.id,
                conversation_id=self.conv.id,
                user_message="Check lazy load elimination",
                client_request_id="req_stage_1b_sync",
            )
        finally:
            event.remove(engine, "before_cursor_execute", _capture_sql)

        # Locate the user message INSERT and the wallet reservation SELECT
        user_msg_insert_idx = next(
            i for i, s in enumerate(executed_sql) if s.startswith("INSERT INTO messages")
        )
        wallet_select_idx = next(
            i for i, s in enumerate(executed_sql)
            if i > user_msg_insert_idx and "FROM wallets" in s
        )
        between_user_msg_and_reserve = executed_sql[user_msg_insert_idx:wallet_select_idx]
        ai_req_selects = [s for s in between_user_msg_and_reserve if "FROM ai_request_logs" in s]
        self.assertEqual(
            ai_req_selects,
            [],
            f"Expected zero lazy-load SELECTs on ai_request_logs between user message save and reserve_credits, got: {ai_req_selects}",
        )

        log = self.db.query(AIRequestLog).filter_by(client_request_id="req_stage_1b_sync").first()
        self.assertIsNotNone(log)
        self.assertEqual(log.status, RequestStatus.COMPLETED)
        txs = self.db.query(LedgerTransaction).filter_by(reference_id=str(log.id)).all()
        self.assertEqual(len(txs), 3)


if __name__ == "__main__":
    unittest.main()
