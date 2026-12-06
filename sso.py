"""
sso.py - PyBank 1.6 (launch part): customers sign in with Google, Microsoft, Apple, Facebook, Yandex
or GitHub. (The same module as in my Yo Delivery, CalcWise and TaskFlow projects, so all four sites check the providers in
exactly the same way. The first part of 1.4 had only Google and Microsoft, in oidc.py.)

A button is shown only when the keys of that provider are set (server secrets, never in the code):

    GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET
    MICROSOFT_CLIENT_ID, MICROSOFT_CLIENT_SECRET            (MICROSOFT_TENANT, default "common")
    APPLE_CLIENT_ID (the Services ID), APPLE_TEAM_ID, APPLE_KEY_ID, APPLE_PRIVATE_KEY (the .p8 text)
    FACEBOOK_CLIENT_ID, FACEBOOK_CLIENT_SECRET
    YANDEX_CLIENT_ID, YANDEX_CLIENT_SECRET
    GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET

Redirect address to register at each provider:  https://michel-pybank.fly.dev/auth/sso/<provider>/callback

Two kinds of providers:
  * OpenID Connect (Google, Microsoft, Apple): the answer is an ID token (a JWT). It is checked here: RS256 / ES256
    signature with the provider's published keys, issuer, audience, expiry and the nonce we sent.
  * OAuth 2 with a profile address (Facebook, Yandex, GitHub): the access token is used once to read the profile.
Always: a random "state" against forged answers, and PKCE where the provider supports it.
"""

import base64
import hashlib
import json
import secrets
import time
import urllib.parse
import urllib.request

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature, encode_dss_signature

PROVIDERS = {
    "google": {"name": "Google", "kind": "oidc", "pkce": True,
               "auth": "https://accounts.google.com/o/oauth2/v2/auth", "token": "https://oauth2.googleapis.com/token",
               "jwks": "https://www.googleapis.com/oauth2/v3/certs",
               "issuers": ("https://accounts.google.com", "accounts.google.com"), "scope": "openid email profile"},
    "microsoft": {"name": "Microsoft", "kind": "oidc", "pkce": True,
                  "auth": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
                  "token": "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
                  "jwks": "https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys",
                  "issuers": ("https://login.microsoftonline.com/{tid}/v2.0",), "scope": "openid email profile"},
    "apple": {"name": "Apple", "kind": "oidc", "pkce": False, "form_post": True,
              "auth": "https://appleid.apple.com/auth/authorize", "token": "https://appleid.apple.com/auth/token",
              "jwks": "https://appleid.apple.com/auth/keys", "issuers": ("https://appleid.apple.com",),
              "scope": "name email"},
    "facebook": {"name": "Facebook", "kind": "oauth", "pkce": True,
                 "auth": "https://www.facebook.com/v19.0/dialog/oauth",
                 "token": "https://graph.facebook.com/v19.0/oauth/access_token",
                 "profile": "https://graph.facebook.com/me?fields=id,name,email", "scope": "email public_profile"},
    "yandex": {"name": "Yandex", "kind": "oauth", "pkce": True,
               "auth": "https://oauth.yandex.ru/authorize", "token": "https://oauth.yandex.ru/token",
               "profile": "https://login.yandex.ru/info?format=json", "scope": "login:email login:info"},
    "github": {"name": "GitHub", "kind": "oauth", "pkce": True,
               "auth": "https://github.com/login/oauth/authorize", "token": "https://github.com/login/oauth/access_token",
               "profile": "https://api.github.com/user", "emails": "https://api.github.com/user/emails",
               "scope": "read:user user:email"},
}
ORDER = ("google", "microsoft", "apple", "facebook", "yandex", "github")


class SignInError(Exception):
    pass


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64url_decode(text):
    text = text if isinstance(text, str) else text.decode()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def config(env, name):
    p = PROVIDERS.get(name)
    if not p:
        return None
    up = name.upper()
    cid = env.get(f"{up}_CLIENT_ID", "")
    if name == "apple":
        if not (cid and env.get("APPLE_TEAM_ID") and env.get("APPLE_KEY_ID") and env.get("APPLE_PRIVATE_KEY")):
            return None
        secret = None                                        # made fresh for every token request
    else:
        secret = env.get(f"{up}_CLIENT_SECRET", "")
        if not (cid and secret):
            return None
    tenant = env.get("MICROSOFT_TENANT", "common") or "common"
    return dict(p, id=name, client_id=cid, client_secret=secret, env=env,
                **{k: p[k].replace("{tenant}", tenant) for k in ("auth", "token", "jwks") if k in p})


def enabled(env):
    return [c for c in (config(env, n) for n in ORDER) if c]


# ------------------------------------------------------------------ Apple: the client secret is a short JWT (ES256)
def es256_sign(private_pem, data):
    key = serialization.load_pem_private_key(private_pem.encode() if isinstance(private_pem, str) else private_pem, None)
    r, s = decode_dss_signature(key.sign(data, ec.ECDSA(hashes.SHA256())))
    return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def apple_client_secret(env, now=None):
    now = int(now or time.time())
    head = b64url(json.dumps({"alg": "ES256", "kid": env["APPLE_KEY_ID"]}).encode())
    body = b64url(json.dumps({"iss": env["APPLE_TEAM_ID"], "iat": now, "exp": now + 600,
                              "aud": "https://appleid.apple.com", "sub": env["APPLE_CLIENT_ID"]}).encode())
    pem = env["APPLE_PRIVATE_KEY"].replace("\\n", "\n")
    return f"{head}.{body}.{b64url(es256_sign(pem, f'{head}.{body}'.encode()))}"


# ------------------------------------------------------------------ the flow
def start(cfg, redirect_uri):
    """(address to send the browser to, values to keep in the session)."""
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    q = {"client_id": cfg["client_id"], "response_type": "code", "scope": cfg["scope"],
         "redirect_uri": redirect_uri, "state": state}
    if cfg["kind"] == "oidc":
        q["nonce"] = nonce
    if cfg.get("pkce"):
        q.update(code_challenge=b64url(hashlib.sha256(verifier.encode()).digest()), code_challenge_method="S256")
    if cfg.get("form_post"):
        q["response_mode"] = "form_post"                   # Apple sends name and email with a POST
    if cfg["id"] in ("google", "microsoft"):
        q["prompt"] = "select_account"
    return cfg["auth"] + "?" + urllib.parse.urlencode(q), {
        "provider": cfg["id"], "state": state, "nonce": nonce, "verifier": verifier, "at": int(time.time())}


def _json(http, req):
    with (http or urllib.request.urlopen)(req, timeout=15) as resp:
        return json.loads(resp.read().decode("utf-8"))


def exchange(cfg, code, verifier, redirect_uri, http=None):
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri, "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"] or apple_client_secret(cfg["env"])}
    if cfg.get("pkce"):
        form["code_verifier"] = verifier
    req = urllib.request.Request(cfg["token"], data=urllib.parse.urlencode(form).encode(), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"})
    data = _json(http, req)
    if "error" in data:
        raise SignInError("The provider refused the sign-in.")
    return data


def public_key(jwk):
    if jwk.get("kty") == "RSA":
        n = int.from_bytes(b64url_decode(jwk["n"]), "big")
        e = int.from_bytes(b64url_decode(jwk["e"]), "big")
        return rsa.RSAPublicNumbers(e, n).public_key()
    if jwk.get("kty") == "EC" and jwk.get("crv") == "P-256":
        x, y = (int.from_bytes(b64url_decode(jwk[k]), "big") for k in ("x", "y"))
        return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    raise SignInError("Unknown key type.")


def verify_jwt(token, jwks, allowed=("RS256", "ES256")):
    try:
        head_b, body_b, sig_b = token.split(".")
        head, claims = json.loads(b64url_decode(head_b)), json.loads(b64url_decode(body_b))
    except Exception:
        raise SignInError("The ID token is not valid.")
    alg = head.get("alg")
    if alg not in allowed:
        raise SignInError("The ID token uses a signature we do not accept.")
    jwk = next((k for k in jwks.get("keys", []) if k.get("kid") == head.get("kid")), None)
    if not jwk:
        raise SignInError("The key of the ID token is unknown.")
    key, signed, sig = public_key(jwk), f"{head_b}.{body_b}".encode(), b64url_decode(sig_b)
    try:
        if alg == "RS256":
            key.verify(sig, signed, padding.PKCS1v15(), hashes.SHA256())
        else:
            if len(sig) != 64:
                raise ValueError
            der = encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
            key.verify(der, signed, ec.ECDSA(hashes.SHA256()))
    except Exception:
        raise SignInError("The signature of the ID token is wrong.")
    return claims


def check_claims(cfg, claims, nonce, now=None):
    now = now or time.time()
    issuers = [i.replace("{tid}", str(claims.get("tid", ""))) for i in cfg["issuers"]]
    aud = claims.get("aud")
    if claims.get("iss") not in issuers:
        raise SignInError("The ID token comes from another issuer.")
    if aud != cfg["client_id"] and not (isinstance(aud, list) and cfg["client_id"] in aud):
        raise SignInError("The ID token is for another application.")
    if float(claims.get("exp", 0)) < now - 60:
        raise SignInError("The ID token has expired.")
    if claims.get("nonce") != nonce:
        raise SignInError("The sign-in answer does not match this browser.")
    email = str(claims.get("email") or claims.get("preferred_username") or "").strip().lower()
    verified = claims.get("email_verified")
    if cfg["id"] == "microsoft" and verified is None:
        verified = bool(email)                                 # managed by the company or by Microsoft
    verified = verified in (True, "true")
    return {"subject": str(claims.get("sub", "")), "email": email, "verified": verified and "@" in email,
            "name": str(claims.get("name") or "").strip()}


def read_profile(cfg, access_token, http=None):
    auth = f"OAuth {access_token}" if cfg["id"] == "yandex" else f"Bearer {access_token}"
    hdr = {"Authorization": auth, "Accept": "application/json", "User-Agent": "PyBank-SignIn"}
    p = _json(http, urllib.request.Request(cfg["profile"], headers=hdr))
    if cfg["id"] == "yandex":
        email = p.get("default_email") or (p.get("emails") or [""])[0]
        return {"subject": str(p.get("id", "")), "email": str(email).lower(), "verified": bool(email),
                "name": p.get("real_name") or p.get("display_name") or ""}
    if cfg["id"] == "github":
        email, verified = "", False
        for e in _json(http, urllib.request.Request(cfg["emails"], headers=hdr)):
            if e.get("primary"):
                email, verified = str(e.get("email", "")).lower(), bool(e.get("verified"))
        return {"subject": str(p.get("id", "")), "email": email, "verified": verified and bool(email),
                "name": p.get("name") or p.get("login") or ""}
    email = str(p.get("email") or "").lower()                   # Facebook gives only a confirmed address
    return {"subject": str(p.get("id", "")), "email": email, "verified": bool(email), "name": p.get("name") or ""}


def finish(cfg, saved, args, redirect_uri, http=None):
    """The callback: check the answer and return {"subject", "email", "verified", "name"} of the person."""
    if args.get("error"):
        raise SignInError("Sign-in was cancelled.")
    if not saved or saved.get("provider") != cfg["id"] or not secrets.compare_digest(str(saved.get("state", "")),
                                                                                    str(args.get("state", ""))):
        raise SignInError("The sign-in answer does not match this browser. Please try again.")
    if time.time() - saved.get("at", 0) > 600:
        raise SignInError("The sign-in took too long. Please try again.")
    tokens = exchange(cfg, args.get("code", ""), saved["verifier"], redirect_uri, http)
    if cfg["kind"] == "oidc":
        if "id_token" not in tokens:
            raise SignInError("The provider did not send an ID token.")
        jwks = _json(http, urllib.request.Request(cfg["jwks"], headers={"Accept": "application/json"}))
        who = check_claims(cfg, verify_jwt(tokens["id_token"], jwks), saved["nonce"])
        if cfg["id"] == "apple" and args.get("user"):          # Apple sends the name only the first time
            try:
                n = json.loads(args["user"]).get("name") or {}
                who["name"] = " ".join(x for x in (n.get("firstName"), n.get("lastName")) if x) or who["name"]
            except ValueError:
                pass
    else:
        if "access_token" not in tokens:
            raise SignInError("The provider did not send an access token.")
        who = read_profile(cfg, tokens["access_token"], http)
    if not who["subject"]:
        raise SignInError("The provider did not say who you are.")
    return who
