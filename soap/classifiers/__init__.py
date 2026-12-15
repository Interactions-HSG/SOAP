"""Classifiers: the multimodal LLMs that rate posts against a persona."""

from __future__ import annotations

from soap.classifiers.base import BlockedResponse, Classifier, build_prompt, parse_response
from soap.config import ConfigError, Settings


def build_classifier(settings: Settings) -> Classifier:
    """Create the classifier selected with ``SOAP_LLM_PROVIDER`` in ``.env``."""
    provider = settings.llm_provider
    if provider == "gemini":
        from soap.classifiers.gemini import GeminiClassifier

        return GeminiClassifier(settings)
    if provider == "openai":
        from soap.classifiers.openai_compatible import OpenAICompatibleClassifier

        return OpenAICompatibleClassifier(settings)
    if provider == "mock":
        from soap.classifiers.mock import MockClassifier

        return MockClassifier()
    raise ConfigError(f"Unknown SOAP_LLM_PROVIDER '{provider}'")


__all__ = ["BlockedResponse", "Classifier", "build_classifier", "build_prompt", "parse_response"]
