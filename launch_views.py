"""
launch_views.py - the pages of the launch part of PyBank 1.6 (the rules are in launch.py).

Public        sign in with Google, Microsoft, Apple, Facebook, Yandex or GitHub; sign in with a passkey; pay a payment
              request (/pay/<token>, with a QR code); the sandbox shop for virtual cards.
Net Banking   passkeys and linked sign-in accounts, payment requests, credit card rewards / EMI / virtual cards.
Back office   approval rules and the approval queue, branches with their vaults and cash between branches, the
              official sanctions lists, the selfie check of applicants, the MICR line of cheques, the weekly report.
"""

import time

from flask import Response, abort, flash, jsonify, redirect, render_template, request, session, url_for

import passkeys as pk
import roles
import sso
import world
from bank import BankError, parse_amount
from launch import BRANCH_CODES, EMI_RATES, OPERATIONS, POINT_VALUE

# back-office addresses of the launch part -> the ability they need (put in front of the list of version 1.6)
PAGE_RULES = [("/admin/approval-rules", "abilities.manage"),
              ("/admin/branches", "vault.manage"), ("/admin/official-lists", "screening"),
              ("/admin/face-check", "applications"), ("POST:/admin/cheques/*/micr", "cheques.clear"),
              ("/admin/weekly-report", "reports.view")]


def register(app, bank, office, h):
    login_required, current = h["login_required"], h["current"]
    staff_required, office_page, client_ip = h["staff_required"], h["office_page"], h["client_ip"]
    env = bank.notifier.env
    if PAGE_RULES[0] not in roles.ABILITY_FOR_PATH:
        roles.ABILITY_FOR_PATH[2:2] = PAGE_RULES
    # every staff member may open the queue; signing still needs the ability named in the rule
    roles.OPEN_PATHS.add("/admin/approval-queue")

    def base():
        return (env.get("APP_URL") or request.host_url).rstrip("/")

    def rp_id():
        return request.host.split(":")[0]

    @app.context_processor
    def launch_globals():
        return {"SSO_PROVIDERS": sso.enabled(env), "BRANCHES_ALL": office.branches(), "OPERATIONS": OPERATIONS,
                "EMI_RATES": EMI_RATES}

    def start_customer_session(c):
        """The same steps as the password login: a new session, the language, the second step when 2FA is on."""
        keep = {k: session[k] for k in ("csrf_token", "staff_id", "staff_active", "lang") if k in session}
        session.clear()
        session.update(**keep)
        if c.totp_enabled:
            session.update(pending_cid=c.customer_id, pending_at=time.time(), pending_tries=0,
                           pending_previous=c.last_login)
            return redirect(url_for("login_verify"))
        session.update(cid=c.customer_id, last_active=time.time(), previous_login=c.last_login,
                       sid=bank.start_session(c.customer_id, client_ip(), request.user_agent.string))
        with bank._connect() as conn:
            conn.execute("UPDATE customers SET last_login = ? WHERE customer_id = ?",
                         (time.strftime("%Y-%m-%d %H:%M:%S"), c.customer_id))
        return redirect(url_for("dashboard"))

    # ================================================================ sign in with other accounts
    def sso_redirect(name):
        return base() + url_for("sso_callback", provider=name)

    def seal():
        from itsdangerous import URLSafeTimedSerializer
        return URLSafeTimedSerializer(app.secret_key, salt="sso-apple")

    @app.route("/auth/sso/<provider>")
    def sso_start(provider):
        cfg = sso.config(env, provider)
        if not cfg:
            abort(404)
        url, saved = sso.start(cfg, sso_redirect(provider))
        session["sso"] = saved
        resp = redirect(url)
        if cfg.get("form_post"):                  # Apple posts from its own site: the Lax session cookie is not sent
            resp.set_cookie("pb_sso", seal().dumps(saved), max_age=600, secure=True, httponly=True, samesite="None",
                            path=url_for("sso_callback", provider=provider))
        return resp

    @app.route("/auth/sso/<provider>/callback", methods=["GET", "POST"])
    def sso_callback(provider):
        cfg = sso.config(env, provider)
        if not cfg or (request.method == "POST" and not cfg.get("form_post")):
            abort(404)
        saved = session.pop("sso", None)
        if saved is None and request.cookies.get("pb_sso"):
            try:
                saved = seal().loads(request.cookies["pb_sso"], max_age=600)
            except Exception:
                saved = None
        args = request.form if request.method == "POST" else request.args
        if not bank.rate_ok("login", client_ip()):
            flash("Too many login attempts from this network. Please wait 10 minutes.", "error")
            return redirect(url_for("login"))
        try:
            who = sso.finish(cfg, saved, args, sso_redirect(provider), http=getattr(bank, "http", None))
            c = bank.customer_for_sso(provider, who["subject"], who["email"], who["verified"])
        except (sso.SignInError, BankError) as e:
            flash(str(e), "error")
            return redirect(url_for("login"))
        except Exception:
            flash(f"Sign-in with {cfg['name']} did not work. Please try again.", "error")
            return redirect(url_for("login"))
        if c is None:
            session["sso_prefill"] = {"email": who["email"], "full_name": who["name"]}
            flash(f"No PyBank customer has the email {who['email']}. You can open an account; your name and email "
                  "are already filled in.", "info")
            return redirect(url_for("register"))
        resp = start_customer_session(c)
        resp.delete_cookie("pb_sso", path=url_for("sso_callback", provider=provider))
        return resp

    # ================================================================ passkeys
    @app.route("/passkeys/login/options", methods=["POST"])
    def passkey_login_options():
        if not bank.rate_ok("login", client_ip()):
            return jsonify(error="Too many login attempts from this network. Please wait 10 minutes."), 429
        saved = pk.new_challenge()
        session["pk_login"] = saved
        return jsonify(pk.assertion_options(saved, rp_id()))

    @app.route("/passkeys/login", methods=["POST"])
    def passkey_login():
        try:
            challenge = pk.check_challenge(session.pop("pk_login", None))
            cred = (request.get_json(silent=True) or {}).get("credential") or {}
            stored = bank.passkey(str(cred.get("id", "")))
            if not stored:
                raise pk.PasskeyError("This passkey is not known here. Log in with your password and add it in Security.")
            count, uv = pk.verify_assertion(cred, challenge, base(), rp_id(), stored)
        except pk.PasskeyError as e:
            return jsonify(error=str(e)), 400
        bank.passkey_used(stored["cred_id"], count)
        c = bank.get_customer(stored["customer_id"])
        if c.status != "Active":
            return jsonify(error="This customer account is not active. Please contact the bank."), 403
        if uv:                                   # fingerprint / face / device PIN: counts as the second step
            c.totp_enabled = 0
        resp = start_customer_session(c)
        return jsonify(next=resp.location)

    @app.route("/netbanking/sign-in-methods", methods=["GET", "POST"])
    @login_required
    def nb_signin_methods():
        cid = session["cid"]
        if request.method == "POST":
            f = request.form
            if f.get("action") == "delete_passkey":
                bank.delete_passkey(cid, int(f.get("id") or 0))
                flash("The passkey was removed.", "success")
            elif f.get("action") == "unlink":
                bank.remove_customer_login(cid, int(f.get("id") or 0))
                flash("The account is not linked any more.", "success")
            return redirect(url_for("nb_signin_methods"))
        customer, acc = current()
        return render_template("netbanking/signin_methods.html", customer=customer, account=acc, acc=acc,
                               keys=bank.passkeys(cid), logins=bank.customer_logins(cid))

    @app.route("/netbanking/passkeys/options", methods=["POST"])
    @login_required
    def passkey_reg_options():
        c = bank.get_customer(session["cid"])
        saved = pk.new_challenge()
        session["pk_reg"] = saved
        return jsonify(pk.registration_options(saved, rp_id(), "PyBank", c.customer_id, c.email, c.full_name,
                                               bank.passkey_ids(c.customer_id)))

    @app.route("/netbanking/passkeys", methods=["POST"])
    @login_required
    def passkey_register():
        body = request.get_json(silent=True) or {}
        try:
            bank._check_pin(session["cid"], str(body.get("pin", "")))          # the transaction PIN confirms
            challenge = pk.check_challenge(session.pop("pk_reg", None))
            cred = pk.verify_registration(body.get("credential") or {}, challenge, base(), rp_id())
            bank.add_passkey(session["cid"], cred, body.get("name") or "")
        except (pk.PasskeyError, BankError) as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True, message="Your passkey is saved. Next time, log in with your fingerprint or face.")

    # ================================================================ payment requests
    @app.route("/netbanking/request-money", methods=["GET", "POST"])
    @login_required
    def nb_pay_requests():
        customer, acc = current()
        if request.method == "POST":
            f = request.form
            try:
                if f.get("action") == "cancel":
                    bank.cancel_pay_request(customer.customer_id, int(f.get("id") or 0))
                    flash("The request was cancelled.", "success")
                else:
                    token = bank.create_pay_request(customer.customer_id, f.get("account") or acc.number,
                                                    parse_amount(f.get("amount", ""), acc.currency), f.get("note"),
                                                    f.get("days") or 7)
                    session["new_request"] = token
                    flash("Your request is ready. Share the link or let the payer scan the QR code.", "success")
            except BankError as e:
                flash(str(e), "error")
            return redirect(url_for("nb_pay_requests"))
        return render_template("netbanking/pay_requests.html", customer=customer, account=acc, acc=acc,
                               rows=bank.pay_requests(customer.customer_id), base=base(),
                               new=session.pop("new_request", None), accounts=bank.accounts_of(customer.customer_id))

    @app.route("/pay/<token>", methods=["GET", "POST"])
    def pay_request_page(token):
        r = bank.pay_request(token, count=request.method == "GET")
        if r is None:
            abort(404)
        if request.method == "POST":
            if "cid" not in session:
                session["after_login"] = url_for("pay_request_page", token=token)
                return redirect(url_for("login"))
            try:
                ref = bank.pay_the_request(session["cid"], token, request.form.get("pin", ""), request.form.get("account"))
                flash(f"Paid. Reference {ref}.", "success")
                return redirect(url_for("dashboard"))
            except BankError as e:
                flash(str(e), "error")
            r = bank.pay_request(token)
        accounts = bank.accounts_of(session["cid"]) if "cid" in session else []
        resp = app.make_response(render_template("public/pay_request.html", r=r, accounts=accounts, base=base()))
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp

    @app.route("/pay/<token>/qr.svg")
    def pay_request_qr(token):
        if bank.pay_request(token) is None:
            abort(404)
        return Response(bank.qr_svg(base() + url_for("pay_request_page", token=token)), mimetype="image/svg+xml")

    # ================================================================ credit card extras
    @app.route("/netbanking/credit-card/extras", methods=["GET", "POST"])
    @login_required
    def nb_cc_extras():
        customer, acc = current()
        cid = customer.customer_id
        card = bank.credit_card(cid)
        new_card = None
        if request.method == "POST" and card:
            f = request.form
            try:
                if f.get("action") == "redeem":
                    v = bank.redeem_points(cid, int(f.get("points") or 0))
                    flash(f"{world.format_money(v, 'INR')} was taken off your card balance.", "success")
                elif f.get("action") == "emi":
                    emi = bank.convert_to_emi(cid, int(f.get("tx") or 0), int(f.get("months") or 0))
                    flash(f"Done. You pay {world.format_money(emi, 'INR')} a month.", "success")
                elif f.get("action") == "virtual":
                    new_card = bank.create_virtual_card(cid, parse_amount(f.get("limit", ""), "INR"))
                elif f.get("action") == "close_virtual":
                    bank.close_virtual_card(cid, int(f.get("id") or 0))
                    flash("The virtual card was closed.", "success")
            except (BankError, ValueError) as e:
                flash(str(e), "error")
            if not new_card:
                return redirect(url_for("nb_cc_extras"))
        return render_template("netbanking/cc_extras.html", customer=customer, account=acc, acc=acc, card=card, new_card=new_card,
                               points=bank.reward_points(card["id"]) if card else 0, point_value=POINT_VALUE,
                               options=bank.emi_options(cid) if card else [], plans=bank.emi_plans(card["id"]) if card else [],
                               vcards=bank.virtual_cards(card["id"]) if card else [])

    @app.route("/sandbox/shop", methods=["GET", "POST"])
    def sandbox_shop():
        result = None
        if request.method == "POST":
            f = request.form
            try:
                result = bank.vc_purchase(f.get("number", ""), f.get("cvv", ""), f.get("expires", ""),
                                          parse_amount(f.get("amount", ""), "INR"), f.get("merchant") or "Sandbox shop")
            except BankError as e:
                result = "DECLINED: " + str(e)
        return render_template("public/sandbox_shop.html", result=result)

    # ================================================================ back office: approvals
    @app.route("/admin/approval-rules", methods=["GET", "POST"])
    @staff_required()
    def office_approval_rules():
        if request.method == "POST":
            f = request.form
            try:
                if f.get("action") == "delete":
                    office.delete_approval_rule(request.staff, int(f.get("id") or 0))
                else:
                    cur = f.get("currency") or "INR"
                    office.save_approval_rule(request.staff, f.get("operation"), f.get("currency"),
                                              parse_amount(f.get("min_amount") or "0", cur) if f.get("min_amount") else 0,
                                              f.get("ability"), f.get("approvers"))
                flash("Saved.", "success")
            except BankError as e:
                flash(str(e), "error")
            return redirect(url_for("office_approval_rules"))
        return office_page("approval_rules.html", rules=office.approval_rules(), currencies=list(world.CURRENCIES))

    @app.route("/admin/approval-queue", methods=["GET", "POST"])
    @staff_required()
    def office_approval_queue():
        if request.method == "POST":
            try:
                res = office.sign_approval(request.staff, int(request.form.get("id") or 0),
                                           request.form.get("action") != "reject")
                flash(res + ".", "success")
            except BankError as e:
                flash(str(e), "error")
            return redirect(url_for("office_approval_queue"))
        return office_page("approval_queue.html", rows=office.approvals(), done=office.approvals("Approved")[:20])

    # ================================================================ back office: branches
    @app.route("/admin/branches", methods=["GET", "POST"])
    @staff_required()
    def office_branches():
        me = request.staff
        if request.method == "POST":
            f = request.form
            try:
                a = f.get("action")
                cur = f.get("currency") or "INR"
                if a == "request":
                    office.request_branch_cash(me, f.get("from"), f.get("to"), cur, parse_amount(f.get("amount", ""), cur),
                                               f.get("note", ""))
                    flash("The cash move waits for a second signature.", "success")
                elif a == "approve":
                    office.approve_branch_cash(me, int(f.get("id") or 0))
                    flash("Signed. The cash is on its way.", "success")
                elif a == "receive":
                    office.receive_branch_cash(me, int(f.get("id") or 0))
                    flash("The cash arrived and is in the vault of the branch.", "success")
                elif a == "fund":
                    office.fund_branch(me, f.get("branch"), cur, parse_amount(f.get("amount", ""), cur))
                    flash("Opening cash added.", "success")
            except BankError as e:
                flash(str(e), "error")
            return redirect(url_for("office_branches"))
        vaults = {code: office.branch_vault(code) for code in BRANCH_CODES}
        return office_page("branches.html", vaults=vaults, moves=office.branch_moves(), currencies=list(world.CURRENCIES))

    # ================================================================ back office: official lists
    @app.route("/admin/official-lists", methods=["GET", "POST"])
    @staff_required()
    def office_official_lists():
        if request.method == "POST":
            f = request.form
            try:
                if f.get("action") == "auto":
                    with bank._connect() as conn:
                        bank.save_setting(conn, "sanctions_auto", "1" if f.get("on") == "1" else "0")
                    flash("Saved.", "success")
                else:
                    up = request.files.get("file")
                    if not up or not up.filename:
                        raise BankError("Choose the file of the list.")
                    n = bank.load_official_list(request.staff["staff_id"], f.get("source"),
                                                up.read(30 * 1024 * 1024).decode("utf-8", "replace"))
                    bank.screen_all()
                    flash(f"{n} names loaded; all customers were screened again.", "success")
            except (BankError, ValueError) as e:
                flash(str(e), "error")
            return redirect(url_for("office_official_lists"))
        return office_page("official_lists.html", s=bank.settings())

    # ================================================================ back office: selfie check, MICR, report
    @app.route("/admin/face-check/<cid>", methods=["GET", "POST"])
    @staff_required()
    def office_face_check(cid):
        if request.method == "POST":
            try:
                office.record_face_check(request.staff, cid, request.form.get("result"), request.form.get("note"))
                flash("Saved.", "success")
                return redirect(url_for("office_applications"))
            except BankError as e:
                flash(str(e), "error")
        docs = bank.documents(cid)
        return office_page("face_check.html", customer=bank.get_customer(cid), last=office.face_check(cid),
                           selfie=next((d for d in docs if d["kind"] == "Selfie"), None),
                           idproof=next((d for d in docs if d["kind"] == "ID proof"), None))

    @app.route("/admin/cheques/<int:qid>/micr", methods=["POST"])
    @staff_required()
    def office_cheque_micr(qid):
        try:
            img = request.files.get("image")
            m = office.add_cheque_micr(request.staff, qid, request.form.get("micr", ""),
                                       (img.filename, img.read()) if img and img.filename else None)
            flash(f"MICR checked: cheque {m['cheque_no']}, bank code {m['bank']}, branch {m['branch']}.", "success")
        except BankError as e:
            flash(str(e), "error")
        return redirect(url_for("office_cheques"))

    @app.route("/admin/weekly-report", methods=["GET", "POST"])
    @staff_required()
    def office_weekly_report():
        if request.method == "POST":
            n = office.send_weekly_report(force=True)
            flash(f"Sent to {n} administrators (demo and test addresses are skipped).", "success" if n else "info")
            return redirect(url_for("office_weekly_report"))
        subject, text = office.weekly_report_text()
        return office_page("weekly_report.html", rep=office.weekly_report(), subject=subject, text=text)

    # ================================================================ the jobs of the launch part
    @app.before_request
    def launch_jobs():
        if not app.config.get("HOUSEKEEPING") or request.endpoint == "static":
            return
        last = app.config.get("LAUNCH_JOBS_AT", 0)
        if time.time() - last < 600:
            return
        app.config["LAUNCH_JOBS_AT"] = time.time()
        for job in (bank.refresh_rates_if_old, office.send_weekly_report):
            try:
                job()
            except Exception as e:                         # never block the website because of a job
                app.logger.warning("launch job failed: %s", e)
