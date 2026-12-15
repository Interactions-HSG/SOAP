# SOAP – System for Observing and Analyzing Posts

SOAP is an open-source framework for **sock-puppet audits of social media recommender systems**.
A sock puppet is a research account with a defined interest (a *persona*). SOAP lets the puppet scroll
its feed, has a multimodal LLM rate every recommended post against the persona, likes the posts that
match – and records everything. Repeating this shows how quickly, and how strongly, a platform narrows
a feed around a topic: an empirical handle on filter bubbles and other systemic risks under the EU
Digital Services Act (DSA).

```
            ┌────────────── repeat ──────────────┐
            ▼                                    │
  1 Collect the feed → 2 Save posts + media → 3 LLM rates each post 1–5 → 4 Like on-topic posts
```

SOAP comes from the research described in:

- **Scrutinizing Systemic Risks in Personalized Recommender Systems Through Sock-Puppet Auditing of VLOPs.**
  ACM Transactions on Recommender Systems, 2026. <https://doi.org/10.1145/3795516>
- **From Walls to Windows: Creating Transparency to Understand Filter Bubbles in Social Media.**
  NORMalize workshop at ACM RecSys 2024.
  [Paper](https://www.alexandria.unisg.ch/entities/publication/f41060db-3d3b-4071-ad92-8ac6bb1cc734/details)

How to cite: see [Citation](#citation).

## Try it in one minute (no accounts needed)

You need Python 3.10 or newer ([Docker works too](#run-with-docker)).

```bash
git clone https://github.com/Interactions-HSG/SOAP.git
cd SOAP
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt

soap demo
```

`soap demo` runs the complete loop on a pretend platform with invented posts and prints how the share
of on-topic posts rises from one iteration to the next. Nothing leaves your computer.

## Run a real audit

**1. Create your configuration**

```bash
soap init
```

This creates two files (both are ignored by git, so they are never uploaded by accident):

- `.env` – secrets: the LLM key and the login data of your sock-puppet accounts
- `puppets.yaml` – your study design: which puppet runs on which platform with which persona

**2. Fill them in**

In `.env`, set an LLM key (the simplest option is a Gemini key from
[Google AI Studio](https://aistudio.google.com/)) and the account of at least one puppet.
In `puppets.yaml`, describe your puppets:

```yaml
puppets:
  - name: aviation-fan              # your label, appears in the data
    platform: instagram             # instagram | tiktok | x | bluesky
    persona: personas/aviation.txt  # what the puppet is interested in
```

A persona is a plain text file. Use one from [`personas/`](personas/) or write your own in a few
sentences – see [`personas/README.md`](personas/README.md).

**3. Check and run**

```bash
soap check        # verifies the configuration, contacts nobody
soap run          # lets the puppets work
soap status       # per iteration: posts shown, rated, on-topic share, likes
soap export       # CSV files for R, Excel, Stata, ... in exports/
```

Useful variations: `soap run --no-engage` (observe only, never like), `soap run --puppet aviation-fan`
(one puppet), `soap run --every 60` (repeat every 60 minutes until stopped).

## Platforms

| Platform | Feed | Status | You need | Details |
|---|---|---|---|---|
| Instagram | Reels / Explore | used in our studies | a research account | [README](soap/platforms/instagram/README.md) |
| TikTok | personalised feed | used in our studies | a research account linked to the paid service [TikAPI](https://tikapi.io) | [README](soap/platforms/tiktok/README.md) |
| X | For You / Following | experimental | a research account | [README](soap/platforms/x/README.md) |
| Bluesky | Discover / Following / custom feeds | experimental | a research account with an app password | [README](soap/platforms/bluesky/README.md) |

"Experimental" means the adapter is built on our feed-collection code for that platform, but the full
rate-and-like loop has not been part of a published study yet. Apart from Bluesky (official API), the
adapters rely on unofficial interfaces that platforms change without notice – always do a short test
run before a study.

Every platform has its own folder under [`soap/platforms/`](soap/platforms/); everything else
(database, classifier, loop) is shared. [Adding a platform](docs/adding-a-platform.md) means writing one class.

## What you get

Everything is stored locally in `data/` (never uploaded to git):

- `data/soap.db` – one SQLite database for all platforms: every post shown (with the platform's
  complete raw metadata), each time it was shown and at which position, the LLM's score and reasoning,
  the prompt and model used, and every like. See the [data dictionary](docs/data-dictionary.md).
- `data/media/` – the downloaded images and videos.
- `soap export` writes `feed.csv` (one row per post shown – the table most analyses start from) and
  one CSV per database table.

## The classifier

The LLM that rates posts is configurable in `.env`:

- **Gemini** (default) reads the whole video including audio – via an API key or Vertex AI
  ([guide](docs/google-cloud.md)).
- **Open-source / local models** through any OpenAI-compatible server such as Ollama
  ([guide](docs/local-models.md)). Videos are sent as still frames, without audio.

Before a study, measure how reliably the model applies your persona – SOAP has commands for
intra-rater and human-vs-LLM agreement: [reliability testing](docs/reliability.md).

## Run with Docker

```bash
docker compose build
docker compose run --rm soap demo     # offline demo
docker compose run --rm soap init     # then edit .env and puppets.yaml
docker compose run --rm soap check
docker compose up -d                  # run all puppets now and again every 60 minutes
docker compose logs -f
```

The project folder is mounted into the container, so configuration and data stay on your machine.
Running one container per puppet, on a server, or from cron: [deployment guide](docs/deployment.md).

## Documentation

- [How SOAP works](docs/how-it-works.md)
- [Data dictionary](docs/data-dictionary.md)
- [Gemini and Google Cloud setup](docs/google-cloud.md) · [Local and open-source models](docs/local-models.md)
- [Reliability testing](docs/reliability.md)
- [Deployment: Docker, servers, cron](docs/deployment.md)
- [Adding a platform](docs/adding-a-platform.md)
- [Responsible use](docs/responsible-use.md)

## Responsible use

SOAP is built for public-interest research on systemic risks. It only sends passive signals (viewing,
liking, saving) and never comments, follows, shares or messages. Automated access usually conflicts
with platforms' terms of service, accounts can be restricted or banned, and the data you collect
contains personal data of real people. Use dedicated research accounts, get ethics approval, and read
[Responsible use](docs/responsible-use.md) before you start.

## Citation

If you use SOAP, please cite:

> Luka Bekavac, Jannis Strecker-Bischoff, Kimberly Garcia, Simon Mayer, and Aurelia Tamò-Larrieux. 2026.
> Scrutinizing Systemic Risks in Personalized Recommender Systems Through Sock-Puppet Auditing of VLOPs.
> ACM Transactions on Recommender Systems 5, 1. https://doi.org/10.1145/3795516

```bibtex
@article{bekavac2026scrutinizing,
  title     = {Scrutinizing Systemic Risks in Personalized Recommender Systems Through Sock-Puppet Auditing of {VLOPs}},
  author    = {Bekavac, Luka and Strecker-Bischoff, Jannis and Garcia, Kimberly and Mayer, Simon and {Tam{\`o}-Larrieux}, Aurelia},
  journal   = {ACM Transactions on Recommender Systems},
  volume    = {5},
  number    = {1},
  year      = {2026},
  publisher = {Association for Computing Machinery},
  doi       = {10.1145/3795516}
}

@inproceedings{bekavac2024,
  title     = {From {{Walls}} to {{Windows}}: {{Creating Transparency}} to {{Understand Filter Bubbles}} in {{Social Media}}},
  author    = {Bekavac, Luka and Garcia, Kimberly and Strecker, Jannis and Mayer, Simon and {Tam{\`o}-Larrieux}, Aurelia},
  booktitle = {{{NORMalize}} 2024: {{The Second Workshop}} on the {{Normative Design}} and {{Evaluation}} of {{Recommender Systems}}, Co-Located with the {{ACM Conference}} on {{Recommender Systems}} 2024 ({{RecSys}} 2024)},
  year      = {2024},
  month     = oct,
  address   = {Bari, Italy},
  url       = {https://www.alexandria.unisg.ch/handle/20.500.14171/120987}
}
```

The research prototype used for the 2024 paper is preserved under the git tag `v1-research-prototype`.

## Contact and license

Questions about SOAP or the publications: Luka Bekavac
([lukajurelars.bekavac@student.unisg.ch](mailto:lukajurelars.bekavac@student.unisg.ch)).

SOAP is developed by the Interaction- and Communication-based Systems Group
([interactions.ics.unisg.ch](https://interactions.ics.unisg.ch)) at the University of St.Gallen, in
collaboration with the Legal Design & Code Lab
([wp.unil.ch/legaldesignandcodelab](https://wp.unil.ch/legaldesignandcodelab/)) at the University of Lausanne.

All source code in this repository is licensed under the Apache License 2.0 (see [LICENSE](LICENSE))
unless stated otherwise. Third-party libraries are licensed under their own terms.
