"""私有仓库内容的临时同步工具（只放通用逻辑，私有内容不落盘到本仓库）。

用法：
  python scripts/private_sync.py fetch --dest <临时目录>   # 拉私有仓库最新代码+状态
  python scripts/private_sync.py push  --src  <临时目录>   # 把运行后变化的状态文件回写私有仓库

需要环境变量：
  PRIVATE_REPO        私有仓库，默认 YSBXS/apk-watch
  PRIVATE_REPO_TOKEN  有该仓库 Contents 读写权限的 PAT
"""
import argparse
import base64
import io
import json
import os
import shutil
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"

# 只回写这些状态类文件，其余（脚本/工作流）一律不回写，避免误改私有仓库
PUSH_PATHS = ["data/apk_state.json", "data/xiaosa_version.txt", "data/apk_disabled.json", "README.md"]
PUSH_DIRS = ["data/version_history"]


def env(name, default=""):
    return (os.environ.get(name) or default).strip()


def repo():
    return env("PRIVATE_REPO", "YSBXS/apk-watch")


def token():
    t = env("PRIVATE_REPO_TOKEN")
    if not t:
        sys.exit("[错误] 缺少环境变量 PRIVATE_REPO_TOKEN（需要私有仓库 Contents 读写权限）")
    return t


def req(url, method="GET", data=None, raw=False):
    r = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token(),
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "private-sync",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(r, timeout=180) as resp:
            body = resp.read()
            return body if raw else (json.loads(body) if body else {})
    except urllib.error.HTTPError as e:
        print(f"  [HTTP {e.code}] {url}")
        raise


def fetch(dest):
    """下载私有仓库 main 分支的 tar 包并解到 dest（仅 runner 临时目录，不进版本库）。"""
    name = repo()
    print(f"[拉取] {name}@main -> {dest}")
    blob = req(f"{API}/repos/{name}/tarball/main", raw=True)
    raw_dir = dest + "_tar"
    if os.path.isdir(raw_dir):
        shutil.rmtree(raw_dir)
    os.makedirs(raw_dir, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
        tf.extractall(raw_dir)
    root = os.path.join(raw_dir, os.listdir(raw_dir)[0])
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    shutil.copytree(root, dest)
    shutil.rmtree(raw_dir)
    print("[拉取] 完成：" + "、".join(sorted(os.listdir(dest))))


def remote_file(path_):
    """取私有仓库里某个文件的内容与 sha；不存在返回 (None, None)。

    更新已有文件时 GitHub 的 contents 接口必须带上当前 sha，否则 422。
    """
    url = f"{API}/repos/{repo()}/contents/{urllib.parse.quote(path_)}?ref=main"
    try:
        d = req(url)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, None
        raise
    if isinstance(d, list):
        return None, None
    return base64.b64decode(d.get("content") or ""), d.get("sha")


def put_file(rel, cur, old, sha, message):
    body = {
        "message": message,
        "content": base64.b64encode(cur).decode("ascii"),
        "branch": "main",
    }
    if sha:
        body["sha"] = sha
    req(f"{API}/repos/{repo()}/contents/{urllib.parse.quote(rel)}", "PUT",
        json.dumps(body).encode("utf-8"))


def push(src):
    """把临时目录里变化的状态文件回写私有仓库（保持私有仓库仍是唯一数据源）。"""
    changed, added = [], []
    for rel in PUSH_PATHS:
        p = os.path.join(src, rel)
        if not os.path.isfile(p):
            continue
        with open(p, "rb") as f:
            cur = f.read()
        old, sha = remote_file(rel)
        if old == cur:
            continue
        put_file(rel, cur, old, sha, "chore: 更新检查状态（公开仓库运行）")
        (added if old is None else changed).append(rel)

    for d in PUSH_DIRS:
        p = os.path.join(src, d)
        if not os.path.isdir(p):
            continue
        for fn in sorted(os.listdir(p)):
            rel = f"{d}/{fn}"
            with open(os.path.join(p, fn), "rb") as f:
                cur = f.read()
            old, sha = remote_file(rel)
            if old == cur:
                continue
            put_file(rel, cur, old, sha, "chore: 新增版本快照（公开仓库运行）")
            (added if old is None else changed).append(rel)

    if changed or added:
        print(f"[回写] 更新 {len(changed)} 个、新增 {len(added)} 个文件到 {repo()}")
        for rel in changed:
            print(f"  ~ {rel}")
        for rel in added:
            print(f"  + {rel}")
    else:
        print("[回写] 状态无变化")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["fetch", "push"])
    ap.add_argument("--dest", default="")
    ap.add_argument("--src", default="")
    args = ap.parse_args()
    if args.action == "fetch":
        if not args.dest:
            sys.exit("缺少 --dest")
        fetch(args.dest)
    else:
        if not args.src:
            sys.exit("缺少 --src")
        push(args.src)
    return 0


if __name__ == "__main__":
    sys.exit(main())
