"""
launch.py - the launch part of PyBank 1.6 (the data rules; the pages are in launch_views.py).

The report of version 1.6 ended with limitations and ideas for the future. This part solves them and adds what a
bank needs before real customers rely on it every day:

  sign-in        customers sign in with Google, Microsoft, Apple, Facebook, Yandex or GitHub (only a verified email
                 that belongs to an active customer), or with a passkey (fingerprint / face of the phone)
  approvals      the administrator writes approval rules: which operation, from which amount, which ability approves
                 and how many different people must approve (used for manual entries, branch cash and credit limits)
  branches       several branches, each with its own vault; cash moves between branches with two signatures and a
                 third person who confirms that it arrived
  sanctions      the official UN and OFAC lists are read from their own files (every day when switched on)
  credit card    reward points, EMI on large purchases and virtual cards for online shopping
  pay requests   a customer asks for money with a link and a QR code; the payer pays with his PIN
  help answers   the assistant answers from the bank's own pages and FAQ when no rule fits
  selfie check   online applicants can add a selfie; staff compare it with the ID photo and record the result
  cheques        the MICR line of a cheque is read and checked; a picture of the cheque can be kept
  weekly report  every Monday the administrators get a short report of the past week
  intraday rates exchange rates are read every few hours (a setting), not once a day
"""

import csv
import hashlib
import io
import json
import math
import re
import secrets
import urllib.request
import defusedxml.ElementTree as ET   # blocks entity tricks in files from outside
from collections import Counter
from datetime import date, datetime, timedelta

import world
from core import BankError, now
from world import format_money

LAUNCH_SCHEMA = """
CREATE TABLE IF NOT EXISTS customer_logins (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    provider    TEXT NOT NULL,
    subject     TEXT NOT NULL,
    email       TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    last_used   TEXT NOT NULL DEFAULT '',
    UNIQUE (provider, subject)
);
CREATE TABLE IF NOT EXISTS passkeys (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    cred_id     TEXT NOT NULL UNIQUE,
    public_key  TEXT NOT NULL,
    sign_count  INTEGER NOT NULL DEFAULT 0,
    alg         INTEGER NOT NULL DEFAULT -7,
    name        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    last_used   TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS approval_rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    operation  TEXT NOT NULL,
    currency   TEXT NOT NULL DEFAULT '',
    min_amount INTEGER NOT NULL DEFAULT 0,
    ability    TEXT NOT NULL,
    approvers  INTEGER NOT NULL DEFAULT 1,
    active     INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    operation   TEXT NOT NULL,
    ref         TEXT NOT NULL,
    summary     TEXT NOT NULL,
    currency    TEXT NOT NULL DEFAULT '',
    amount      INTEGER NOT NULL DEFAULT 0,
    payload     TEXT NOT NULL DEFAULT '{}',
    rule_id     INTEGER NOT NULL DEFAULT 0,
    ability     TEXT NOT NULL DEFAULT '',
    needed      INTEGER NOT NULL DEFAULT 1,
    signed_by   TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'Waiting',
    requested_by TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    decided_at  TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS branch_vaults (
    branch     TEXT NOT NULL,
    currency   TEXT NOT NULL,
    balance    INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (branch, currency)
);
CREATE TABLE IF NOT EXISTS branch_cash_moves (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    from_branch  TEXT NOT NULL,
    to_branch    TEXT NOT NULL,
    currency     TEXT NOT NULL,
    amount       INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'Requested',
    requested_by TEXT NOT NULL,
    approved_by  TEXT NOT NULL DEFAULT '',
    received_by  TEXT NOT NULL DEFAULT '',
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    sent_at      TEXT NOT NULL DEFAULT '',
    received_at  TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS cc_rewards (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id    INTEGER NOT NULL,
    points     INTEGER NOT NULL,
    reason     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cc_emi (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id     INTEGER NOT NULL,
    tx_id       INTEGER NOT NULL UNIQUE,
    principal   INTEGER NOT NULL,
    months      INTEGER NOT NULL,
    rate        REAL NOT NULL,
    emi         INTEGER NOT NULL,
    paid_months INTEGER NOT NULL DEFAULT 0,
    next_due    TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'Active',
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS virtual_cards (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    card_id      INTEGER NOT NULL,
    number_hash  TEXT NOT NULL UNIQUE,
    last4        TEXT NOT NULL,
    cvv_hash     TEXT NOT NULL,
    expires      TEXT NOT NULL,
    spend_limit  INTEGER NOT NULL DEFAULT 0,
    spent        INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'Active',
    created_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pay_requests (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    token          TEXT NOT NULL UNIQUE,
    customer_id    TEXT NOT NULL,
    account_number TEXT NOT NULL,
    amount         INTEGER NOT NULL,
    currency       TEXT NOT NULL,
    note           TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'Open',
    paid_by        TEXT NOT NULL DEFAULT '',
    paid_at        TEXT NOT NULL DEFAULT '',
    views          INTEGER NOT NULL DEFAULT 0,
    expires_at     TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS face_checks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    result      TEXT NOT NULL,
    note        TEXT NOT NULL DEFAULT '',
    checked_by  TEXT NOT NULL,
    checked_at  TEXT NOT NULL
);
"""

LAUNCH_MIGRATIONS = {"cheques": [("micr", "TEXT NOT NULL DEFAULT ''"), ("image_doc", "INTEGER NOT NULL DEFAULT 0")]}

OPERATIONS = {"manual_entry": "Manual credit or debit", "branch_cash": "Cash between branches",
              "credit_limit": "New credit card limit"}
BRANCH_CODES = ("IN", "CH", "RU")                         # CH: the second Indian branch of the launch part
REWARD_PER = 100 * 100                                    # 1 point for each 100 rupees of purchases
POINT_VALUE = 25                                          # 1 point = 0.25 rupee (in paise)
EMI_MIN = 5_000 * 100
EMI_RATES = {3: 13.0, 6: 14.0, 12: 15.0}
VC_BIN = "478999"
REQUEST_DAYS_MAX = 30
UN_URL = "https://scsanctions.un.org/resources/xml/en/consolidated.xml"
OFAC_URL = "https://www.treasury.gov/ofac/downloads/sdn.csv"
MICR_RE = re.compile(r"^\D*(\d{6})\D+(\d{9})\D+(\d{6})\D+(\d{2})\D*$")
WORD = re.compile(r"[a-zа-яё0-9]+", re.I)
STOP = set("a an the and or of to in on for is are be with my me i you your how what can do does at by it this "
           "that from as".split())


def luhn_digit(body):
    total = 0
    for i, ch in enumerate(reversed(body)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def luhn_ok(number):
    return number.isdigit() and len(number) >= 12 and luhn_digit(number[:-1]) == number[-1]


def emi_amount(principal, months, rate):
    """Equal monthly instalment (in paise) for a yearly rate in per cent."""
    r = rate / 12 / 100
    return int(round(principal * r * (1 + r) ** months / ((1 + r) ** months - 1)))


def parse_micr(line):
    """The MICR line of an Indian CTS-2010 cheque: cheque number (6), MICR code (9 = city 3 + bank 3 + branch 3),
    short account number (6) and transaction code (2). Returns a dict, or raises BankError."""
    m = MICR_RE.match((line or "").strip())
    if not m:
        raise BankError("A MICR line has 6 + 9 + 6 + 2 digits, for example 123456 110002001 004512 31.")
    no, code, acc, tc = m.groups()
    if tc not in ("10", "11", "29", "31"):
        raise BankError("The transaction code of the MICR line is not one of 10, 11, 29 or 31.")
    return {"cheque_no": no, "micr": code, "city": code[:3], "bank": code[3:6], "branch": code[6:],
            "account_short": acc, "tx_code": tc}


def words(text):
    return [w for w in WORD.findall((text or "").lower()) if w not in STOP and len(w) > 1]


class LaunchMixin:
    def _launch_init(self):
        with self._connect() as conn:
            for table, cols in LAUNCH_MIGRATIONS.items():
                have = conn.columns(table)
                for name, ddl in cols:
                    if name not in have:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")

    # ================================================================ sign-in with other accounts
    def customer_for_sso(self, provider, subject, email, verified):
        """The customer who may sign in with this account: first the saved link, then a verified email."""
        with self._connect() as conn:
            row = conn.execute("SELECT customer_id FROM customer_logins WHERE provider = ? AND subject = ?",
                               (provider, str(subject))).fetchone()
            cid = row["customer_id"] if row else None
            if cid is None:
                if not verified:
                    raise BankError("The email address of this account is not confirmed.")
                row = conn.execute("SELECT customer_id FROM customers WHERE lower(email) = ?",
                                   ((email or "").strip().lower(),)).fetchone()
                if row is None:
                    return None
                cid = row["customer_id"]
                conn.execute("INSERT INTO customer_logins (customer_id, provider, subject, email, created_at) "
                             "VALUES (?, ?, ?, ?, ?)", (cid, provider, str(subject), email or "", now()))
            conn.execute("UPDATE customer_logins SET last_used = ? WHERE provider = ? AND subject = ?",
                         (now(), provider, str(subject)))
        c = self.get_customer(cid)
        if c.status != "Active":
            raise BankError("This customer account is not active. Please contact the bank.")
        if c.locked_until and c.locked_until > now():
            raise BankError("This login is locked for some minutes after wrong passwords.")
        return c

    def customer_logins(self, cid):
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM customer_logins WHERE customer_id = ? ORDER BY id",
                                                  (cid,))]

    def remove_customer_login(self, cid, login_id):
        with self._connect() as conn:
            conn.execute("DELETE FROM customer_logins WHERE id = ? AND customer_id = ?", (login_id, cid))

    # ================================================================ passkeys
    def passkeys(self, cid):
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT id, name, created_at, last_used FROM passkeys "
                                                  "WHERE customer_id = ? ORDER BY id", (cid,))]

    def passkey_ids(self, cid):
        with self._connect() as conn:
            return [r[0] for r in conn.execute("SELECT cred_id FROM passkeys WHERE customer_id = ?", (cid,))]

    def add_passkey(self, cid, cred, name):
        with self._connect() as conn:
            if conn.execute("SELECT COUNT(*) FROM passkeys WHERE customer_id = ?", (cid,)).fetchone()[0] >= 5:
                raise BankError("You can keep at most 5 passkeys.")
            conn.execute("INSERT INTO passkeys (customer_id, cred_id, public_key, sign_count, alg, name, created_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)", (cid, cred["cred_id"], cred["public_key"], cred["sign_count"],
                                                         cred["alg"], " ".join((name or "My phone").split())[:40], now()))

    def passkey(self, cred_id):
        with self._connect() as conn:
            r = conn.execute("SELECT * FROM passkeys WHERE cred_id = ?", (cred_id,)).fetchone()
        return dict(r, user_id=r["customer_id"]) if r else None

    def passkey_used(self, cred_id, sign_count):
        with self._connect() as conn:
            conn.execute("UPDATE passkeys SET sign_count = ?, last_used = ? WHERE cred_id = ?", (sign_count, now(), cred_id))

    def delete_passkey(self, cid, pid):
        with self._connect() as conn:
            conn.execute("DELETE FROM passkeys WHERE id = ? AND customer_id = ?", (pid, cid))

    # ================================================================ official sanctions lists
    @staticmethod
    def parse_un_list(xml_text):
        """Individuals and entities of the UN Security Council consolidated list (its own XML format)."""
        root = ET.fromstring(xml_text)
        out = []
        for ind in root.iter("INDIVIDUAL"):
            name = " ".join(filter(None, (ind.findtext(t, "").strip() for t in
                                          ("FIRST_NAME", "SECOND_NAME", "THIRD_NAME", "FOURTH_NAME"))))
            aliases = [a.findtext("ALIAS_NAME", "").strip() for a in ind.iter("INDIVIDUAL_ALIAS")]
            dob = ind.findtext("INDIVIDUAL_DATE_OF_BIRTH/DATE", "") or ind.findtext("INDIVIDUAL_DATE_OF_BIRTH/YEAR", "")
            country = ind.findtext("NATIONALITY/VALUE", "")
            out.append({"name": name, "aliases": "; ".join(a for a in aliases if a), "dob": dob.strip(),
                        "country": country.strip(), "program": "UN " + ind.findtext("UN_LIST_TYPE", "").strip()})
        for ent in root.iter("ENTITY"):
            aliases = [a.findtext("ALIAS_NAME", "").strip() for a in ent.iter("ENTITY_ALIAS")]
            out.append({"name": ent.findtext("FIRST_NAME", "").strip(), "aliases": "; ".join(a for a in aliases if a),
                        "dob": "", "country": "", "program": "UN " + ent.findtext("UN_LIST_TYPE", "").strip()})
        return [r for r in out if r["name"]]

    @staticmethod
    def parse_ofac_sdn(csv_text):
        """OFAC SDN list (sdn.csv: number, name, type, program, ...; no header line). Vessels and aircraft are skipped."""
        out = []
        for row in csv.reader(io.StringIO(csv_text)):
            if len(row) < 4 or row[2].strip().lower() in ("vessel", "aircraft"):
                continue
            name = row[1].strip()
            if "," in name and row[2].strip().lower() == "individual":
                last, first = name.split(",", 1)
                name = f"{first.strip()} {last.strip()}"
            out.append({"name": " ".join(name.split()), "aliases": "", "dob": "", "country": "",
                        "program": "OFAC " + row[3].strip().strip('"')})
        return [r for r in out if r["name"] and r["name"] != "-0-"]

    def load_official_list(self, by, source, text):
        """Replace the entries of one official list (UN or OFAC); the bank's own entries stay."""
        rows = self.parse_un_list(text) if source == "UN" else self.parse_ofac_sdn(text)
        if not rows:
            raise BankError("No names were found in this file.")
        with self._connect() as conn:
            conn.execute("DELETE FROM sanctions_list WHERE program LIKE ?", (source + " %",))
            for r in rows:
                conn.execute("INSERT INTO sanctions_list (name, aliases, country, dob, program, added_by, added_at) "
                             "VALUES (?, ?, ?, ?, ?, ?, ?)", (r["name"][:100], r["aliases"][:400], r["country"][:40],
                                                             r["dob"][:20], r["program"][:60], by, now()))
            self.save_setting(conn, f"sanctions_{source.lower()}_at", now())
            self.save_setting(conn, f"sanctions_{source.lower()}_count", len(rows))
        return len(rows)

    def refresh_official_lists(self, fetch=None):
        """Daily job: download both lists when the setting is on. fetch(url) -> text (tests pass a fake one)."""
        if self.settings().get("sanctions_auto") != "1":
            return "off"
        fetch = fetch or (lambda url: urllib.request.urlopen(  # nosec B310 - fixed https addresses only
            urllib.request.Request(url, headers={"User-Agent": "PyBank-Screening/1.6"}), timeout=60).read().decode("utf-8", "replace"))
        done = {}
        for source, url in (("UN", UN_URL), ("OFAC", OFAC_URL)):
            try:
                done[source] = self.load_official_list("system", source, fetch(url))
            except Exception as e:
                done[source] = f"failed: {str(e)[:80]}"
        self.screen_all()
        return done

    # ================================================================ credit card: rewards, EMI, virtual cards
    def cc_purchase(self, card_id, amount, merchant, when=None):
        result = super().cc_purchase(card_id, amount, merchant, when)
        points = amount // REWARD_PER if result == "APPROVED" else 0
        if points:
            with self._connect() as conn:
                conn.execute("INSERT INTO cc_rewards (card_id, points, reason, created_at) VALUES (?, ?, ?, ?)",
                             (card_id, points, f"Purchase: {merchant}"[:60], when or now()))
        return result

    def reward_points(self, card_id):
        with self._connect() as conn:
            return conn.execute("SELECT COALESCE(SUM(points), 0) FROM cc_rewards WHERE card_id = ?", (card_id,)).fetchone()[0]

    def redeem_points(self, cid, points):
        card = self.credit_card(cid)
        if not card or card["status"] != "Active":
            raise BankError("You have no active credit card.")
        points = int(points)
        have = self.reward_points(card["id"])
        if points < 100 or points > have:
            raise BankError(f"You can redeem from 100 points up to your {have} points.")
        value = points * POINT_VALUE
        with self._connect() as conn:
            conn.execute("INSERT INTO cc_rewards (card_id, points, reason, created_at) VALUES (?, ?, ?, ?)",
                         (card["id"], -points, "Redeemed as statement credit", now()))
            conn.execute("UPDATE credit_cards SET outstanding = outstanding - ? WHERE id = ?", (value, card["id"]))
            conn.execute("INSERT INTO cc_transactions (card_id, kind, amount, merchant, created_at) VALUES (?, ?, ?, ?, ?)",
                         (card["id"], "Reward credit", value, f"{points} points", now()))
        return value

    def emi_options(self, cid):
        """Purchases of the last 30 days from 5,000 rupees that are not on EMI yet."""
        card = self.credit_card(cid)
        if not card:
            return []
        since = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT t.* FROM cc_transactions t WHERE t.card_id = ? AND t.kind = 'Purchase' AND t.amount >= ? "
                "AND t.created_at >= ? AND NOT EXISTS (SELECT 1 FROM cc_emi e WHERE e.tx_id = t.id) ORDER BY t.id DESC",
                (card["id"], EMI_MIN, since))]
        for r in rows:
            r["plans"] = {m: emi_amount(r["amount"], m, rate) for m, rate in EMI_RATES.items()}
        return rows

    def convert_to_emi(self, cid, tx_id, months):
        months = int(months)
        if months not in EMI_RATES:
            raise BankError("Choose 3, 6 or 12 months.")
        if not any(o["id"] == int(tx_id) for o in self.emi_options(cid)):
            raise BankError("This purchase cannot be changed into EMI.")
        card = self.credit_card(cid)
        with self._connect() as conn:
            tx = conn.execute("SELECT * FROM cc_transactions WHERE id = ?", (tx_id,)).fetchone()
            emi = emi_amount(tx["amount"], months, EMI_RATES[months])
            conn.execute("INSERT INTO cc_emi (card_id, tx_id, principal, months, rate, emi, next_due, created_at) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (card["id"], tx["id"], tx["amount"], months, EMI_RATES[months],
                                                            emi, (date.today() + timedelta(days=30)).isoformat(), now()))
            # the purchase leaves the revolving balance; every month one instalment comes back into it
            conn.execute("UPDATE credit_cards SET outstanding = outstanding - ? WHERE id = ?", (tx["amount"], card["id"]))
            conn.execute("INSERT INTO cc_transactions (card_id, kind, amount, merchant, created_at) VALUES (?, ?, ?, ?, ?)",
                         (card["id"], "Moved to EMI", tx["amount"], f"{months} x {format_money(emi, 'INR')}", now()))
        return emi

    def emi_plans(self, card_id):
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM cc_emi WHERE card_id = ? ORDER BY id DESC", (card_id,))]

    def bill_emis(self, today=None):
        """Daily job: put the instalments that are due into the card balance."""
        today = (today or date.today()).isoformat()
        n = 0
        with self._connect() as conn:
            for e in conn.execute("SELECT * FROM cc_emi WHERE status = 'Active' AND next_due <= ?", (today,)).fetchall():
                conn.execute("UPDATE credit_cards SET outstanding = outstanding + ? WHERE id = ?", (e["emi"], e["card_id"]))
                conn.execute("INSERT INTO cc_transactions (card_id, kind, amount, merchant, created_at) VALUES (?, ?, ?, ?, ?)",
                             (e["card_id"], "EMI", e["emi"], f"Instalment {e['paid_months'] + 1} of {e['months']}", now()))
                paid = e["paid_months"] + 1
                nxt = (date.fromisoformat(e["next_due"]) + timedelta(days=30)).isoformat()
                conn.execute("UPDATE cc_emi SET paid_months = ?, next_due = ?, status = ? WHERE id = ?",
                             (paid, nxt, "Closed" if paid >= e["months"] else "Active", e["id"]))
                n += 1
        return n

    def make_cc_statements(self, today=None):
        self.bill_emis(today)
        return super().make_cc_statements(today)

    def create_virtual_card(self, cid, spend_limit):
        """A card number only for shopping online, on the same credit limit. The full number and the CVV are shown
        once; PyBank keeps only their hashes."""
        card = self.credit_card(cid)
        if not card or card["status"] != "Active":
            raise BankError("You need an active credit card first.")
        if spend_limit <= 0 or spend_limit > card["limit_amount"]:
            raise BankError("The limit of a virtual card is above zero and not above the credit limit.")
        with self._connect() as conn:
            if conn.execute("SELECT COUNT(*) FROM virtual_cards WHERE card_id = ? AND status = 'Active'",
                            (card["id"],)).fetchone()[0] >= 3:
                raise BankError("You can have 3 active virtual cards.")
            body = VC_BIN + "".join(secrets.choice("0123456789") for _ in range(9))
            number = body + luhn_digit(body)
            cvv = "".join(secrets.choice("0123456789") for _ in range(3))
            expires = (date.today() + timedelta(days=365)).strftime("%m/%y")
            conn.execute("INSERT INTO virtual_cards (card_id, number_hash, last4, cvv_hash, expires, spend_limit, "
                         "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (card["id"], hashlib.sha256(number.encode()).hexdigest(), number[-4:],
                          hashlib.sha256((number + cvv).encode()).hexdigest(), expires, spend_limit, now()))
        return {"number": number, "cvv": cvv, "expires": expires}

    def virtual_cards(self, card_id):
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM virtual_cards WHERE card_id = ? ORDER BY id DESC", (card_id,))]

    def close_virtual_card(self, cid, vid):
        card = self.credit_card(cid)
        with self._connect() as conn:
            conn.execute("UPDATE virtual_cards SET status = 'Closed' WHERE id = ? AND card_id = ?",
                         (vid, card["id"] if card else -1))

    def vc_purchase(self, number, cvv, expires, amount, merchant):
        """Sandbox online shop: pays with a virtual card."""
        number = re.sub(r"\D", "", number or "")
        if not luhn_ok(number):
            return "DECLINED: wrong card number"
        with self._connect() as conn:
            v = conn.execute("SELECT * FROM virtual_cards WHERE number_hash = ?",
                             (hashlib.sha256(number.encode()).hexdigest(),)).fetchone()
            if v is None or v["cvv_hash"] != hashlib.sha256((number + str(cvv)).encode()).hexdigest() \
                    or v["expires"] != expires:
                return "DECLINED: card details do not match"
            if v["status"] != "Active":
                return "DECLINED: virtual card closed"
            if v["spent"] + amount > v["spend_limit"]:
                return "DECLINED: limit of the virtual card reached"
        result = self.cc_purchase(v["card_id"], amount, f"{merchant} (virtual ..{v['last4']})")
        if result == "APPROVED":
            with self._connect() as conn:
                conn.execute("UPDATE virtual_cards SET spent = spent + ? WHERE id = ?", (amount, v["id"]))
        return result

    # ================================================================ payment requests (link + QR)
    def create_pay_request(self, cid, account_number, amount, note, days=7):
        acc = self.account_of(cid, account_number) if account_number else self.get_account(cid)
        if acc.status != "Active":
            raise BankError("Money can only be asked into an active account.")
        if amount <= 0:
            raise BankError("Enter an amount above zero.")
        days = int(days or 7)
        if not 1 <= days <= REQUEST_DAYS_MAX:
            raise BankError(f"A request can stay open from 1 to {REQUEST_DAYS_MAX} days.")
        token = secrets.token_urlsafe(12)
        with self._connect() as conn:
            if conn.execute("SELECT COUNT(*) FROM pay_requests WHERE customer_id = ? AND status = 'Open'",
                            (cid,)).fetchone()[0] >= 20:
                raise BankError("You can have 20 open requests.")
            conn.execute("INSERT INTO pay_requests (token, customer_id, account_number, amount, currency, note, "
                         "expires_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (token, cid, acc.number, amount, acc.currency, " ".join((note or "").split())[:60],
                          (datetime.now() + timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S"), now()))
        return token

    def pay_requests(self, cid):
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM pay_requests WHERE customer_id = ? ORDER BY id DESC",
                                                  (cid,))]
        for r in rows:
            if r["status"] == "Open" and r["expires_at"] < now():
                r["status"] = "Expired"
        return rows

    def pay_request(self, token, count=False):
        with self._connect() as conn:
            r = conn.execute("SELECT * FROM pay_requests WHERE token = ?", (token or "",)).fetchone()
            if r is None:
                return None
            if count:
                conn.execute("UPDATE pay_requests SET views = views + 1 WHERE id = ?", (r["id"],))
        r = dict(r)
        if r["status"] == "Open" and r["expires_at"] < now():
            r["status"] = "Expired"
        c = self.get_customer(r["customer_id"])
        parts = c.full_name.split()
        r["payee"] = parts[0] + (" " + parts[-1][0] + "." if len(parts) > 1 else "")     # first name + initial only
        return r

    def cancel_pay_request(self, cid, rid):
        with self._connect() as conn:
            conn.execute("UPDATE pay_requests SET status = 'Cancelled' WHERE id = ? AND customer_id = ? AND status = 'Open'",
                         (rid, cid))

    def pay_the_request(self, payer_cid, token, pin, from_number=None):
        r = self.pay_request(token)
        if r is None or r["status"] != "Open":
            raise BankError("This request cannot be paid any more.")
        if r["customer_id"] == payer_cid:
            raise BankError("This is your own request.")
        src = self.account_of(payer_cid, from_number) if from_number else self.get_account(payer_cid)
        if src.currency != r["currency"]:
            raise BankError(f"Please pay from an account in {r['currency']}.")
        with self._connect() as conn:                       # mark first: a double click never pays twice
            n = conn.execute("UPDATE pay_requests SET status = 'Paying' WHERE id = ? AND status = 'Open'", (r["id"],)).rowcount
        if not n:
            raise BankError("This request cannot be paid any more.")
        try:
            ref = self.transfer(payer_cid, r["account_number"], r["amount"], pin, f"Request: {r['note']}"[:60],
                                from_number=src.number)
        except BankError:
            with self._connect() as conn:
                conn.execute("UPDATE pay_requests SET status = 'Open' WHERE id = ?", (r["id"],))
            raise
        with self._connect() as conn:
            conn.execute("UPDATE pay_requests SET status = 'Paid', paid_by = ?, paid_at = ? WHERE id = ?",
                         (payer_cid, now(), r["id"]))
        return ref

    @staticmethod
    def qr_svg(text):
        import segno
        buf = io.BytesIO()
        segno.make(text, error="m").save(buf, kind="svg", scale=6, border=2, xmldecl=False, svgns=True, dark="#0b2545")
        return buf.getvalue()

    # ================================================================ help answers from the bank's own pages
    def help_answer(self, question, lang="en"):
        """Find the paragraph of the website or the FAQ that fits the question best (TF-IDF and cosine)."""
        docs = []
        for f in self.faqs(lang):
            docs.append((f["question"], f["answer"], f"/faq#faq-{f['id']}"))
        for p in self.site_pages(lang) if hasattr(self, "site_pages") else []:
            for para in re.split(r"\n\s*\n", p.get("body", "")):
                if len(para) > 40:
                    docs.append((p.get("title", ""), para.strip(), f"/page/{p.get('slug', '')}"))
        q = words(question)
        if not q or not docs:
            return None
        toks = [Counter(words(t + " " + b)) for t, b, _ in docs]
        df = Counter(w for t in toks for w in t)
        n = len(docs)
        idf = {w: math.log((n + 1) / (c + 1)) + 1 for w, c in df.items()}

        def vec(cnt):
            v = {w: c * idf.get(w, 0) for w, c in cnt.items()}
            norm = math.sqrt(sum(x * x for x in v.values())) or 1
            return {w: x / norm for w, x in v.items()}
        qv = vec(Counter(q))
        best, score = None, 0.0
        for i, t in enumerate(toks):
            dv = vec(t)
            s = sum(qv[w] * dv.get(w, 0) for w in qv)
            if s > score:
                best, score = i, s
        if best is None or score < 0.2:
            return None
        title, body, url = docs[best]
        return {"title": title, "text": body[:500], "url": url, "score": round(score, 2)}

    def refresh_rates_if_old(self, hours=None):
        """Exchange rates during the day: read again when they are older than the setting (default 4 hours)."""
        hours = int(hours or self.settings().get("fx_refresh_hours") or 4)
        last = self.settings().get("fx_refreshed_at", "")
        if last and last > (datetime.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S"):
            return False
        with self._connect() as conn:
            self.save_setting(conn, "fx_refreshed_at", now())
        self.refresh_fx_rates()
        return True


class LaunchOfficeMixin:
    """Back-office side of the launch part (mixed into v4_views.Office before the four-eyes class)."""

    # ================================================================ approval rules ("who approves what")
    def approval_rules(self):
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM approval_rules ORDER BY operation, min_amount DESC")]

    def save_approval_rule(self, by, operation, currency, min_amount, ability, approvers):
        import roles
        if operation not in OPERATIONS:
            raise BankError("Choose an operation.")
        if ability not in roles.ABILITIES:
            raise BankError("Choose the ability of the people who approve.")
        approvers = int(approvers or 1)
        if not 1 <= approvers <= 3:
            raise BankError("One, two or three people can approve.")
        currency = (currency or "").upper()
        if currency and currency not in world.CURRENCIES:
            raise BankError("Unknown currency.")
        if min_amount < 0:
            raise BankError("The amount cannot be negative.")
        with self._connect() as conn:
            rid = conn.execute("INSERT INTO approval_rules (operation, currency, min_amount, ability, approvers, "
                               "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (operation, currency, min_amount, ability, approvers, by["staff_id"], now())).lastrowid
            self.audit(conn, by, "Approval rule", operation, f"from {min_amount} {currency}: {ability} x{approvers}")
        return rid

    def delete_approval_rule(self, by, rid):
        with self._connect() as conn:
            conn.execute("DELETE FROM approval_rules WHERE id = ?", (rid,))
            self.audit(conn, by, "Approval rule deleted", str(rid))

    def rule_for(self, operation, currency, amount):
        """The strictest active rule that covers this amount (highest threshold first), or None."""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM approval_rules WHERE active = 1 AND operation = ? AND min_amount <= ? "
                                "AND (currency = '' OR currency = ?) ORDER BY min_amount DESC, approvers DESC",
                                (operation, amount, currency)).fetchall()
        return dict(rows[0]) if rows else None

    def ask_approval(self, by, operation, ref, summary, currency, amount, payload):
        """Put an operation into the approval queue when a rule covers it; returns the approval id or None."""
        rule = self.rule_for(operation, currency, amount)
        if rule is None:
            return None
        with self._connect() as conn:
            return conn.execute("INSERT INTO approvals (operation, ref, summary, currency, amount, payload, rule_id, "
                                "ability, needed, requested_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                                (operation, ref, summary[:200], currency, amount, json.dumps(payload), rule["id"],
                                 rule["ability"], rule["approvers"], by, now())).lastrowid

    def approvals(self, status="Waiting"):
        with self._connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM approvals WHERE status = ? ORDER BY id DESC LIMIT 200",
                                                  (status,))]
        for r in rows:
            r["signed"] = [s for s in r["signed_by"].split(",") if s]
        return rows

    def sign_approval(self, staff, approval_id, approve=True):
        """One signature. The person who asked can never sign, nobody signs twice, and the signer needs the ability
        of the rule. When enough people have signed, the operation is done."""
        import roles
        with self._connect() as conn:
            a = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
            if a is None or a["status"] != "Waiting":
                raise BankError("This approval is not waiting any more.")
            a = dict(a)
            if staff["staff_id"] == a["requested_by"]:
                raise BankError("The person who asked cannot approve it too (four-eyes rule).")
            signed = [s for s in a["signed_by"].split(",") if s]
            if staff["staff_id"] in signed:
                raise BankError("You have already signed this approval.")
            if not roles.can(staff, a["ability"]):
                raise BankError("Your abilities do not allow you to approve this.")
            if not approve:
                conn.execute("UPDATE approvals SET status = 'Rejected', decided_at = ?, signed_by = ? WHERE id = ?",
                             (now(), ",".join(signed + [staff["staff_id"]]), approval_id))
                self.audit(conn, staff, "Approval rejected", str(approval_id))
                return "Rejected"
            signed.append(staff["staff_id"])
            done = len(signed) >= a["needed"]
            conn.execute("UPDATE approvals SET signed_by = ?, status = ?, decided_at = ? WHERE id = ?",
                         (",".join(signed), "Approved" if done else "Waiting", now() if done else "", approval_id))
            self.audit(conn, staff, "Approval signed", str(approval_id), f"{len(signed)} of {a['needed']}")
        if done:
            self._run_approved(a, staff)
            return "Approved"
        return f"Signed {len(signed)} of {a['needed']}"

    def _run_approved(self, a, staff):
        p = json.loads(a["payload"] or "{}")
        if a["operation"] == "branch_cash":
            self._branch_move_approved(int(a["ref"]), staff)
        elif a["operation"] == "credit_limit":
            with self._connect() as conn:
                conn.execute("UPDATE credit_cards SET limit_amount = ? WHERE id = ?", (p["limit"], p["card_id"]))
                self.audit(conn, staff, "Credit limit (approved)", str(p["card_id"]), str(p["limit"]))
        elif a["operation"] == "manual_entry":
            maker = self.get_staff(a["requested_by"]) or staff
            super().manual_entry(maker, p["cid"], p["kind"], p["amount"], p["description"], checked=True)

    def manual_entry(self, by, cid, kind, amount, description, checked=False):
        """A rule of the administrator decides who approves a manual entry; without a rule the four-eyes limit of
        version 1.4 stays."""
        if not checked:
            acc = self.bank.get_account(cid)
            description = " ".join((description or "").split())
            if kind in ("CR", "DR") and len(description) >= 5:
                aid = self.ask_approval(by["staff_id"], "manual_entry", cid,
                                        f"{'Credit' if kind == 'CR' else 'Debit'} {format_money(amount, acc.currency)} "
                                        f"for {cid}: {description}", acc.currency, amount,
                                        {"cid": cid, "kind": kind, "amount": amount, "description": description})
                if aid:
                    return {"pending": aid, "rule": True}
        return super().manual_entry(by, cid, kind, amount, description, checked=checked)

    def set_credit_limit(self, by, card_id, limit):
        aid = self.ask_approval(by["staff_id"], "credit_limit", str(card_id), f"New credit limit {format_money(limit, 'INR')} "
                                f"for card {card_id}", "INR", limit, {"card_id": card_id, "limit": limit})
        if aid:
            return {"pending": aid}
        return self.bank.set_credit_limit(by, card_id, limit)

    # ================================================================ branches and their vaults
    def branches(self):
        return {code: world.BRANCHES[code] for code in BRANCH_CODES if code in world.BRANCHES}

    def branch_vault(self, branch):
        if branch == "IN":                                   # the head office keeps the vault of version 1.6
            self.ensure_vault()
            return {r["currency"]: r["balance"] for r in self.vault()}
        with self._connect() as conn:
            return {r["currency"]: r["balance"] for r in conn.execute(
                "SELECT currency, balance FROM branch_vaults WHERE branch = ? ORDER BY currency", (branch,))}

    def _vault_add(self, conn, branch, currency, delta):
        if branch == "IN":
            row = conn.execute("SELECT balance FROM vault WHERE currency = ?", (currency,)).fetchone()
            if row is None:
                conn.execute("INSERT INTO vault (currency, balance, updated_at) VALUES (?, 0, ?)", (currency, now()))
                row = {"balance": 0}
            if row["balance"] + delta < 0:
                raise BankError("The vault of the sending branch does not have this much cash.")
            conn.execute("UPDATE vault SET balance = balance + ?, updated_at = ? WHERE currency = ?", (delta, now(), currency))
            return
        row = conn.execute("SELECT balance FROM branch_vaults WHERE branch = ? AND currency = ?", (branch, currency)).fetchone()
        if row is None:
            conn.execute("INSERT INTO branch_vaults (branch, currency, balance, updated_at) VALUES (?, ?, 0, ?)",
                         (branch, currency, now()))
            row = {"balance": 0}
        if row["balance"] + delta < 0:
            raise BankError("The vault of the sending branch does not have this much cash.")
        conn.execute("UPDATE branch_vaults SET balance = balance + ?, updated_at = ? WHERE branch = ? AND currency = ?",
                     (delta, now(), branch, currency))

    def fund_branch(self, by, branch, currency, amount):
        """Opening cash of a new branch (from the cash van of the head office)."""
        if branch not in self.branches() or branch == "IN":
            raise BankError("Choose a branch.")
        with self._connect() as conn:
            self._vault_add(conn, branch, currency, amount)
            self.audit(conn, by, "Branch vault opening cash", branch, f"{amount} {currency}")

    def request_branch_cash(self, by, from_branch, to_branch, currency, amount, note=""):
        b = self.branches()
        if from_branch not in b or to_branch not in b or from_branch == to_branch:
            raise BankError("Choose two different branches.")
        if amount <= 0:
            raise BankError("Enter an amount above zero.")
        if self.branch_vault(from_branch).get(currency, 0) < amount:
            raise BankError("The vault of the sending branch does not have this much cash.")
        with self._connect() as conn:
            mid = conn.execute("INSERT INTO branch_cash_moves (from_branch, to_branch, currency, amount, requested_by, "
                               "note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (from_branch, to_branch, currency, amount, by["staff_id"], (note or "")[:80], now())).lastrowid
            self.audit(conn, by, "Branch cash asked", f"{from_branch}->{to_branch}", f"{amount} {currency}")
        aid = self.ask_approval(by["staff_id"], "branch_cash", str(mid),
                                f"{format_money(amount, currency)} from {b[from_branch]['name']} to {b[to_branch]['name']}",
                                currency, amount, {})
        if aid is None:                                     # no rule: one second person signs on the vault page
            return mid
        with self._connect() as conn:
            conn.execute("UPDATE branch_cash_moves SET status = 'Waiting approval' WHERE id = ?", (mid,))
        return mid

    def branch_moves(self, limit=100):
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM branch_cash_moves ORDER BY id DESC LIMIT ?", (limit,))]

    def approve_branch_cash(self, by, move_id):
        """Second signature (when no approval rule covers the move): the cash leaves the sending vault."""
        with self._connect() as conn:
            m = conn.execute("SELECT * FROM branch_cash_moves WHERE id = ?", (move_id,)).fetchone()
        if m is None or m["status"] != "Requested":
            raise BankError("This cash move is not waiting for a signature.")
        if m["requested_by"] == by["staff_id"]:
            raise BankError("The person who asked cannot sign the move too (two signatures).")
        self._branch_move_approved(move_id, by)

    def _branch_move_approved(self, move_id, staff):
        with self._connect() as conn:
            m = conn.execute("SELECT * FROM branch_cash_moves WHERE id = ?", (move_id,)).fetchone()
            if m is None or m["status"] not in ("Requested", "Waiting approval"):
                raise BankError("This cash move is not waiting for a signature.")
            self._vault_add(conn, m["from_branch"], m["currency"], -m["amount"])
            conn.execute("UPDATE branch_cash_moves SET status = 'In transit', approved_by = ?, sent_at = ? WHERE id = ?",
                         (staff["staff_id"], now(), move_id))
            self.audit(conn, staff, "Branch cash sent", str(move_id))

    def receive_branch_cash(self, by, move_id):
        """Third person at the receiving branch confirms that the cash arrived; then it is in that vault."""
        with self._connect() as conn:
            m = conn.execute("SELECT * FROM branch_cash_moves WHERE id = ?", (move_id,)).fetchone()
            if m is None or m["status"] != "In transit":
                raise BankError("This cash is not on its way.")
            if by["staff_id"] in (m["requested_by"], m["approved_by"]):
                raise BankError("Somebody who did not send the cash must confirm that it arrived.")
            self._vault_add(conn, m["to_branch"], m["currency"], m["amount"])
            conn.execute("UPDATE branch_cash_moves SET status = 'Received', received_by = ?, received_at = ? WHERE id = ?",
                         (by["staff_id"], now(), move_id))
            self.audit(conn, by, "Branch cash received", str(move_id))

    # ================================================================ selfie check of online applicants
    def face_check(self, cid):
        with self._connect() as conn:
            r = conn.execute("SELECT * FROM face_checks WHERE customer_id = ? ORDER BY id DESC", (cid,)).fetchone()
        return dict(r) if r else None

    def record_face_check(self, by, cid, result, note=""):
        if result not in ("Match", "No match", "Unclear"):
            raise BankError("Choose Match, No match or Unclear.")
        if not any(d["kind"] == "Selfie" for d in self.bank.documents(cid)):
            raise BankError("This customer has no selfie.")
        with self._connect() as conn:
            conn.execute("INSERT INTO face_checks (customer_id, result, note, checked_by, checked_at) VALUES (?, ?, ?, ?, ?)",
                         (cid, result, (note or "")[:120], by["staff_id"], now()))
            self.audit(conn, by, "Face check", cid, result)

    # ================================================================ cheques: MICR line and picture
    def add_cheque_micr(self, by, cheque_id, micr_line, image=None):
        m = parse_micr(micr_line)
        with self._connect() as conn:
            q = conn.execute("SELECT * FROM cheques WHERE id = ?", (cheque_id,)).fetchone()
            if q is None:
                raise BankError("Cheque not found.")
            if q["cheque_no"] and q["cheque_no"] != m["cheque_no"]:
                raise BankError(f"The MICR line says cheque {m['cheque_no']}, the cheque was entered as {q['cheque_no']}.")
        doc = 0
        if image:
            doc = self.bank.add_document(q["customer_id"], "Other", image[0], image[1], purpose=f"cheque:{cheque_id}")
        with self._connect() as conn:
            conn.execute("UPDATE cheques SET micr = ?, image_doc = ? WHERE id = ?",
                         (f"{m['cheque_no']} {m['micr']} {m['account_short']} {m['tx_code']}", doc or 0, cheque_id))
            self.audit(conn, by, "Cheque MICR", str(cheque_id), m["micr"])
        return m

    # ================================================================ weekly report and intraday rates
    def weekly_report(self, today=None):
        today = today or date.today()
        since = (today - timedelta(days=7)).isoformat()
        with self._connect() as conn:
            one = lambda sql, *a: conn.execute(sql, a).fetchone()[0] or 0          # noqa: E731
            return {"since": since, "until": today.isoformat(),
                    "new_customers": one("SELECT COUNT(*) FROM customers WHERE created_at >= ?", since),
                    "customers": one("SELECT COUNT(*) FROM customers WHERE status = 'Active'"),
                    "transactions": one("SELECT COUNT(*) FROM transactions WHERE created_at >= ?", since),
                    "pending_apps": one("SELECT COUNT(*) FROM customers WHERE status = 'Pending'"),
                    "held": one("SELECT COUNT(*) FROM payment_holds WHERE status = 'Held'"),
                    "approvals": one("SELECT COUNT(*) FROM approvals WHERE status = 'Waiting'"),
                    "in_transit": one("SELECT COUNT(*) FROM branch_cash_moves WHERE status = 'In transit'"),
                    "pay_requests": one("SELECT COUNT(*) FROM pay_requests WHERE paid_at >= ?", since),
                    "errors": one("SELECT COUNT(*) FROM error_log WHERE at >= ?", since)}

    def weekly_report_text(self, today=None):
        r = self.weekly_report(today)
        return ("PyBank weekly report",
                f"Week {r['since']} to {r['until']}\n\n"
                f"Active customers: {r['customers']} ({r['new_customers']} new)\n"
                f"Applications waiting: {r['pending_apps']}\nTransactions: {r['transactions']}\n"
                f"Payments held by screening: {r['held']}\nApprovals waiting: {r['approvals']}\n"
                f"Cash on its way between branches: {r['in_transit']}\nPayment requests paid: {r['pay_requests']}\n"
                f"Errors: {r['errors']}\n\n- PyBank")

    def send_weekly_report(self, today=None, force=False):
        from bank import is_example_email
        today = today or date.today()
        if not force:
            if today.weekday() != 0 or self.bank.settings().get("weekly_report_on", "1") != "1":
                return 0
            with self._connect() as conn:
                row = conn.execute("SELECT value FROM settings WHERE key = 'weekly_report_at'").fetchone()
                if row and row[0] >= today.isoformat():
                    return 0
                self.bank.save_setting(conn, "weekly_report_at", today.isoformat())
        subject, text = self.weekly_report_text(today)
        sent = 0
        for s in self.staff_list():
            if s.get("role") == "admin" and s.get("active") and s.get("email") and not is_example_email(s["email"]):
                try:
                    self.bank.notifier.send_email(s["email"], subject, text)
                    sent += 1
                except Exception:
                    pass
        return sent
