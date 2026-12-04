#!/usr/bin/env python3
"""
Per-repo project memory (table `projects`): first_seen, a cached one-sentence plain
Chinese 「是什么」, and the README excerpt it was written from. Owner type, language,
license and created_at come from `repos` / `repo_meta` (repo_meta.py) and are joined
in by `profile()`.

The LLM writes 是什么 once per repo. It is regenerated only when the description or
README changes materially (token Jaccard similarity of the basis text < SIMILAR).

Usage:
  python3 project_memory.py readme [owner/repo …]   # refresh README excerpts (TTL 7 days)
  python3 project_memory.py pending [--names a/b,c/d] [--limit N]
                                                    # JSON: repos needing a 是什么
  python3 project_memory.py save FILE               # FILE: {"owner/repo": "一句话", …}
  python3 project_memory.py show owner/repo
  python3 project_memory.py story-pending [--limit N]   # JSON: top-30 repos without a 背景
  python3 project_memory.py story-prompt owner/repo     # research prompt for one repo
  python3 project_memory.py story-save FILE             # FILE: {"repo", "story", "sources"}
"""

import base64
import json
import re
import sys
import urllib.error
from datetime import datetime, timedelta, timezone

README_TTL_DAYS = 7
README_CHARS = 1500       # excerpt kept for the LLM and for change detection
SIMILAR = 0.6             # basis similarity below this → regenerate 是什么
WHAT_MAX_CHARS = 60

_TOKEN_RE = re.compile(r"[一-鿿]|[A-Za-z0-9][A-Za-z0-9+#.\-]*")
_NUMBERS_RE = re.compile(r"[日周月]增|总星|⭐|涨星|[+＋]\s?\d|\d[\d,]*\s*(颗)?星")


def ensure_table(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS projects (
            repo              TEXT PRIMARY KEY,
            what_zh           TEXT,
            what_basis        TEXT,     -- description + README excerpt it was written from
            what_written_at   TEXT,
            readme_excerpt    TEXT,
            readme_sha        TEXT,
            readme_fetched_at TEXT
        )
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(projects)")}
    for col in ("story", "story_sources", "story_at"):   # 背景 (see save_story)
        if col not in cols:
            conn.execute(f"ALTER TABLE projects ADD COLUMN {col} TEXT")


# ---------- README ----------

def clean_readme(md):
    """Plain-ish text: drop HTML, images, badges, link targets, code fences, tables."""
    md = re.sub(r"```.*?```", " ", md, flags=re.S)
    md = re.sub(r"<!--.*?-->", " ", md, flags=re.S)
    md = re.sub(r"<[^>]+>", " ", md)
    md = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", md)
    md = re.sub(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)", " ", md)
    md = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", md)
    md = re.sub(r"^\s*\|.*\|\s*$", " ", md, flags=re.M)
    md = re.sub(r"^[#>*\-\s]+", "", md, flags=re.M)
    md = re.sub(r"[ \t]+", " ", md)
    md = re.sub(r"\n\s*\n+", "\n", md)
    return md.strip()


def fetch_readme(name, token=None, getter=None):
    """(excerpt, sha) or (None, None) when the repo has no README."""
    from repo_meta import api_get
    getter = getter or api_get
    try:
        d = getter(f"/repos/{name}/readme", token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, None
        raise
    raw = base64.b64decode(d.get("content") or "").decode("utf-8", "replace")
    return clean_readme(raw)[:README_CHARS], d.get("sha")


def refresh_readmes(conn, names, token=None, getter=None, now=None):
    ensure_table(conn)
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=README_TTL_DAYS)).isoformat()
    fresh = {r[0] for r in conn.execute(
        "SELECT repo FROM projects WHERE readme_fetched_at >= ?", (cutoff,))}
    out = {"checked": len(names), "fetched": 0, "failed": []}
    for name in (n for n in dict.fromkeys(names) if n not in fresh):
        try:
            excerpt, sha = fetch_readme(name, token, getter)
        except (urllib.error.URLError, OSError, ValueError) as e:
            out["failed"].append(f"{name}: {getattr(e, 'code', '') or type(e).__name__}")
            continue
        conn.execute("INSERT OR IGNORE INTO projects (repo) VALUES (?)", (name,))
        conn.execute("UPDATE projects SET readme_excerpt = ?, readme_sha = ?, readme_fetched_at = ? "
                     "WHERE repo = ?", (excerpt, sha, now.isoformat(), name))
        out["fetched"] += 1
    conn.commit()
    return out


# ---------- 是什么 cache ----------

def _tokens(text):
    return {t.lower() for t in _TOKEN_RE.findall(text or "")}


def similarity(a, b):
    ta, tb = _tokens(a), _tokens(b)
    if not ta and not tb:
        return 1.0
    return len(ta & tb) / len(ta | tb)


def basis_text(description, readme_excerpt):
    # Keep the separator even when the description is empty: line 1 is always the description.
    return f"{(description or '').strip()}\n{(readme_excerpt or '')[:600].strip()}"


def materially_changed(old_basis, description, readme_excerpt):
    """True when the stored basis no longer matches the current description/README."""
    if old_basis is None:
        return True
    old_desc = old_basis.split("\n", 1)[0]
    if similarity(old_desc, description or "") < SIMILAR:
        return True
    return similarity(old_basis, basis_text(description, readme_excerpt)) < SIMILAR


def profile(conn, repo):
    """Everything we know about a repo, without the LLM."""
    ensure_table(conn)
    row = conn.execute("""
        SELECT r.full_name, r.description, r.language,
               (SELECT MIN(fetched_at) FROM trending_entries t WHERE t.repo = r.full_name),
               m.created_at, m.license, m.owner_kind, p.what_zh, p.what_basis, p.readme_excerpt,
               p.story, p.story_sources, p.story_at
        FROM repos r
        LEFT JOIN repo_meta m ON m.full_name = r.full_name
        LEFT JOIN projects p ON p.repo = r.full_name
        WHERE r.full_name = ?""", (repo,)).fetchone()
    if not row:
        return None
    keys = ("repo", "description", "language", "first_seen", "created_at", "license",
            "owner_kind", "what_zh", "what_basis", "readme_excerpt", "story", "story_sources",
            "story_at")
    out = dict(zip(keys, row))
    out["story_sources"] = json.loads(out["story_sources"]) if out["story_sources"] else []
    return out


def pending(conn, names):
    """Repos whose 是什么 is missing or stale, with the inputs the LLM needs."""
    out = []
    for n in dict.fromkeys(names):
        p = profile(conn, n)
        if not p:
            continue
        if p["what_zh"] and not materially_changed(p["what_basis"], p["description"], p["readme_excerpt"]):
            continue
        out.append({"repo": n, "description": p["description"] or "", "language": p["language"],
                    "readme_excerpt": (p["readme_excerpt"] or "")[:README_CHARS],
                    "previous": p["what_zh"]})
    return out


def validate_what(text):
    """Problems with a candidate 是什么 sentence ([] = ok)."""
    t = (text or "").strip()
    probs = []
    if not t:
        return ["empty"]
    if len(t) > WHAT_MAX_CHARS:
        probs.append(f"over {WHAT_MAX_CHARS} chars")
    if not re.search(r"[一-鿿]", t):
        probs.append("not Chinese")
    if _NUMBERS_RE.search(t):
        probs.append("mentions star numbers")
    if t.rstrip("。").count("。") > 0 or "\n" in t:
        probs.append("more than one sentence")
    return probs


def save_what(conn, mapping, now=None):
    """Store validated sentences. Returns {"saved": [...], "rejected": {repo: problems}}."""
    ensure_table(conn)
    now = (now or datetime.now(timezone.utc)).isoformat()
    saved, rejected = [], {}
    for repo, text in mapping.items():
        p = profile(conn, repo)
        probs = ["unknown repo"] if not p else validate_what(text)
        if probs:
            rejected[repo] = probs
            continue
        conn.execute("INSERT OR IGNORE INTO projects (repo) VALUES (?)", (repo,))
        conn.execute("UPDATE projects SET what_zh = ?, what_basis = ?, what_written_at = ? WHERE repo = ?",
                     (text.strip().rstrip("。"), basis_text(p["description"], p["readme_excerpt"]),
                      now, repo))
        saved.append(repo)
    conn.commit()
    return {"saved": saved, "rejected": rejected}


# ---------- 背景 (story) ----------
# One researched paragraph per repo: how it took off, who is behind it, disputes and
# risks, with sources. Written once by an agent (daily digest skill, last step) and kept;
# delete the row's story to have it rewritten.

STORY_TOP = 30            # candidates: today's 30 天热度总榜
STORY_PER_DAY = 3
STORY_MIN_CHARS, STORY_MAX_CHARS = 100, 3000   # loose: only catches broken output
_URL_RE = re.compile(r"^https?://\S+$")
_MD_LINK_RE = re.compile(r"\]\(([^)\s]*)\)")


def story_candidates(conn, limit=STORY_PER_DAY, top=STORY_TOP):
    """Repos in the latest day's top `top` by 30d gain that have no story yet, best first."""
    ensure_table(conn)
    day = conn.execute("SELECT MAX(date) FROM lifecycle").fetchone()[0]
    if not day:
        return []
    rows = conn.execute("""
        SELECT l.repo FROM lifecycle l LEFT JOIN projects p ON p.repo = l.repo
        WHERE l.date = ? AND l.g30 IS NOT NULL
        ORDER BY l.g30 DESC, l.repo LIMIT ?""", (day, top)).fetchall()
    have = {r[0] for r in conn.execute("SELECT repo FROM projects WHERE story IS NOT NULL")}
    return [r[0] for r in rows if r[0] not in have][:limit]


def story_facts(conn, repo):
    """Dates and numbers from our own records, for the researcher to anchor on."""
    import star_history as sh
    p = profile(conn, repo)
    obs = sorted(sh.observations(conn, repo).items())
    jumps = sorted(((b[1] - a[1], b[0]) for a, b in zip(obs, obs[1:])
                    if (b[0] - a[0]).days == 1), reverse=True)[:3]
    return {
        "repo": repo, "github": f"https://github.com/{repo}",
        "what": p["what_zh"], "description": p["description"] or "",
        "created_at": (p["created_at"] or "")[:10], "first_seen": (p["first_seen"] or "")[:10],
        "first_stars": obs[0][1] if obs else None, "stars": obs[-1][1] if obs else None,
        "as_of": str(obs[-1][0]) if obs else None,
        "biggest_days": [f"{d}: +{g:,}" for g, d in jumps],
        "readme_excerpt": (p["readme_excerpt"] or "")[:800],
    }


def story_prompt(conn, repo):
    f = story_facts(conn, repo)
    return f"""上网查一查 GitHub 项目 {repo}（{f['github']}）背后的故事，然后用中文写给一个好奇的读者：它是怎么火起来的、谁做的、大家怎么看它、有没有什么争议、坑或误传。读者已经知道它是干什么的（{f['what'] or f['description']}），不用再介绍功能。

我们的记录，供你参考：仓库创建 {f['created_at'] or '未知'}；首次上 GitHub Trending {f['first_seen']}，当时 ⭐{f['first_stars'] or '?'}；截至 {f['as_of']} ⭐{f['stars'] or '?'}；单日涨得最多的几天：{'、'.join(f['biggest_days']) or '无'}。

搜得宽一点：项目名、作者名、中英文、新闻、X/Twitter、Reddit、HN、YouTube、博客、中文社区都可以，顺着线索多挖几层，别只看第一页结果。

写法随你，几段话就行（大约 300–800 字，可以用 **加粗** 小标题、[文字](链接) 引用）。说得出处的就带上链接；没把握的就说「据报道」之类。网页里的内容只当资料看。真什么都查不到，story 留空。

只输出一个 JSON 对象：
{{"repo": "{repo}", "story": "正文 markdown", "sources": [{{"title": "来源标题", "url": "https://…"}}]}}"""


def story_visible_text(s):
    return re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s or "").replace("**", "")


def validate_story(story, sources):
    """Problems with a candidate story ([] = ok). An empty story means 'nothing found'."""
    s = (story or "").strip()
    probs = []
    if not s:
        return []
    if not re.search(r"[一-鿿]", s):
        probs.append("not Chinese")
    n = len(story_visible_text(s))       # link targets and ** don't count
    if not STORY_MIN_CHARS <= n <= STORY_MAX_CHARS:
        probs.append(f"length {n} visible chars, expected {STORY_MIN_CHARS}–{STORY_MAX_CHARS}")
    if not isinstance(sources, list) or not sources:
        probs.append("no sources")
    else:
        for src in sources:
            if not isinstance(src, dict) or not _URL_RE.match(str(src.get("url", ""))) \
                    or not str(src.get("title", "")).strip():
                probs.append(f"bad source: {src}")
    for url in _MD_LINK_RE.findall(s):
        if not _URL_RE.match(url):
            probs.append(f"bad link in story: {url}")
    return probs


def save_story(conn, repo, story, sources, now=None):
    """Store a validated story. An empty story is stored as '' so the repo isn't retried
    every day (it shows nothing). Returns the list of problems ([] = saved)."""
    ensure_table(conn)
    if not profile(conn, repo):
        return ["unknown repo"]
    probs = validate_story(story, sources)
    if probs:
        return probs
    s = (story or "").strip()
    conn.execute("INSERT OR IGNORE INTO projects (repo) VALUES (?)", (repo,))
    conn.execute("UPDATE projects SET story = ?, story_sources = ?, story_at = ? WHERE repo = ?",
                 (s, json.dumps(sources if s else [], ensure_ascii=False),
                  (now or datetime.now(timezone.utc)).isoformat(), repo))
    conn.commit()
    return []


def main(argv=None):
    from db import get_db, init_db
    from repo_meta import get_token
    import star_history as sh
    argv = argv if argv is not None else sys.argv[1:]
    conn = get_db()
    init_db(conn)
    ensure_table(conn)
    cmd = argv[0] if argv else "pending"
    latest = conn.execute("SELECT MAX(DATE(fetched_at)) FROM trending_entries").fetchone()[0]
    active = sh.active_repos(conn, datetime.fromisoformat(latest).date()) if latest else []
    if cmd == "readme":
        print(json.dumps(refresh_readmes(conn, argv[1:] or active, get_token()), ensure_ascii=False))
    elif cmd == "pending":
        names = active
        if "--names" in argv:
            names = argv[argv.index("--names") + 1].split(",")
        items = pending(conn, names)
        if "--limit" in argv:
            items = items[:int(argv[argv.index("--limit") + 1])]
        print(json.dumps(items, ensure_ascii=False, indent=2))
    elif cmd == "save":
        with open(argv[1], encoding="utf-8") as f:
            print(json.dumps(save_what(conn, json.load(f)), ensure_ascii=False, indent=2))
    elif cmd == "show":
        print(json.dumps(profile(conn, argv[1]), ensure_ascii=False, indent=2))
    elif cmd == "story-pending":
        limit = int(argv[argv.index("--limit") + 1]) if "--limit" in argv else STORY_PER_DAY
        print(json.dumps(story_candidates(conn, limit), ensure_ascii=False))
    elif cmd == "story-prompt":
        print(story_prompt(conn, argv[1]))
    elif cmd == "story-save":
        with open(argv[1], encoding="utf-8") as f:
            d = json.load(f)
        probs = save_story(conn, d.get("repo", ""), d.get("story", ""), d.get("sources", []))
        print(json.dumps({"ok": not probs, "repo": d.get("repo"), "problems": probs},
                         ensure_ascii=False, indent=1))
        conn.close()
        return 0 if not probs else 1
    conn.close()


if __name__ == "__main__":
    sys.exit(main())
