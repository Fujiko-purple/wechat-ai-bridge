import argparse
import os
import time
from pathlib import Path

from .core import Conversation
from .transport import ilink, model
from .wechat import Bridge


def main():
    parser = argparse.ArgumentParser(description="WeChat AI Bridge")
    parser.add_argument("--live", action="store_true", help="receive and send real messages")
    parser.add_argument("--persona", type=Path)
    args = parser.parse_args()
    prompt = (args.persona.read_text(encoding="utf-8-sig").strip() if args.persona
              else "你是一个聊天助手。请用对方使用的语言简洁回答。")
    if not prompt:
        parser.error("人设文件不能为空")
    if not args.live:
        def echo(messages):
            return "离线模拟，收到：" + messages[-1]["content"]

        chat = Conversation(prompt, [echo])
        print("离线演示，无模型调用。输入 /reset 清空，/quit 退出。")
        while True:
            try:
                text = input("> ").strip()
            except EOFError:
                return
            if text == "/quit":
                return
            if text:
                chat.turn("demo", text, print)

    def required(key):
        value = os.environ.get("WAB_" + key, "").strip()
        if not value:
            parser.error("请设置 WAB_" + key)
        return value

    token = required("ILINK_TOKEN")
    allowed = {p.strip() for p in required("ALLOW").split(",") if p.strip()}
    if not allowed or "*" in allowed:
        parser.error("请指定允许的用户 ID")
    providers = [model(required("URL"), required("KEY"), required("MODEL"))]
    if os.environ.get("WAB_BACKUP_URL"):
        providers.append(model(required("BACKUP_URL"), required("BACKUP_KEY"),
                               required("BACKUP_MODEL")))
    bridge = Bridge(Conversation(prompt, providers), allowed,
                    lambda method, body: ilink(token, method, body))
    print("已启用在线收发，仅处理允许的私聊。Ctrl+C 停止。")
    while True:
        if bridge.poll():
            print("有消息处理失败，已跳过。请检查模型和微信配置。")
        time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception:
        raise SystemExit("运行停止。请检查人设文件、凭据、网络和服务状态。") from None
