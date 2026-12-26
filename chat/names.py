# -*- coding: utf-8 -*-


def display_name(sender: str, names: dict[str, str]) -> str:
    if sender and sender.startswith("wxid_"):
        return names.get(sender, sender)
    return sender or ""


def _is_asker(sender: str, asker: str, asker_wxid: str,
              names: dict | None = None) -> bool:

    s = str(sender or "")
    if not s:
        return False
    if asker_wxid and s == str(asker_wxid):
        return True
    if asker:
        if s == str(asker):
            return True
        if names and display_name(s, names) == str(asker):
            return True
    return False
