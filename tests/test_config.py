from pathlib import Path

import pytest

from soap.config import DEFAULT_GEMINI_MODEL, ConfigError, load_persona, load_puppets, load_settings


def write_puppets(project: Path, text: str) -> Path:
    path = project / "puppets.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_settings_defaults_and_env_file(project):
    (project / ".env").write_text("GEMINI_API_KEY=from-file\nSOAP_DATA_DIR=mydata\nEMPTY=\n", encoding="utf-8")
    settings = load_settings(project, environ={})
    assert settings.llm_provider == "gemini"
    assert settings.llm_model == DEFAULT_GEMINI_MODEL
    assert settings.gemini_api_key == "from-file"
    assert settings.data_dir == project / "mydata"
    assert settings.database_path == project / "mydata" / "soap.db"
    assert settings.get("EMPTY") is None


def test_real_environment_wins_over_env_file(project):
    (project / ".env").write_text("GEMINI_API_KEY=from-file\n", encoding="utf-8")
    settings = load_settings(project, environ={"GEMINI_API_KEY": "from-env"})
    assert settings.gemini_api_key == "from-env"


def test_secrets_are_not_in_the_repr(project):
    settings = load_settings(project, environ={"GEMINI_API_KEY": "s3cret", "SOAP_PROXY": "http://u:pw@h:1"})
    assert "s3cret" not in repr(settings)
    assert "pw@" not in repr(settings)


def test_unknown_provider_is_rejected(project):
    with pytest.raises(ConfigError, match="SOAP_LLM_PROVIDER"):
        load_settings(project, environ={"SOAP_LLM_PROVIDER": "chatgpt"})


def test_load_puppets_applies_defaults_and_overrides(project, make_settings):
    settings = make_settings(INSTAGRAM_2_USERNAME="u", INSTAGRAM_2_PASSWORD="p", SOAP_PROXY="http://global")
    write_puppets(
        project,
        """
defaults:
  iterations: 5
  like_threshold: 3
  options: {delay: 1}
puppets:
  - name: first
    platform: instagram
    persona: personas/kittens.txt
  - name: second
    platform: Instagram
    persona: personas/kittens.txt
    account: instagram_2
    iterations: 1
    engage: false
    options: {feed: explore}
""",
    )
    first, second = load_puppets("puppets.yaml", settings)
    assert (first.account, first.iterations, first.like_threshold, first.engage) == ("INSTAGRAM", 5, 3, True)
    assert first.options == {"delay": 1}
    assert (second.account, second.iterations, second.engage) == ("INSTAGRAM_2", 1, False)
    assert second.options == {"delay": 1, "feed": "explore"}
    assert second.credential(settings, "USERNAME") == "u"
    assert second.proxy(settings) == "http://global"
    with pytest.raises(ConfigError, match="INSTAGRAM_PASSWORD"):
        first.credential(settings, "PASSWORD")
    assert first.credential(settings, "PASSWORD", required=False) is None


@pytest.mark.parametrize(
    "body, message",
    [
        ("puppets: []", "does not define any puppets"),
        ("puppets:\n  - {name: a, platform: myspace, persona: personas/kittens.txt}", "not supported"),
        ("puppets:\n  - {name: a, platform: x, persona: personas/missing.txt}", "persona file not found"),
        ("puppets:\n  - {name: 'bad name!', platform: x, persona: personas/kittens.txt}", "needs a 'name'"),
        ("puppets:\n  - {name: a, platform: x, persona: personas/kittens.txt, like_threshold: 9}", "between 1 and 5"),
        ("puppets:\n  - {name: a, platform: x, persona: personas/kittens.txt, pasword: x}", "unknown setting"),
        (
            "puppets:\n  - {name: a, platform: x, persona: personas/kittens.txt}\n"
            "  - {name: a, platform: x, persona: personas/kittens.txt}",
            "must be unique",
        ),
        ("just text", "list called 'puppets'"),
        ("puppets: [1, 2", "not valid YAML"),
    ],
)
def test_invalid_puppet_files_give_helpful_errors(project, make_settings, body, message):
    write_puppets(project, body)
    with pytest.raises(ConfigError, match=message):
        load_puppets("puppets.yaml", make_settings())


def test_missing_puppet_file_points_to_soap_init(project, make_settings):
    with pytest.raises(ConfigError, match="soap init"):
        load_puppets("puppets.yaml", make_settings())


def test_persona_comments_are_stripped(project):
    path = project / "personas" / "p.txt"
    path.write_text("# a comment\n\nLikes {post_text}\n  # another\n", encoding="utf-8")
    persona = load_persona(path)
    assert persona.name == "p"
    assert persona.text == "Likes {post_text}"
    assert persona.is_full_prompt
    path.write_text("# only a comment\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="empty"):
        load_persona(path)


def test_shipped_example_files_are_valid():
    """The examples in the repository must load without errors."""
    root = Path(__file__).resolve().parent.parent
    settings = load_settings(root, environ={"SOAP_LLM_PROVIDER": "mock"}, env_file=root / ".env.example")
    puppets = load_puppets(root / "puppets.example.yaml", settings)
    assert puppets and puppets[0].platform == "instagram"
    for persona_file in (root / "personas").glob("*.txt"):
        assert load_persona(persona_file).text


def test_empty_option_values_count_as_not_set(make_puppet):
    puppet = make_puppet("demo", options={"feed": None, "seed": 0})
    assert puppet.option("feed", "reels") == "reels"
    assert puppet.option("seed", 7) == 0
    assert puppet.option("missing") is None
