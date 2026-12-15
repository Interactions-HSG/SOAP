# Bluesky

**Status: EXPERIMENTAL.** In our research, SOAP was only used to *collect* Bluesky feeds. The full
loop (rate every post, like the on-topic ones) is new for Bluesky, has not been part of a published
study and is so far covered by offline tests only. Do a short test run with a few posts before you
rely on it.

Bluesky offers an official, open API, so this adapter needs no browser and no paid service.

## What you need

1. **A Bluesky account for the puppet** – a dedicated research account, not a personal one.
2. **Its handle**, for example `my-puppet.bsky.social`.
3. **An app password** for that account. Create it in Bluesky under
   *Settings → Privacy and security → App passwords* (<https://bsky.app/settings/app-passwords>).
   It looks like `abcd-efgh-ijkl-mnop`.
   - Never put the account's main password into SOAP. An app password can do less and can be revoked
     at any time without changing the main password.
   - Leave "Allow access to your direct messages" switched off – SOAP never reads or sends messages.
4. Optional: [`ffmpeg`](https://ffmpeg.org/download.html). Only needed as a fallback for videos whose
   original file cannot be downloaded (see [Media](#media)).

## `.env`

```ini
BLUESKY_HANDLE=my-puppet.bsky.social
BLUESKY_APP_PASSWORD=abcd-efgh-ijkl-mnop
# optional, only for this puppet (otherwise SOAP_PROXY is used, if set):
# BLUESKY_PROXY=http://user:password@host:port
```

For a second Bluesky puppet, give it `account: BLUESKY_2` in `puppets.yaml` and add
`BLUESKY_2_HANDLE` and `BLUESKY_2_APP_PASSWORD`.

## `puppets.yaml`

```yaml
puppets:
  - name: hiking-fan
    platform: bluesky
    persona: personas/hiking.txt
    account: BLUESKY
    options:
      feed: discover      # discover (default) | following | at://... address of another feed
      language: "en"      # optional, keep the quotes
      delay_seconds: 1    # default
```

| Option | Default | Meaning |
|---|---|---|
| `feed` | `discover` | `discover`: Bluesky's own personalised "Discover" feed. `following`: the puppet's home timeline (posts of accounts it follows, newest first). Or the `at://` address of any other feed, e.g. `at://did:plc:…/app.bsky.feed.generator/science`. |
| `language` | none | Sent as `Accept-Language` with every feed request, e.g. `"de"` or `"en-US,en;q=0.8"`. A hint about the languages the puppet reads; the feed decides what it does with it. Always write it in quotes (YAML reads an unquoted `no` as "false"). |
| `delay_seconds` | `1` | Minimum pause between two requests to Bluesky (feed pages, likes). |

The usual settings (`posts_per_iteration`, `iterations`, `like_threshold`, `engage`, …) work as on
every platform.

**Address of a custom feed.** The link of a feed in the app looks like
`https://bsky.app/profile/<creator>/feed/<name>`; its address is
`at://<creator's DID>/app.bsky.feed.generator/<name>`. If `<creator>` is a handle rather than a
`did:plc:…`, open `https://bsky.social/xrpc/com.atproto.identity.resolveHandle?handle=<creator>` in a
browser to see the DID.

## What SOAP does on Bluesky

- **Log in** with handle and app password. The login session is kept in
  `data/sessions/bluesky_<puppet name>_session.txt` (readable only by you, never committed) so that
  later runs do not log in again. Delete the file to force a fresh login.
- **Collect** the next posts of the chosen feed, in the order Bluesky returns them. A post that
  shows up twice while collecting is returned once.
- **Engage** = one *like* per post the classifier rates as on-topic. Nothing else is ever sent: no
  reply, repost, quote, follow or message. A post the puppet has already liked is not liked again.

### Data

| SOAP field | Bluesky |
|---|---|
| `post_id` | the post's address (AT-URI): `at://<author DID>/app.bsky.feed.post/<post key>` |
| `url` | `https://bsky.app/profile/<author handle>/post/<post key>` |
| `author` | the author's handle (their DID if the handle is no longer valid) |
| `text`, `created_at` | text and creation time as written by the author's app |
| `media_type` | `video`, `image` (one image), `album` (several images) or `text` |
| `like_count`, `comment_count`, `share_count` | likes, replies, reposts (quotes are in the raw data) |
| `view_count`, `is_ad` | always empty – the API reports neither |
| raw data | the complete feed entry as returned by Bluesky, including the repost / reply context |

### Media

- Images are downloaded in full size.
- Videos are downloaded as the original file from the author's server. If that fails, SOAP records
  the video stream with `ffmpeg`; without `ffmpeg` the video is skipped and the log explains what to
  install.
- A Bluesky post id contains `:` and `/` and cannot be a file name. Files are therefore called
  `<author DID with "-" instead of ":">_<post key>_<number>.<extension>`, for example
  `did-plc-abc123_3kxyz_1.jpg` for the first image of `at://did:plc:abc123/app.bsky.feed.post/3kxyz`.

## Known limitations

- **Experimental**, see the top of this page.
- **Likes are the only signal.** The official app also reports to the Discover feed which posts were
  shown and opened. SOAP does not send these reports, so the feed may react differently (probably more
  slowly) to a puppet than to a person using the app.
- Link previews (including GIFs from external GIF services) and quoted posts count as `text`. The
  media of a quoted post is not downloaded; a quote post's *own* images or video are.
- `created_at` is set by the author's app and can be wrong; the time Bluesky indexed the post is in
  the raw data (`indexedAt`).
- At most 100 posts per request are possible; SOAP pages automatically and stops after a few extra
  requests if a feed only repeats itself, so you can get fewer posts than `posts_per_iteration`.
- With a proxy, the `ffmpeg` fallback only works for `http://` proxies. For other proxy types the
  video is skipped rather than fetched around the proxy.
- Bluesky limits how often an account may log in and how many actions it may take per hour and day.
  SOAP's default settings stay far below these limits.
