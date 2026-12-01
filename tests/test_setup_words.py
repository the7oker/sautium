"""The first-run setup's words (desktop/setup_words, WIZARD-WORDS-1): one
source for the launcher's wizard and the Web UI's setup page where they say
the same, and every sentence true of what the code does.

- The email: a typed address is not a verified one, and nothing in the setup
  verifies it. Every gain the words name — no identity calculation, invites
  by email, standing kept across a new identity, a way in while peers are
  busy — is a verified address's, said as such; the summary says where to
  verify (B-203). The old hint's claims ("admits you at once", "priority
  access", "Friends find you by it") are gone from both surfaces.
- The summary names every provider the wizard offers (a Codex pick read
  "codex"), and no word names a model the provider does not run.
These read the words and the sources as text: the lab image has no Tk.
"""

import re

from desktop import setup_words
from tests.conftest import REPO_ROOT

WIZARD = (REPO_ROOT / "desktop" / "wizard.py").read_text(encoding="utf-8")
AUTH = (REPO_ROOT / "backend" / "static" / "auth.js").read_text(encoding="utf-8")
SHELL = (REPO_ROOT / "backend" / "static" / "app-shell.js").read_text(encoding="utf-8")


def _all_words() -> list:
    out = []
    for launcher in (True, False):
        for value in setup_words.page_words(launcher).values():
            out += value if isinstance(value, list) else [value]
    return out + [setup_words.EMAIL_WIZARD, setup_words.email_more(setup_words.WIZARD),
                  setup_words.EMAIL_SUMMARY, *setup_words.random_key(setup_words.WIZARD)]


def test_the_email_s_gains_are_a_verified_address_s():
    for says in (setup_words.EMAIL_WIZARD, setup_words.EMAIL_PAGE):
        assert says.startswith(("Verified", "Optional. Verified")) and "More › Profile" in says
    for where in (setup_words.WIZARD, setup_words.LAUNCHER_PAGE, setup_words.DOCKER_PAGE):
        more = setup_words.email_more(where)
        assert "until you enter that code the address does nothing" in more
        assert "A verified address also lets you invite friends by email" in more
        assert setup_words.EMAIL_SENDER in more
    assert "Verify it after setup in the Web UI (More › Profile)" in setup_words.EMAIL_SUMMARY


def test_no_word_claims_what_an_unverified_address_does_not_do():
    stale = ("admits you at once", "priority access", "Friends find you by it", "no proof of work",
             "mailbox carries your standing")
    for text in [*_all_words(), WIZARD, AUTH]:
        for claim in stale:
            assert claim not in text, claim


def test_the_wizard_says_no_email_verified_it_never_verifies():
    assert "email_verified" not in WIZARD
    assert '"Email", f"{account[\'email\']} — not verified yet", setup_words.EMAIL_SUMMARY' in WIZARD


def test_the_summary_names_every_provider_the_wizard_offers():
    offered = set(re.findall(r'value="(\w+)",\s*command=self\._update_provider_fields', WIZARD))
    assert offered == {"none", "claude_code", "codex", "anthropic", "openai"}
    assert set(setup_words.PROVIDERS) == offered
    assert "setup_words.PROVIDERS.get(provider, provider)" in WIZARD
    assert "GPT-4" not in WIZARD


def test_the_wizard_holds_no_copy_of_the_shared_words():
    """The sentences both surfaces say come from the module: the wizard
    reads them, never restates them."""
    for shared in (setup_words.PASSWORD_MAKES, setup_words.RANDOM_KEY, setup_words.PHRASE,
                   setup_words.NICKNAME[1], setup_words.EMAIL_WIZARD, setup_words.EMAIL_SUMMARY):
        assert shared not in WIZARD and shared not in AUTH and shared not in SHELL
    assert "it sits inside your invite code" not in SHELL      # Profile's change sheet reads the node's
