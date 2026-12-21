#!/usr/bin/env python3
"""Безпечно обнуляє технічну GitHub staging-гілку одним orphan-комітом.

Захист:
- дозволені лише точні назви технічних гілок;
- main ніколи не чіпається;
- якщо workflow Publish Furniture Content зараз виконується, reset заборонено;
- останній коміт гілки має бути старший за 2 години;
- плановий запуск обнуляє лише гілку, де дерево складається тільки зі staging-шляхів;
- ручний запуск із підтвердженням RESET може обнулити технічну гілку і з повним
  деревом репозиторію, бо Alex дозволив чистити технічні гілки.
"""

import os
import sys
from datetime import datetime, timedelta, timezone

import requests

ALLOWED_BRANCHES = {"tmp-story-assets", "tmp-post-assets"}
STAGING_PREFIXES = (".staging_stories/", ".staging_posts/")


def api(method, repo, path, headers, **kwargs):
    res = requests.request(
        method, f"https://api.github.com/repos/{repo}/{path}",
        headers=headers, timeout=60, **kwargs)
    if res.status_code == 404:
        return None
    if res.status_code not in (200, 201, 204):
        raise RuntimeError(f"GitHub API {method} {path}: {res.status_code} {res.text[:300]}")
    return res.json() if res.content else {}


def main():
    token = os.environ.get("GITHUB_TOKEN")
    repo = os.environ.get("GITHUB_REPOSITORY")
    branch = os.environ.get("STAGING_BRANCH", "tmp-story-assets")
    confirm = os.environ.get("RESET_CONFIRM", "")
    event = os.environ.get("GITHUB_EVENT_NAME", "")
    if not token or not repo:
        print("❌ Немає GITHUB_TOKEN/GITHUB_REPOSITORY")
        sys.exit(1)
    if branch not in ALLOWED_BRANCHES:
        print(f"❌ Гілка {branch!r} не входить до allowlist технічних staging-гілок")
        sys.exit(1)

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    runs = api("GET", repo, "actions/workflows/mebli_poster.yml/runs?status=in_progress&per_page=1",
               headers) or {}
    if runs.get("total_count"):
        print("❌ Publish Furniture Content зараз виконується; staging не чіпаємо")
        sys.exit(1)

    ref = api("GET", repo, f"git/ref/heads/{branch}", headers)
    if not ref:
        print(f"ℹ️ Технічної гілки {branch} ще немає; нічого чистити")
        return
    head_sha = ref["object"]["sha"]
    commit = api("GET", repo, f"git/commits/{head_sha}", headers)
    commit_date = datetime.fromisoformat(
        commit["committer"]["date"].replace("Z", "+00:00"))
    if datetime.now(timezone.utc) - commit_date < timedelta(hours=2):
        print("❌ Останній staging-коміт молодший за 2 години; reset відкладено")
        sys.exit(1)

    tree = api("GET", repo, f"git/trees/{commit['tree']['sha']}?recursive=1", headers) or {}
    paths = [x["path"] for x in tree.get("tree", []) if x.get("type") == "blob"]
    staging_only = all(path.startswith(STAGING_PREFIXES) for path in paths)
    manual_confirmed = event == "workflow_dispatch" and confirm == "RESET"
    if not staging_only and not manual_confirmed:
        print("❌ У технічній гілці є не-staging файли. Плановий reset скасовано; "
              "для ручного очищення потрібне підтвердження RESET.")
        sys.exit(1)

    empty_tree = api("POST", repo, "git/trees", headers, json={"tree": []})
    orphan = api("POST", repo, "git/commits", headers, json={
        "message": f"chore(staging): reset {branch}",
        "tree": empty_tree["sha"],
        "parents": [],
    })
    api("PATCH", repo, f"git/refs/heads/{branch}", headers,
        json={"sha": orphan["sha"], "force": True})
    print(f"✅ Технічну гілку {branch} обнулено orphan-комітом {orphan['sha']}")


if __name__ == "__main__":
    main()
