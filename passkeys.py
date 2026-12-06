"""
passkeys.py - sign-in with a passkey (WebAuthn), PyBank 1.6 (launch part; the same module as in CalcWise 1.5).

A passkey is a key pair made by the phone, the computer or a security key. The private key never leaves the device;
the device asks for a fingerprint, the face or the screen lock before it signs. PyBank keeps only the public key.

Registration:  options() -> navigator.credentials.create() in the browser -> verify_registration()
Sign-in:       options()  -> navigator.credentials.get() in the browser    -> verify_assertion()

Checked every time: the challenge (random, used once, valid 5 minutes), the type, the origin of the page, the hash
of the site name (rp id), the "user present" flag, the signature (ES256 or RS256) and the signature counter.
The attestation (who made the device) is not needed for a website like this, so every format is accepted as "none".
"""

import base64
import hashlib
import json
import secrets
import struct
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

ES256, RS256 = -7, -257
CHALLENGE_SECONDS = 300


class PasskeyError(ValueError):
    pass


def b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64u(text):
    text = str(text or "")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


# ------------------------------------------------------------------ a small CBOR reader (RFC 8949), enough for WebAuthn
def cbor_decode(data, pos=0):
    """(value, next position)."""
    if pos >= len(data):
        raise PasskeyError("The answer of the device is cut off.")
    first = data[pos]
    major, info = first >> 5, first & 31
    pos += 1
    if info < 24:
        arg = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if pos + size > len(data):
            raise PasskeyError("The answer of the device is cut off.")
        arg = int.from_bytes(data[pos:pos + size], "big")
        pos += size
    else:
        raise PasskeyError("The answer of the device cannot be read.")
    if major == 0:
        return arg, pos
    if major == 1:
        return -1 - arg, pos
    if major in (2, 3):
        if pos + arg > len(data):
            raise PasskeyError("The answer of the device is cut off.")
        raw = data[pos:pos + arg]
        return (bytes(raw) if major == 2 else raw.decode("utf-8")), pos + arg
    if major == 4:
        out = []
        for _ in range(arg):
            v, pos = cbor_decode(data, pos)
            out.append(v)
        return out, pos
    if major == 5:
        out = {}
        for _ in range(arg):
            k, pos = cbor_decode(data, pos)
            v, pos = cbor_decode(data, pos)
            out[k] = v
        return out, pos
    if major == 7 and info in (20, 21, 22):
        return {20: False, 21: True, 22: None}[info], pos
    raise PasskeyError("The answer of the device cannot be read.")


def cose_to_pem(cose):
    """(PEM of the public key, algorithm) from a COSE key."""
    alg = cose.get(3)
    if cose.get(1) == 2 and alg == ES256 and cose.get(-1) == 1:
        x, y = cose.get(-2), cose.get(-3)
        if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == len(y) == 32):
            raise PasskeyError("The key of the device is not valid.")
        key = ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
    elif cose.get(1) == 3 and alg == RS256:
        n, e = cose.get(-1), cose.get(-2)
        if not (isinstance(n, bytes) and isinstance(e, bytes)) or len(n) < 256:
            raise PasskeyError("The key of the device is not valid.")
        key = rsa.RSAPublicNumbers(int.from_bytes(e, "big"), int.from_bytes(n, "big")).public_key()
    else:
        raise PasskeyError("This kind of passkey is not supported. Please use another device.")
    pem = key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    return pem, alg


def parse_auth_data(data, rp_id, need_credential=False):
    if len(data) < 37:
        raise PasskeyError("The answer of the device is cut off.")
    if data[:32] != hashlib.sha256(rp_id.encode()).digest():
        raise PasskeyError("This passkey belongs to another website.")
    flags = data[32]
    count = struct.unpack(">I", data[33:37])[0]
    out = {"up": bool(flags & 1), "uv": bool(flags & 4), "count": count}
    if not out["up"]:
        raise PasskeyError("The device did not confirm that you are there.")
    if need_credential:
        if not flags & 0x40 or len(data) < 55:
            raise PasskeyError("The device did not send a key.")
        n = struct.unpack(">H", data[53:55])[0]
        cred_id = data[55:55 + n]
        if len(cred_id) != n or n == 0:
            raise PasskeyError("The answer of the device is cut off.")
        cose, _ = cbor_decode(data, 55 + n)
        if not isinstance(cose, dict):
            raise PasskeyError("The key of the device is not valid.")
        out["cred_id"], out["cose"] = cred_id, cose
    return out


def _client_data(raw, kind, challenge, origin):
    try:
        cd = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise PasskeyError("The answer of the browser cannot be read.")
    if cd.get("type") != kind:
        raise PasskeyError("The answer of the browser is of the wrong kind.")
    if not secrets.compare_digest(str(cd.get("challenge", "")), challenge):
        raise PasskeyError("This answer does not belong to this sign-in. Please try again.")
    if cd.get("origin") != origin:
        raise PasskeyError("This passkey was used on another website.")
    return cd


# ------------------------------------------------------------------ options for the browser
def new_challenge():
    return {"challenge": b64u(secrets.token_bytes(32)), "at": time.time()}


def check_challenge(saved):
    if not saved or time.time() - saved.get("at", 0) > CHALLENGE_SECONDS:
        raise PasskeyError("The passkey request is too old. Please try again.")
    return saved["challenge"]


def registration_options(saved, rp_id, rp_name, user_id, email, name, exclude=()):
    return {"challenge": saved["challenge"], "rp": {"id": rp_id, "name": rp_name},
            "user": {"id": b64u(f"pb-customer-{user_id}".encode()), "name": email, "displayName": name or email},
            "pubKeyCredParams": [{"type": "public-key", "alg": ES256}, {"type": "public-key", "alg": RS256}],
            "timeout": CHALLENGE_SECONDS * 1000, "attestation": "none",
            "authenticatorSelection": {"residentKey": "required", "requireResidentKey": True, "userVerification": "preferred"},
            "excludeCredentials": [{"type": "public-key", "id": c} for c in exclude]}


def assertion_options(saved, rp_id):
    return {"challenge": saved["challenge"], "rpId": rp_id, "timeout": CHALLENGE_SECONDS * 1000,
            "userVerification": "preferred", "allowCredentials": []}


def user_handle(uid):
    return b64u(f"pb-customer-{uid}".encode())


# ------------------------------------------------------------------ checks
def verify_registration(resp, challenge, origin, rp_id):
    """{cred_id, public_key, alg, sign_count} from the answer of navigator.credentials.create()."""
    try:
        r = resp["response"]
        raw_cd, att = unb64u(r["clientDataJSON"]), unb64u(r["attestationObject"])
    except (KeyError, TypeError, ValueError):
        raise PasskeyError("The answer of the browser cannot be read.")
    _client_data(raw_cd, "webauthn.create", challenge, origin)
    obj, _ = cbor_decode(att)
    if not isinstance(obj, dict) or not isinstance(obj.get("authData"), bytes):
        raise PasskeyError("The answer of the device cannot be read.")
    ad = parse_auth_data(obj["authData"], rp_id, need_credential=True)
    pem, alg = cose_to_pem(ad["cose"])
    cred_id = b64u(ad["cred_id"])
    if resp.get("id") and resp["id"] != cred_id:
        raise PasskeyError("The answer of the device does not match.")
    return {"cred_id": cred_id, "public_key": pem, "alg": alg, "sign_count": ad["count"]}


def verify_assertion(resp, challenge, origin, rp_id, stored):
    """Checks the answer of navigator.credentials.get() against the saved passkey. Returns (new sign count, uv)."""
    try:
        r = resp["response"]
        raw_cd, auth, sig = unb64u(r["clientDataJSON"]), unb64u(r["authenticatorData"]), unb64u(r["signature"])
    except (KeyError, TypeError, ValueError):
        raise PasskeyError("The answer of the browser cannot be read.")
    _client_data(raw_cd, "webauthn.get", challenge, origin)
    ad = parse_auth_data(auth, rp_id)
    handle = r.get("userHandle")
    if handle and handle != user_handle(stored["user_id"]):
        raise PasskeyError("This passkey belongs to another account.")
    key = serialization.load_pem_public_key(stored["public_key"].encode())
    signed = auth + hashlib.sha256(raw_cd).digest()
    try:
        if stored["alg"] == ES256:
            key.verify(sig, signed, ec.ECDSA(hashes.SHA256()))
        else:
            key.verify(sig, signed, padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, ValueError, TypeError):
        raise PasskeyError("The signature of the passkey is not right.")
    if stored["sign_count"] and ad["count"] and ad["count"] <= stored["sign_count"]:
        raise PasskeyError("This passkey was copied. Please remove it and make a new one.")
    return ad["count"], ad["uv"]
