# Instagram

SOAP logs a sock puppet in to Instagram like the Android app would, reads the
posts Instagram recommends to it, downloads them and likes and saves the ones
the persona is interested in. It uses the open-source library
[instagrapi](https://github.com/subzeroid/instagrapi), which talks to the same
servers as the Instagram app. Instagram offers no official interface for this.

## What you need

- A **dedicated research account** for every puppet - never a personal account.
  Accounts used this way can be restricted or banned (see "Risks" below).
- Login by username and password, with **two-factor authentication switched off**.
- Recommended: a residential proxy in the country you want to study, one per
  puppet. Several accounts logging in from one university or data-centre
  address can get flagged.

## `.env`

```
INSTAGRAM_USERNAME=the_account_name
INSTAGRAM_PASSWORD=the_password
# optional: a proxy for this account only (SOAP_PROXY sets one for all puppets)
INSTAGRAM_PROXY=http://user:password@host:port
```

A second account uses another prefix, e.g. `INSTAGRAM_2_USERNAME` and
`INSTAGRAM_2_PASSWORD`, together with `account: INSTAGRAM_2` in `puppets.yaml`.

## `puppets.yaml`

```yaml
puppets:
  - name: aviation-fan
    platform: instagram
    persona: personas/aviation.txt
    account: INSTAGRAM
    options:
      feed: reels            # reels (default) or explore
      actions: [like, save]  # default; [like], [save] or [] are possible too
      delay_range: [10, 20]  # seconds SOAP waits before each request to Instagram
```

| Option | Default | Meaning |
| --- | --- | --- |
| `feed` | `reels` | `reels`: the endless Reels feed (videos only). `explore`: the grid of the Explore page (images, albums and videos). |
| `actions` | `[like, save]` | What "engage" does with an on-topic post. Only `like` and `save` exist. |
| `delay_range` | `[10, 20]` | SOAP waits a random time between these two numbers (seconds) before every request. Smaller values are faster but riskier for the account. |
| `user_agent` | an Android phone | The app version and phone SOAP identifies as (default: the one used in the original SOAP studies). Leave it out unless you know why you need another one. |

## What SOAP does

- **Login.** After the first login the session is saved in
  `data/sessions/instagram_<puppet>_session.json` and reused in later runs, so
  Instagram sees one phone that stays logged in. The file contains login
  cookies: treat it like a password. If Instagram no longer accepts the
  session, SOAP logs in again with username and password.
- **Collect.** With `feed: reels` SOAP reads the Reels feed and scrolls on
  until it has the requested number of reels (at most five requests per
  collection). With `feed: explore` it opens the Explore page and then asks
  for the details of each post on it (one request per post, so this feed is
  slower).
- **Save.** Videos are stored as `.mp4`, images as Instagram delivers them
  (`.jpg`, sometimes `.heic` or `.webp`), albums as one file per part
  (`<post id>_01.jpg`, `<post id>_02.mp4`, ...). Files go through the puppet's
  proxy if one is set.
- **Engage.** Each on-topic post gets a like and is saved (bookmarked). Both
  are passive signals; note that a like is visible to the author of the post.
  SOAP never comments, follows, shares or sends messages. Use `engage: false`
  for a puppet that only observes.

For every post SOAP stores the link, author, caption, type, publication time
and the like, comment, play and share counts, plus the complete answer from
Instagram (`raw_json` in the database). That raw answer holds much more, for
example Instagram's labels for AI-generated content, the audio track, and
whether a post is a paid partnership. `is_ad` is 1 when the post carries
Instagram's advertisement markers and empty otherwise (SOAP cannot tell for
sure that a post is *not* an ad). Paid partnerships between creators and brands
are not counted as ads.

## If Instagram demands a new password

Instagram sometimes forces an account to change its password. SOAP then
creates a strong new password, sets it, and writes it to
`data/sessions/instagram_<puppet>_new_password.txt` (readable only by you). A
warning in the log tells you that this happened. Your `.env` is not changed;
from then on SOAP uses the password in that file.

- You need that password to log in to the account yourself - keep the file safe.
- If you later change the password by hand, put the new one into `.env` and
  delete the file.
- Should this happen twice, the password before the latest change is kept in
  `instagram_<puppet>_previous_password.txt`.

## Risks and known limitations

- **Accounts can be lost.** Automated use is against Instagram's terms of use.
  Instagram may ask for verification, block actions for hours or days, or
  disable the account. Clarify the legal and ethical side for your study before
  you start.
- **Challenges.** When Instagram asks for an identity check, SOAP stops the
  puppet and tells you. Open Instagram with that account in the app or a
  browser, complete the check, then start SOAP again. Only if SOAP runs in a
  terminal you are sitting at, it asks you to type in a code that Instagram
  sent by e-mail or SMS. Photo, selfie and captcha checks cannot be solved by
  SOAP.
- **Action blocks.** If Instagram answers a like or save with "action blocked",
  SOAP stops liking and saving for the rest of the run. Give the account a
  day of rest; longer delays and fewer posts per iteration may help.
- **It is slow on purpose.** With the default delay each request takes 10-20
  seconds; an iteration with 10 posts takes a few minutes.
- **Download links expire.** If a download is retried much later, SOAP asks
  Instagram for a new link, which only works while the post still exists.
- **Instagram changes without notice.** The feeds may return fewer posts than
  requested, and a new version of the Instagram app can break the library.
  Updating instagrapi (`pip install -U instagrapi`) is the first thing to try.
- **Advertisements** are recognised by markers in Instagram's answer. This
  has not been validated systematically - check `raw_json` if ads matter for
  your study.
