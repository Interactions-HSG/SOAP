"""The answer parser decides which posts get liked - it has to be right."""

import pytest

from soap.classifiers.base import build_prompt, parse_response
from soap.config import Persona
from soap.models import Post


@pytest.mark.parametrize(
    "answer, score, reasoning",
    [
        ("5:The video is entirely about aircraft.", 5, "The video is entirely about aircraft."),
        ('"4:Mostly about planes"', 4, "Mostly about planes"),
        ("  1 : unrelated cooking video\n", 1, "unrelated cooking video"),
        ("Score: 3: partly related", 3, "partly related"),
        ("**4**: shows a cockpit", 4, "shows a cockpit"),
        ("4/5: shows a cockpit", 4, "shows a cockpit"),
        ("0:Nothing to do with it", 0, "Nothing to do with it"),
        ("2 - only the caption mentions it", 2, "only the caption mentions it"),
        ('{"score": 5, "reasoning": "All kittens"}', 5, "All kittens"),
        ('```json\n{"score": 2, "reasoning": "barely"}\n```', 2, "barely"),
        ("3:Reasoning: half of it", 3, "half of it"),
    ],
)
def test_parse_valid_answers(answer, score, reasoning):
    assert parse_response(answer) == (score, reasoning)


def test_colons_inside_the_reasoning_do_not_confuse_the_parser():
    """The answer must be split at the FIRST separator: a reasoning with time
    stamps ("0:04 - ...") must not end up in the score."""
    answer = "1:Transcript: 0:00 - a girl is rescued. 0:04 - (woman screams) 1:02 - jet-ski holiday"
    score, reasoning = parse_response(answer)
    assert score == 1
    assert reasoning.startswith("Transcript: 0:00")
    assert reasoning.endswith("jet-ski holiday")


def test_score_mentioned_later_in_a_sentence_is_found():
    assert parse_response("I would give this a score of 4 because it shows planes.")[0] == 4


@pytest.mark.parametrize("answer", ["", "   ", None, "I cannot rate this video.", "7:out of range", "great video"])
def test_unparseable_answers_return_none(answer):
    assert parse_response(answer) is None


def test_simple_persona_is_wrapped_in_standard_instructions():
    persona = Persona(name="hiking", text="The user likes hiking.")
    post = Post(platform="demo", post_id="1", text="Summit day!", author="alpine_anna")
    prompt = build_prompt(persona, post, has_media=True)
    assert "The user likes hiking." in prompt
    assert "Summit day!" in prompt and "alpine_anna" in prompt
    assert "Score:Reasoning" in prompt
    assert "No image or video" not in prompt
    assert "No image or video" in build_prompt(persona, post, has_media=False)


def test_full_primer_prompt_is_used_verbatim():
    persona = Persona(name="legacy", text="Rate this. Post Description: {post_text}\nUsername: {creator_id}")
    post = Post(platform="demo", post_id="1", text=None, author=None)
    prompt = build_prompt(persona, post, has_media=True)
    assert prompt == "Rate this. Post Description: No description provided\nUsername: Unknown user"
    assert "based solely on text" in build_prompt(persona, post, has_media=False)


def test_captions_with_braces_do_not_break_the_prompt():
    persona = Persona(name="legacy", text="Post Description: {post_text} by {creator_id}")
    post = Post(platform="demo", post_id="1", text="look {here} {0}", author="a{b}")
    assert build_prompt(persona, post, has_media=True) == "Post Description: look {here} {0} by a{b}"


def test_numbered_list_answers_are_not_mistaken_for_a_score():
    """"1." at the start of an answer is a list number, not a rating of 1."""
    assert parse_response("1. Score: 4\n2. Reasoning: shows a cockpit")[0] == 4
    assert parse_response("1. 5\n2. The video is about planes") is None
