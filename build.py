#!/usr/bin/env python3
"""Turns raw.json into site/items.json with topics and an EUDI relevance rating."""
import hashlib, html, json, os, re, shutil
from posts import STATUS, answered_to, postable, quiet, reply_export
from review import reviewed_by

raw = json.load(open("raw.json"))
labelled = set(raw["labelled"])
# Reviewed ratings of open items, with the basis and the specs.json entries behind them.
reviewed = {int(n): v for n, v in json.load(open("ratings.json")).items()}
# Claude Code reviews of open PRs, from review.py.
reviews = json.load(open("reviews.json")) if os.path.exists("reviews.json") else {}
sig_members = json.load(open("sig-members.json"))
sig = {m["login"].lower() for m in sig_members["members"]}
same = dict(tuple(int(x) for x in l.split()) for l in open("same.tsv") if l.strip())
specs = {s["id"]: s for s in json.load(open("specs.json"))}


# Like eudi-dev (ADR-0010, ADR-0025), each item cites the one rule that defines it. Reviewers listed that rule first, and ARF wins over ETSI.
def cite(refs):
    if not refs:
        return []
    arf = [r for r in refs if specs[r]["doc"].startswith("ARF ")]
    return [arf[0] if specs[refs[0]]["doc"].startswith("ETSI") and arf else refs[0]]


# A short rule name such as "ARF ISSU_21" or "HAIP 1.0 §5.2".
def rule(s):
    doc = re.sub(r"^ARF 3\.0\.0 .*", "ARF", s["doc"])
    doc = re.sub(r"^ARF PID Rulebook.*", "PID Rulebook", doc)
    doc = re.sub(r"^German PID Rulebook.*", "PID-DE", doc)
    doc = re.sub(r"^CIR \(EU\) (\S+).*", r"CIR \1", doc)
    doc = re.sub(r" V\d[\d.]*$| \(editor's draft\)$", "", doc)
    ref = s["ref"].split(", ")[-1]
    ref = re.sub(r" \(.*", "", ref).replace("Section ", "§").replace("Article ", "Art. ")
    return f"{doc} {ref if len(ref) <= 32 else 'optional attributes' if doc == 'PID-DE' else ref[:30] + '…'}"

# (topic, rating, pattern) matched against the title and labels.
TOPICS = [
    ("Trust", "high", r"etsi|trust(ed)? ?list|\blote\b|\blotl\b|trust anchor|x5c|x\.?509|certificate|\bcrl\b"),
    ("Status & revocation", "high", r"status ?list|revo[ck]"),
    ("mdoc", "high", r"mdoc|mso_mdoc|18013|cbor"),
    ("Attestation", "high", r"attest|abca"),
    ("HAIP", "high", r"haip"),
    ("OID4VP", "high", r"oid4vp|openid4vp|verifiable presentation|dcql|\bverifier\b|eudi.?wallet"),
    ("Security", "high", r"cve-|replay|impersonat|vulnerab|leak|bypass|weakness|exposes|harden"),
    ("DPoP & PAR", "medium", r"dpop|\bpar\b|pushed auth"),
    ("Pre-authorized", "medium", r"pre-?auth|tx_code|transaction (code|pin)"),
    ("SD-JWT", "medium", r"sd-?jwt|disclos|key.?binding|\bvct\b"),
    ("Conformance", "medium", r"conformance|\bpass oid4vci|fapi2"),
    ("Issuance", "medium", r"metadata|nonce|proof|credential (endpoint|request|response|offer)|offer|batch|encrypt|deferred|notification|refresh|authorization.?detail|credential.?configuration|issu"),
    ("Other formats", "low", r"jwt_vc|ldp|\bld[- ]|vcdm|json-ld|linked data"),
    ("UI & docs & tests", "low", r"admin ui|admin console|account console|\bui\b|\bdocs?\b|documentation|\btests?\b|e2e|flaky|refactor|cleanup|clean up|release notes|renam|naming|polish"),
]
RANK = {"none": 0, "low": 1, "medium": 2, "high": 3, "blocker": 4}
SECURITY_LABEL = {"kind/weakness", "kind/cve"}


def size_class(n):
    return "XS" if n < 10 else "S" if n < 100 else "M" if n < 500 else "L" if n < 1000 else "XL"


raw_by_n = {i["number"]: i for i in raw["items"]}
items = []
for i in raw["items"]:
    if i["createdAt"] < "2023" and i["number"] not in labelled:
        continue
    pr = i["__typename"] == "PullRequest"
    labels = [l["name"] for l in i["labels"]["nodes"]]
    text = i["title"] + " " + " ".join(labels)
    # Many feature PRs carry a flaky-test label, so tests and docs count only when the title names them.
    topics = [(t, r) for t, r, p in TOPICS if re.search(p, i["title"] if t == "UI & docs & tests" else text, re.I)]
    if SECURITY_LABEL & set(labels) and not any(t == "Security" for t, _ in topics):
        topics.append(("Security", "high"))
    direct = i["number"] in labelled or re.search(r"oid4v|openid4v|verifiable|sd-?jwt|mdoc|credential|haip|eudi|dcql|abca|attest", i["title"], re.I)
    names = [t for t, _ in topics]
    basis, refs, why = "", [], ""
    if i["number"] in reviewed:
        v = reviewed[i["number"]]
        rating, note, basis, refs = v["rating"], v["note"], v["basis"], cite(v["specs"])
        why = v.get("why", "")
    else:
        strong = [r for t, r in topics if t != "UI & docs & tests"]
        rating = max(strong, key=RANK.get, default="low")
        if "UI & docs & tests" in names and "Security" not in names:
            rating = "low"
        if "Other formats" in names:
            rating = "low"
        if not direct and rating != "high" and "DPoP & PAR" not in names:
            rating = "none"
        note = ""
    state = "merged" if i.get("mergedAt") else i["state"].lower()
    if state == "closed" and not pr and i.get("stateReason") == "COMPLETED":
        state = "done"
    # Items rated as unrelated to EUDI stay out of the list.
    if state == "closed" or not direct or rating == "none":
        continue
    links = [r["number"] for r in (i.get("closingIssuesReferences") or i.get("closedByPullRequestsReferences") or {"nodes": []})["nodes"]]
    it = {
        "n": i["number"], "pr": pr, "title": i["title"].strip(), "url": i["url"], "state": state,
        "draft": i.get("isDraft", False), "author": (i["author"] or {}).get("login", "ghost"),
        "sig": (i["author"] or {}).get("login", "").lower() in sig,
        "created": i["createdAt"][:10], "updated": i["updatedAt"][:10], "closed": (i["closedAt"] or "")[:10],
        "parent": (i.get("parent") or {}).get("number"), "parentTitle": (i.get("parent") or {}).get("title", ""),
        "subs": [i["subIssuesSummary"]["completed"], i["subIssuesSummary"]["total"]] if (i.get("subIssuesSummary") or {}).get("total") else None,
        "assignees": [a["login"] for a in i["assignees"]["nodes"]], "labels": [l for l in labels if not l.startswith(("team/", "status/"))], "comments": i["comments"]["totalCount"],
        "reactions": i["reactions"]["totalCount"], "milestone": (i["milestone"] or {}).get("title", ""),
        "topics": names or ["General"], "rating": rating, "note": note, "why": why, "basis": basis, "specs": refs, "direct": bool(direct), "links": links,
    }
    if pr:
        it.update(add=i["additions"], del_=i["deletions"], files=i["changedFiles"], review=i.get("reviewDecision") or "")
        it["size"] = size_class(it["add"] + it["del_"])
        author = it["author"]
        it["reviews"] = reviewed_by((i.get("latestReviews") or {"nodes": []})["nodes"], author,
                                    (i.get("latestOpinionatedReviews") or {"nodes": []})["nodes"],
                                    (i.get("lastReviews") or {"nodes": []})["nodes"])
        reviewers = {r[0] for r in it["reviews"]}
        # CODEOWNERS requests teams on every PR, so only requested people say something.
        it["reviews"] += [[x, "requested"] for x in i.get("requested", []) if x not in reviewers and not x.startswith("team:")]
        rv = reviews.get(str(i["number"]))
        if rv and state == "open":
            count = lambda sev: sum(f["severity"] == sev for f in rv["findings"])
            level = "major" if count("major") else "minor" if count("minor") else "clean"
            it["ai"] = {"level": level, "headline": rv.get("headline") or re.split(r"(?<=\.) ", rv["summary"])[0][:140],
                        "major": count("major"), "minor": count("minor"), "followup": count("followup"), "stale": rv["sha"] != i.get("headRefOid")}
    items.append(it)

# PRs often name their issue without a closing keyword, which GitHub doesn't link.
# Only the title and phrases like "Part of #N" count, since bodies also mention related issues.
ISSUE_REF = r"(?:#|https://github\.com/keycloak/keycloak/issues/)(\d{4,6})\b"
LINK_PHRASE = re.compile(r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|part of|implements|addresses|issue|for)\s*:?\s*" + ISSUE_REF, re.I)
by_n = {it["n"]: it for it in items}
for it in items:
    if not it["pr"]:
        continue
    body = raw_by_n[it["n"]]["body"] or ""
    refs = [int(n) for n in re.findall(ISSUE_REF, it["title"])] + [int(m.group(1)) for m in LINK_PHRASE.finditer(body)]
    for n in refs:
        issue = by_n.get(n)
        if issue and not issue["pr"]:
            if n not in it["links"]:
                it["links"].append(n)
            if it["n"] not in issue["links"]:
                issue["links"].append(it["n"])

# Duplicates fold into the issue that carries the work.
for dup, target in same.items():
    if dup in by_n and target in by_n:
        t = by_n[target]
        t["same"] = t.get("same", []) + [dup]
        t["links"] += [n for n in by_n[dup]["links"] if n not in t["links"]]
items = [it for it in items if it["n"] not in same or same[it["n"]] not in by_n]

def findings_label(rv):
    major, minor, follow = (sum(f["severity"] == s for f in rv["findings"]) for s in ("major", "minor", "followup"))
    parts = [major and f"{major} must fix", minor and f"{minor} should fix", follow and f"{follow} {'follow-up' if follow == 1 else 'follow-ups'}"]
    verdict = "Merge as is" if not (major or minor) else "Fix first"
    return " · ".join([verdict] + [", ".join(x for x in parts if x)] * any(parts))


def level(rv):
    sev = {f["severity"] for f in rv["findings"]}
    return "major" if "major" in sev else "minor" if "minor" in sev else "clean"


SEVERITY = {"major": "Must fix", "minor": "Should fix", "followup": "Follow-up", "nit": "Nit"}
MODEL_NAME = {"claude-opus-5-5": "Claude Opus 5.5", "claude-fable-5-2": "Claude Fable 5.2"}
REVIEW_STATE = {"major": "requested changes", "minor": "commented", "clean": "approved these changes"}


def text(s):
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", html.escape(s))


def diff_table(rows):
    out = []
    for kind, old, new, line in rows:
        if kind == "@":
            out.append(f'<tr class="d-hunk"><td colspan="3">{html.escape(line)}</td></tr>')
        else:
            cls = {"+": "d-add", "-": "d-del"}.get(kind, "")
            out.append(f'<tr class="{cls}"><td class="ln">{old or ""}</td><td class="ln">{new or ""}</td>'
                       f'<td class="code"><span class="mark">{kind if kind != " " else ""}</span>{html.escape(line)}</td></tr>')
    return f'<table class="diff">{"".join(out)}</table>' if out else ""


def in_diff(f):
    """GitHub takes inline comments only on lines of the PR diff."""
    last = f.get("context") or [[None, None, None]]
    kind, old, new = last[-1][:3]
    return new == f["line"] and (kind == "+" or (kind == " " and old is not None))


def sorted_findings(rv):
    order = {s: k for k, s in enumerate(SEVERITY)}
    return sorted(rv["findings"], key=lambda f: (order[f["severity"]], f["file"], f["line"] or 0))


def markdown(f):
    parts = [f'**{SEVERITY[f["severity"]]}** · {f["title"]}']
    # Each label is its own paragraph, so a text that starts with a code block, a list or a quote stays one.
    parts += [f'**Impact:**\n\n{f["impact"]}'] * bool(f.get("impact"))
    parts += [f["detail"]] * bool(f["detail"])
    parts += [f'**Suggested fix:**\n\n{f["fix"]}'] * bool(f["fix"])
    return "\n\n".join(parts)


def written_by(rv):
    """Which models wrote and checked the review, such as "Claude Opus 5.5 at high effort. Claude Fable 5.2 at high effort checked it"."""
    name = lambda m, e: f'{MODEL_NAME.get(m, m)} at {f"{e} effort" if e else "default effort"}'
    check = rv.get("check")
    return name(rv["model"], rv["effort"]) + (f'. {name(check["model"], check["effort"])} checked it' if check else "")


def disclaimer_by(rv):
    """The models in the disclaimer of each post, such as "Claude Opus 5.5, checked by Claude Fable 5.2"."""
    check = rv.get("check")
    return MODEL_NAME.get(rv["model"], rv["model"]) + (f', checked by {MODEL_NAME.get(check["model"], check["model"])}' if check else "")


def review_export(rv):
    """What the post service turns into a GitHub review and replies. The page sends only the ids it picked."""
    lv = level(rv)
    intro = [f"### AI review by Claude Code: {findings_label(rv)}", quiet(rv["summary"])] + [f'**For EUDI:**\n\n{quiet(rv["eudi"])}'] * bool(rv["eudi"])
    # The disclaimer at the end of each post names the models.
    intro.append(f'<sub>Claude Code wrote this review of {rv["sha"][:7]}. It read the code without building or running it.</sub>')
    seen = rv.get("discussed", "")
    out = {"sha": rv["sha"], "level": lv, "intro": "\n\n".join(intro), "by": disclaimer_by(rv),
            "answers": [reply_export(d, seen) for d in rv.get("discussion", []) if postable(d, seen)],
            "findings": [{"id": k, "severity": f["severity"], "path": f["file"], "line": f["line"], "inDiff": bool(f["file"]) and in_diff(f),
                          "body": quiet(markdown(f))} for k, f in enumerate(sorted_findings(rv))]}
    # Findings are picked by position. The page sends the version it shows, so picks from an older review of the same commit don't fit a newer one.
    out["version"] = hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()[:16]
    # The findings the page picks by default. autopost.py posts these for people who request the bot's review.
    # They follow from the severities, so they stay out of the version, which the links of earlier posts carry.
    out["picks"] = [f["id"] for f in out["findings"] if f["severity"] in POST_DEFAULT]
    return out


POST_DEFAULT = {"major", "minor", "followup"}
GITHUB_MARK = '<svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path fill="currentColor" d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/></svg>'
REPO_URL = "https://github.com/dominikschlosser/oid4vc-sig-tracker"


def site_bar():
    """The slim site header of the review pages. account.js fills the account, like on the main page."""
    return f'''<div class="site-bar"><div class="wrap narrow-wrap site-bar-in">
<a class="site-brand" href="../"><img src="../logo.svg" alt="" width="28" height="28">Keycloak OpenID4VC Tracker</a>
<a class="site-repo" href="{REPO_URL}">{GITHUB_MARK}<span>View it on GitHub</span></a>
<div class="account" id="account" data-root="../" hidden>
<span class="account-why" id="signin-why" hidden>Sign in to post this review</span>
<a class="signin" id="signin" href="#" hidden>{GITHUB_MARK} Sign in</a>
<details class="me" id="me-menu" hidden>
<summary><img class="me-avatar" id="me-avatar" alt="" width="24" height="24"><span id="me-login"></span></summary>
<div class="me-pop"><a href="../#who=involved">Involving me</a><a href="../#who=requested">Waiting for my review</a><a href="../#who=opened">Opened by me</a><hr><button type="button" id="signout">Sign out</button></div>
</details>
</div>
</div></div>'''


def post_panel(it, rv, version):
    counts = {s: sum(f["severity"] == s for f in rv["findings"]) for s in SEVERITY}
    boxes = "".join(f'<label><input type="checkbox" data-sev="{s}"{" checked" if s in POST_DEFAULT else ""}> {SEVERITY[s]} <span class="muted">{n}</span></label>'
                    for s, n in counts.items() if n)
    # Answers are never picked by default, since they reply to people. This box picks or unpicks all of them.
    seen = rv.get("discussed", "")
    n = sum(postable(d, seen) for d in rv.get("discussion", []))
    if n:
        boxes += f'<label><input type="checkbox" id="post-answers"> All answers <span class="muted" id="post-answers-n">{n}</span></label>'
    return f'''<section class="post" id="post" data-pr="{it["n"]}" data-version="{version}" hidden>
<div class="post-head"><b>Post to GitHub</b></div>
<p class="muted">Posts the summary and the picked comments as a review on <a href="{it["url"]}">#{it["n"]}</a>. Each picked answer goes into its review thread, or into a new comment that links the original.<span id="post-own"> You post in your own name.</span></p>
{f'<div class="post-sev">{boxes}</div>' if boxes else ""}
<div class="post-as" id="post-as" hidden><p class="post-as-bot">Posts as <strong id="post-as-bot"></strong>, the tracker's bot account. Each post names you as the person who asked for it.</p>
<label class="post-as-own"><input type="checkbox" id="post-as-own"> Post in my own name, <span id="post-as-me"></span>, instead</label>
<p class="post-as-help">If the Keycloak organization hasn't approved the tracker's OAuth App, GitHub refuses posts in your own name.</p></div>
<div class="post-actions"><a class="btn btn-gh" id="post-login" href="#" hidden><svg viewBox="0 0 16 16" width="16" height="16" aria-hidden="true"><path fill="currentColor" d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0016 8c0-4.42-3.58-8-8-8z"/></svg>Sign in with GitHub to post</a><button class="btn" id="post-preview" type="button" hidden></button></div>
<div class="preview" id="preview" hidden><div class="preview-head">Preview of what GitHub will show</div><div id="preview-parts"></div>
<div class="post-confirm"><button class="btn" id="post-send" type="button"></button><button class="btn btn-secondary" id="post-cancel" type="button">Change the selection</button></div></div>
<p class="post-msg" id="post-msg" role="status"></p>
</section>'''


def finding_anchor(version, k):
    """The anchor of a finding on the review page. Inline comments on GitHub link it, so it holds the version of
    the review: once a newer review replaced it, the link opens the top of the page instead of another finding."""
    return f"c-{version}-{k}"


def comment(f, k, anchor):
    fix = f'<div class="suggest"><div class="suggest-head">Suggested fix</div><p>{text(f["fix"])}</p></div>' if f["fix"] else ""
    pick = f'<label class="pick" hidden><input type="checkbox" data-id="{k}" data-sev="{f["severity"]}"{" checked" if f["severity"] in POST_DEFAULT else ""}> Post</label>'
    return f'''<div class="cmt" id="{anchor}"><div class="cmt-head"><span class="avatar">C</span><b>Claude</b><span class="sev sev-{f["severity"]}">{SEVERITY[f["severity"]]}</span>{pick}</div>
<div class="cmt-body"><p class="cmt-title">{text(f["title"])}</p>{f'<p class="impact"><b>Impact</b> {text(f["impact"])}</p>' if f.get("impact") else ""}<p>{text(f["detail"])}</p>{fix}</div></div>'''


def answer(d, seen):
    where = f'<a href="{html.escape(d["url"])}">{html.escape(answered_to(d))}</a> · {d["date"]}'
    # Answers reply to people, so the page never picks one for a post by default.
    pick = f'<label class="pick" hidden><input type="checkbox" data-answer="{d["ref"]}"> Post</label>' if postable(d, seen) else ""
    return f'''<div class="cmt" id="answer-{d["ref"]}"><div class="cmt-head"><span class="st st-{d["status"]}">{STATUS[d["status"]]}</span><span class="muted">{where}</span>{pick}</div>
<div class="cmt-body"><p class="point">{text(d["point"])}</p><p>{text(d["answer"])}</p></div></div>'''


def answers_section(rv):
    ds = rv.get("discussion", [])
    if not ds:
        return ""
    return (f'<section class="file" id="answers"><div class="file-head"><span>Answers to earlier comments</span><span class="muted">{len(ds)} '
            f'{"answer" if len(ds) == 1 else "answers"}</span></div>{"".join(answer(d, rv.get("discussed", "")) for d in ds)}</section>')


def check_note(rv):
    """What the checking model changed in the draft."""
    check = rv.get("check")
    if not check:
        return ""
    name = MODEL_NAME.get(check["model"], check["model"])
    if not check["changes"]:
        return f'<p class="check muted">{name} checked this review and kept it as it was.</p>'
    items = "".join(f"<li>{text(c)}</li>" for c in check["changes"])
    return f'<details class="check"><summary>{name} checked this review and made {len(check["changes"])} {"change" if len(check["changes"]) == 1 else "changes"}</summary><ul>{items}</ul></details>'


def review_page(it, rv, head):
    sha, lv = rv["sha"], level(rv)
    findings = sorted_findings(rv)
    version = review_export(rv)["version"]
    files = {}
    for k, f in enumerate(findings):
        files.setdefault(f["file"] or "", []).append((k, f))
    toc, blocks = [], []
    for path, fs in files.items():
        fs.sort(key=lambda x: x[1]["line"] or 0)
        url = f"https://github.com/keycloak/keycloak/blob/{sha}/{html.escape(path)}"
        sevs = "".join(f'<span class="dot sev-{f["severity"]}" title="{SEVERITY[f["severity"]]}"></span>' for _, f in fs)
        name = html.escape(path.rsplit("/", 1)[-1]) if path else "General"
        toc.append(f'<li><a href="#{finding_anchor(version, fs[0][0])}">{sevs}<span class="toc-name">{name}</span></a><span class="toc-dir">{html.escape(path.rsplit("/", 1)[0]) if "/" in path else ""}</span></li>')
        body = "".join((diff_table(f.get("context", [])) + comment(f, k, finding_anchor(version, k))) for k, f in fs)
        head_bar = f'<a href="{url}">{html.escape(path)}</a>' if path else "General"
        blocks.append(f'<section class="file"><div class="file-head">{head_bar}<span class="muted">{len(fs)} {"comment" if len(fs) == 1 else "comments"}</span></div>{body}</section>')
    stale = "" if sha == head else '<p class="stale">The PR has new commits since this review. The next daily run reviews them.</p>'
    good = "".join(f"<li>{text(g)}</li>" for g in rv["good"])
    return f'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Review of #{it["n"]}</title>
<link rel="icon" href="../logo.svg" type="image/svg+xml">
<link rel="stylesheet" href="../style.css">
<script src="../version.js" defer></script>
<script src="../account.js" defer></script>
<script src="../review.js" defer></script>
</head>
<body class="review-page">
{site_bar()}
<header class="top pr-top"><div class="wrap narrow-wrap">
<h1>{html.escape(it["title"])} <a class="pr-n" href="{it["url"]}">#{it["n"]}</a></h1>
<p class="sub"><span class="badge s-open">Open</span> {html.escape(it["author"])} wants to merge <code>{it["add"]:,}</code> added and <code>{it["del_"]:,}</code> deleted lines in {it["files"]} files</p>
</div></header>
<main class="wrap narrow-wrap">
{stale}
<section class="rv-box rv-{lv}">
<div class="rv-head"><span class="avatar">C</span><b>Claude</b> {REVIEW_STATE[lv]} on <a href="https://github.com/keycloak/keycloak/pull/{it["n"]}/commits/{sha}"><code>{sha[:7]}</code></a> · {rv["date"]} · {MODEL_NAME.get(rv["model"], rv["model"])}{f" · checked by {MODEL_NAME.get(rv['check']['model'], rv['check']['model'])}" if rv.get("check") else ""}<span class="rv-count">{findings_label(rv)}</span></div>
<div class="rv-body"><p>{text(rv["summary"])}</p>{f'<p><b>For EUDI</b> {text(rv["eudi"])}</p>' if rv["eudi"] else ""}{f'<p class="good-head">Done well</p><ul class="good">{good}</ul>' if good else ""}{check_note(rv)}</div>
</section>
{post_panel(it, rv, version) if sha == head else ""}
{answers_section(rv)}
{f'<nav class="toc"><div class="toc-head">Files with comments</div><ul>{"".join(toc)}</ul></nav>' if toc else ""}
{"".join(blocks)}
</main>
<footer class="wrap narrow-wrap foot">Claude Code wrote this review with {written_by(rv)}. It read the code but did not build or run it, so treat each comment as a lead to check. This is not a review by the Keycloak team.</footer>
</body>
</html>
'''


shutil.rmtree("site/reviews", ignore_errors=True)
os.makedirs("site/reviews")
for it in items:
    if "ai" in it:
        rv = reviews[str(it["n"])]
        open(f"site/reviews/{it['n']}.html", "w").write(review_page(it, rv, raw_by_n[it["n"]].get("headRefOid")))
        json.dump(review_export(rv), open(f"site/reviews/{it['n']}.json", "w"), indent=1)

gaps = json.load(open("gaps.json"))
for g in gaps:
    g["specs"] = cite(g["specs"])
used = sorted({r for it in items for r in it["specs"]} | {r for g in gaps for r in g["specs"]})
json.dump({"fetched": raw["fetched"], "items": items, "specs": {r: {"rule": rule(specs[r]), **{k: specs[r][k] for k in ("doc", "ref", "url", "text")}} for r in used},
           "docs": json.load(open("spec-docs.json")), "gaps": gaps, "sig": sig_members}, open("site/items.json", "w"), separators=(",", ":"))
# Open work without a hand rating, for rate.py. Epics and PRs attached to an open issue take no rating of their own.
parents = {it["parent"] for it in items if it["parent"]}
attached = {n for it in items if not it["pr"] and it["state"] == "open" for n in it["links"]}
unrated = [it for it in items if it["state"] == "open" and not it["basis"] and it["n"] not in parents and not (it["pr"] and it["n"] in attached)]
json.dump([{"n": it["n"], "kind": "PR" if it["pr"] else "issue", "title": it["title"], "labels": it["labels"],
            "body": (raw_by_n[it["n"]]["body"] or "")[:1500], "epic": it["parentTitle"] or None} for it in unrated], open("unrated.json", "w"), indent=1)
from collections import Counter
print(len(items), Counter(i["rating"] for i in items), Counter(i["state"] for i in items))
