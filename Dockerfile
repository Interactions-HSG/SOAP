# SOAP - sock-puppet auditing of social media recommender systems
#
#   docker compose build
#   docker compose run --rm soap demo
#
# The image contains the code only. Your configuration (.env, puppets.yaml,
# personas/) and all collected data (data/) stay on your computer and are
# mounted into the container at /project - see docker-compose.yml.

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # the container may run under any user id (see docker-compose.yml)
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/.cache

# ffmpeg: video frames for local models, video download helpers
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/soap
COPY pyproject.toml README.md LICENSE ./
COPY soap ./soap
RUN pip install ".[gcs]"

# Examples, so that "soap init" works in an empty project folder too.
COPY .env.example puppets.example.yaml ./
COPY personas ./personas
ENV SOAP_EXAMPLES_DIR=/opt/soap

WORKDIR /project
ENTRYPOINT ["soap"]
CMD ["--help"]
