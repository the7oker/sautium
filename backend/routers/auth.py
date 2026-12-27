"""Device authentication endpoints — how a browser earns a signing token.

Unauthenticated by necessity (a client with no token cannot sign yet), so
every route here is either read-only about *how* to log in, or itself the
credential check. See backend/device_auth.py for the model and for why the
brute-force defences differ between password and PIN.

Every route that carries a credential — a password or PIN in, a token out —
speaks the boxed envelope (`BoxedRequest` in, `{nonce, box}` out): the Web UI
rides plain HTTP, and the box is what keeps a LAN sniffer from reading the
exchange. `GET /handshake` mints the server half of one exchange; the
credential request that quotes it consumes it (device_auth "Credential
channel").

`boxed(Model)` is shared beyond these doors: every route elsewhere that
takes a secret typed in the Web UI (an AI key, a sign-in's code, the email's
code, a pasted invite link) takes its body through it — it guards the LAN's
wire (CLAUDE.md Security Posture rule 8). A paired browser is the owner
(STEP-UP-PIN-1 §7, 2026-12-01): only a change of who the node is asks again
(`vouch_identity`); the changes that act outside the node are said instead
(routers/settings.report_change).
"""

import asyncio
import logging
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

import device_auth
from auth_hmac import ensure_secret, secret_path
from db_pool import in_grant_lane
from desktop.console_command import INSTALLED_FOLDER, PAIR_IN_CONTAINER, Place, console_command
from desktop.node_identity import AccountReplaced, KeyExists

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _secret() -> bytes:
    # The same file main's middleware signs with (auth_hmac.secret_path),
    # read without importing the app: every handshake reads it now (its tag)
    return ensure_secret(secret_path())


class LoginRequest(BaseModel):
    # No username: the node has one account, and which one is not the
    # signer's choice — the server reads it from its own settings.
    password: str = Field(default="", max_length=256)


# A pairing code: 7 groups of 4 and their hyphens (device_auth.PIN_GROUPS)
PIN_MAX = 64


class PairRequest(BaseModel):
    code: str = Field(default="", max_length=PIN_MAX)


class ChangeIdentityRequest(BaseModel):
    username: str = Field(default="", max_length=32)
    # Empty = minted, as in the wizard: the identity stays this machine's.
    password: str = Field(default="", max_length=256)
    # The person's word for a password one GPU would find within a year,
    # given after the time was said (device_auth.check_new_password)
    keep: bool = False
    # The account's password as it is now — a device token alone does not
    # change who the node is. An anonymous account has none anyone knows:
    # its host vouches instead, by the pairing code it shows now.
    current_password: str = Field(default="", max_length=256)
    pin: str = Field(default="", max_length=PIN_MAX)


class EmptyPayload(BaseModel):
    pass


class BoxedRequest(BaseModel):
    """One sealed credential exchange: the handshake it answers (`eph`), the
    browser's own box key, and the nonce + ciphertext of the JSON payload."""
    eph: str = Field(max_length=64)
    client: str = Field(max_length=64)
    nonce: str = Field(max_length=64)
    # An invite link's welcome message (2000 characters, Cyrillic two bytes
    # each) rides one too
    box: str = Field(max_length=16384)


def _open(req: BoxedRequest, model):
    """The payload inside the box, validated as `model`, plus the reply
    sealer. A box that does not open is a 400 marked `channel` — a handshake
    the table has let go since, as often as a broken one: the page asks for
    a fresh one once; a payload of the wrong shape is the 422 the plain body
    used to get."""
    try:
        payload, reply = device_auth.unbox(req.eph, req.client, req.nonce, req.box)
    except device_auth.ChannelError as e:
        raise HTTPException(status_code=400, detail=str(e),
                            headers={"X-Sautium-Auth-Error": "channel"})
    try:
        return model.model_validate(payload), reply
    except ValidationError as e:
        # The refusal rides in the clear: it names the field, never what was in it
        raise HTTPException(status_code=422, detail=e.errors(include_url=False, include_input=False,
                                                             include_context=False))


_ENVELOPE = frozenset(BoxedRequest.model_fields)


def boxed(model):
    """The dependency of every route whose body rides the box (`model` is the
    payload's shape): the envelope opened (_open) and the reply sealer, as
    `(payload, reply)`. A body that is not an envelope is refused before it
    is read as anything — the 400 marked `unboxed` names no field of it:
    FastAPI's own 422 for a body of the wrong shape echoes the body back,
    which for a plain API key is the key."""
    async def opened(request: Request):
        try:
            body = await request.json()
        except (ValueError, RecursionError):        # nested deeper than the parser goes
            body = None
        if not isinstance(body, dict) or set(body) != _ENVELOPE:
            raise HTTPException(status_code=400,
                                detail="This is accepted only through the credential box — reload the page",
                                headers={"X-Sautium-Auth-Error": "unboxed"})
        try:
            envelope = BoxedRequest.model_validate(body)
        except ValidationError:
            raise HTTPException(status_code=400, detail="malformed envelope")
        return _open(envelope, model)
    return Depends(opened)


class IdentityWord(BaseModel):
    """What a payload carries for a decision on who the node is
    (device_auth.vouch_identity): the account's password, or on an anonymous
    account the pairing code its host shows now."""
    password: str = Field(default="", max_length=256)
    pin: str = Field(default="", max_length=PIN_MAX)


def host_code_needed(place: Place) -> str:
    """The refusal of a decision on who the node is, on an account with no
    password and no host's code: where the code comes from, said by what the
    node is and with its folder (the paired page's alone, B-303, B-318). A
    command said whole is the one to run; one said with where to run it
    keeps the container's way beside it. A launcher's window shows its own
    code. The page's note under the form is its twin (app-shell.js
    stepUpHostNote)."""
    said = console_command("pair", place)
    if said is None:
        where = ""
    elif said.endswith(INSTALLED_FOLDER):
        where = f" (on a Docker node, the link printed by {said}, or by {PAIR_IN_CONTAINER})"
    else:
        where = f" (the link printed by {said})"
    return (f"This node has no password: open this page from the computer that runs Sautium{where}, or scan its "
            "QR code, and do it within a few minutes")


async def vouch_identity(req: IdentityWord) -> None:
    """The person's own word, or the refusal that says what was missing: a
    403 marked `step-up` (the page asks again), 429 while the door waits out
    its delay, 503 when the node cannot derive now."""
    try:
        await device_auth.vouch_identity(req.password, req.pin)
    except device_auth.Busy:
        raise HTTPException(status_code=503, detail="busy", headers={"Retry-After": "5"})
    except device_auth.Shut as e:
        raise _shut(e)
    except device_auth.WrongPassword:
        raise HTTPException(status_code=403, detail="That is not this account's password",
                            headers={"X-Sautium-Auth-Error": "step-up"})
    except device_auth.WrongPin:
        from routers.host import console_place
        raise HTTPException(status_code=403, detail=host_code_needed(await asyncio.to_thread(console_place)),
                            headers={"X-Sautium-Auth-Error": "step-up"})
    except device_auth.OlderIdentity:
        raise _older()


def _older() -> HTTPException:
    """An identity made before SEC-S5: its password can no longer be checked."""
    return HTTPException(status_code=409, detail=device_auth.OlderIdentity.WORDS,
                         headers={"X-Sautium-Auth-Error": "older-identity"})


@router.get("/handshake")
async def handshake() -> dict:
    """The server half of one credential exchange, signed by the node's
    identity key so a browser that knows this node can tell it from something
    answering in its place. Unsigned while the node has no identity yet; its
    `tag` is the same under the device token, for a browser that holds one
    and pinned nothing yet (device_auth.open_channel)."""
    return device_auth.open_channel(_secret)


@router.get("/status")
async def auth_status() -> dict:
    """What this node accepts, so the UI knows which form to show. Says
    nothing secret — only whether an account exists to log into and whether a
    pairing PIN is currently outstanding."""
    configured = device_auth.account_configured()
    onboarding = not configured and not device_auth.identity_key_on_disk()
    begin_anew = device_auth.begin_anew_at()
    form = onboarding or begin_anew == "code"
    older = device_auth.older_identity()
    return {
        # An anonymous account (wizard, random password nobody has seen) is
        # configured and still has no password door. Reporting one sent the
        # UI to a prompt that could never be satisfied, on the very nodes the
        # PIN exists for. Nor has an identity made before SEC-S5: nothing
        # checks its password
        "password_login": device_auth.password_door(),
        # Where the account's key stands (device_auth.key_state): "ready",
        # "deriving", "another_identity", "interrupted", or None. Before the
        # key the node answers its handshake unsigned, and a browser signs in
        # all the same — it pins the node when the key is there
        "key": device_auth.key_state(),
        # Who makes an interrupted key: this node at a sign-in, or its launcher
        "key_here": device_auth.births_here(),
        "older_identity": older,
        # No account yet: the node cannot be signed into at all, so the UI
        # offers to create one. Never open over a key on disk, named or not.
        "onboarding": onboarding,
        # An account whose key has never existed: a lost password loses the
        # account alone, which is begun anew by the setup code ("code") or in
        # the launcher's window ("window"). `begin_anew_of`: that account, as
        # the request that replaces it names it
        "begin_anew": begin_anew,
        "begin_anew_of": device_auth.begin_anew_of() if begin_anew == "code" else None,
        # No identity, while the database says the node had one: the setup
        # brings that one back, and makes another only when told to
        "identity_missing": form and device_auth.identity_missing(),
        # A key with no account beside it: nothing here can sign a browser in
        "unnamed_key": not configured and device_auth.identity_key_on_disk(),
        "pairing_open": device_auth.pin_state() is not None,
        # A host that shows pairing codes (the launcher): without one the
        # account password is the only way in, so it is never minted away
        "pin_door": device_auth.pin_door(),
        # A launcher's node (its window, its identity folder) or a Docker
        # node (its console, its log): where its setup code and its pairing
        # code are found
        "launcher": device_auth.launcher_mode(),
        "username": device_auth.account_username(),
        # While the setup form is open: this node never earns its identity
        # by computing (it runs no model — routers/p2p._email_road), so the
        # form's optional email is the way to one, and says so
        "email_road": form and _runs_no_model(),
        # The setup's and the password block's sentences, one source with the
        # launcher's wizard (desktop/setup_words): here, so a form has them
        # before any sealed exchange — a node not yet accepted answers none
        "words": _page_words(),
    }


def _page_words() -> dict:
    from desktop import setup_words
    return setup_words.page_words(device_auth.launcher_mode())


def _runs_no_model() -> bool:
    import hardware_profile
    return not hardware_profile.resolve().ml_available


def signed_by(request: Request):
    """The digest of the device token the signing middleware checked this
    request against (auth_hmac: state.token_digest), or None for the host's
    own key: what an act that hands out a credential or ends the others'
    binds to (device_auth._signed_grant), and what a flow the request starts
    keeps, to end with that token (an agent's sign-in, the Last.fm flow)."""
    return request.state.token_digest if request.state.signer == "device" else None


def signed_out() -> HTTPException:
    """What an act refuses a token that ended before it: the signing
    middleware's own answer to a dead token, which the page reads as one."""
    return HTTPException(status_code=401, detail="this device was signed out",
                         headers={"X-Sautium-Auth-Error": "bad-sig"})


def act_as_signer(request: Request, act, *args):
    """`act(*args)`, a change that outlasts every sign-out, done under the
    token that signed `request` (device_auth.act_under), or refused as that
    token's death is at the door: every route of such a change calls its
    write through here, off the loop."""
    try:
        return device_auth.act_under(_secret(), signed_by(request), act, *args)
    except device_auth.SignedOut:
        raise signed_out() from None


@router.post("/sign-in-link")
async def sign_in_link(request: Request, opened=boxed(EmptyPayload)) -> dict:
    """Profile › "Add a device" (B-424): as it opens, a paired browser has
    the node make a sign-in link for another device — the owner's other
    browser, a friend's phone — and gets this node's own addresses as links
    carrying it, with their QR codes (device_links.py), on every node: one
    way, whatever the account. A signed route: the token is the owner
    (CLAUDE.md Security Posture rule 8), so the link gives nothing the
    browser could not give already. The code comes back sealed alone; one
    use, the host's code's minutes, one at a time, bound to the token that
    signed this request (device_auth.mint_link): one an epoch bump ended
    while it was on its way gets what the signature check would have said
    a moment later — that token is dead. Its making is the owner's own look
    at the sheet, not news; its use is (pair). A node that knows no address
    of its own mints nothing: no link would carry it."""
    import device_links as links
    _, reply = opened
    # The port the page reached the node on; a page that came through a
    # front (a name, the scheme's own port) is given the node's own door
    port = request.url.port or int(os.getenv("UVICORN_PORT") or 8800)
    if not await asyncio.to_thread(links._own_addresses):
        return reply({"links": [], "pair_seconds": 0})
    made = await asyncio.to_thread(device_auth.mint_link, _secret(), signed_by(request))
    if made is None:
        raise signed_out()
    return reply({"links": await asyncio.to_thread(links.links, port, made["code"]),
                  "pair_seconds": made["seconds"]})


class CreateAccountRequest(BaseModel):
    username: str = Field(default="", max_length=32)
    # Empty: no password — a random key, made at once (SEC-S5 §15, §20)
    password: str = Field(default="", max_length=256)
    # The email typed beside it, read here only as a word an attacker would
    # try first (the form sets it on the account once it exists)
    email: str = Field(default="", max_length=254)
    keep: bool = False
    # The code the node wrote to its log and its identity folder at start —
    # or a line pasted around it, which the code is read out of
    setup_code: str = Field(default="", max_length=256)
    # The owner's word, asked by the page after a refusal said so: an
    # identity other than the one this node's records were signed with
    new_identity: bool = False
    # The account begun anew over one whose key has never existed, its
    # password lost: which one goes (the status's `begin_anew_of`, as the
    # form was opened); empty from every other form
    anew: str = Field(default="", max_length=32)


@router.post("/create-account")
async def create_account(opened=boxed(CreateAccountRequest)) -> dict:
    """First-run setup for a node with no identity — the Docker case, where
    there is no launcher to show a pairing code and no password to know.

    Unsigned, because nothing exists yet to sign with; what stands in for
    a credential is the setup code the node wrote where only its owner
    reads (its log, its identity folder — device_auth.prepare_setup). An
    account that exists refuses a second call — but for `anew`, the account
    begun anew by the same code while its key has never existed
    (device_auth.begin_anew_at); once the key is there, that too.

    The account is the node's P2P identity, not a local login — so this also
    turns on sync, chat and analysis signing, which stay dark without one.

    On a node that lost its key (`identity_missing` in the status) the setup
    brings that identity back from its nickname and password. Whether the
    pair makes that identity is known when its key is made, minutes later:
    a pair that makes another waits for the owner's word (status `key`
    "another_identity", POST /new-identity) — or is made at once with
    `new_identity`, the page's "a new one" said before."""
    req, reply = opened
    try:
        # The check lives inside create_account, under its lock — testing it
        # out here as well would only re-open the race it exists to close.
        info = await device_auth.create_account(req.username, req.password, req.setup_code,
                                                req.new_identity, req.keep, req.email, req.anew)
    except device_auth.WeakPassword as e:
        return reply(_weak(e))
    except (KeyExists, AccountReplaced) as e:
        from desktop import setup_words
        raise HTTPException(status_code=409, detail=setup_words.anew_refused(e, device_auth.account_username()))
    except device_auth.AccountExists:
        raise HTTPException(status_code=409, detail="account already exists")
    except device_auth.WrongSetupCode:
        raise HTTPException(status_code=403, detail="That is not this node's setup code: the node writes a "
                                                    "new one at each start, to its log and its identity folder")
    except device_auth.Shut as e:
        raise HTTPException(status_code=429,
                            detail=f"Too many wrong setup codes: the next is taken in {e.seconds} s",
                            headers={"Retry-After": str(e.seconds), "X-Sautium-Auth-Error": "shut"})
    except ValueError as e:                       # username shape
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"account creation failed: {e}")
        raise HTTPException(status_code=500, detail="could not create account")
    # The account exists from now on, and this browser is signed in to it;
    # its key is made in the background, and what speaks for the node — the
    # chat client, the identity worker, the peer surface under the key — is
    # started when it lands (device_auth._key_arrived), with no restart.
    return reply({"token": device_auth.current_token(_secret()), **info})


class NewIdentityRequest(IdentityWord):
    make: bool
    # The person's word for a password one GPU would find within a year
    keep: bool = False


@router.post("/new-identity")
async def new_identity(opened=boxed(NewIdentityRequest)) -> dict:
    """The owner's word on the key the setup made, which is not the identity
    this node's records were signed with (status `key`:
    "another_identity"): make it the node's — those records are another
    author's from then on — or take the account back and set up again. Who
    the node is changes only on the person's own word: boxed, with the
    account's password (vouch_identity), and the answer sealed — a refusal of a
    weak password says something of the password."""
    req, reply = opened
    await vouch_identity(req)
    try:
        return reply(await device_auth.decide_new_identity(req.make, req.keep))
    except device_auth.NothingHeld:
        raise HTTPException(status_code=409, detail="no key waits for that answer")
    except device_auth.WeakPassword as e:
        return reply(_weak(e))


@router.post("/resume-key")
async def resume_key(opened=boxed(IdentityWord)) -> dict:
    """The account's password, asked by the page when its key's making was
    stopped (the identity line's "interrupted", device_auth.say_key_at_start):
    checked at the signed door, and the key is made again (password_tried's
    resume). 403 marked `step-up` for a wrong one, as every such word."""
    req, reply = opened
    await vouch_identity(req)
    return reply({"key": device_auth.key_state()})


def _weak(e: "device_auth.WeakPassword") -> dict:
    """A door's answer to a password under its edge, sealed: a 200 whose
    body says `password` — the time in the clear would tell a LAN listener
    the password is near the top of the lists. A refusal brings a phrase."""
    from desktop import password_strength
    said = dict(e.verdict)
    if said["zone"] == "refused":
        said["offer"] = password_strength.phrase_offer()
    return {"password": said}


class EstimateRequest(BaseModel):
    password: str = Field(default="", max_length=256)
    username: str = Field(default="", max_length=32)
    email: str = Field(default="", max_length=254)


# The setup form's meter is unsigned (no token exists yet): one estimate at a
# time for it, so a LAN neighbour buys at most one of zxcvbn's bounded runs
_setup_estimates = 0


@router.post("/setup-estimate")
async def setup_estimate(opened=boxed(EstimateRequest)) -> dict:
    """The first-run form's meter: the time one GPU would take to find the
    password typed, as the setup door will read it. Only while that door is
    open (device_auth.setup_open); the words an attacker tries first are what
    the request carries — the nickname and email typed beside it — never the
    node's own."""
    global _setup_estimates
    req, reply = opened
    if not device_auth.setup_open():
        raise HTTPException(status_code=409, detail="account already exists")
    if _setup_estimates:
        raise HTTPException(status_code=503, detail="busy", headers={"Retry-After": "1"})
    from desktop import password_strength
    _setup_estimates += 1
    try:
        return reply(await asyncio.to_thread(password_strength.verdict, req.password,
                                             (req.username, req.email)))
    finally:
        _setup_estimates -= 1


@router.post("/estimate")
async def estimate(opened=boxed(EstimateRequest)) -> dict:
    """The meter of a signed form (a new password for this account): as the
    setup's, with the account's own email among the words tried first."""
    req, reply = opened
    from desktop import password_strength
    return reply(await asyncio.to_thread(
        password_strength.verdict, req.password, (req.username, device_auth.account_email())))


@router.post("/setup-phrase")
async def setup_phrase(opened=boxed(EmptyPayload)) -> dict:
    """A phrase for the first-run form, drawn by `secrets` on the node, with
    the draw's own count; sealed, as a password is. Only while the setup's
    door is open."""
    _, reply = opened
    if not device_auth.setup_open():
        raise HTTPException(status_code=409, detail="account already exists")
    from desktop import password_strength
    return reply(password_strength.phrase_offer())


@router.post("/phrase")
async def phrase(opened=boxed(EmptyPayload)) -> dict:
    """A phrase for a signed form (a new password for this account)."""
    _, reply = opened
    from desktop import password_strength
    return reply(password_strength.phrase_offer())


def _shut(e: "device_auth.Shut") -> HTTPException:
    return HTTPException(status_code=429, detail="too many wrong passwords",
                         headers={"Retry-After": str(e.seconds), "X-Sautium-Auth-Error": "shut"})


@router.post("/login")
async def login(opened=boxed(LoginRequest)) -> dict:
    """Exchange the account password for a device token, through the
    password door: shut by wrong passwords it answers 429 before anything is
    derived; each wrong one is counted and told to the owner
    (device_auth.password_tried)."""
    req, reply = opened
    # Read before the password is: an account begun anew, or a password
    # changed, between the check and the answer gives its own token to nobody
    grant = device_auth._grant()
    try:
        ok = await device_auth.password_tried(req.password)
    except device_auth.Shut as e:
        raise _shut(e)
    except device_auth.Busy:
        raise HTTPException(status_code=503, detail="busy", headers={"Retry-After": "5"})
    except device_auth.OlderIdentity:
        raise _older()
    if not ok:
        raise HTTPException(status_code=401, detail="invalid credentials")
    # The first sign-in of this key's password since S2: its time, said
    # once when it is under a year (the page shows it, nothing keeps it)
    told = await asyncio.to_thread(device_auth.told_once, req.password)
    return reply({"token": device_auth.token_of(_secret(), grant),
                  **({"password": told} if told else {})})


@router.post("/pair")
async def pair(request: Request, opened=boxed(PairRequest)) -> dict:
    """Exchange a pairing code for a device token: the host's, which pairs
    until it expires, or a paired browser's sign-in link, which pairs once
    (device_auth.pair_with) into the token it was made under — and its use
    is said in its report, with the address where the node sees the real
    one: whether a device got in by a link is what its owner needs to know.
    A wrong code is told to the owner. `host` says which: only the host's
    code is a word for a change of who the node is (auth.js keeps it for
    that, vouch_identity takes no other)."""
    from routers.settings import _said_address, report_change
    req, reply = opened
    opened_by = await device_auth.pair_with(req.code)
    if opened_by is None:
        raise HTTPException(status_code=401, detail="invalid or expired code")
    door, grant = opened_by
    if door == "host":
        return reply({"token": device_auth.current_token(_secret()), "host": True})
    await asyncio.to_thread(report_change, "change.sign_in_link", _said_address(request))
    return reply({"token": device_auth.token_of(_secret(), grant), "host": False})


@router.post("/change-identity")
async def change_identity(opened=boxed(ChangeIdentityRequest)) -> dict:
    """A new name and/or password. The name and the password are both KDF
    inputs, so either change IS a new key: on a launcher friends are told by
    a notice the old key signed (its P2P manager; a Docker node sends none),
    a verified email has to be verified again from the new key (which is
    what makes the notary record succession), other devices sign in with the
    new pair, and every paired browser is out — this one gets a fresh token
    in the reply, like logout-all.

    Signature-protected (not whitelisted): only a paired browser or the
    host can rotate, and an account with a password has it typed again — an
    anonymous one carries the pairing code its host shows now — checked with
    the rotation, under its lock, before anything else is derived
    (device_auth.rotate_identity). Every host shows a pairing code (a
    Docker node's console since SEC-S5 §18), so a change to no password
    leaves a way in. Boxed all the same — the passwords go in and the new
    token comes out."""
    req, reply = opened
    username = req.username.strip()
    if not username:
        raise HTTPException(status_code=422, detail="Nickname required")
    try:
        info = await device_auth.rotate_identity(username, req.password, req.current_password, req.pin,
                                                 req.keep)
    except device_auth.WeakPassword as e:
        return reply(_weak(e))
    except device_auth.Busy:
        raise HTTPException(status_code=503, detail="busy", headers={"Retry-After": "5"})
    except device_auth.Shut as e:
        raise _shut(e)
    except device_auth.WrongPassword:
        raise HTTPException(status_code=403, detail="The current password is not this account's")
    except device_auth.WrongPin:
        raise HTTPException(status_code=403, detail="This node has no password: open this page from the "
                                                    "computer that runs Sautium, or scan its QR code, "
                                                    "and change it within a few minutes")
    except device_auth.OlderIdentity:
        raise _older()
    except device_auth.KeyBeingMade:
        raise HTTPException(status_code=409, detail="This node's key is being made: change it once that is done")
    except ValueError as e:                       # username shape / same pair
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    if info.get("key") == "deriving":
        # The new key is made in the background; the old identity signs in
        # with the old password until it lands, and then every browser — this
        # one too — signs in again with the new one (the epoch's bump)
        from config import settings
        return reply({"username": info["username"], "key": "deriving",
                      "restart_required": not settings.p2p_listen_port})
    from config import settings
    return reply({
        "token": device_auth.current_token(_secret()),
        "username": info["username"],
        "invite_code": info["invite_code"],
        "public_key_hex": info["public_key_hex"],
        "anonymous": info["anonymous"],
        "email_needs_verification": bool(info.get("email")),
        # The launcher restarts its P2P manager on the NOTIFY; a Docker
        # node serves its peer surface from this process: its certificate
        # and its request check follow the key at once
        # (main._peer_surface_follows_identity), its admission gate keeps the key the
        # start built it on.
        "restart_required": not settings.p2p_listen_port,
    })


@router.post("/logout-all")
async def logout_all(request: Request, opened=boxed(EmptyPayload)) -> dict:
    """Invalidate every device token, including the caller's — then hand the
    caller a fresh one so the browser that pressed the button stays signed in.
    Requires a valid signature, so only an already-authenticated client (or
    the host) can trigger it. The fresh token rides back in the box.

    Bound to the token that signed it (device_auth.sign_out_others). A token
    another sign-out or an identity change ended while this request's body
    was on its way is refused by the middleware (auth_hmac._token_ended).
    Two sign-outs signed by the one token can both pass it before either
    acts; the second's answer is `already`: no bump and no token. The others
    are out already. It is a 200, not the middleware's 401: the sign-out that
    came first may be another tab of this same browser, which shares its
    storage and so the new token. auth.js reads `already` as signed out
    where the stored token did not move on, and sends the tap once more
    under the token it holds where it did — as its fetch wrapper does with
    the middleware's 401 over a token that is no longer the stored one.
    On the grant lane, never queued behind the node's threads nor refused by
    its full pool: a change a signed-out device queued there meets the new
    epoch at its act (act_as_signer)."""
    _, reply = opened
    token = await in_grant_lane(device_auth.sign_out_others, _secret(), signed_by(request))
    return reply({"token": token} if token else {"already": True})


def _host_only(request: Request) -> None:
    """The pairing code is the host's to show: a request a browser's device
    token signed is refused — the code is what vouches for a browser, and
    for an identity change of an account with no password."""
    if getattr(request.state, "signer", None) != "host":
        raise HTTPException(status_code=403, detail="the host's own")


@router.get("/pin")
async def get_pin(request: Request) -> dict:
    """The pairing code to put on screen, with the deadline the host needs to
    schedule its own refresh. Idempotent: repeated calls return the same code
    while it lives, so the QR and the button that mints the URL cannot drift
    apart — asking used to replace it, which silently invalidated whatever was
    already drawn.

    Signed by the host alone (_host_only): the launcher holds the server
    secret; a browser's device token is refused."""
    _host_only(request)
    return await asyncio.to_thread(device_auth.current_pin)
