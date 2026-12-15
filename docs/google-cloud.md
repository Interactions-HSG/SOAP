# Gemini and Google Cloud setup

SOAP's default classifier is Google Gemini because it analyses complete videos including the audio
track. There are two ways to connect; you only need one.

## Option A – API key (recommended to start)

1. Open [Google AI Studio](https://aistudio.google.com/) and create an API key.
2. Put it into `.env`:

   ```
   SOAP_LLM_PROVIDER=gemini
   GEMINI_API_KEY=your-key
   ```

3. Run `soap check`.

No cloud project, bucket or billing setup inside Google Cloud is required. Videos up to about 15 MB
are sent directly with the request; larger files are uploaded through Gemini's Files API
automatically. Check the current prices and data-use terms of the tier you use (free tiers may use
submitted content to improve Google's products – usually not acceptable for research data).

## Option B – Vertex AI (Google Cloud project)

Use this if your institution works with Google Cloud, or if you need data-processing terms and
regions under your control. This is the setup of the original SOAP studies.

1. Create a Google Cloud project and enable the Vertex AI API.
2. Authenticate, either with `gcloud auth application-default login` on your computer, or with a
   service-account key file (the account needs the role *Vertex AI User*).
3. Put into `.env` (leave `GEMINI_API_KEY` empty):

   ```
   SOAP_LLM_PROVIDER=gemini
   GOOGLE_CLOUD_PROJECT=your-project-id
   GOOGLE_CLOUD_LOCATION=global
   GOOGLE_APPLICATION_CREDENTIALS=secrets/vertex-key.json   # only when using a key file
   ```

   A relative path is relative to the project folder. The folder `secrets/` and files named
   `*credentials*.json` or `*service-account*.json` are ignored by git.
   With Docker, the project folder is mounted at `/project`, so a relative path keeps working.

## Optional: copy media to a storage bucket

```
SOAP_GCS_BUCKET=your-bucket-name
```

Every downloaded image/video is then also uploaded to that bucket under
`<platform>/<puppet>/<file>`; the local copy in `data/media/` is always kept. With Vertex AI the
bucket is also used to hand files larger than 15 MB to the model. The authenticated account needs
write access to the bucket (for example the role *Storage Object User* on that bucket).

## Choosing the model

`SOAP_LLM_MODEL` selects the model; leave it empty for SOAP's default (shown by `soap check`).
Google retires model versions regularly – the published SOAP studies used Gemini 1.5 Flash and
2.5 Flash, which are no longer available. For a study:

- fix the model name explicitly in `.env` and report it (it is stored with every rating);
- run a [reliability check](reliability.md) with exactly that model and your persona;
- do not switch models in the middle of a data collection.

SOAP sends the same generation settings as the published studies (temperature 1.0, top-p 0.95) and
switches the provider's content filters off, because an audit has to be able to rate problematic
content. If the model still refuses, the post is stored with status `blocked` and is not liked.
