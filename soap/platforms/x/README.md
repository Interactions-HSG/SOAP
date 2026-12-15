# X (Twitter)

**Status: EXPERIMENTAL.** In the original SOAP studies X was only used to
*collect* feeds. The full loop (collect, classify, like) is new for X. This
adapter has been tested against a simulated X only, **not yet against a live
account** - expect rough edges and please report what you find.

The adapter uses [twikit](https://github.com/d60/twikit), an unofficial
client that talks to the same web interface as the X website. No paid API
access is needed.

## What you need

- An X account for each sock puppet: user name, e-mail address and password.
  Use accounts created for your study, never a personal account.
- Nothing else. `twikit` is installed together with SOAP's other requirements.

## `.env`

```
X_USERNAME=the_puppets_handle        # without the @
X_EMAIL=address-of-the-account@example.org
X_PASSWORD=...

# optional
X_TOTP_SECRET=...                     # only with two-factor login: the setup key of the authenticator app
X_PROXY=http://user:password@host:port
```

`X_` is the default prefix. A puppet with `account: X_2` in `puppets.yaml`
reads `X_2_USERNAME`, `X_2_EMAIL`, ... instead. Without `X_PROXY` the global
`SOAP_PROXY` is used, if set. The proxy applies to everything sent to X:
login, feed requests, likes and media downloads.

## `puppets.yaml`

```yaml
puppets:
  - name: x-kittens
    platform: x
    persona: personas/kittens.txt
    options:
      feed: foryou          # or: following
      language: en-US
      delay_seconds: 2
```

| Option          | Default  | Meaning                                                                 |
|-----------------|----------|-------------------------------------------------------------------------|
| `feed`          | `foryou` | `foryou` = the recommended "For you" timeline, `following` = the "Following" timeline |
| `language`      | `en-US`  | Language the client reports to X                                         |
| `delay_seconds` | `2`      | Minimum pause between two requests to X (feed pages, likes)              |

## What happens in a run

1. **Login.** The first login uses user name, e-mail and password. The
   session is then saved in `data/sessions/x_<puppet>_cookies.json` and reused,
   so the password is rarely sent again. Treat that file like a password. To
   force a fresh login, delete it.
   If X asks for a confirmation code (common on the first login from a new
   computer), run SOAP in a terminal: the message from X appears and you type
   the code after `>>>`. In unattended runs SOAP stops that puppet with an
   error instead of waiting.
2. **Collect.** SOAP reads the chosen timeline in the order X returns it.
   One request brings roughly 20 posts; SOAP asks for more at most 5 times
   to reach `posts_per_iteration` and otherwise continues with fewer posts.
3. **Media.** Photos are saved as image files, videos and GIFs as MP4 in the
   best quality X offers, named `<post id>_<number>.<ext>`.
4. **Engage.** Posts the persona is interested in are **liked**. That is the
   only action: SOAP never replies, reposts, bookmarks, follows or messages.

## Known limitations

- **twikit breaks when X changes its website**, which happens regularly.
  Errors that mention `KeyError` or "unexpected answer" usually mean this.
  Try `pip install -U twikit`; sometimes you have to wait for a new release.
- **Advertisements cannot be recognised.** Promoted posts show up in the
  feed like any other post and `is_ad` stays empty.
- **Accounts can get locked or suspended.** X restricts automated use. A
  locked account must be unlocked by hand in a browser; SOAP cannot solve
  captchas. Check that your study is covered by your legal basis and ethics
  approval.
- **Reposts** are stored under the id and account of the repost, with the
  complete text of the original (`RT @author: ...`).
- **Quoted posts, polls and link previews** are kept in the raw data, but
  only the post's own text and media are shown to the classifier.
- **Viewing is not reported to X.** Only likes are sent; X is not told which
  posts the puppet "saw", so consecutive iterations may contain the same posts.
- Photos are saved in the size X serves by default, which can be smaller
  than the original upload.
- The adapter does not work inside a Jupyter notebook. Use the `soap`
  command line.
