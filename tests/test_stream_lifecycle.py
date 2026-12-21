import json
import unittest
import asyncio
from unittest.mock import patch, MagicMock

from app.models.ai_request import AIRequestLog, RequestStatus, UsageSource
from app.models.ledger import LedgerTransaction, TransactionType
from app.services.chat import build_server_timing_header, process_chat_stream
from app.models.conversation import Conversation
from app.models.user import User

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from app.db.database import Base

SQLALCHEMY_DATABASE_URL = "sqlite:///:memory:"
engine = create_engine(SQLALCHEMY_DATABASE_URL, connect_args={"check_same_thread": False})
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

class TestProcessChatStream(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.metadata.create_all(bind=engine)
        self.db = TestingSessionLocal()
        
        self.user = User(first_name="T", last_name="U", email="test@ex.com", hashed_password="pw")
        self.db.add(self.user)
        self.db.commit()
        
        from app.models.wallet import Wallet
        self.wallet = Wallet(user_id=self.user.id, subscription_balance=1000)
        self.db.add(self.wallet)
        
        self.conv = Conversation(user_id=self.user.id, title="Test Conv")
        self.db.add(self.conv)
        self.db.commit()

    def tearDown(self):
        self.db.close()
        Base.metadata.drop_all(bind=engine)

    @patch("app.services.chat.get_conversation_messages")
    @patch("app.services.chat.save_message")
    @patch("app.services.chat.structured_chat_stream")
    async def test_successful_completion(self, mock_stream, mock_save, mock_history):
        mock_history.return_value = []
        
        async def mock_generator():
            yield {"type": "content", "content": "Hello "}
            yield {"type": "content", "content": "world"}
            yield {"type": "usage", "provider_request_id": "req-1", "prompt_tokens": 10, "completion_tokens": 2}
        mock_stream.return_value = mock_generator()
        
        gen = await process_chat_stream(self.db, self.user.id, self.conv.id, "Hi", "client_req_1")
        
        output = [chunk async for chunk in gen]
        self.assertEqual(output, ["Hello ", "world"])
        
        # Check AIRequestLog status
        log = self.db.query(AIRequestLog).filter_by(client_request_id="client_req_1").first()
        self.assertEqual(log.status, RequestStatus.COMPLETED)
        self.assertEqual(log.provider_request_id, "req-1")
        self.assertEqual(log.prompt_tokens, 10)
        self.assertEqual(log.usage_source, UsageSource.PROVIDER)

    @patch("app.services.chat.get_conversation_messages")
    @patch("app.services.chat.save_message")
    @patch("app.services.chat.structured_chat_stream")
    async def test_provider_failure_no_output(self, mock_stream, mock_save, mock_history):
        mock_history.return_value = []
        
        async def mock_generator():
            raise Exception("API Error")
            yield  # just to make it a generator
        mock_stream.return_value = mock_generator()
        
        gen = await process_chat_stream(self.db, self.user.id, self.conv.id, "Hi", "client_req_2")
        
        with self.assertRaises(Exception):
            async for chunk in gen:
                pass
                
        log = self.db.query(AIRequestLog).filter_by(client_request_id="client_req_2").first()
        self.assertEqual(log.status, RequestStatus.FAILED)
        
    @patch("app.services.chat.get_conversation_messages")
    @patch("app.services.chat.save_message")
    @patch("app.services.chat.structured_chat_stream")
    async def test_client_disconnect_partial_output(self, mock_stream, mock_save, mock_history):
        mock_history.return_value = []
        
        async def mock_generator():
            yield {"type": "content", "content": "Partial "}
            # Simulate GeneratorExit raised when client disconnects
            raise GeneratorExit()
            
        mock_stream.return_value = mock_generator()
        
        gen = await process_chat_stream(self.db, self.user.id, self.conv.id, "Hi", "client_req_3")
        
        with self.assertRaises(GeneratorExit):
            async for chunk in gen:
                pass
                
        log = self.db.query(AIRequestLog).filter_by(client_request_id="client_req_3").first()
        self.assertEqual(log.status, RequestStatus.PARTIAL)
        self.assertIsNone(log.provider_request_id)
        self.assertIsNone(log.usage_source)

    @patch("app.services.title_generator.dispatch_background_title")
    @patch("app.services.chat.structured_chat_stream")
    async def test_stream_db_backed_title_trigger_and_bounded_context(self, mock_stream, mock_title):
        from datetime import datetime, timedelta, timezone
        from app.models.message import Message
        from app.services.context_manager import ContextManager
        from app.services.prompt_builder import SYSTEM_PROMPT

        async def _gen1():
            yield {"type": "content", "content": "Stream reply 1"}
            yield {"type": "usage", "provider_request_id": "req-s1", "prompt_tokens": 20, "completion_tokens": 4}

        mock_stream.return_value = _gen1()

        # First message in conversation triggers title dispatch
        gen1 = await process_chat_stream(self.db, self.user.id, self.conv.id, "First stream msg", "stream_req_first")
        chunks1 = [c async for c in gen1]
        self.assertEqual(chunks1, ["Stream reply 1"])
        mock_title.assert_called_once_with(self.conv.id, "First stream msg")
        mock_title.reset_mock()

        # Seed messages so history overflows a tight budget
        base = datetime.now(timezone.utc) - timedelta(minutes=10)
        for idx in range(10):
            self.db.add(
                Message(
                    conversation_id=self.conv.id,
                    role="user" if idx % 2 == 0 else "assistant",
                    content=f"Stream history {idx} " + ("word " * 15),
                    created_at=base + timedelta(seconds=idx),
                )
            )
        self.db.commit()

        async def _gen2():
            yield {"type": "content", "content": "Stream reply 2"}
            yield {"type": "usage", "provider_request_id": "req-s2", "prompt_tokens": 30, "completion_tokens": 4}

        mock_stream.return_value = _gen2()

        with patch("app.core.config.settings.MAX_INPUT_TOKENS", 260):
            gen2 = await process_chat_stream(
                self.db, self.user.id, self.conv.id, "Second stream msg", "stream_req_bounded"
            )
            chunks2 = [c async for c in gen2]
            self.assertEqual(chunks2, ["Stream reply 2"])

        mock_title.assert_not_called()

        sent_contents = mock_stream.call_args[0][0]
        all_msgs = (
            self.db.query(Message)
            .filter(Message.conversation_id == self.conv.id)
            .order_by(Message.created_at.asc(), Message.id.asc())
            .all()
        )
        prior_before_reply = all_msgs[:-2]
        raw_prior = [{"role": m.role, "content": m.content} for m in prior_before_reply]
        expected_ctx = ContextManager(max_input_tokens=260).build_context(
            SYSTEM_PROMPT, raw_prior, "Second stream msg"
        )
        expected_contents = expected_ctx["bounded_history"] + [
            {"role": "user", "content": "Second stream msg"}
        ]
        self.assertEqual(sent_contents, expected_contents)
        self.assertLess(len(expected_ctx["bounded_history"]), len(raw_prior))

    @patch("app.services.title_generator.dispatch_background_title")
    @patch("app.services.chat.structured_chat_stream")
    async def test_stage_1a_stream_timing_log_privacy_and_server_timing_header(self, mock_stream, mock_title):
        secret_prompt = "STREAM_SECRET_USER_PROMPT_888"
        secret_reply_chunk = "STREAM_SECRET_ASSISTANT_CHUNK_777"

        async def _gen():
            yield {"type": "metadata", "provider_request_id": "req-stream-timing-1"}
            yield {"type": "content", "content": secret_reply_chunk}
            yield {
                "type": "usage",
                "provider_request_id": "req-stream-timing-1",
                "prompt_tokens": 16,
                "completion_tokens": 6,
                "cached_tokens": 0,
            }

        mock_stream.return_value = _gen()
        pre_stream_timing: dict = {}

        with self.assertLogs("app.services.chat", level="INFO") as captured_logs:
            gen = await process_chat_stream(
                self.db,
                self.user.id,
                self.conv.id,
                secret_prompt,
                "stream_timing_req_1",
                timing_out=pre_stream_timing,
            )

            # Pre-stream Server-Timing header is built before sse_generator yields chunks
            pre_stream_header = build_server_timing_header(pre_stream_timing)
            for metric_prefix in (
                "setup;dur=",
                "user_msg;dur=",
                "history_db;dur=",
                "tokenize;dur=",
                "context;dur=",
                "reserve;dur=",
                "pre_stream_total;dur=",
            ):
                self.assertIn(metric_prefix, pre_stream_header)

            chunks = [c async for c in gen]
            self.assertEqual(chunks, [secret_reply_chunk])

        raw_logs = "\n".join(captured_logs.output)
        self.assertNotIn(secret_prompt, raw_logs)
        self.assertNotIn(secret_reply_chunk, raw_logs)

        payload = json.loads(captured_logs.records[-1].getMessage().split("chat_timing ", 1)[1])
        self.assertEqual(payload["event"], "chat_timing")
        self.assertEqual(payload["endpoint"], "/chat/stream")
        self.assertEqual(payload["client_request_id"], "stream_timing_req_1")
        self.assertEqual(payload["conversation_id"], self.conv.id)
        self.assertEqual(payload["user_id"], self.user.id)
        self.assertEqual(payload["status"], "COMPLETED")
        self.assertIsNone(payload["error_category"])

        for key in (
            "auth_setup_ms",
            "user_message_save_ms",
            "history_db_ms",
            "tokenization_ms",
            "context_load_ms",
            "credit_reservation_ms",
            "openai_request_start_ms",
            "provider_first_chunk_ms",
            "provider_metadata_persist_ms",
            "first_text_chunk_yield_ms",
            "provider_stream_completion_ms",
            "assistant_message_save_ms",
            "credit_settlement_ms",
            "settlement_total_ms",
            "total_request_ms",
        ):
            self.assertIsInstance(payload[key], (int, float), f"{key} should be numeric")
            self.assertGreaterEqual(payload[key], 0.0)

    @patch("app.services.title_generator.dispatch_background_title")
    @patch("app.services.chat.structured_chat_stream")
    async def test_stage_1b_and_1c_eliminates_pre_first_text_db_roundtrips(self, mock_stream, mock_title):
        async def _gen():
            yield {"type": "metadata", "provider_request_id": "req-meta-only-1c"}
            yield {"type": "content", "content": "First token"}
            yield {"type": "content", "content": " second token"}
            # Usage chunk without provider_request_id to verify metadata fallback persistence
            yield {"type": "usage", "prompt_tokens": 14, "completion_tokens": 5, "cached_tokens": 0}

        mock_stream.return_value = _gen()

        events_log: list[str] = []

        def _on_sql(conn, cursor, statement, parameters, context, executemany):
            events_log.append("SQL: " + " ".join(statement.strip().split()))

        def _on_commit(conn):
            events_log.append("COMMIT")

        event.listen(engine, "before_cursor_execute", _on_sql)
        event.listen(engine, "commit", _on_commit)
        try:
            gen = await process_chat_stream(
                self.db,
                self.user.id,
                self.conv.id,
                "Optimize latency",
                "req_1b_1c_stream",
            )

            # Stage 1B check: no SELECT on ai_request_logs between user message INSERT and wallet SELECT
            user_insert_idx = next(
                i for i, e in enumerate(events_log) if e.startswith("SQL: INSERT INTO messages")
            )
            wallet_select_idx = next(
                i for i, e in enumerate(events_log)
                if i > user_insert_idx and "FROM wallets" in e
            )
            between_save_and_reserve = events_log[user_insert_idx:wallet_select_idx]
            self.assertEqual(
                [e for e in between_save_and_reserve if "FROM ai_request_logs" in e],
                [],
            )

            # Stage 1C check: zero SQL queries or COMMITs between generator creation and first text chunk
            events_before_iter = len(events_log)
            first_chunk = await gen.__anext__()
            self.assertEqual(first_chunk, "First token")
            events_during_first_chunk = events_log[events_before_iter:]
            self.assertEqual(
                events_during_first_chunk,
                [],
                f"Expected zero DB operations between metadata chunk and first text chunk, got: {events_during_first_chunk}",
            )

            remaining = [c async for c in gen]
            self.assertEqual(remaining, [" second token"])
        finally:
            event.remove(engine, "before_cursor_execute", _on_sql)
            event.remove(engine, "commit", _on_commit)

        # Verify metadata provider_request_id was persisted during final settlement
        log = self.db.query(AIRequestLog).filter_by(client_request_id="req_1b_1c_stream").first()
        self.assertIsNotNone(log)
        self.assertEqual(log.status, RequestStatus.COMPLETED)
        self.assertEqual(log.provider_request_id, "req-meta-only-1c")
        self.assertEqual(log.prompt_tokens, 14)
        self.assertEqual(log.completion_tokens, 5)

    @patch("app.services.title_generator.dispatch_background_title")
    @patch("app.services.chat.structured_chat_stream")
    async def test_stage_1c_metadata_preserved_on_disconnect_and_provider_error(self, mock_stream, mock_title):
        # 1. Client disconnect after metadata + partial text (no usage chunk)
        async def _disconnect_gen():
            yield {"type": "metadata", "provider_request_id": "req-meta-disconnect-99"}
            yield {"type": "content", "content": "Partial answer before disconnect"}
            raise GeneratorExit()

        mock_stream.return_value = _disconnect_gen()
        gen_disc = await process_chat_stream(
            self.db, self.user.id, self.conv.id, "Disconnect test", "req_meta_disc"
        )
        with self.assertRaises(GeneratorExit):
            async for _ in gen_disc:
                pass

        disc_log = self.db.query(AIRequestLog).filter_by(client_request_id="req_meta_disc").first()
        self.assertIsNotNone(disc_log)
        self.assertEqual(disc_log.status, RequestStatus.PARTIAL)
        self.assertEqual(disc_log.provider_request_id, "req-meta-disconnect-99")
        self.assertIsNone(disc_log.usage_source)
        self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.reserved_balance, 0)

        # 2. Provider exception mid-stream after metadata chunk (no usage chunk)
        async def _error_gen():
            yield {"type": "metadata", "provider_request_id": "req-meta-error-88"}
            yield {"type": "content", "content": "Partial before crash"}
            raise RuntimeError("Stream connection reset by peer")

        mock_stream.return_value = _error_gen()
        balance_before_err = self.wallet.available_credits
        gen_err = await process_chat_stream(
            self.db, self.user.id, self.conv.id, "Error test", "req_meta_err"
        )
        with self.assertRaises(RuntimeError):
            async for _ in gen_err:
                pass

        err_log = self.db.query(AIRequestLog).filter_by(client_request_id="req_meta_err").first()
        self.assertIsNotNone(err_log)
        self.assertEqual(err_log.status, RequestStatus.FAILED)
        self.assertEqual(err_log.provider_request_id, "req-meta-error-88")
        self.db.refresh(self.wallet)
        self.assertEqual(self.wallet.reserved_balance, 0)
        self.assertEqual(self.wallet.available_credits, balance_before_err)
        err_txs = self.db.query(LedgerTransaction).filter_by(reference_id=str(err_log.id)).all()
        self.assertNotIn(TransactionType.CHARGE, [t.transaction_type for t in err_txs])


if __name__ == "__main__":
    unittest.main()
