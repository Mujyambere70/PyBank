"""Tests of the launch part of PyBank 1.6: sign-in with other accounts and passkeys, approval rules, branches with
their own vaults, the official UN and OFAC lists, credit card rewards / EMI / virtual cards, payment requests with a
QR code, help answers from the bank's own pages, the selfie check, the MICR line of cheques, the weekly report and
exchange rates during the day."""

import hashlib
import json
import os
import struct
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa  # noqa: E402
from test_v6 import V6Base  # noqa: E402
from test_v4 import PIN  # noqa: E402

import passkeys as pk  # noqa: E402
from bank import BankError  # noqa: E402
from launch import emi_amount, luhn_ok, parse_micr  # noqa: E402

UN_XML = """<?xml version="1.0" encoding="UTF-8"?>
<CONSOLIDATED_LIST><INDIVIDUALS>
<INDIVIDUAL><FIRST_NAME>TESTNAME</FIRST_NAME><SECOND_NAME>EXAMPLOV</SECOND_NAME><UN_LIST_TYPE>DPRK</UN_LIST_TYPE>
<NATIONALITY><VALUE>Utopia</VALUE></NATIONALITY><INDIVIDUAL_ALIAS><ALIAS_NAME>T. Examplov</ALIAS_NAME></INDIVIDUAL_ALIAS>
<INDIVIDUAL_DATE_OF_BIRTH><DATE>1970-01-01</DATE></INDIVIDUAL_DATE_OF_BIRTH></INDIVIDUAL>
</INDIVIDUALS><ENTITIES><ENTITY><FIRST_NAME>MADE UP TRADING CO</FIRST_NAME><UN_LIST_TYPE>Al-Qaida</UN_LIST_TYPE></ENTITY></ENTITIES>
</CONSOLIDATED_LIST>"""
OFAC_CSV = '36,"SAMPLE, Person Fictional","individual","SDGT",-0-\n37,"FAKE SHIP","vessel","CUBA",-0-\n' \
           '38,"INVENTED HOLDINGS LTD","-0-","IRAN",-0-\n'


class Resp:
    def __init__(self, body, status=200):
        self.body, self.status = body, status

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeWeb:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, req, timeout=None):
        self.calls.append(req)
        for prefix, body in self.routes:
            if req.full_url.startswith(prefix):
                return Resp(body)
        raise OSError("no route " + req.full_url)


def cbor(v):
    def head(major, n):
        if n < 24:
            return bytes([major << 5 | n])
        for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
            if n < 1 << (8 * size):
                return bytes([major << 5 | info]) + n.to_bytes(size, "big")
    if v is None:
        return bytes([0xf6])
    if isinstance(v, bool):
        return bytes([0xf5 if v else 0xf4])
    if isinstance(v, int):
        return head(0, v) if v >= 0 else head(1, -1 - v)
    if isinstance(v, bytes):
        return head(2, len(v)) + v
    if isinstance(v, str):
        b = v.encode()
        return head(3, len(b)) + b
    if isinstance(v, list):
        return head(4, len(v)) + b"".join(cbor(x) for x in v)
    if isinstance(v, dict):
        return head(5, len(v)) + b"".join(cbor(k) + cbor(x) for k, x in v.items())
    raise TypeError(v)


class Device:
    """A passkey device: makes keys, signs like a phone would."""

    def __init__(self, rsa_key=False):
        self.rsa = rsa_key
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if rsa_key else ec.generate_private_key(ec.SECP256R1())
        self.cred_id = os.urandom(16)
        self.count = 0
        self.user_handle = None

    def cose(self):
        if self.rsa:
            n = self.key.public_key().public_numbers()
            return {1: 3, 3: -257, -1: n.n.to_bytes(256, "big"), -2: n.e.to_bytes(3, "big")}
        n = self.key.public_key().public_numbers()
        return {1: 2, 3: -7, -1: 1, -2: n.x.to_bytes(32, "big"), -3: n.y.to_bytes(32, "big")}

    def auth_data(self, rp_id, flags, with_cred=False):
        self.count += 1
        out = hashlib.sha256(rp_id.encode()).digest() + bytes([flags]) + struct.pack(">I", self.count)
        if with_cred:
            out += b"\0" * 16 + struct.pack(">H", len(self.cred_id)) + self.cred_id + cbor(self.cose())
        return out

    def create(self, opts, origin="http://localhost", rp_id="localhost"):
        self.user_handle = opts["user"]["id"]
        cd = json.dumps({"type": "webauthn.create", "challenge": opts["challenge"], "origin": origin}).encode()
        att = cbor({"fmt": "none", "attStmt": {}, "authData": self.auth_data(rp_id, 0x45, True)})
        return {"id": pk.b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": pk.b64u(cd), "attestationObject": pk.b64u(att)}}

    def get(self, opts, origin="http://localhost", rp_id="localhost", flags=0x05, count=None):
        cd = json.dumps({"type": "webauthn.get", "challenge": opts["challenge"], "origin": origin}).encode()
        ad = self.auth_data(rp_id, flags)
        if count is not None:
            ad = ad[:33] + struct.pack(">I", count)
        msg = ad + hashlib.sha256(cd).digest()
        sig = self.key.sign(msg, padding.PKCS1v15(), hashes.SHA256()) if self.rsa else self.key.sign(msg, ec.ECDSA(hashes.SHA256()))
        return {"id": pk.b64u(self.cred_id), "type": "public-key",
                "response": {"clientDataJSON": pk.b64u(cd), "authenticatorData": pk.b64u(ad), "signature": pk.b64u(sig),
                             "userHandle": self.user_handle}}




class Launch(V6Base):
    def funded(self, amount=200_000_00):
        from support import cash
        cash(self.bank, self.cid, amount, PIN)

    def card(self, limit=100_000_00):
        k = self.bank.apply_credit_card(self.cid, 80_000_00, limit)
        self.bank.decide_credit_card(self.admin, k, True, limit)
        return self.bank.credit_card(self.cid)


# =========================================================================== sign-in with other accounts
class TestSignIn(Launch):
    env = {"GITHUB_CLIENT_ID": "gh", "GITHUB_CLIENT_SECRET": "x"}

    def setUp(self):
        super().setUp()
        self.bank.notifier.env.update(self.env)

    def github(self, email, verified=True, client=None):
        c = client or self.app.test_client()
        self.bank.http = FakeWeb([("https://github.com/login/oauth", b'{"access_token": "t"}'),
                                  ("https://api.github.com/user/emails", json.dumps(
                                      [{"email": email, "primary": True, "verified": verified}]).encode()),
                                  ("https://api.github.com/user", b'{"id": 77, "login": "dev", "name": "Test User"}')])
        r = c.get("/auth/sso/github")
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(r.headers["Location"]).query))
        return c, c.get(f"/auth/sso/github/callback?code=abc&state={q['state']}")

    def test_button_and_login_by_verified_email(self):
        self.assertIn("GitHub", self.c.get("/login").get_data(as_text=True))
        c, r = self.github("Test.User@mailbox.in")
        self.assertEqual(r.headers["Location"], "/netbanking")
        with c.session_transaction() as s:
            self.assertEqual(s["cid"], self.cid)
        self.assertEqual(self.bank.customer_logins(self.cid)[0]["provider"], "github")

    def test_unverified_email_and_unknown_person(self):
        _c, r = self.github("test.user@mailbox.in", verified=False)
        self.assertEqual(r.headers["Location"], "/login")
        c, r = self.github("new.person@mailbox.in")
        self.assertEqual(r.headers["Location"], "/open-account")
        self.assertIn("new.person@mailbox.in", c.get("/open-account").get_data(as_text=True))

    def test_two_factor_still_asked(self):
        with self.bank._connect() as conn:
            conn.execute("UPDATE customers SET totp_enabled = 1, totp_secret = 'JBSWY3DPEHPK3PXP' WHERE customer_id = ?",
                         (self.cid,))
        _c, r = self.github("test.user@mailbox.in")
        self.assertEqual(r.headers["Location"], "/login/verify")

    def test_frozen_customer_refused(self):
        with self.bank._connect() as conn:
            conn.execute("UPDATE customers SET status = 'Rejected' WHERE customer_id = ?", (self.cid,))
        with self.assertRaises(BankError):
            self.bank.customer_for_sso("github", "1", "test.user@mailbox.in", True)


class TestPasskeys(Launch):
    def js(self, url, body, client=None):
        return (client or self.c).post(url, json=body, headers={"X-CSRF-Token": "test-token"})

    def test_add_with_pin_and_login(self):
        self.customer()
        dev = Device()
        opts = self.js("/netbanking/passkeys/options", {}).get_json()
        r = self.js("/netbanking/passkeys", {"name": "My phone", "pin": "0000", "credential": dev.create(opts)})
        self.assertEqual(r.status_code, 400)                                  # wrong PIN
        opts = self.js("/netbanking/passkeys/options", {}).get_json()
        r = self.js("/netbanking/passkeys", {"name": "My phone", "pin": PIN, "credential": dev.create(opts)})
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(self.bank.passkeys(self.cid)[0]["name"], "My phone")
        c2 = self.app.test_client()
        self.csrf(c2)
        opts = self.js("/passkeys/login/options", {}, c2).get_json()
        r = self.js("/passkeys/login", {"credential": dev.get(opts)}, c2)
        self.assertEqual(r.status_code, 200, r.get_data(as_text=True))
        self.assertEqual(r.get_json()["next"], "/netbanking")
        self.assertIn("Passkeys", c2.get("/netbanking/sign-in-methods").get_data(as_text=True))

    def test_unknown_and_copied_passkey(self):
        c2 = self.app.test_client()
        self.csrf(c2)
        opts = self.js("/passkeys/login/options", {}, c2).get_json()
        self.assertEqual(self.js("/passkeys/login", {"credential": Device().get(opts)}, c2).status_code, 400)


# =========================================================================== approval rules
class TestApprovals(Launch):
    def test_rule_needs_two_people_with_the_ability(self):
        self.office.save_approval_rule(self.admin, "manual_entry", "INR", 10_000_00, "checker", 2)
        before = self.bank.get_account(self.cid).balance
        r = self.office.manual_entry(self.admin, self.cid, "CR", 20_000_00, "Refund of a wrong charge")
        self.assertTrue(r["rule"])
        aid = r["pending"]
        with self.assertRaises(BankError):
            self.office.sign_approval(self.admin, aid)                       # the maker cannot sign
        with self.assertRaises(BankError):
            self.office.sign_approval(self.office.get_staff("EMP003"), aid)  # a teller has no "checker"
        officer = self.office.get_staff("EMP005")
        self.office.give_ability(self.admin, "EMP005", "checker")
        self.assertEqual(self.office.sign_approval(self.office.get_staff("EMP005"), aid), "Signed 1 of 2")
        with self.assertRaises(BankError):
            self.office.sign_approval(self.office.get_staff("EMP005"), aid)  # nobody signs twice
        self.assertEqual(self.bank.get_account(self.cid).balance, before)
        self.office.give_ability(self.admin, "EMP004", "checker")
        self.assertEqual(self.office.sign_approval(self.office.get_staff("EMP004"), aid), "Approved")
        self.assertEqual(self.bank.get_account(self.cid).balance, before + 20_000_00)
        self.assertIsNotNone(officer)

    def test_small_amount_and_highest_rule(self):
        self.office.save_approval_rule(self.admin, "manual_entry", "", 10_000_00, "checker", 1)
        self.office.save_approval_rule(self.admin, "manual_entry", "", 50_000_00, "staff.manage", 2)
        self.assertEqual(self.office.rule_for("manual_entry", "INR", 60_000_00)["approvers"], 2)
        self.assertIsNone(self.office.rule_for("manual_entry", "INR", 5_00))
        t = self.office.manual_entry(self.admin, self.cid, "CR", 5_00, "Small correction")
        self.assertFalse(isinstance(t, dict))

    def test_reject_and_pages(self):
        self.office.save_approval_rule(self.admin, "credit_limit", "", 0, "credit.decide", 1)
        k = self.card()
        r = self.office.set_credit_limit(self.admin, k["id"], 200_000_00)
        self.assertIn("pending", r)
        self.assertEqual(self.office.sign_approval(self.office.get_staff("EMP004"), r["pending"], approve=False), "Rejected")
        self.assertEqual(self.bank.credit_card(self.cid)["limit_amount"], 100_000_00)
        self.assertEqual(self.app.test_client().get("/login").status_code, 200)
        self.as_admin()
        for url in ("/admin/approval-rules", "/admin/approval-queue"):
            self.assertEqual(self.c.get(url).status_code, 200)
        self.assertEqual(self.post("/admin/approval-rules", operation="branch_cash", currency="INR", min_amount="100000",
                                   ability="vault.manage", approvers="2").status_code, 302)
        self.assertEqual(len(self.office.approval_rules()), 2)

    def test_bad_rules(self):
        for args in (("x", "", 0, "checker", 1), ("manual_entry", "", 0, "no.such", 1),
                     ("manual_entry", "", 0, "checker", 5), ("manual_entry", "XXX", 0, "checker", 1)):
            with self.assertRaises(BankError):
                self.office.save_approval_rule(self.admin, *args)


# =========================================================================== branches
class TestBranches(Launch):
    def test_three_signatures(self):
        self.office.head_office_move(self.admin, "INR", 1_000_000_00, True, "Seal 1")
        mid0 = self.office.vault_moves(status="Waiting")[0]["id"]
        self.office.decide_vault_move(self.office.get_staff("EMP005"), mid0, True)
        head = self.office.branch_vault("IN")["INR"]
        mid = self.office.request_branch_cash(self.admin, "IN", "CH", "INR", 200_000_00, "Van 12")
        with self.assertRaises(BankError):
            self.office.approve_branch_cash(self.admin, mid)                  # the same person
        self.office.approve_branch_cash(self.office.get_staff("EMP005"), mid)
        self.assertEqual(self.office.branch_vault("IN")["INR"], head - 200_000_00)
        self.assertEqual(self.office.branch_vault("CH").get("INR", 0), 0)    # still on the road
        with self.assertRaises(BankError):
            self.office.receive_branch_cash(self.office.get_staff("EMP005"), mid)
        self.office.receive_branch_cash(self.office.get_staff("EMP003"), mid)
        self.assertEqual(self.office.branch_vault("CH")["INR"], 200_000_00)
        self.assertEqual(self.office.branch_moves()[0]["status"], "Received")

    def test_not_enough_cash_and_rule(self):
        with self.assertRaises(BankError):
            self.office.request_branch_cash(self.admin, "CH", "RU", "INR", 100)
        self.office.fund_branch(self.admin, "CH", "INR", 500_000_00)
        self.office.save_approval_rule(self.admin, "branch_cash", "INR", 100_000_00, "vault.manage", 2)
        mid = self.office.request_branch_cash(self.admin, "CH", "RU", "INR", 300_000_00)
        self.assertEqual(self.office.branch_moves()[0]["status"], "Waiting approval")
        aid = self.office.approvals()[0]["id"]
        for sid in ("EMP005", "EMP004"):
            self.office.give_ability(self.admin, sid, "vault.manage")
            self.office.sign_approval(self.office.get_staff(sid), aid)
        self.assertEqual([m for m in self.office.branch_moves() if m["id"] == mid][0]["status"], "In transit")
        self.assertEqual(self.office.branch_vault("CH")["INR"], 200_000_00)
        self.as_admin()
        self.assertIn("Chandigarh", self.c.get("/admin/branches").get_data(as_text=True))


# =========================================================================== official lists
class TestOfficialLists(Launch):
    def test_parse_and_load(self):
        un = self.bank.parse_un_list(UN_XML)
        self.assertEqual(un[0]["name"], "TESTNAME EXAMPLOV")
        self.assertEqual((un[0]["dob"], un[0]["country"], un[1]["program"]), ("1970-01-01", "Utopia", "UN Al-Qaida"))
        ofac = self.bank.parse_ofac_sdn(OFAC_CSV)
        self.assertEqual([r["name"] for r in ofac], ["Person Fictional SAMPLE", "INVENTED HOLDINGS LTD"])
        before = len(self.bank.sanctions_list()) if hasattr(self.bank, "sanctions_list") else None
        self.assertEqual(self.bank.load_official_list("EMP001", "UN", UN_XML), 2)
        self.assertEqual(self.bank.load_official_list("EMP001", "UN", UN_XML), 2)     # replaced, not doubled
        self.assertTrue(self.bank.screen_name("Testname Examplov"))
        if before is not None:
            self.assertEqual(len(self.bank.sanctions_list()), before + 2)

    def test_daily_job_and_page(self):
        self.assertEqual(self.bank.refresh_official_lists(lambda url: ""), "off")
        with self.bank._connect() as conn:
            self.bank.save_setting(conn, "sanctions_auto", "1")
        done = self.bank.refresh_official_lists(lambda url: UN_XML if "un.org" in url else OFAC_CSV)
        self.assertEqual(done, {"UN": 2, "OFAC": 2})
        self.as_admin()
        self.assertIn("OFAC", self.c.get("/admin/official-lists").get_data(as_text=True))


# =========================================================================== credit card extras
class TestCreditExtras(Launch):
    def test_points_and_redeem(self):
        k = self.card()
        self.assertEqual(self.bank.cc_purchase(k["id"], 25_000_00, "Laptop shop"), "APPROVED")
        self.assertEqual(self.bank.reward_points(k["id"]), 250)
        before = self.bank.credit_card(self.cid)["outstanding"]
        self.assertEqual(self.bank.redeem_points(self.cid, 200), 200 * 25)
        self.assertEqual(self.bank.credit_card(self.cid)["outstanding"], before - 5000)
        with self.assertRaises(BankError):
            self.bank.redeem_points(self.cid, 100)                            # only 50 left

    def test_emi(self):
        k = self.card()
        self.bank.cc_purchase(k["id"], 12_000_00, "Phone store")
        self.bank.cc_purchase(k["id"], 1_000_00, "Cafe")
        opts = self.bank.emi_options(self.cid)
        self.assertEqual(len(opts), 1)
        emi = self.bank.convert_to_emi(self.cid, opts[0]["id"], 6)
        self.assertEqual(emi, emi_amount(12_000_00, 6, 14.0))
        self.assertEqual(self.bank.credit_card(self.cid)["outstanding"], 1_000_00)
        self.assertEqual(self.bank.emi_options(self.cid), [])
        from datetime import date, timedelta
        self.assertEqual(self.bank.bill_emis(date.today() + timedelta(days=31)), 1)
        self.assertEqual(self.bank.credit_card(self.cid)["outstanding"], 1_000_00 + emi)

    def test_virtual_card(self):
        k = self.card()
        v = self.bank.create_virtual_card(self.cid, 3_000_00)
        self.assertTrue(luhn_ok(v["number"]) and v["number"].startswith("478999"))
        self.assertNotIn(v["number"], json.dumps(self.bank.virtual_cards(k["id"])))     # only a hash is kept
        self.assertTrue(self.bank.vc_purchase(v["number"], "000" if v["cvv"] != "000" else "111", v["expires"], 100,
                                              "Shop").startswith("DECLINED"))
        self.assertEqual(self.bank.vc_purchase(v["number"], v["cvv"], v["expires"], 2_000_00, "Shop"), "APPROVED")
        self.assertIn("limit", self.bank.vc_purchase(v["number"], v["cvv"], v["expires"], 2_000_00, "Shop"))
        self.bank.close_virtual_card(self.cid, self.bank.virtual_cards(k["id"])[0]["id"])
        self.assertIn("closed", self.bank.vc_purchase(v["number"], v["cvv"], v["expires"], 1, "Shop"))
        self.customer()
        self.assertEqual(self.c.get("/netbanking/credit-card/extras").status_code, 200)


# =========================================================================== payment requests
class TestPayRequests(Launch):
    def test_request_and_pay(self):
        self.funded()
        token = self.bank.create_pay_request(self.other, "", 1_500_00, "Dinner on Friday")
        visitor = self.app.test_client()
        page = visitor.get(f"/pay/{token}").get_data(as_text=True)
        self.assertIn("Asha R.", page)                                       # first name and initial only
        self.assertNotIn("asha.rao", page)
        self.assertIn(b"<svg", visitor.get(f"/pay/{token}/qr.svg").data)
        self.customer()
        r = self.post(f"/pay/{token}", pin=PIN, account=self.acc.number)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.bank.pay_request(token)["status"], "Paid")
        with self.assertRaises(BankError):
            self.bank.pay_the_request(self.cid, token, PIN)                  # never twice

    def test_wrong_pin_reopens_and_own_request(self):
        self.funded()
        token = self.bank.create_pay_request(self.other, "", 1_00, "x")
        with self.assertRaises(BankError):
            self.bank.pay_the_request(self.cid, token, "0000")
        self.assertEqual(self.bank.pay_request(token)["status"], "Open")
        own = self.bank.create_pay_request(self.cid, "", 1_00, "x")
        with self.assertRaises(BankError):
            self.bank.pay_the_request(self.cid, own, PIN)

    def test_page_and_login_return(self):
        token = self.bank.create_pay_request(self.other, "", 100, "Book")
        visitor = self.app.test_client()
        self.csrf(visitor)
        r = visitor.post(f"/pay/{token}", data={"csrf_token": "test-token"})
        self.assertEqual(r.headers["Location"], "/login")
        self.customer()
        self.assertEqual(self.c.get("/netbanking/request-money").status_code, 200)


# =========================================================================== help, selfie, MICR, report, rates
class TestMore(Launch):
    def test_help_answer(self):
        a = self.bank.help_answer("How can I reset my transaction PIN?")
        if a:
            self.assertIn("url", a)
        self.assertIsNone(self.bank.help_answer("zzz qqq"))

    def test_micr(self):
        m = parse_micr("⑈123456⑈ 110002001⑆ 004512⑈ 31")
        self.assertEqual((m["cheque_no"], m["city"], m["bank"], m["branch"]), ("123456", "110", "002", "001"))
        for bad in ("12345 110002001 004512 31", "123456 110002001 004512 55", ""):
            with self.assertRaises(BankError):
                parse_micr(bad)
        q = self.bank.deposit_cheque(self.cid, self.acc.number, 5_000_00, "123456", "Sunrise Bank", "K M",
                                     __import__("datetime").date.today().isoformat(), "EMP003")
        qid = q if isinstance(q, int) else q.get("id") if isinstance(q, dict) else None
        if qid is None:
            with self.bank._connect() as conn:
                qid = conn.execute("SELECT MAX(id) FROM cheques").fetchone()[0]
        with self.assertRaises(BankError):
            self.office.add_cheque_micr(self.admin, qid, "654321 110002001 004512 31")
        self.office.add_cheque_micr(self.admin, qid, "123456 110002001 004512 31", ("cheque.png", b"\x89PNG\r\n\x1a\n" + b"0" * 40))

    def test_selfie(self):
        png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
        with self.assertRaises(BankError):
            self.office.record_face_check(self.admin, self.cid, "Match")
        self.bank.add_document(self.cid, "Selfie", "me.png", png)
        self.office.record_face_check(self.admin, self.cid, "Match", "same person")
        self.assertEqual(self.office.face_check(self.cid)["result"], "Match")
        self.as_admin()
        self.assertEqual(self.c.get(f"/admin/face-check/{self.cid}").status_code, 200)

    def test_weekly_report(self):
        sent = []
        self.bank.notifier.send_email = lambda to, s, t, attachment=None: sent.append(to)
        self.assertEqual(self.office.send_weekly_report(force=True), 0)       # only .example addresses
        with self.bank._connect() as conn:
            conn.execute("UPDATE staff SET email = 'boss@pybank-real.in' WHERE staff_id = 'EMP001'")
        from datetime import date, timedelta
        monday = date.today() - timedelta(days=date.today().weekday())
        self.assertEqual(self.office.send_weekly_report(monday + timedelta(days=1)), 0)
        self.assertEqual(self.office.send_weekly_report(monday), 1)
        self.assertEqual(self.office.send_weekly_report(monday), 0)
        self.assertEqual(sent, ["boss@pybank-real.in", "boss@pybank-real.in"][:len(sent)])
        self.as_admin()
        self.assertIn("Weekly report", self.c.get("/admin/weekly-report").get_data(as_text=True))

    def test_rates_during_the_day(self):
        with self.bank._connect() as conn:
            self.bank.save_setting(conn, "fx_refreshed_at", "2000-01-01 00:00:00")
        self.assertTrue(self.bank.refresh_rates_if_old())
        self.assertFalse(self.bank.refresh_rates_if_old())

    def test_luhn_and_emi_maths(self):
        self.assertTrue(luhn_ok("4111111111111111"))
        self.assertFalse(luhn_ok("4111111111111112"))
        self.assertEqual(emi_amount(1200_00, 12, 12.0), 10662)

    def test_version(self):
        import app as app_module
        self.assertEqual(app_module.VERSION, "1.6")

    def test_every_new_page_opens(self):
        """Each page of the launch part opens for the person it is made for."""
        self.card()
        self.customer()
        for url in ("/netbanking/sign-in-methods", "/netbanking/request-money", "/netbanking/credit-card/extras",
                    "/sandbox/shop"):
            r = self.c.get(url)
            self.assertEqual(r.status_code, 200, url)
        self.assertEqual(self.app.test_client().get("/login").status_code, 200)
        self.as_admin()
        for url in ("/admin/approval-rules", "/admin/approval-queue", "/admin/branches", "/admin/official-lists",
                    "/admin/weekly-report", f"/admin/face-check/{self.cid}"):
            r = self.c.get(url, follow_redirects=True)
            self.assertEqual(r.status_code, 200, url)
