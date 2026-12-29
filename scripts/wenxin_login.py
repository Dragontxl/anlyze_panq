#!/usr/bin/env python3
"""刷新流水线的文心（百度）登录态。

做两件事：
  1) 在本地 chatbaidu 目录运行 src/export-cookies.js，把本机登录态目录里的百度 Cookie 导出为 JSON；
  2) 把这份 Cookie 写入 GitHub Actions Secret：WENXIN_COOKIES_JSON（供每日流水线注入浏览器使用）。

用法（在仓库根目录）：
    python scripts/wenxin_login.py                # 导出并更新 Secret
    python scripts/wenxin_login.py --no-secret    # 只导出到本地，不更新 Secret
    python scripts/wenxin_login.py --check        # 只检查已导出的本地文件是否仍有登录 Cookie

前提：
  - 本机 chatbaidu 已完成 npm run login（登录态在 chatbaidu/data/baidu-profile）；
  - 更新 Secret 需要 gh auth login，或环境变量 GITHUB_TOKEN（secrets:write）+ GITHUB_REPO。

Cookie 过期后（流水线日志出现“login_wall / not_logged_in / 未检测到登录 Cookie”），
先在 chatbaidu 目录重新 npm run login，再重新运行本脚本即可。
"""
import argparse
import os
import shutil
import subprocess
import sys

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

import wenxin  # noqa: E402

SECRET_NAME = "WENXIN_COOKIES_JSON"


def local_chatbaidu_dir() -> str:
    """本机 chatbaidu 目录（排除仓库内的流水线副本 tools/chatbaidu）。"""
    d = wenxin.resolve_chatbaidu_dir()
    vendored = os.path.normcase(os.path.abspath(os.path.join(ROOT, "tools", "chatbaidu")))
    if not d or os.path.normcase(os.path.abspath(d)) == vendored:
        sys.exit(
            "未找到本机 chatbaidu 项目。请把 chatbaidu 放在仓库同级/上级目录，或设置 CHATBAIDU_DIR。"
        )
    if not os.path.isfile(os.path.join(d, "src", "export-cookies.js")):
        sys.exit(
            f"本机 chatbaidu（{d}）缺少 src/export-cookies.js，请先更新 chatbaidu 项目。"
        )
    return d


def export_cookies(chat_dir: str, output: str, check: bool = False) -> bool:
    node = shutil.which("node")
    if not node:
        sys.exit("未找到 node，请先安装 Node.js（>= 20）。")
    env = os.environ.copy()
    env.pop("BAIDU_COOKIES_FILE", None)  # 导出时始终读本机持久化登录态目录
    args = [node, os.path.join("src", "export-cookies.js"), f"--output={output}"]
    if check:
        args.append("--check")
    return subprocess.run(args, cwd=chat_dir, env=env).returncode == 0


def update_secret(cookie_file: str, repo: str = "") -> bool:
    import setup_secrets as ss  # 同目录的既有脚本：封装 gh CLI / GitHub API 写 Secret

    with open(cookie_file, "r", encoding="utf-8") as f:
        value = f.read().strip()
    if not value:
        print("Cookie 文件为空，未更新 Secret。")
        return False
    try:
        repo = repo or ss.repo_slug()
    except SystemExit as e:
        print(f"无法确定目标仓库（{e}），可用 --repo owner/repo 指定。")
        return False
    if shutil.which("gh"):
        ok, msg = ss.set_via_gh(SECRET_NAME, value, repo)
        via = "gh CLI"
    else:
        ok, msg = ss.set_via_api(SECRET_NAME, value, repo)
        via = "GitHub API"
    if ok:
        print(f"已更新 GitHub Secret {SECRET_NAME}（{repo}，方式：{via}）")
        return True
    print(f"更新 Secret 失败（{via}）：{msg}")
    return False


def main() -> int:
    parser = argparse.ArgumentParser(description="导出百度文心登录态并写入 GitHub Secret（流水线用）")
    parser.add_argument("--file", default="", help="Cookie JSON 路径（默认 chatbaidu/data/baidu-cookies.json）")
    parser.add_argument("--check", action="store_true", help="只检查本地 Cookie 文件，不重新导出")
    parser.add_argument("--no-secret", action="store_true", help="只导出到本地，不更新 GitHub Secret")
    parser.add_argument("--repo", default="", help="owner/repo（默认从 git remote 推断或 GITHUB_REPO）")
    args = parser.parse_args()

    chat_dir = local_chatbaidu_dir()
    output = os.path.abspath(args.file) if args.file else os.path.join(chat_dir, "data", "baidu-cookies.json")

    if args.check:
        if not export_cookies(chat_dir, output, check=True):
            return 1
    else:
        if not export_cookies(chat_dir, output):
            print("\n导出失败：请先在 chatbaidu 目录运行 npm run login 完成百度登录，再重试本脚本。")
            return 1

    if args.no_secret:
        print(f"完成：已导出到 {output}（未更新 GitHub Secret）。")
        return 0
    if not update_secret(output, args.repo):
        print("手动方式：GitHub 仓库 Settings → Secrets and variables → Actions → 新建/更新 Secret")
        print(f"  Name: {SECRET_NAME}    Value: 粘贴文件内容 {output}")
        return 1

    print("完成：流水线下次运行会用新的 Cookie 注入百度登录态；Cookie 过期后重新运行本脚本即可。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
