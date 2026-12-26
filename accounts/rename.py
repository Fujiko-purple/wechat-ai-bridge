# -*- coding: utf-8 -*-

from __future__ import annotations

import argparse
import json
import sys

from .identity import (DISPLAY_NAME_MAX, list_display_names, resolve_display_name,
                       set_display_name, validate_display_name)


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="python -m accounts.rename",
        description="查看 / 修改账号显示名（accounts.json 的 display_name，唯一事实源）")
    ap.add_argument("account", nargs="?", help="账号 id（不传 = 只列出）")
    ap.add_argument("display_name", nargs="?", help="新的显示名")
    ap.add_argument("--registry", default="", help="accounts.json 路径（默认 <data root>/accounts.json）")
    ap.add_argument("--json", action="store_true", help="机器可读输出")
    ap.add_argument("--dry-run", action="store_true", help="只校验/预览，不写盘")
    ap.add_argument("--limit", type=int, default=DISPLAY_NAME_MAX,
                    help="显示名长度上限（默认 %d）" % DISPLAY_NAME_MAX)
    return ap


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    reg = args.registry.strip() or None

    if not args.account:
        rows = list_display_names(registry_path=reg)
        if args.json:
            print(json.dumps({"accounts": rows}, ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print("注册表里没有任何账号（%s）" % (reg or "<data root>/accounts.json"))
            return 0
        for row in rows:
            print("%-12s %-20s 来源=%s  配置名=%s"
                  % (row["id"], row["display_name"], row["source"], row["config_name"] or "-"))
        return 0

    if args.display_name is None:
        name = resolve_display_name(args.account, registry_path=reg)
        print("%s -> %s" % (args.account, name))
        return 0

    try:
        validate_display_name(args.display_name)
        result = set_display_name(args.account, args.display_name,
                                  registry_path=reg, dry_run=args.dry_run)
    except (ValueError, KeyError) as exc:
        msg = str(exc)
        if args.json:
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
        else:
            print("改名失败：%s" % msg, file=sys.stderr)
        return 2 if isinstance(exc, ValueError) else 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if result["changed"]:
            verb = "将改为（dry-run，未写盘）" if result["dry_run"] else "已改名"
            print("%s：%s  %s -> %s" % (verb, result["account_id"],
                                        result["previous"] or "-", result["display_name"]))
        else:
            print("显示名没变：%s = %s（没有写盘）"
                  % (result["account_id"], result["display_name"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
