#!/usr/bin/env python3
"""把本机 chatbaidu 的运行时文件同步到 tools/chatbaidu（仓库内副本，供每日流水线使用）。

流水线（GitHub Actions）上没有本机 chatbaidu 项目，src/wenxin.py 会回退到仓库里的
tools/chatbaidu 作为文心桥接运行时。本地修改 chatbaidu/src 后运行本脚本保持同步。
只复制运行所需的 JS/JSON 文件，不复制 node_modules、data、output、登录态。

用法：
    python scripts/sync_wenxin_runtime.py           # 同步
    python scripts/sync_wenxin_runtime.py --check   # 只检查是否已同步（有差异时退出码 1）
"""
import argparse
import filecmp
import os
import shutil
import sys

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
import wenxin  # noqa: E402

DEST = os.path.join(ROOT, "tools", "chatbaidu")
FILES = [
    "package.json",
    "package-lock.json",
    "src/ask.js",
    "src/bridge.js",
    "src/config.js",
    "src/doctor.js",
    "src/login.js",
    "src/export-cookies.js",
    "src/selectors.js",
    "src/lib/chat.js",
]


def local_chatbaidu_dir() -> str:
    d = wenxin.resolve_chatbaidu_dir()
    if not d or os.path.normcase(os.path.abspath(d)) == os.path.normcase(os.path.abspath(DEST)):
        sys.exit("未找到本机 chatbaidu 项目（tools/chatbaidu 不算）。请把它放在仓库同级/上级目录，或设置 CHATBAIDU_DIR。")
    return d


def main() -> int:
    parser = argparse.ArgumentParser(description="同步 chatbaidu 运行时到 tools/chatbaidu")
    parser.add_argument("--check", action="store_true", help="只检查差异，不复制")
    args = parser.parse_args()

    src = local_chatbaidu_dir()
    missing = [f for f in FILES if not os.path.isfile(os.path.join(src, f))]
    if missing:
        sys.exit("本机 chatbaidu 缺少文件：" + "、".join(missing))

    diffs = []
    for rel in FILES:
        s, d = os.path.join(src, rel), os.path.join(DEST, rel)
        if not os.path.isfile(d) or not filecmp.cmp(s, d, shallow=False):
            diffs.append(rel)

    if args.check:
        if diffs:
            print("tools/chatbaidu 与本机 chatbaidu 不一致：" + "、".join(diffs))
            return 1
        print("tools/chatbaidu 已与本机 chatbaidu 同步。")
        return 0

    for rel in diffs:
        s, d = os.path.join(src, rel), os.path.join(DEST, rel)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.copy2(s, d)
    if diffs:
        print(f"已同步 {len(diffs)} 个文件：{src} → tools/chatbaidu（" + "、".join(diffs) + "）")
    else:
        print("无需同步：tools/chatbaidu 已是最新。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
