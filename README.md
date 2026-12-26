# WeChat AI Bridge · 微信接入 AI

用 Python 把微信文字私聊接到支持 Chat Completions 的 AI 服务。换一个文本文件就能换人设，切换模型无需修改消息处理代码。

**实验版** · Python 3.10+ · 仅标准库 · [MIT](LICENSE) · [隐私与安全](SECURITY.md)

本项目使用腾讯公开的 [iLink 协议](https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol.md)。目前覆盖持有有效 Bot 凭据后的文字收发，已用模拟响应验证，尚未进行微信真机联调。暂不提供扫码绑定、群聊、图片或语音功能。

## 先在本地体验

~~~sh
git clone https://github.com/Fujiko-purple/wechat-ai-bridge.git
cd wechat-ai-bridge
python -m bridge
~~~

输入一句话查看模拟回声。输入 `/reset` 清除当前会话的短期记忆，`/quit` 退出演示。默认模式不联网，不调用模型，不接触微信。模拟回声不模拟人设风格。

## 如何处理一条消息

1. [微信适配器](bridge/wechat.py) 长轮询收件，只处理白名单用户的文字私聊。按用户与消息 ID 去重，忽略群聊和机器人自己的回复。
2. [会话模块](bridge/core.py) 组合人设、该用户最近六轮对话和当前消息。主模型连续失败两次后暂停 30 秒，重试仍失败则延长冷却，最长五分钟。配置备用模型时，当次失败即可切换。
3. 会话模块把模型回复按空行分为最多三条消息，再经[网络模块](bridge/transport.py)使用原会话的上下文令牌回复。所有分段发送成功后才记入本地历史。

## 接入微信

准备一个**专用测试机器人**的有效 iLink Bot 令牌和获准测试的用户 ID。请通过有权使用的渠道完成绑定。本版本使用默认 iLink 服务地址，不适合要求其他接入地址的账号。不要让多个轮询程序共用同一令牌。

通过终端会话或密钥管理器注入以下环境变量。程序不加载 .env 文件。

| 变量 | 填写内容 |
| --- | --- |
| `WAB_ILINK_TOKEN` | 专用机器人的 iLink 令牌 |
| `WAB_ALLOW` | 允许的发送方 ID，多个用英文逗号分隔，不支持通配符 |
| `WAB_URL` | 模型服务完整 HTTPS 地址，例如 `https://example.invalid/v1/chat/completions` |
| `WAB_KEY` | 模型服务密钥 |
| `WAB_MODEL` | 服务商提供的模型名 |
| `WAB_BACKUP_URL`、`WAB_BACKUP_KEY`、`WAB_BACKUP_MODEL` | 可选，使用备用模型时三项一起填写 |

将[人设示例](personas/example.txt)复制到仓库外的 UTF-8 文本文件，自行定义语气、身份和回答边界。启动时传入该文件的路径。省略 `--persona` 会使用通用助手。

~~~sh
python -m bridge --live --persona personas/example.txt
~~~

**在线模式会实际收发微信消息，模型调用可能产生费用。** 只在获得参与者同意后启用。按 Ctrl+C 停止。更换人设后重启生效。

## 验证与贡献

~~~sh
python -B -m unittest discover -s tests -v
~~~

[测试](tests/test_bridge.py)使用虚构消息，覆盖收件、模型请求、回包、分段、去重、会话隔离和故障恢复。提交改动时请附上可离线复现的测试，用合成样例描述问题。

## English

A small Python bridge for WeChat iLink text DMs and Chat Completions compatible models. Run `python -m bridge` for an offline echo demo. Use `--live` only with a dedicated pre-bound bot, an explicit sender allowlist and trusted model endpoints. The adapter is tested with simulated traffic only. Each chat keeps six turns in memory. A UTF-8 file supplied via `--persona` defines the assistant's role.
