#!/usr/bin/env python3
"""Posts the tracker's review through the bot account on each open PR that requests the bot's review.

update.sh runs it after the deploy, so the post service has the review that this run wrote. The service
posts the findings that the review page picks by default and no answers, and names the person who requested
the review. GitHub drops the request once the bot has reviewed, so each request leads to one post. A request
stays while the review is of an older commit, and the next run posts once review.py has caught up.

    python3 autopost.py            # every PR that requests the bot
    python3 autopost.py --dry-run  # only say what it would post
"""
import json, os, subprocess, sys, urllib.error, urllib.request

from fetch import REPO
from review import BOT, gh

PUBLIC_URL = os.environ.get("PUBLIC_URL", "https://oid4vc-sig.eudi-test.dev")
# The shared secret of the post service, also in its api.env as AUTO_POST_TOKEN. The Keychain holds it as the
# brain secret oid4vc-sig-auto-post-token. The launchd job reads it with security, since brain isn't on its PATH.
SECRET = "oid4vc-sig-auto-post-token"


def token():
    if os.environ.get("AUTO_POST_TOKEN"):
        return os.environ["AUTO_POST_TOKEN"]
    return subprocess.run(["/usr/bin/security", "find-generic-password", "-a", SECRET, "-s", "external-brain", "-w"],
                          check=True, capture_output=True, text=True).stdout.strip()


def requester(n):
    """The login of the person who last requested the bot's review on PR n, or None."""
    events = gh("api", f"repos/{REPO}/issues/{n}/timeline?per_page=100", "--paginate", "--slurp")
    asks = [e for page in events for e in page
            if e.get("event") == "review_requested" and (e.get("requested_reviewer") or {}).get("login") == BOT]
    return asks[-1]["actor"]["login"] if asks else None


def post(n, version, asker, secret):
    req = urllib.request.Request(f"{PUBLIC_URL}/api/auto/{n}", method="POST",
                                 data=json.dumps({"version": version, "asker": asker}).encode(),
                                 headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            return res.status, json.load(res)
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except ValueError:
            return e.code, {"error": e.reason}


def main():
    dry = "--dry-run" in sys.argv[1:]
    raw = json.load(open("raw.json"))["items"]
    asked = [i for i in raw if i["__typename"] == "PullRequest" and i["state"] == "OPEN" and BOT in i.get("requested", [])]
    secret = None
    for pr in asked:
        n = pr["number"]
        path = f"site/reviews/{n}.json"
        if not os.path.exists(path):
            print(f"#{n} requests {BOT}, but the tracker has no review page for it")
            continue
        e = json.load(open(path))
        if e["sha"] != pr["headRefOid"]:
            print(f"#{n} requests {BOT}, and waits for a review of {pr['headRefOid'][:7]}")
            continue
        # The bot reviews each commit once, so a draft whose check failed would keep the checked review off GitHub.
        if ", checked by " not in e["by"]:
            print(f"#{n} requests {BOT}, and waits for the check of its review")
            continue
        asker = requester(n)
        if not asker:
            print(f"#{n} requests {BOT}, but GitHub doesn't say who asked")
            continue
        if dry:
            print(f"#{n} would post findings {e.get('picks', [])} of {e['sha'][:7]} for {asker}")
            continue
        secret = secret or token()
        code, out = post(n, e["version"], asker, secret)
        if code == 200:
            print(f"#{n} posted for {asker}: {out.get('url') or 'replies only'}")
        else:
            print(f"#{n} not posted for {asker} ({code}): {out.get('error')}")


if __name__ == "__main__":
    main()
