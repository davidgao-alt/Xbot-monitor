import fcntl
import hashlib
import json
import os
import re
import sys
import time
import requests

from datetime import datetime, timedelta, timezone


# =========================================================
# CONFIG
# =========================================================

BASE_DIR = "/root/tronbot"
ENV_FILE = os.path.join(BASE_DIR, ".env")


def load_env(path=ENV_FILE):
    env = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


ENV = load_env()

SOCIALDATA_API_KEY = ENV["SOCIALDATA_API_KEY"]
TG_BOT_TOKEN = ENV["TG_BOT_TOKEN"]
TG_CHAT_ID = ENV["TG_CHAT_ID"]

# Failure alerts go here (defaults to the push group)
ALERT_CHAT_ID = ENV.get("ALERT_CHAT_ID") or TG_CHAT_ID

# Optional healthchecks.io ping URL; empty = disabled
HEALTHCHECK_URL = ENV.get("HEALTHCHECK_URL", "")

ACCOUNTS_FILE = os.path.join(BASE_DIR, "accounts.json")
SEEN_FILE = os.path.join(BASE_DIR, "seen_ids.json")
STATE_FILE = os.path.join(BASE_DIR, "state.json")
USER_IDS_FILE = os.path.join(BASE_DIR, "user_ids.json")

# Cron runs every 24h; 1h overlap covers start-time jitter.
# Overlap cannot cause repeat pushes because of seen_ids.
LOOKBACK_HOURS = 25
MAX_TWEETS_PER_ACCOUNT = 10

# Keep seen ids for this many days (lookback is only 25h)
SEEN_RETENTION_DAYS = 30

# Alert if more than this fraction of accounts failed to fetch.
# A run counts as successful (for catch-up / --retry) below this.
FAILED_ACCOUNTS_ALERT_RATIO = 0.2

# Where posts come from:
#   "search":   /twitter/search from:<account> since_time:... (default;
#               returns only posts inside the window, so it is cheaper)
#   "timeline": /twitter/user/<id>/tweets-and-replies (~20 posts per
#               account; used when search fails, as on 2026-12-20)
# The other one is used as fallback.
PRIMARY_SOURCE = "search"

# After this many accounts in a row fail on the primary source,
# switch the rest of the run to the other source
PRIMARY_FAILS_BEFORE_SWITCH = 3

# Catch-up: if the last successful run is older than the normal
# window, look back to it (+1h), but never more than this
MAX_LOOKBACK_HOURS = 72

# --retry runs (extra cron entries) do nothing if a successful
# run happened within this many hours
RETRY_SKIP_IF_SUCCESS_WITHIN_HOURS = 20


SOCIALDATA_REQUEST_DELAY = 0.7

TG_SEND_DELAY = 1.5

# Plain words also match their #hashtag / $cashtag forms
# (the match only requires no letter/digit/_ right before or after),
# so "tron" already covers "#tron" and "$tron".
KEYWORDS = [
    "tron",
    "trx",
    "trc20",
    "justinsuntron",
    "justin sun",
    "yuchen sun",
    "孙宇晨",
    "usdt",
    "@trondao",
    "@justinsuntron",
    "t3 fcu"
]


SOCIALDATA_HEADERS = {
    "Authorization": f"Bearer {SOCIALDATA_API_KEY}",
    "Accept": "application/json"
}


session = requests.Session()


# =========================================================
# KEYWORD FILTER
# =========================================================

def keyword_hit(text: str) -> bool:
    text_lower = text.lower()

    for k in KEYWORDS:
        k_lower = k.lower()

        # @mention, or Chinese (no word boundaries) -> substring match
        if k_lower.startswith("@") or not k_lower.isascii():
            if k_lower in text_lower:
                return True

        # Normal words / $ticker / #hashtag
        else:
            pattern = (
                r"(?<![a-zA-Z0-9_])"
                + re.escape(k_lower)
                + r"(?![a-zA-Z0-9_])"
            )

            if re.search(pattern, text_lower):
                return True

    return False


# =========================================================
# TEXT DEDUPE
# =========================================================

def text_key(text: str) -> str:
    """
    Key for "same content" de-duplication: t.co links removed,
    whitespace collapsed, case ignored. Stored in seen_ids
    next to post IDs, with a "text:" prefix.
    """
    t = re.sub(r"https?://t\.co/\S+", "", text)
    t = " ".join(t.split()).lower()
    return "text:" + hashlib.sha1(t.encode("utf-8")).hexdigest()


# =========================================================
# DATETIME
# =========================================================

def parse_datetime(value):
    if not value:
        return None

    try:
        return datetime.fromisoformat(
            value.replace("Z", "+00:00")
        )
    except Exception:
        return None


# =========================================================
# SEEN IDS
# =========================================================

def load_seen():
    """
    Returns {dedupe_id: first_seen_unix_ts}.

    Old format (plain list of ids) is migrated with
    first_seen = now, so nothing is pruned early.
    """
    if not os.path.exists(SEEN_FILE):
        return {}

    try:
        with open(SEEN_FILE, "r") as f:
            data = json.load(f)

        if isinstance(data, dict):
            return {str(k): int(v) for k, v in data.items()}

        now_ts = int(time.time())
        return {str(x): now_ts for x in data}

    except Exception as e:
        # Do not silently start from empty: that would re-push everything
        raise RuntimeError(f"seen file unreadable: {e}")


def prune_seen(seen):
    cutoff_ts = int(time.time()) - SEEN_RETENTION_DAYS * 86400
    before = len(seen)

    for k in [k for k, v in seen.items() if v < cutoff_ts]:
        del seen[k]

    removed = before - len(seen)
    if removed:
        print(f"[SEEN] Pruned {removed} id(s) older than {SEEN_RETENTION_DAYS}d")


def save_seen(seen):
    # Atomic write to reduce risk of corrupted JSON
    temp_file = SEEN_FILE + ".tmp"

    with open(temp_file, "w") as f:
        json.dump(seen, f, sort_keys=True)

    os.replace(temp_file, SEEN_FILE)


# =========================================================
# SOCIALDATA
# =========================================================

class InsufficientBalance(Exception):
    pass


SD_BASE = "https://api.socialdata.tools"


def sd_get(path, params, label):
    """
    GET a SocialData endpoint with retries.

    Returns the parsed JSON on success, None on failure.
    Raises InsufficientBalance on HTTP 402.
    """

    for attempt in range(3):

        try:
            r = session.get(
                SD_BASE + path,
                headers=SOCIALDATA_HEADERS,
                params=params,
                timeout=30
            )

            if r.status_code == 200:
                return r.json()

            # Balance insufficient -> abort the whole run
            if r.status_code == 402:
                print("[SD ERROR] Insufficient SocialData balance")
                raise InsufficientBalance(r.text[:300])

            # Rate limited
            if r.status_code == 429:
                wait = 5 * (attempt + 1)
                print(f"[SD 429] {label} waiting {wait}s")
                time.sleep(wait)
                continue

            # Temporary server errors
            if r.status_code in (500, 502, 503, 504):
                wait = 3 * (attempt + 1)
                print(f"[SD {r.status_code}] {label} retry in {wait}s")
                time.sleep(wait)
                continue

            print(
                f"[SD ERROR] {label} "
                f"status={r.status_code} "
                f"response={r.text[:300]}"
            )
            return None

        except requests.RequestException as e:
            wait = 3 * (attempt + 1)
            print(f"[SD NETWORK ERROR] {label}: {e}")
            time.sleep(wait)

    print(f"[SD FAILED] {label}")
    return None


def tweets_from(data):
    if isinstance(data, dict):
        return data.get("tweets", []) or []
    if isinstance(data, list):
        return data
    return []


def search_tweets(username, since_timestamp):
    """
    One search page of tweets/replies/native
    retweets from this account since since_timestamp.
    Returns a list, or None on failure.
    """
    query = (
        f"from:{username} "
        f"include:nativeretweets "
        f"since_time:{since_timestamp}"
    )

    data = sd_get(
        "/twitter/search",
        {"query": query, "type": "Latest"},
        username
    )

    if data is None:
        return None

    tweets = tweets_from(data)
    print(f"[SD OK] {username} returned={len(tweets)}")
    return tweets


# ---------- fallback: user timeline ----------

def load_user_ids():
    try:
        with open(USER_IDS_FILE) as f:
            return {k.lower(): str(v) for k, v in json.load(f).items()}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[USER IDS] unreadable, starting empty: {e}")
        return {}


def save_user_ids(ids):
    tmp = USER_IDS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ids, f, indent=2, sort_keys=True)
    os.replace(tmp, USER_IDS_FILE)


def resolve_user_id(username, user_ids):
    """
    Username -> numeric id, cached in user_ids.json so each
    account is looked up at most once.
    """
    key = username.lower()

    if key in user_ids:
        return user_ids[key]

    data = sd_get(f"/twitter/user/{username}", None, f"{username} (user lookup)")

    if not isinstance(data, dict) or not (data.get("id_str") or data.get("id")):
        return None

    uid = str(data.get("id_str") or data.get("id"))
    user_ids[key] = uid
    save_user_ids(user_ids)
    return uid


def timeline_tweets(username, user_ids):
    """
    The first page
    (~20 posts) of the account's tweets-and-replies timeline.
    Includes native retweets and replies, like the search.
    Older posts are dropped later by the local cutoff check.
    Returns a list, or None on failure.
    """
    uid = resolve_user_id(username, user_ids)

    if not uid:
        print(f"[TL FAILED] {username}: could not resolve user id")
        return None

    data = sd_get(
        f"/twitter/user/{uid}/tweets-and-replies",
        None,
        f"{username} (timeline)"
    )

    if data is None:
        return None

    tweets = tweets_from(data)
    print(f"[TL OK] {username} returned={len(tweets)}")
    return tweets


class Fetcher:
    """
    Fetch one account's recent posts from the primary source
    (PRIMARY_SOURCE); if that fails, try the other source for
    that account. When the primary source fails for
    PRIMARY_FAILS_BEFORE_SWITCH accounts in a row, use the other
    source directly for the rest of the run instead of spending
    ~18s of retries per account on an endpoint that is down.
    """

    def __init__(self):
        self.user_ids = load_user_ids()
        self.primary = PRIMARY_SOURCE
        self.secondary = "search" if PRIMARY_SOURCE == "timeline" else "timeline"
        self.primary_down = False
        self.fail_streak = 0
        self.fallback_accounts = []

    def _fetch(self, source, username, since_timestamp):
        if source == "timeline":
            return timeline_tweets(username, self.user_ids)
        return search_tweets(username, since_timestamp)

    def get(self, username, since_timestamp):

        if not self.primary_down:
            tweets = self._fetch(self.primary, username, since_timestamp)

            if tweets is not None:
                self.fail_streak = 0
                return tweets

            self.fail_streak += 1

            if self.fail_streak >= PRIMARY_FAILS_BEFORE_SWITCH:
                self.primary_down = True
                print(
                    f"[FALLBACK] {self.primary} failed for {self.fail_streak} "
                    f"accounts in a row, using {self.secondary} for the rest of this run"
                )

        tweets = self._fetch(self.secondary, username, since_timestamp)

        if tweets is not None:
            self.fallback_accounts.append(username)

        return tweets


# =========================================================
# NORMALIZE TWEET
# =========================================================

def normalize_tweet(tweet, monitored_account):
    """
    Returns:
        tweet_id
        dedupe_id
        created_at
        text
        x_link
    """

    tweet_id = (
        tweet.get("id_str")
        or str(tweet.get("id", ""))
    )

    created_at = (
        tweet.get("tweet_created_at")
        or tweet.get("created_at")
    )

    dt = parse_datetime(created_at)

    text = (
        tweet.get("full_text")
        or tweet.get("text")
        or ""
    )

    # Native retweet handling
    retweeted = tweet.get("retweeted_status")

    if isinstance(retweeted, dict):

        original_id = (
            retweeted.get("id_str")
            or str(retweeted.get("id", ""))
        )

        original_text = (
            retweeted.get("full_text")
            or retweeted.get("text")
            or text
        )

        original_user = (
            retweeted.get("user", {}).get("screen_name")
            or monitored_account
        )

        if original_id:
            dedupe_id = original_id
            x_link = (
                f"https://x.com/"
                f"{original_user}/status/{original_id}"
            )
        else:
            dedupe_id = tweet_id
            x_link = (
                f"https://x.com/"
                f"{monitored_account}/status/{tweet_id}"
            )

        text = (
            f"RT by @{monitored_account}: "
            f"{original_text}"
        )

    else:

        dedupe_id = tweet_id

        screen_name = (
            tweet.get("user", {}).get("screen_name")
            or monitored_account
        )

        x_link = (
            f"https://x.com/"
            f"{screen_name}/status/{tweet_id}"
        )

    return {
        "tweet_id": tweet_id,
        "dedupe_id": dedupe_id,
        "dt": dt,
        "text": text,
        "link": x_link
    }


# =========================================================
# TELEGRAM
# =========================================================

def send_to_tg(message, chat_id=None):
    url = (
        f"https://api.telegram.org/"
        f"bot{TG_BOT_TOKEN}/sendMessage"
    )

    # Telegram message hard limit is around 4096 chars.
    # Keep some buffer.
    if len(message) > 4000:
        message = message[:3970] + "\n...[truncated]"

    payload = {
        "chat_id": chat_id or TG_CHAT_ID,
        "text": message,
        "disable_web_page_preview": True
    }

    for attempt in range(3):

        try:
            r = session.post(
                url,
                data=payload,
                timeout=30
            )

            if r.status_code == 200:
                return True

            if r.status_code == 429:

                try:
                    retry_after = (
                        r.json()
                        .get("parameters", {})
                        .get("retry_after", 5)
                    )
                except Exception:
                    retry_after = 5

                print(
                    f"[TG 429] waiting "
                    f"{retry_after}s"
                )

                time.sleep(retry_after)
                continue

            print(
                f"[TG ERROR] "
                f"status={r.status_code} "
                f"response={r.text[:300]}"
            )

        except requests.RequestException as e:
            print(f"[TG NETWORK ERROR] {e}")

        time.sleep(3)

    return False


# =========================================================
# ALERTS / HEALTHCHECK
# =========================================================

def alert(text):
    print(f"[ALERT] {text}")
    send_to_tg(f"[X monitor] {text}", chat_id=ALERT_CHAT_ID)


def ping_healthcheck(fail=False, body=""):
    if not HEALTHCHECK_URL:
        return

    url = HEALTHCHECK_URL.rstrip("/") + ("/fail" if fail else "")

    try:
        session.post(url, data=body.encode()[:10000], timeout=10)
    except requests.RequestException as e:
        print(f"[HC ERROR] {e}")


# =========================================================
# RUN
# =========================================================

def run():
    print(f"\n########## RUN START {datetime.now().isoformat(timespec='seconds')} ##########")

    seen_ids = load_seen()
    prune_seen(seen_ids)

    with open(ACCOUNTS_FILE, "r") as f:
        raw_accounts = json.load(f)

    # Remove duplicate usernames while preserving order
    accounts = list(dict.fromkeys(raw_accounts))

    if len(accounts) != len(raw_accounts):
        print(
            f"[ACCOUNTS] Removed "
            f"{len(raw_accounts) - len(accounts)} "
            f"duplicate account(s)"
        )

    # Time window: normally LOOKBACK_HOURS; if the last successful
    # run is older than that (outage, failed day), reach back to it
    now = datetime.now(timezone.utc)
    lookback_hours = LOOKBACK_HOURS
    last_ok = load_state().get("last_success_ts")

    if last_ok:
        since_last = (now.timestamp() - last_ok) / 3600 + 1
        if since_last > lookback_hours:
            lookback_hours = min(since_last, MAX_LOOKBACK_HOURS)
            print(f"[CATCH-UP] last success {since_last - 1:.1f}h ago, lookback {lookback_hours:.1f}h")

    cutoff = now - timedelta(hours=lookback_hours)
    since_timestamp = int(cutoff.timestamp())

    fetcher = Fetcher()

    total_api_tweets = 0
    total_checked = 0
    total_hits = 0
    total_sent = 0
    total_duplicates = 0
    total_text_duplicates = 0
    total_tg_failed = 0
    failed_accounts = []

    for acc in accounts:

        tweets = fetcher.get(
            acc,
            since_timestamp
        )

        if tweets is None:
            failed_accounts.append(acc)
            tweets = []

        total_api_tweets += len(tweets)

        # Normalize + keep valid tweets
        normalized = []

        for tweet in tweets:

            item = normalize_tweet(
                tweet,
                acc
            )

            if not item["tweet_id"]:
                continue

            if not item["dt"]:
                continue

            # Extra local lookback check
            if item["dt"] < cutoff:
                continue

            normalized.append(item)

        # Newest first
        normalized.sort(
            key=lambda x: x["dt"],
            reverse=True
        )

        # Only inspect latest N for this account
        normalized = normalized[
            :MAX_TWEETS_PER_ACCOUNT
        ]

        print(
            f"[CHECK] {acc} "
            f"latest={len(normalized)}"
        )

        for item in normalized:

            total_checked += 1

            dedupe_id = item["dedupe_id"]

            # Persistent duplicate check
            if dedupe_id in seen_ids:
                total_duplicates += 1
                continue

            text = item["text"]

            # Keyword filter
            if not keyword_hit(text):
                # Log non-matching posts so keywords can be evaluated later
                one_line = " ".join(text.split())[:280]
                print(f"[NOHIT] {acc} | {item['link']} | {one_line}")
                continue

            # Same content already sent (e.g. repeated quote posts)
            tkey = text_key(text)

            if tkey in seen_ids:
                total_text_duplicates += 1
                print(f"[TEXT DUP] {acc} {item['link']}")
                seen_ids[dedupe_id] = int(time.time())
                continue

            total_hits += 1

            message = (
                f"{acc}\n"
                f"{text}\n"
                f"{item['link']}"
            )

            print()
            print(message)

            success = send_to_tg(message)

            # Only mark seen after successful TG delivery
            if success:

                seen_ids[dedupe_id] = int(time.time())
                seen_ids[tkey] = int(time.time())

                # Save immediately
                save_seen(seen_ids)

                total_sent += 1

                time.sleep(TG_SEND_DELAY)

            else:

                total_tg_failed += 1

                print(
                    f"[TG FAILED] "
                    f"Not marking "
                    f"{dedupe_id} as seen"
                )

        # Keep SocialData requests below rate limit
        time.sleep(SOCIALDATA_REQUEST_DELAY)

    # Final save
    save_seen(seen_ids)

    summary = "\n".join([
        "========== RUN SUMMARY ==========",
        f"Accounts: {len(accounts)}",
        f"Failed accounts: {len(failed_accounts)}",
        f"Primary source: {fetcher.primary}",
        f"Fetched via {fetcher.secondary} fallback: {len(fetcher.fallback_accounts)}",
        f"Tweets returned by API: {total_api_tweets}",
        f"Tweets checked: {total_checked}",
        f"Duplicates skipped: {total_duplicates}",
        f"Same-text duplicates skipped: {total_text_duplicates}",
        f"Keyword hits: {total_hits}",
        f"Telegram sent: {total_sent}",
        f"Telegram failed: {total_tg_failed}",
        f"Seen ids stored: {len(seen_ids)}",
        "=================================",
    ])

    print()
    print(summary)

    problems = []

    if accounts and len(failed_accounts) > len(accounts) * FAILED_ACCOUNTS_ALERT_RATIO:
        problems.append(
            f"{len(failed_accounts)}/{len(accounts)} accounts failed to fetch: "
            + ", ".join(failed_accounts[:20])
            + (" ..." if len(failed_accounts) > 20 else "")
        )

    if total_tg_failed:
        problems.append(f"{total_tg_failed} Telegram message(s) failed to send")

    fetch_ok = not (accounts and len(failed_accounts) > len(accounts) * FAILED_ACCOUNTS_ALERT_RATIO)

    if fetch_ok:
        state = load_state()
        state["last_success_ts"] = int(now.timestamp())
        save_state(state)

    if fetcher.primary_down:
        print(f"[FALLBACK] SocialData {fetcher.primary} was failing; this run used {fetcher.secondary}")

    return summary, problems


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"[STATE] unreadable, ignoring: {e}")
        return {}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def main():
    # Never run two copies at once (e.g. a manual run overlapping a cron run)
    lock = open(os.path.join(BASE_DIR, "monitor.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(f"[LOCK] another run is in progress, exiting ({datetime.now().isoformat(timespec='seconds')})")
        return

    # --retry: used by the extra cron entries; only runs when the
    # last successful run is old (today's run failed or didn't run)
    if "--retry" in sys.argv:
        last_ok = load_state().get("last_success_ts")
        if last_ok and time.time() - last_ok < RETRY_SKIP_IF_SUCCESS_WITHIN_HOURS * 3600:
            return
        print(f"\n[RETRY] last successful run: {datetime.fromtimestamp(last_ok).isoformat() if last_ok else 'never'}")

    try:
        summary, problems = run()

    except InsufficientBalance:
        alert("SocialData balance insufficient (HTTP 402). Run aborted, please top up.")
        ping_healthcheck(fail=True, body="SocialData 402")
        sys.exit(1)

    except Exception as e:
        alert(f"Run crashed: {type(e).__name__}: {e}")
        ping_healthcheck(fail=True, body=f"{type(e).__name__}: {e}")
        raise

    if problems:
        alert("\n".join(problems))
        ping_healthcheck(fail=True, body=summary + "\n" + "\n".join(problems))
    else:
        ping_healthcheck(body=summary)


if __name__ == "__main__":
    main()
