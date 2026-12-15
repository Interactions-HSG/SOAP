# Responsible use

SOAP automates research accounts on live platforms and stores content published by real people.
That carries legal, ethical and practical responsibilities. This page is a checklist, **not legal
advice** – involve your institution's legal and ethics experts before a study.

## Purpose

SOAP is meant for public-interest research on how recommender systems shape what people see, in
particular the systemic risks named in the EU Digital Services Act (DSA): for example effects on
civic discourse and elections, on minors, and the spread of illegal or harmful content. The legal
background and the reasoning behind SOAP's design are discussed in the
[paper](https://doi.org/10.1145/3795516). Do not use SOAP to manipulate platforms, to promote
content, to harass or monitor individuals, or to build profiles of private persons.

## What SOAP does – and deliberately does not do

- A puppet **views** its recommendations and sends **passive signals** only: likes, and on
  Instagram saves.
- It never comments, replies, follows, shares, reposts or sends messages, and it does not
  create content. A puppet therefore does not interact with other users in a way they would notice
  beyond a like from an unknown account.
- It collects what the platform recommends to the puppet, not private content.
- Pacing is slow by default. Keep it that way.

## Before you start

- **Terms of service.** Automated access and research accounts usually conflict with platforms'
  terms. Whether your research is nevertheless permitted depends on your jurisdiction, your
  institution and the purpose; the DSA's rules on researcher access to publicly accessible data
  are one relevant framework in the EU. Clarify this before collecting data.
- **Ethics approval.** Obtain approval from your institution's review board. Describe the
  accounts, the signals sent, the data stored and how long you keep it.
- **Accounts.** Use dedicated research accounts, never personal ones. Accounts can be
  challenged, restricted or banned at any time. Do not impersonate real people or organisations;
  do not use profile pictures or names of real persons.
- **Sensitive personas.** Puppets interested in extremist, self-harm, sexual or similar content
  will be shown such content, and everyone who reviews the data will see it. Plan for the
  wellbeing of your team, and think about the (small) contribution each like makes to the
  visibility of a post.
- **Minors.** Do not create accounts that claim to belong to minors without explicit ethical and
  legal clearance.

## Data protection

- The database and media folder contain **personal data** (handles, captions, faces, voices),
  possibly including special categories such as political opinions. In the EU/EEA and Switzerland
  you need a legal basis, a defined purpose, limited retention and adequate security.
- Keep `data/`, `exports/`, `.env` and `puppets.yaml` out of version control. They are listed in
  `.gitignore`; do not override that. Never commit databases, session files or videos.
- Store data on encrypted, access-controlled storage. If you use a cloud LLM, the posts are sent
  to that provider – check its data-processing terms, or use a
  [local model](local-models.md).
- Publish aggregated results. If you share post-level data, share identifiers rather than content
  where possible, and follow your ethics approval.
- Honour deletion: if a creator deletes a post, consider whether you still need your copy.

## Reporting your study

For reproducibility, report at least: platform and feed type, account creation details (age,
location/IP, language, any manual warm-up), the persona text, the exact model name and settings,
the `like_threshold`, the schedule (posts per iteration, iterations, pauses), the data collection
period, the SOAP version (`soap --version`), and the results of your
[reliability check](reliability.md).
