# TikTok

SOAP does not log in to TikTok itself. It reads a puppet's feed and sends its
likes through **TikAPI** (<https://tikapi.io>), a paid third-party service: you
link the puppet's TikTok account to TikAPI once and receive a key for it.
Videos are downloaded with `yt-dlp`. No browser is needed, so the adapter also
runs on a server or in Docker.

## What you need

1. **A TikTok account for the puppet.** Use an account that was created for
   the study. Automated activity can get an account restricted or banned.
2. **A TikAPI subscription.** It gives you one *API key* for all your puppets.
3. **The account linked to TikAPI.** Every TikTok account you link
   ("authorise") in the TikAPI dashboard gets its own *account key*. The key
   needs the permissions to read the feed (`explore`) and, if the puppet should
   like posts, to interact with posts (`media_actions`).
4. **Access to the like endpoint, if the puppet should like posts.** TikAPI
   describes liking a video as "only available to trusted customers", so you
   may have to request it from TikAPI. Without it the puppet still observes its
   feed; refused likes are written to the log and the run carries on.

## `.env`

```
TIKAPI_KEY=your-tikapi-api-key                 # shared by all TikTok puppets
TIKTOK_ACCOUNT_KEY=account-key-of-the-puppet
# optional: a proxy for this puppet (otherwise SOAP_PROXY is used, if set)
TIKTOK_PROXY=http://user:password@proxy.example.org:8080
```

A second TikTok puppet gets its own prefix: set `account: TIKTOK_2` in
`puppets.yaml` and add `TIKTOK_2_ACCOUNT_KEY` (and optionally `TIKTOK_2_PROXY`).

## `puppets.yaml`

```yaml
puppets:
  - name: tiktok-kittens
    platform: tiktok
    persona: personas/kittens.txt
    options:
      feed: explore        # which feed to observe
      like_comments: 0     # how many top comments to like as well
      delay_seconds: 1     # pause between two requests to TikAPI
```

| Option | Default | Meaning |
| --- | --- | --- |
| `feed` | `explore` | `explore` is TikAPI's name for the personalised **For You** feed (the feed the original SOAP study observed). `following` reads the posts of the accounts the puppet follows. |
| `like_comments` | `0` | When a post is liked, also like its first N comments (0 to 30). The original SOAP pipeline used 3. |
| `delay_seconds` | `1` | SOAP waits at least this long between two requests to TikAPI. |

One request to TikAPI returns at most 30 posts. If `posts_per_iteration` is
larger, SOAP sends one request per 30 posts.

## What "engage" does

For a post the persona is interested in, SOAP

1. likes the post, and
2. if `like_comments` is above 0, asks for the post's comments and likes the
   first N of them.

Nothing else is ever sent: SOAP does not comment, follow, share or message.
SOAP records what worked (`like`, `like_comments`). If TikAPI refuses the like,
the comments are left alone and the refusal is recorded with TikAPI's reason.

## Media

Videos are saved as `<post id>.mp4` (or another extension) by `yt-dlp`, which
reads the public page of the post. If that fails, SOAP tries the direct video
links contained in the feed data. Photo posts are saved as `<post id>_01.jpeg`,
`<post id>_02.jpeg`, and so on.

## Known limitations

- **Keys are not tested at login.** TikAPI offers no harmless way to test an
  account key, so a wrong or expired key only shows up as an error when the
  feed is fetched. Malformed keys are reported by SOAP's configuration check.
- **A like counts as done when TikAPI accepts the request.** SOAP does not
  check afterwards whether TikTok shows the like.
- **No "related posts".** The original SOAP code also opened the related posts
  of a liked video, liked their comments and stored them. This is not part of
  this adapter. It also no longer requests a video's details before liking it.
- **The proxy does not hide the puppet from TikTok.** The proxy is used for
  SOAP's requests to TikAPI and for media downloads. The feed and the likes
  reach TikTok from TikAPI's servers, not from your proxy.
- **Encryption check.** The `tikapi` library does not verify the TLS
  certificate of the TikAPI server. Only use networks and proxies you trust.
- **Direct video links expire.** The links stored with a post stop working
  after some time, so the fallback download is only reliable shortly after the
  feed was fetched. Posts that are private, deleted or blocked in the country
  of your server or proxy cannot be downloaded.
- **Photo posts** are saved as pictures only, without their sound.
- **Test status.** The adapter sends the same TikAPI requests as the original
  SOAP code (For You feed, like, comment likes), and these requests are checked
  offline against the `tikapi` library. This version has not yet been run with
  a live account, and `feed: following`, feeds of more than 30 posts and photo
  posts are new. Try a short run with one puppet before you start a study.
- **Costs.** Every feed request, like and comment like is a request to TikAPI.
  Check your TikAPI plan for how requests are counted.
