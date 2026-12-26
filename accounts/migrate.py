
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

from .registry import Account, Registry, SecretRef, Source
from . import state as st

#: 不是账号的配置文件名（示例/端口等）
SKIP_NAMES = ("example", "local", "yaml")


def _load_yaml(path: Path) -> dict:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:                                        # noqa: BLE001 - 坏配置跳过
        return {}
    return data if isinstance(data, dict) else {}


def _canonical_id(short_name: str, bot: dict):
    """config 文件名短名 + bot 配置 -> (规范 id, alias, legacy_alias)。"""
    from .paths import is_valid_account_id
    subject = str((bot or {}).get("expected_wxid") or "").strip()
    if subject and is_valid_account_id(subject):
        alias = short_name if short_name != subject else ""
        return subject, alias, False
    return short_name, "", True


def migrate(project_dir: Path, registry_path: Path) -> dict:
    """扫描项目目录下的 config.*.yaml，生成账号（id=wxid，alias=旧短名）。"""
    base = Path(project_dir)
    common = _load_yaml(base / "config.yaml") if (base / "config.yaml").is_file() else {}
    reg = Registry(registry_path)

    #: id -> {"path", "short", "overlay", "priority"}；priority 越小越权威（wxid 文件名优先）
    chosen = {}
    aliases = {}
    legacy_aliases = set()
    for f in sorted(base.glob("config.*.yaml")):
        short = f.name[len("config."):-len(".yaml")]
        if not short or short in SKIP_NAMES:
            continue
        ov = _load_yaml(f)
        bot = dict(common.get("bot") or {})
        bot.update(ov.get("bot") or {})
        acct_id, alias, legacy = _canonical_id(short, bot)
        if not acct_id or acct_id in SKIP_NAMES:
            continue
        if legacy:
            legacy_aliases.add(acct_id)
        if alias:
            aliases.setdefault(acct_id, alias)
        priority = 0 if f.name == ("config.%s.yaml" % acct_id) else 1
        old = chosen.get(acct_id)
        if old is None or priority < old["priority"]:
            chosen[acct_id] = {"path": f, "short": short, "overlay": ov,
                               "priority": priority}

    found = []
    for acct_id, info in chosen.items():
        f = info["path"]
        ov = info["overlay"]
        b = dict(common.get("bot") or {})
        b.update(ov.get("bot") or {})
        ps = dict(common.get("persona") or {})
        ps.update(ov.get("persona") or {})
        rd = dict(common.get("reader") or {})
        rd.update(ov.get("reader") or {})
        loc = str(rd.get("source_database") or "")
        if not loc:
            # 从 wxid 推断默认库路径
            wx = str(b.get("expected_wxid") or "")
            if wx:
                import glob
                cands = glob.glob(str(Path.home() / "xwechat_files" / (wx + "*") / "db_storage"))
                loc = cands[0] if cands else ""

        display = str(b.get("name") or "").strip() or acct_id
        alias = aliases.get(acct_id, "")
        a = Account(
            id=acct_id,
            subject_id=acct_id if acct_id not in legacy_aliases else "",
            display_name=display,
            alias=alias,
            state="discovered",
            groups=[dict(g) for g in (b.get("groups") or []) if isinstance(g, dict)],
            sources=[Source(id="sess-" + acct_id, location=loc)] if loc else [],
            secrets=[SecretRef(kind="wechat.database-key", source_id="sess-" + acct_id,
                              ref="vault://wechat/" + acct_id)],
        )
        reg.upsert(a)
        found.append(acct_id)

    # 首次迁移：默认选中「当前登录号」对应的账号；否则选第一个
    li = st.detect_logged_in()
    if not reg.selected_id() and found:
        m = st.match(li, reg)
        reg.select(m.id if m else found[0])
    st.refresh(reg, li)
    reg.save()
    return {"logged_in": li, "migrated": found, "selected": reg.selected_id(),
            "legacy_alias": sorted(legacy_aliases), "path": str(registry_path)}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--project", default=str(Path(__file__).resolve().parents[2] / "wechat-ai-bot"))
    ap.add_argument("--out", default=str(Path(__file__).resolve().parents[1] / "data" / "accounts.json"))
    a = ap.parse_args(argv)
    r = migrate(Path(a.project), Path(a.out))
    print("登录号:", r["logged_in"])
    print("迁移账号:", r["migrated"])
    print("选中:", r["selected"])
    if r["legacy_alias"]:
        print("⚠️ 没有 expected_wxid、仍用短名当 id 的配置:", r["legacy_alias"])
    print("注册表:", r["path"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
