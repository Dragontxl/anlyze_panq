#!/usr/bin/env python3
"""一次性脚本：将本地 secrets.local.json 中的键值写入 GitHub Actions Secrets。

前提：
  1) 已 `gh auth login`（推荐），或
  2) 提供环境变量 GITHUB_TOKEN（需 secrets:write 权限）与 GITHUB_REPO=owner/repo
本地文件 secrets.local.json 必须存在且被 .gitignore 忽略，切勿提交。
"""
import base64
import json
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
LOCAL_FILE = os.path.join(HERE, "secrets.local.json")


def load_values():
    if not os.path.exists(LOCAL_FILE):
        sys.exit(f"缺少 {LOCAL_FILE}，请先参考 secrets.local.json.example 创建（勿提交）。")
    with open(LOCAL_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def repo_slug():
    if os.environ.get("GITHUB_REPO"):
        return os.environ["GITHUB_REPO"]
    # 尝试从 git remote 推断
    try:
        out = subprocess.check_output(
            ["git", "remote", "get-url", "origin"], stderr=subprocess.DEVNULL
        ).decode().strip()
        # git@github.com:owner/repo.git 或 https://github.com/owner/repo.git
        out = out.replace("git@github.com:", "https://github.com/").replace(".git", "")
        return out.rstrip("/").split("github.com/")[-1]
    except Exception:
        sys.exit("无法推断仓库，请设置环境变量 GITHUB_REPO=owner/repo")


def set_via_gh(name, value, repo):
    r = subprocess.run(
        ["gh", "secret", "set", name, "--body", value, "--repo", repo],
        capture_output=True, text=True,
    )
    return r.returncode == 0, r.stderr.strip()


def set_via_api(name, value, repo):
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return False, "缺少 GITHUB_TOKEN（需 secrets:write）"
    base = f"https://api.github.com/repos/{repo}/actions/secrets"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    # 1) 取 public key
    r = subprocess if False else __import__("requests")
    verify = os.environ.get("GH_INSECURE_TLS") != "1"  # 默认校验证书；本地 CA 缺失时设 GH_INSECURE_TLS=1
    pk = r.get(f"{base}/public-key", headers=headers, timeout=20, verify=verify).json()
    key_id = pk["key_id"]
    pub = base64.b64decode(pk["key"])
    # 2) libsodium sealed box 加密
    try:
        from nacl.public import PublicKey, SealedBox
    except Exception as e:  # noqa: BLE001
        return False, f"缺少 pynacl: {e}"
    sealed = SealedBox(PublicKey(pub)).encrypt(value.encode("utf-8"))
    enc = base64.b64encode(sealed).decode()
    # 3) PUT
    resp = r.put(f"{base}/{name}", headers=headers, verify=verify,
                 json={"encrypted_value": enc, "key_id": key_id}, timeout=20)
    return resp.status_code in (201, 204), resp.text[:300]


def main():
    values = load_values()
    repo = repo_slug()
    use_gh = shutil.which("gh") is not None
    print(f"目标仓库: {repo}  | 方式: {'gh CLI' if use_gh else 'GitHub API'}")
    for name, value in values.items():
        if value in (None, ""):
            print(f"跳过空值: {name}")
            continue
        if use_gh:
            ok, msg = set_via_gh(name, str(value), repo)
        else:
            ok, msg = set_via_api(name, str(value), repo)
        print(f"  [{'OK' if ok else 'FAIL'}] {name}  {'' if ok else msg}")


if __name__ == "__main__":
    main()
