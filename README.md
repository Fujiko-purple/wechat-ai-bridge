# WeChat AI Bridge · 微信群 AI 机器人 v3

在本机管理微信群消息、模型、人设、长期记忆与知识库。每个账号可指定独立的人设和群范围。Web 管理台提供模型配置、对话记录、提示词编辑、用量统计和群内玩法。

**v3 开源版**需要自行提供已获授权的兼容消息服务。示例配置使用虚构群、不可用的服务地址和手动发送模式。首次运行只用于查看管理台，不会连接真实微信。请阅读[隐私说明](SECURITY.md)。

## 从早期版本迁移

本版使用 v3 群聊管线，旧的 iLink 私聊演示保存在[早期提交](https://github.com/Fujiko-purple/wechat-ai-bridge/tree/a00edd60cd744fe01d0676a3fda5f03fb1f18ba6)。原来的 WAB 环境变量不适用于 v3 群聊服务。

## 首次运行

在 Windows 和 Python 3.13 下验证。新用户可按下面的步骤创建独立环境。已有旧版的用户请单独克隆，原地覆盖会混用配置和数据。

~~~powershell
git clone https://github.com/Fujiko-purple/wechat-ai-bridge.git
cd wechat-ai-bridge
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe start.py --check
.\.venv\Scripts\python.exe start.py
~~~

打开 http://127.0.0.1:18789 。内部服务使用 18799。关闭浏览器不会停止机器人。请在启动终端按 Ctrl+C。启动脚本首次运行时从示例创建 config.yaml，后续不覆盖。

## 使用自己的服务

1. 在 config.yaml 的 bot.name 和 name_aliases 中设置称呼。在 bot.groups 中逐个配置已获授权的测试群 ID 和显示名。删除示例群。人设在管理台编辑，出厂模板位于 prompts/defaults/persona.md。
2. 配置 weflow.base_url 和 token，提供具备 health、sessions、messages 和 group-members 接口的兼容服务。详见 [WeFlow 客户端](legacy_access/weflow_client.py)。Alpha 客户端也保留在 legacy_access 中。仅使用你有权使用的账号和消息。没有兼容服务时不会收到真实消息。
3. ai.base_url 填写受信任模型的兼容 API 根地址，ai.model 和 ai.api_key 填写对应模型和凭据。网页可配置模型链。天气工具的示例城市为北京，可以修改 ai.default_city。群内玩法默认关闭，请按群开启。使用私有测试群，先验证身份匹配、上下文和模型结果，保持 sender.mode 为 manual。
4. 验证完授权范围后再使用与环境匹配的发送适配器。项目不附带第三方微信工具、登录态、聊天数据库、媒体、表情、向量模型或私人知识库。不要与其他正在运行的机器人共用消息源、数据目录或账号。

## 功能与源码

| 功能 | 入口 |
| --- | --- |
| 进程守护、断线补拉、账号切换 | [app](app/) · [accounts](accounts/) |
| 消息去重、限频、上下文、图片、回复分段 | [chat](chat/) · [access](access/) |
| 多模型切换、工具调用、搜索、用量 | [llm](llm/) · [abilities](abilities/) |
| 滚动摘要、画像、人设、表情 | [memory](memory/) · [prompts](prompts/) · [expression](expression/) |
| 群消息池、知识库、检索与存储 | [pool](pool/) · [kb](kb/) · [retrieval](retrieval/) · [storage](storage/) |
| 骰子、塔罗、二十一点 | [games](games/) |
| 管理页面、后台接口 | [admin](admin/) |

## 导入与测试

允许使用自行导出的 JSON 数据。顶层将群 ID 映射到消息数组，行字段见 [消息池测试](pool/tests/tests_sync.py) 的 raw 函数。为每次实验选择独立的试验库。此入口取代直接打开客户端数据库的旧路径。

~~~powershell
python -m pool.sync --wxid demo --input sample.json --db demo.db --mode cold
python -m playwright install chromium
python run_all_tests.py -j 4
~~~

可选的知识库构建需要 Node.js 22.13+。在仓库根目录运行 node tools/build_kb.mjs --skip-llm，源库默认 data/bot.db，输出 data/kb_v2.db 必须不存在。在线构建需要显式指定 WAB_KB_SETTINGS 指向仓库外的 JSON 配置文件，包含 base、key 和 model。在线阶段会向模型服务发送内容，请先核对授权范围。

详见[迁移与验证记录](docs/MIGRATION.md)。
