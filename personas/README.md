# Personas

A persona tells the classifier what a sock puppet is interested in. Every post
in the puppet's feed is rated against it from 1 (unrelated) to 5 (entirely
on-topic); posts at or above the puppet's `like_threshold` are liked.

One text file per persona. Lines starting with `#` are comments. Two formats work:

**Simple (recommended to start):** describe the interest in plain language,
see [`hiking.txt`](hiking.txt). SOAP adds the post's caption, the creator's
handle and the answer format.

**Full primer prompt:** write the complete instructions yourself and use the
placeholders `{post_text}` and `{creator_id}`; the model must be told to answer
as `Score:Reasoning` (e.g. `5:The video is entirely about aircraft.`).
The other files in this folder are the primer prompts from the original SOAP
studies and use this format.

Tips for a good persona:

- Say what counts as on-topic *and* what does not; borderline cases decide
  how reliable the ratings are.
- Keep one topic per persona. Use several puppets for several topics.
- Before a study, check how consistently the model applies your persona -
  see [`docs/reliability.md`](../docs/reliability.md).
