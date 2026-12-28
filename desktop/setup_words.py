"""The first-run setup's words: the launcher's wizard (desktop/wizard.py) and
the Web UI's setup page (auth.js) say each field in one sentence, kept in
sight, and the rest behind an ⓘ beside it (WIZARD-WORDS-1). The sentences
both surfaces say live here once; the page reads them from the node's
`/api/auth/status`, which it asks before it draws any form, so the words a
person must not miss are there before any sealed exchange is.

A pair is (sentence, more): `more` is what the ⓘ unfolds, None where there
is nothing more. The password block's own sentences — the meter, a door's,
the phrase's count, PASSWORD_NOTE — are password_strength's
(WIZARD-WORDS-1-PROPOSAL §2, §3).
"""

from desktop import password_strength
from desktop.console_command import IDENTITY_IN_CONTAINER, console_command

# Where a sentence is said: the wizard, on the computer that runs Sautium;
# the Web UI's page of a launcher's node, or of a Docker node
WIZARD, LAUNCHER_PAGE, DOCKER_PAGE = "wizard", "launcher", "docker"

NICKNAME = ("Latin letters, digits, - or _.", "It sits inside your invite code.")
NICKNAME_MINTED = "Left empty, this computer picks the name shown in the field."

PHRASE = "A phrase is drawn for you — keep it, write it down, or type your own."

# What the password field makes, typed (said in sight: it is the price)
PASSWORD_MAKES = ("This nickname and password make your identity on any machine — and so does anyone who "
                  "guesses them.")

# ...and empty: a random key. The sentence is a warning and stays in sight;
# where the key lives and how other browsers get in is the host's own
RANDOM_KEY = "No password: a random key nobody can make again, not even you — keep its identity file safe."
_RANDOM_MORE = {
    WIZARD: ("The key lives on this computer and in the identity file you export (Settings & Tools › "
             "Backup & Restore). Other browsers sign in with the pairing code this computer shows."),
    LAUNCHER_PAGE: ("It lives on the computer that runs Sautium and in the identity file you export there "
                    "(Settings & Tools › Backup & Restore). Other browsers sign in with the pairing code "
                    "that computer shows."),
    # Said before any browser is paired: the node's folder is not (B-303)
    DOCKER_PAGE: ("It lives on this node and in the identity file its console exports (on Linux, "
                  f"{console_command('identity export', None)}; elsewhere {IDENTITY_IN_CONTAINER}). "
                  "Other browsers sign in with the pairing "
                  f"code its console shows ({console_command('pair', None)}, or python -m pairing in its "
                  "container)."),
}

# The email: every clause of a VERIFIED address (a `method: email`
# certificate — no proof to mine, identity_proof; admitted while a peer's
# verifier is busy, identity_registry.admit; the mailbox's succession,
# birth_authority v4; invites by email, routers/p2p.invite_by_email), and
# nothing sends its code until the person asks in Profile
EMAIL_SENDER = "noreply@sautium.net"
_EMAIL_MORE = ("Sautium's mail service ({sender}) sends a 6-character code to it; until you enter that code "
               "the address does nothing. A verified address also lets you invite friends by email, keeps "
               "your standing if this {place} is lost and you make a new identity, and gets you in when "
               "other nodes are busy.")
EMAIL_WIZARD = "Verified after setup (More › Profile in the Web UI), it lets you invite friends by email."
EMAIL_PAGE = "Optional. Verified later in More › Profile, it spares this node its identity calculation."
# A node that never computes its identity (it runs no model): the email is
# the way to one — a warning, in sight
EMAIL_ROAD = ("This machine cannot compute its network identity: a verified email (More › Profile, after "
              "setup) gives it one.",
              "Without it Sautium still plays and organises your music, but cannot reach Support or be "
              "reached from outside your network.")
# The wizard's summary of an address typed and not verified (B-203): where
# and why, in sight
EMAIL_SUMMARY = "Verify it after setup in the Web UI (More › Profile) to invite friends by email."

# An account started over, its password lost before it had a key (B-702):
# what stays and what goes, said before the press by the launcher's window
# and the Web UI's form
ANEW_ASK = "Password lost?"
ANEW_CAN = "This account has no key yet, so you can start over, and your library stays."
ANEW_LOST = f"{ANEW_ASK} {ANEW_CAN}"
ANEW_IN_WINDOW = ("Press “Start over…” in Sautium's window, on the computer that runs it: Settings & Tools › "
                  "Backup & Restore.")
ANEW_TITLE = "Start the account over"
ANEW_WHY = ("“{username}” has no key yet: nothing was signed with it, and nobody in the network knows it. A new "
            "account can take its place.")
ANEW_STAYS = ("What stays: your library and its analysis, listening history, playlists and chats, settings, music "
              "folders, HQPlayer.")
ANEW_GOES = ("What goes: this account's nickname and password, its unfinished key, and every browser signed in to "
             "it.")
ANEW_NAMED = ("This node's records were signed by an identity that is gone. Its nickname and password bring it "
              "back. Any other pair makes a new identity, and you are asked before this node takes it.")
# Why an account was not started over after all, each where it is what happened
ANEW_TOO_LATE = ("The key of “{username}” was finished meanwhile, so the account stays. Sign in with its nickname "
                 "and password.")
ANEW_MEANWHILE = "This account was started over meanwhile. Sign in with the new nickname and password."
ANEW_TAKEN_BACK = "This account was taken back meanwhile, so there is nothing to start over: set Sautium up again."
# The same, said where a key made for the account waits for the owner's word
ANEW_KEY_UNUSED = "This account was started over meanwhile, so the key just made is not used."
ANEW_HAD_KEY = ("“{username}” had a key before, so the account stays. Sautium asks for its password again at its "
                "next start.")

# The summary's name of each AI provider the wizard offers
PROVIDERS = {"none": "None (built-in search)", "claude_code": "Claude Code", "codex": "OpenAI Codex",
             "anthropic": "Anthropic API", "openai": "OpenAI API"}


def anew_refused(error: Exception, username: str) -> str:
    """Why the account was not started over, by node_identity's refusal."""
    from desktop.node_identity import AccountGone, KeyExists
    if isinstance(error, KeyExists):
        return ANEW_TOO_LATE.format(username=username)
    return ANEW_TAKEN_BACK if isinstance(error, AccountGone) else ANEW_MEANWHILE


def random_key(where: str) -> tuple:
    return RANDOM_KEY, _RANDOM_MORE[where]


def email_more(where: str) -> str:
    return _EMAIL_MORE.format(sender=EMAIL_SENDER, place="computer" if where == WIZARD else "node")


def page_words(launcher: bool) -> dict:
    """What the Web UI's setup page and its password block say, for the
    host the node has (auth.js reads it from the status)."""
    where = LAUNCHER_PAGE if launcher else DOCKER_PAGE
    return {
        "nickname": list(NICKNAME),
        "phrase": PHRASE,
        "meter_more": password_strength.METER_MORE,
        "password_makes": PASSWORD_MAKES,
        "random_key": list(random_key(where)),
        "email": [EMAIL_PAGE, email_more(where)],
        "email_road": list(EMAIL_ROAD),
        "email_sender": EMAIL_SENDER,
        "anew": {"ask": ANEW_ASK, "can": ANEW_CAN, "in_window": ANEW_IN_WINDOW, "title": ANEW_TITLE,
                 "why": ANEW_WHY, "stays": ANEW_STAYS, "goes": ANEW_GOES, "named": ANEW_NAMED,
                 "too_late": ANEW_TOO_LATE},
    }
