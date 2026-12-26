#!/usr/bin/env python3
"""Tests for Rumble Chat Actor's Cocorum 3.4 integration.

These tests stub login, Live Stream API, and chat so nothing is sent to Rumble.
"""

import queue
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import rumchat_actor
from rumchat_actor import static, utils
from rumchat_actor.commands import ChatCommand


class FakeBadge:
    """Chat badge stand-in with the slug ChatCommand reads."""

    def __init__(self, slug):
        self.slug = slug

    def __eq__(self, other):
        if isinstance(other, str):
            return other == self.slug
        if hasattr(other, "slug"):
            return self.slug == other.slug
        return False


class FakeUser:
    """Chat user stand-in."""

    def __init__(self, username, badges=None):
        self.username = username
        self.badges = badges or []


class FakeMessage:
    """Chat message stand-in matching the fields the actor reads."""

    def __init__(self, text, username="viewer", badges=None, rant_price_cents=0):
        self.text = text
        self.user = FakeUser(username, badges)
        self.time = time.time()
        self.deleted = False
        self.raid_notification = False
        self.rant_price_cents = rant_price_cents
        self.gift_purchase_notification = False


def make_servicephp(username="actorbot", token="session-token"):
    """Build a logged-in ServicePHP stand-in with a shared scraper."""
    scraper = Mock()
    scraper.get_channels.return_value = []
    scraper.get_rls_api_keys.return_value = []
    servicephp = Mock()
    servicephp.username = username
    servicephp.session_token = token
    servicephp.scraper = scraper
    servicephp.logout = Mock()
    return servicephp


class MessageCapture:
    """Message action that records message text."""

    def __init__(self, seen):
        self.seen = seen

    def __call__(self, message, act_props, actor_obj):
        self.seen.append(message.text)
        return {}


def make_chat():
    """Build a ChatAPI stand-in that records send/close calls."""
    chat = Mock()
    staff = FakeUser("actorbot", [FakeBadge("moderator")])
    chat.send_message.return_value = (1, staff)
    chat.get_message.return_value = None
    chat.clear_mailbox = Mock()
    chat.close = Mock()
    chat.delete_message = Mock()
    chat.mute_user = Mock()
    chat.unmute_user = Mock()
    chat.pin_message = Mock()
    chat.unpin_message = Mock()
    return chat


class CocorumIntegrationTests(unittest.TestCase):
    """Verify the actor uses current Cocorum APIs and dropped old workarounds."""

    def make_actor(self, chat=None, servicephp=None, **kwargs):
        """Construct an actor against stubbed Cocorum objects."""
        chat = chat or make_chat()
        servicephp = servicephp or make_servicephp()
        kwargs.setdefault("session", "session-token")
        kwargs.setdefault("stream_id", "2lh8yh")
        kwargs.setdefault("logout_on_exit", False)

        patches = [
            patch("rumchat_actor.servicephp.ServicePHP", return_value=servicephp),
            patch("rumchat_actor.ChatAPI", return_value=chat),
            patch("rumchat_actor.utils.is_staff", return_value=True),
        ]
        for item in patches:
            item.start()
            self.addCleanup(item.stop)

        actor = rumchat_actor.RumbleChatActor(**kwargs)
        self.addCleanup(actor.quit)
        actor._test_chat = chat
        actor._test_servicephp = servicephp
        return actor

    def test_installed_cocorum_exposes_current_apis(self):
        """Cocorum 3.4 should provide the APIs this actor now depends on."""
        import cocorum
        from cocorum.chatapi import ChatAPI
        from cocorum.servicephp import ServicePHP
        from cocorum.static import Delays, Message

        version = tuple(int(part) for part in cocorum.static.__version__.split(".")[:2])
        self.assertGreaterEqual(version, (3, 4))
        self.assertTrue(hasattr(ServicePHP, "session_token"))
        self.assertFalse(hasattr(ServicePHP, "session_cookie"))
        self.assertTrue(hasattr(ServicePHP, "scraper"))
        self.assertTrue(hasattr(ChatAPI, "close"))
        self.assertTrue(hasattr(Delays.request_timeout, "read_timeout"))
        self.assertEqual(Message.max_len, 200)
        self.assertEqual(Message.send_cooldown, 3)

    def test_actor_logs_in_with_session_token_and_shared_scraper(self):
        """Login state comes from ServicePHP.session_token and the shared scraper."""
        actor = self.make_actor()
        self.assertEqual(actor.username, "actorbot")
        self.assertIs(actor.scraper, actor.servicephp.scraper)
        self.assertEqual(actor.stream_id, "2lh8yh")
        self.assertEqual(actor.stream_id_b36, "2lh8yh")
        self.assertEqual(actor.stream_id_b10, int("2lh8yh", 36))
        actor._test_chat.clear_mailbox.assert_called_once()

    def test_quit_closes_chat_with_cocorum_close(self):
        """quit() relies on Cocorum's thread-safe ChatAPI.close()."""
        actor = self.make_actor()
        actor.quit()
        actor._test_chat.close.assert_called()

    def test_sender_loop_lets_cocorum_enforce_send_cooldown(self):
        """The actor queues messages and lets ChatAPI.send_message rate-limit them."""
        actor = self.make_actor()
        self.assertFalse(hasattr(actor, "last_message_send_time"))
        actor.send_message("hello chat")
        deadline = time.time() + 2
        while time.time() < deadline:
            texts = [call.args[0] for call in actor._test_chat.send_message.call_args_list]
            if any(text.endswith("hello chat") for text in texts):
                break
            time.sleep(0.05)
        texts = [call.args[0] for call in actor._test_chat.send_message.call_args_list]
        self.assertTrue(any(text.endswith("hello chat") for text in texts))

    def test_mainloop_stops_when_cocorum_reports_chat_closed(self):
        """get_message() returning None means Cocorum closed the chat."""
        actor = self.make_actor()
        actor.mainloop()
        self.assertFalse(actor.keep_running)

    def test_staff_and_command_badge_checks_use_cocorum_badges(self):
        """Staff checks accept badge objects, and commands read badge.slug."""
        staff = FakeUser("mod", [FakeBadge("moderator")])
        viewer = FakeUser("viewer", [FakeBadge("premium")])
        self.assertTrue(utils.is_staff(staff))
        self.assertFalse(utils.is_staff(viewer))

        actor = SimpleNamespace(send_message=Mock())
        command = ChatCommand(
            name="mods",
            actor=actor,
            exclusive=True,
            allowed_badges=["moderator"],
            target=Mock(),
        )
        command.call(FakeMessage("!mods", username="mod", badges=staff.badges), {})
        command.target.assert_called_once()

        command.target.reset_mock()
        command.call(FakeMessage("!mods", username="viewer", badges=viewer.badges), {})
        command.target.assert_not_called()
        actor.send_message.assert_called()

    def test_clip_timeout_uses_cocorum_timeout_read_seconds(self):
        """Clip speed tests need a numeric timeout, which Cocorum now exposes as read_timeout."""
        self.assertEqual(static.REQUEST_TIMEOUT.read_timeout, 15)
        self.assertEqual(static.Message.max_len, 200)
        self.assertEqual(static.Message.send_cooldown, 3)
        self.assertFalse(hasattr(static, "Driver"))
        self.assertFalse(hasattr(static.Message, "sendable_check_interval"))
        self.assertFalse(hasattr(static.Moderation, "mute_levels"))

    def test_process_message_skips_own_echo_by_username(self):
        """The actor records its username so its own queued messages are not reprocessed."""
        actor = self.make_actor()
        actor.sent_messages.append(static.Message.bot_prefix + "hello chat")
        seen = []
        actor.register_message_action(MessageCapture(seen))
        actor._RumbleChatActor__process_message(
            FakeMessage(static.Message.bot_prefix + "hello chat", username="actorbot")
        )
        self.assertEqual(seen, [])

        actor._RumbleChatActor__process_message(
            FakeMessage("hello from chat", username="viewer")
        )
        self.assertEqual(seen, ["hello from chat"])

    def test_outbox_full_drops_oldest_message(self):
        """A full outbox still drops the oldest waiting message."""
        actor = self.make_actor()
        actor.keep_running = False
        actor.sender_thread.join(timeout=1)
        actor.outbox = queue.Queue(1)
        actor.outbox.put("already queued")
        actor.send_message("second")
        self.assertEqual(actor.outbox.get_nowait(), static.Message.bot_prefix + "second")


if __name__ == "__main__":
    unittest.main()
