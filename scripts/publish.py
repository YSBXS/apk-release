import os
import re
import sys
import json
import time
import argparse
import subprocess
import urllib.error
import urllib.parse
import urllib.request

DL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "_dl")

UA = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}


def download(url, dest, tries=3):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    last = None
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=300) as resp:
                total = int(resp.headers.get("Content-Length", "0") or "0")
                got = 0
                with open(dest, "wb") as f:
                    while True:
                        chunk = resp.read(262144)
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                print(f"    {os.path.basename(dest)}  {got / 1048576:.1f} MB"
                      + (f" / {total / 1048576:.1f} MB" if total else ""))
            return True
        except Exception as e:
            last = e
            if attempt < tries - 1:
                time.sleep(2)
    print(f"    download failed: {last}")
    return False


def run_gh(args):
    try:
        proc = subprocess.run(["gh"] + args, capture_output=True, text=True)
    except FileNotFoundError:
        return 127, "gh: not found"
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def release_exists(tag, repo):
    code, _ = run_gh(["release", "view", tag, "--repo", repo])
    return code == 0


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


_head_tree = {}


def ensure_tag(repo, token, tag, when):
    """让 tag 指向一个「提交日期 = when」的空提交。

    GitHub 的 Release created_at 取自 tag 所指 commit 的提交日期，不是创建时间；
    tag 都指向同一个 commit 时所有 created_at 相同，发布页会退化成按 tag 名排序。
    tag 已存在则不动它。"""
    ref = f"https://api.github.com/repos/{repo}/git/ref/tags/{urllib.parse.quote(tag, safe='')}"
    try:
        api("GET", ref, token)
        return
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
    if repo not in _head_tree:
        info = api("GET", f"https://api.github.com/repos/{repo}", token)
        head = api("GET", f"https://api.github.com/repos/{repo}/commits/"
                          f"{urllib.parse.quote(info['default_branch'], safe='')}", token)
        _head_tree[repo] = head["commit"]["tree"]["sha"]
    who = {"name": "apk-release", "email": "apk-release@users.noreply.github.com", "date": when}
    commit = api("POST", f"https://api.github.com/repos/{repo}/git/commits", token,
                 json.dumps({"message": f"release {tag}", "tree": _head_tree[repo],
                             "parents": [], "author": who, "committer": who}).encode("utf-8"))
    api("POST", f"https://api.github.com/repos/{repo}/git/refs", token,
        json.dumps({"ref": f"refs/tags/{tag}", "sha": commit["sha"]}).encode("utf-8"))


def asset_dl(a):
    dl = (a.get("dl") or "").strip()
    if dl:
        return dl
    s = re.sub(r"[^0-9A-Za-z._-]", "-", a.get("name") or "")
    s = re.sub(r"-{2,}", "-", s).strip("-._")
    return s or "file"


# 上游有时在“检查完成→下载开始”之间替换资产（换版本号、删旧文件），
# 导致计划里的旧文件名 404。这里按同前缀同后缀找版本号最大的新资产顶上。
VER_RE = re.compile(r"^(.*?)(\d+(?:\.\d+)+)(.*)$")
GH_ASSET_RE = re.compile(
    r"^https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/(.+)$")


def _ver_tuple(v):
    return tuple(int(x) for x in v.split("."))


def resolve_asset(url, token):
    """解析资产 URL 所属 Release，返回同族最新资产；找不到返回 None。"""
    m = GH_ASSET_RE.match(url)
    if not m:
        return None
    owner, repo, tag, fname = m.groups()
    tm = VER_RE.match(fname)
    if not tm:
        return None
    pre, old_ver, suf = tm.groups()
    try:
        rel = api("GET", f"https://api.github.com/repos/{owner}/{repo}/releases/tags/"
                         f"{urllib.parse.quote(tag, safe='')}", token)
    except Exception:
        return None
    best = None
    for a in rel.get("assets") or []:
        am = VER_RE.match(a.get("name") or "")
        if not am:
            continue
        apre, aver, asuf = am.groups()
        if apre != pre or asuf != suf or a["name"] == fname:
            continue
        if best is None or _ver_tuple(aver) > _ver_tuple(best[0]):
            best = (aver, a)
    if not best:
        return None
    return old_ver, best[0], best[1]


def build_notes(assets):
    lines = [
        "| 发布文件名 | 上游原文件名 | 下载文件名 |",
        "| --- | --- | --- |",
    ]
    for a in assets:
        lines.append(f"| `{a.get('name') or ''}` | `{a.get('src') or ''}` | `{asset_dl(a)}` |")
    return "\n".join(lines)


def api(method, url, token, data=None, ctype="application/json", tries=4):
    """调用 GitHub API。5xx / 429 / 次级限流（403 + rate limit）和网络中断
    （连接被重置、超时）都要重试：一次失败不该让整轮发布挂掉。"""
    last = None
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "apk-release",
            "Content-Type": ctype,
        })
        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                raw = resp.read()
            return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "ignore")
            except Exception:
                pass
            limited = e.code == 403 and "rate limit" in detail.lower()
            last = f"HTTP {e.code}" + ("（限流）" if limited else "")
            if not (e.code in (429, 500, 502, 503, 504) or limited) or attempt == tries - 1:
                raise
            if limited:
                # 次级限流要求冷却，按 60/120/180 秒退避
                delay = 60 * (attempt + 1)
                print(f"    [限流] {method} 接口触发次级限流，{delay}s 后再试（第 {attempt + 2} 次）")
                time.sleep(delay)
                continue
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            last = f"{type(e).__name__}: {e}"
            if attempt == tries - 1:
                raise
        delay = min(2 * 3 ** attempt, 20)
        print(f"    [重试] {method} 接口异常（{last}），{delay}s 后第 {attempt + 2} 次")
        time.sleep(delay)


def get_release(repo, tag, token):
    try:
        return api("GET", f"https://api.github.com/repos/{repo}/releases/tags/"
                          f"{urllib.parse.quote(tag, safe='')}", token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def upload_asset(repo, token, release_id, path, name, label):
    q = urllib.parse.urlencode({"name": name, "label": label or name})
    url = f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?{q}"
    with open(path, "rb") as f:
        blob = f.read()
    return api("POST", url, token, data=blob, ctype="application/octet-stream")


def publish(item, repo, dry_run=False):
    tag = item["tag_name"]
    title = item.get("release_title") or tag
    assets = item.get("assets") or []

    if not assets:
        print("    no files in plan")
        return False

    if dry_run:
        for a in assets:
            print(f"   [dry-run] {asset_dl(a)}")
        return True

    token = os.environ.get("GH_TOKEN", "").strip()
    # 已经完整发过的 Release 直接跳过，避免状态没回写时重复下载大文件
    if token and not dry_run:
        rel = get_release(repo, tag, token)
        if rel:
            have = {a.get("name") for a in rel.get("assets", [])}
            want = {asset_dl(a) for a in assets}
            if want and want <= have:
                print("    release 已完整存在，跳过")
                return True
    local, failed = [], []
    for a in assets:
        dl = asset_dl(a)
        dest = os.path.join(DL_DIR, dl)
        print(f"   {dl}")
        ok = download(a["url"], dest)
        if not ok:
            rep = resolve_asset(a["url"], token)
            if rep:
                old_ver, new_ver, new_asset = rep
                print(f"    [重试] 上游已换包：{old_ver} -> {new_ver}"
                      f"（{new_asset['name']}）")
                a["url"] = new_asset["browser_download_url"]
                a["src"] = new_asset["name"]
                a["name"] = (a.get("name") or "").replace(old_ver, new_ver)
                a["dl"] = (a.get("dl") or "").replace(old_ver, new_ver)
                dl = asset_dl(a)
                dest = os.path.join(DL_DIR, dl)
                print(f"   {dl}")
                ok = download(a["url"], dest)
        if ok:
            local.append((a, dest))
        else:
            failed.append(dl)

    if failed:
        print(f"    {len(failed)} file(s) failed, skip release")
        return False

    os.makedirs(DL_DIR, exist_ok=True)
    notes_file = os.path.join(DL_DIR, "_notes.md")
    with open(notes_file, "w", encoding="utf-8") as f:
        f.write(build_notes(assets))

    if not release_exists(tag, repo):
        if token:
            ensure_tag(repo, token, tag, (item.get("published") or "").strip() or now_iso())
            try:
                api("POST", f"https://api.github.com/repos/{repo}/releases", token,
                    json.dumps({"tag_name": tag, "name": title, "body": build_notes(assets),
                                "make_latest": "false"}, ensure_ascii=False).encode("utf-8"))
            except urllib.error.HTTPError as e:
                # 重试时上一次其实已建成功（返回 500 但服务端已写入）：422 已完成，继续传资产
                if e.code == 422:
                    print("    release 已存在，跳过创建")
                else:
                    raise
        else:
            code, out = run_gh(["release", "create", tag, "--repo", repo,
                                "--title", title, "--notes-file", notes_file,
                                "--latest=false"])
            if code != 0:
                print(f"    create failed: {out.strip()[:500]}")
                return False

    if not token:
        code, out = run_gh(["release", "upload", tag, "--repo", repo,
                            "--clobber"] + [p for _, p in local])
        if code != 0:
            print(f"    upload failed: {out.strip()[:500]}")
            return False
    else:
        rel = get_release(repo, tag, token)
        if not rel:
            print("    release not found, assets not uploaded")
            return False
        old = {a.get("name"): a.get("id") for a in rel.get("assets", [])}
        for a, path in local:
            dl = asset_dl(a)
            if dl in old:
                api("DELETE", f"https://api.github.com/repos/{repo}/releases/assets/{old[dl]}", token)
            upload_asset(repo, token, rel["id"], path, dl, a.get("name") or dl)

    print(f"    https://github.com/{repo}/releases/tag/{urllib.parse.quote(tag)}")
    return True


def load_items(args):
    if args.plan_file:
        with open(args.plan_file, "r", encoding="utf-8") as f:
            plan = json.load(f)
        return plan if isinstance(plan, list) else [plan]
    raw = os.environ.get("PLAN_JSON", "").strip()
    if not raw or raw in ("null", "{}", "[]"):
        return []
    plan = json.loads(raw)
    return plan if isinstance(plan, list) else [plan]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan-file", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    items = load_items(args)
    if not items:
        print("no plan received")
        return 0

    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo:
        code, out = run_gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"])
        repo = out.strip() if code == 0 else ""

    ok, bad = 0, []
    for i, item in enumerate(items):
        if i:
            time.sleep(1.2)      # 相邻 Release 的创建时间错开，页面顺序才稳定
        name = item.get("release_title") or item.get("tag_name")
        print(f"[{i + 1}/{len(items)}] {name}")
        # 单个 Release 失败只跳过它自己，后面的继续发（原来一次异常会中断整轮）
        try:
            if publish(item, repo, dry_run=args.dry_run):
                ok += 1
            else:
                bad.append(name)
        except Exception as e:
            print(f"    [异常] {type(e).__name__}: {e}")
            bad.append(name)
            # 次级限流会对紧接着的请求继续返回 403，整体冷却一下再发下一个
            if isinstance(e, urllib.error.HTTPError) and e.code in (403, 429):
                print("    [限流] 冷却 90s 后继续")
                time.sleep(90)

    print(f"[done] {ok}/{len(items)}")
    if bad:
        print("[失败] " + "、".join(bad))
    return 0 if ok == len(items) else 1


if __name__ == "__main__":
    sys.exit(main())
