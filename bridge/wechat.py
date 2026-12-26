"""Text DMs only. Each instance belongs to a single dedicated bot."""
import uuid
from collections import deque


class Bridge:
    def __init__(self, conversation, allowed, call):
        self.conversation = conversation
        self.allowed = frozenset(allowed)
        self.call = call
        self.cursor = ""
        self.seen = deque(maxlen=1024)

    def handle(self, msg):
        peer = msg.get("from_user_id")
        context = msg.get("context_token")
        event = msg.get("message_id")
        if (not peer or peer not in self.allowed or msg.get("group_id")
                or msg.get("message_type") != 1 or not context or event is None):
            return
        key = (peer, event)
        if key in self.seen:
            return
        text = "\n".join(item["text_item"]["text"] for item in msg.get("item_list", [])
                         if item.get("type") == 1).strip()
        if not text:
            return
        # Do not automatically replay a partially delivered response.
        self.seen.append(key)

        def send(part):
            self.call("sendmessage", {"msg": {
                "from_user_id": "", "to_user_id": peer, "context_token": context,
                "client_id": uuid.uuid4().hex, "message_type": 2, "message_state": 2,
                "item_list": [{"type": 1, "text_item": {"text": part}}],
            }})

        self.conversation.turn(peer, text, send)

    def poll(self):
        batch = self.call("getupdates", {"get_updates_buf": self.cursor})
        failures = 0
        for msg in batch.get("msgs", []):
            try:
                self.handle(msg)
            except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
                failures += 1
        self.cursor = batch.get("get_updates_buf") or self.cursor
        return failures
