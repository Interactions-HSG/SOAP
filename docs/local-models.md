# Local and open-source models

SOAP can use any vision-capable model behind an **OpenAI-compatible API** – for example models
served by [Ollama](https://ollama.com/), vLLM, LM Studio or llama.cpp. Nothing is sent to a cloud
provider, which can matter for data protection.

## Example with Ollama

1. Install Ollama and download a vision model, e.g. `ollama pull qwen2.5vl` (any model that accepts
   images works; larger models rate more consistently).
2. Install [ffmpeg](https://ffmpeg.org/) (the Docker image already contains it).
3. Put into `.env`:

   ```
   SOAP_LLM_PROVIDER=openai
   OPENAI_BASE_URL=http://localhost:11434/v1
   SOAP_LLM_MODEL=qwen2.5vl
   SOAP_VIDEO_FRAMES=6
   ```

   From inside Docker use `http://host.docker.internal:11434/v1` instead.
4. Run `soap check`.

`OPENAI_API_KEY` is only needed for servers that require a key.

## What is different from Gemini

- **Videos become still images.** These models do not read video files, so SOAP extracts evenly
  spaced frames (`SOAP_VIDEO_FRAMES`, default 6) and sends them with the caption.
- **Audio is not analysed.** Speech and music – often decisive for political or news content – are
  invisible to the model.
- **Quality varies a lot between models.** Small models often ignore the answer format; such
  answers are stored with status `parse_error` and are never liked.

Ratings from different models are therefore not interchangeable. Run a
[reliability check](reliability.md) for the exact model you use and report it with your results.
