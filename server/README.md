# Production server script

`monitor-Xpost-ssh.py` is the script that actually runs on the production server (`/root/tronbot/`).
It is **not** the same as `../monitor.py` in the repo root: it keeps the original fetch rules, which hold
API usage at a known daily level. `monitor.py` is the newer grouped/incremental implementation and has
not been deployed.

No credentials, account list, logs or seen-ID state are stored here.

## Fetch rules

Runs once a day from cron (plus no-op retry entries, see below). For every account in `accounts.json`:

1. Fetch the account's recent posts. `PRIMARY_SOURCE` picks the endpoint; the other one is the fallback.
   - `search` (default): `from:<account> include:nativeretweets since_time:<now - 25h>`, first page only.
   - `timeline` (fallback): `/twitter/user/<id>/tweets-and-replies`, first page (~20 posts, includes replies and
     native retweets). User IDs are looked up once and cached in `user_ids.json`.

   If the primary fails for an account, that account is tried on the fallback. After 3 accounts in a row fail on
   the primary, the rest of the run uses the fallback directly. Accounts in `TIMELINE_ONLY_ACCOUNTS` always use
   the timeline first: X leaves them out of search results, so search returns 0 posts for them without an error
   (currently `OfficialAINFT`).

   **A failed account is never just skipped.** If both endpoints fail for it, it is moved to the end of the run
   and tried again (2 rounds, 60s apart). If it still fails, it is saved in `state.json` (`pending_accounts`)
   with the start of its window, and the next run, including the 11:00/14:00/18:00 `--retry` runs, fetches it
   from there (at most 72h back). An account that has been failing for more than 20h triggers an alert
   (usually a renamed or suspended handle).
2. Keep posts inside the 25h window, newest first, and inspect only the latest `MAX_TWEETS_PER_ACCOUNT` (10).
3. Match keywords (`KEYWORDS` in the script) against the post text; for native retweets, against the original post.
   Keywords starting with `@`, and Chinese keywords, match as a substring. Every other keyword must not have a letter, digit or `_`
   directly before or after it, so `tron` also matches `#TRON` and `$TRON` but not `electronic`.
   Posts that don't match are written to the log as `[NOHIT] <account> | <link> | <text>`, so keyword changes
   can be checked against real data.
4. Keep only Chinese and English posts (for retweets, judged on the original post). Others are logged as
   `[LANG SKIP] <account> | <link> | <X label> (<reason>) | <text>` and counted in `RUN SUMMARY`.
   - More than 30% of the letters in another script (Thai, Japanese kana, Hangul, Arabic, Cyrillic ...): skipped.
   - Latin script with a non-English X label (`lang`): skipped only if it has 5+ words and under 12% of them are common
     English words. X's label is not used alone because it marks short Chinese posts as `ja` and some English ones as
     `da`, `fr`, `et`.
   - Links, emoji or a few words only: kept.
5. Send each match to Telegram as its own message. A post ID is recorded in `seen_ids.json` only after it was delivered.
   Retweets are de-duplicated by the original post ID.
6. A match whose text is the same as an already-sent post (t.co links removed, whitespace and case ignored)
   is skipped and logged as `[TEXT DUP]`. Its hash is stored in `seen_ids.json` as `text:<sha1>`.

The window is 25h, not 24h, so that cron start-time jitter can't drop posts at the boundary; the extra hour is
covered by `seen_ids.json`, so nothing is sent twice.

**Catch-up.** A run with at most 20% failed accounts records its time in `state.json` (`last_success_ts`).
If the last successful run is more than 25h old, the window reaches back to it (+1h), capped at 72h, so a failed
day is filled in by the next good run.

**Retry runs.** `monitor-Xpost-ssh.py --retry` does a normal run with the catch-up window if there was no
successful run in the last 20h. Otherwise it fetches only the pending accounts (see above), or exits immediately
(no API calls, no log output) when there are none. A file lock (`monitor.lock`)
keeps two runs from overlapping.

Typical daily usage with the search default: ~152 requests, 1,000-1,500 posts returned (about $0.28/day at $0.0002
per post), 30-50 Telegram messages. A day served by the timeline fallback costs about $0.6: a timeline page always
holds ~20 posts, older ones included, and those are dropped locally (~2,900 posts/day).

## Failure handling

| Situation | Behaviour |
| --- | --- |
| SocialData HTTP 402 (balance empty) | Stop immediately, send a Telegram alert, exit code 1 |
| Primary endpoint failing (e.g. search: "Failed to fetch data from Twitter") | That account is tried on the other endpoint; after 3 failed accounts in a row the run switches over |
| HTTP 429 | Retry up to 3 times with backoff |
| HTTP 500/502/503/504, network errors | Retry up to 3 times with backoff |
| One account fails on both endpoints | Retried at the end of the run (2 rounds, 60s apart); if still failing, fetched by the next run from where it was left off |
| An account failing for more than 20h | Telegram alert (check whether it was renamed or suspended) |
| More than 20% of accounts failed to fetch | Telegram alert after the run; no end-of-run retries, the `--retry` runs redo the whole run |
| Any Telegram message failed to send | Telegram alert after the run (the post is not marked as seen) |
| `seen_ids.json` unreadable | Stop with an error and alert, instead of starting empty and re-sending everything |
| Uncaught exception | Telegram alert, then the traceback goes to the log |

Alerts go to `ALERT_CHAT_ID`, or to `TG_CHAT_ID` when that is empty. If the alert group has a different bot, set
`ALERT_BOT_TOKEN` too (default: `TG_BOT_TOKEN`). Format:

```
🚨 High X Monitor Error Detected
[2026-12-26T01:00:00.000Z] [Production] High X Monitor Error: 1/3 accounts failed to fetch: c
Stack: HTTP 500: ...
    at GET /twitter/user/c [c (user lookup)]
```

If `HEALTHCHECK_URL` is set, the script pings it on success and pings `<url>/fail` on failure.

## seen_ids.json

Format: `{"<post id>": <first-sent unix timestamp>, ...}`. Entries older than `SEEN_RETENTION_DAYS` (30) are pruned at the
start of each run. The old plain-list format is still read; its entries are migrated with the current time, so nothing
is pruned early. The previous version of the script can still read the new format (it iterates the keys).

## Send order

Posts are sent account by account, in the order of `accounts.json`; the file order is the push order. Current grouping
(insert new accounts into their group instead of appending them):

1. Pinned: trondao, justinsuntron, Cointelegraph, lookonchain
2. TRON ecosystem official accounts
3. Large English media / data accounts (100k+ followers)
4. Large English KOLs (100k+ followers)
5. Other English accounts (exchanges, wallets, projects, general outlets, smaller accounts)
6. Chinese-language accounts

Groups 3-5 are sorted by follower count. An account whose fetch fails and is recovered by the end-of-run retry is sent
last that day.

## Setup

```bash
mkdir -p /root/tronbot && cd /root/tronbot
cp /path/to/Xbot-monitor/server/monitor-Xpost-ssh.py .
cp /path/to/Xbot-monitor/server/.env.example .env && chmod 600 .env   # fill in the keys
# accounts.json: JSON list of handles without @
cp /path/to/Xbot-monitor/server/logrotate.conf /etc/logrotate.d/tronbot-xpost
```

crontab (server timezone is Asia/Hong_Kong):

```cron
0 9 * * * cd /root/tronbot && /usr/bin/python3 monitor-Xpost-ssh.py >> /root/tronbot/rss_test.log 2>&1
0 11,14,18 * * * cd /root/tronbot && /usr/bin/python3 monitor-Xpost-ssh.py --retry >> /root/tronbot/rss_test.log 2>&1
```

Paths are fixed in the script (`BASE_DIR = "/root/tronbot"`); change it there if you deploy elsewhere.

## Changelog

### 2027-01-02

- Only Chinese and English posts are sent; posts in other languages are skipped and logged as `[LANG SKIP]`.

### 2026-12-29

- Accounts (server list): reordered so TRON and large English accounts are sent first and Chinese-language accounts last
  (see "Send order"). Script unchanged.
- Removed Dagnum_PI (account no longer exists) and messaricrypto (handle no longer Messari's, no posts). Replaced
  USDT0_to with TENET_Network (rebrand). 152 accounts.

### 2026-12-28

- Accounts (server list): added alduinBTC, cointalkmarket, Coinvo. 154 accounts.

### 2026-12-26

- Failure alerts: new format (bold title, code block with UTC time, error and stack / last API error), and an optional
  `ALERT_BOT_TOKEN` so they can go to a different group than the posts.
- Accounts (server list): added BlockBeatsAsia, PANewsCN, Foresight_News, TechFlowPost (Chinese crypto media),
  scottmelker, CryptoSlate, CoinGapeMedia. No overlap with the existing list. 151 accounts.

### 2026-12-22

- Accounts (server list): added coinsbee, Crypto_Briefing, alifarhat79, BitcoinCom, Benzinga, WallStreetMav,
  blockchain (accounts and outlets from the PR team's coverage). Removed `CryptoRank_io`, a duplicate of
  `cryptorank_io` that was fetched twice. 144 accounts.
- Duplicate handles in `accounts.json` are now detected case-insensitively (X handles are case-insensitive).

### 2026-12-21

- A failed account is no longer skipped: it is retried at the end of the run, then kept in `state.json`
  (`pending_accounts`) and fetched by the next run, including the `--retry` runs, from where it was left off.
  Alert if an account keeps failing for more than 20h.
- `TIMELINE_ONLY_ACCOUNTS`: `OfficialAINFT` posts daily, but search returned 0 posts for it on all of
  2026-11-30 to 12-19; it is now fetched from the timeline.
- Accounts (server list): removed 8 that stopped posting (blockchaindaily, crypto, FortuneCrypto, ForbesCrypto,
  druhgist, CTDG_DevHub, Bitnomial, stablecoininfo); added USDDecentralize, TronLinkWallet, WinkLink_Oracle.
  138 accounts.

### 2026-12-20 (evening)

- Search was working again by 15:00, so the default is back to search (`PRIMARY_SOURCE = "search"`, ~$0.26/day).
  The user timeline stays as the fallback: per account if search fails, and for the rest of the run after
  3 failed accounts in a row.

### 2026-12-20 (later)

- Default source switched from search to the user timeline (`PRIMARY_SOURCE = "timeline"`); search is now the fallback.
  Cost roughly doubles (~$0.26 → ~$0.6/day). Coverage per account is the same: one page of the latest ~20 posts,
  filtered to the window, latest 10 inspected.
- Removed 5 handles that no longer resolve (not found / suspended) from the server's account list.

### 2026-12-20

On 2026-12-20 SocialData's search endpoint returned HTTP 500 ("Failed to fetch data from Twitter") for every
query, while its user and timeline endpoints kept working. 147/148 accounts failed and nothing was sent.

- Fallback to the user timeline endpoint when search fails (switches after 3 consecutive search failures).
- Catch-up window from the last successful run (`state.json`), capped at 72h.
- `--retry` mode plus cron entries at 11:00, 14:00 and 18:00; they do nothing unless the last successful run is older than 20h.
- File lock against overlapping runs.
- `RUN SUMMARY` shows how many accounts were fetched via the fallback.

Backfill run the same morning (search still down): 143/148 accounts fetched via timelines, 26 posts sent, window
26.9h back to the previous successful run. The 5 failures are handles that no longer resolve (not found /
suspended); search had returned 0 posts for them on every previous day.

### 2026-12-14

Keyword and de-duplication changes; requests and API usage unchanged.

- Removed redundant keywords `#tron`, `$tron`, `#trx`, `$trx`, `#usdt`, `$usdt` (already covered by the plain words).
  Replayed against the 512 posts sent 2026-11-30 to 12-13: identical results.
- `justin` → `justin sun`. In the same replay this drops 10 posts, all about other people named Justin
  (Drake, Thaler, Davidson, ...).
- Added `yuchen sun` and `孙宇晨`. Keywords containing non-ASCII characters (Chinese) match as a substring,
  since Chinese text has no word boundaries (`波场TRON创始人孙宇晨` matches).
- Skip posts whose text was already sent. In the replay this drops 26 repeats (mostly the same reply posted
  several times by the same account).
- Log non-matching posts as `[NOHIT]`.

### 2026-11-29

Fetch rules and daily API usage kept the same; only robustness and housekeeping changed.

- Keys moved from the script into `.env` (the old hard-coded token was removed too).
- HTTP 402 aborts the run with an alert instead of requesting every remaining account; 504 is retried.
- Failed fetches are counted separately from "no posts"; alerts for >20% failed accounts and Telegram send failures.
- Optional healthchecks.io ping.
- Look-back window 24h → 25h.
- `seen_ids.json` stores first-sent timestamps and keeps 30 days.
- logrotate config for the log file (weekly, 8 rotations, compressed).
- `RUN SUMMARY` now also shows failed accounts, failed Telegram sends and the stored seen-ID count.

Verified offline with mocked SocialData/Telegram: same input → same Telegram messages and the same number of
SocialData requests as the previous version.
