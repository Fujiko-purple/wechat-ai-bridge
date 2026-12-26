from pathlib import Path
V2_ROOT = LEGACY_ROOT = _DATA_ROOT = Path(__file__).resolve().parent
_SELF_CONTAINED = True
import os
DATA_DIR = _DATA_ROOT / "data"
if os.getenv("WXBOT_TEST") == "1" and os.getenv("BOT_DATA_DIR"):
    DATA_DIR = Path(os.environ["BOT_DATA_DIR"]).resolve()
#: 主配置（含 token；迁移期读旧项目，v3 自包含后读 v3/config.yaml；不提交）
CONFIG_PATH = _DATA_ROOT / "config.yaml"
#: v2 自己的提示词出厂基线（从旧 defaults/ 复制而来，之后归 v2 管）
DEFAULTS_DIR = V2_ROOT / "prompts" / "defaults"
#: v2 管理台前端（从旧 web/ 复制而来）
ADMIN_WEB_DIR = V2_ROOT / "admin" / "web"
#: 素材目录（迁移期读旧项目；v3 自包含后读 v3/assets）
ASSETS_DIR = _DATA_ROOT / "assets"
#: 表情库（迁移期读旧项目；v3 自包含后读 v3/stickers）
STICKERS_DIR = _DATA_ROOT / "stickers"
#: v2 运行日志（与旧项目日志分开，避免搬移期互相污染）
LOGS_DIR = V2_ROOT / "logs"
