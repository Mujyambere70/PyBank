"""
ai_views.py - the back-office page of the AI assistant (version 1.6, AI update).

    /admin/ai-assistant   switch Claude on or off, choose the model, who may use it and the daily limits;
                          see the questions, tokens, cost, the tools used and the last errors.
                          Opening it needs "assistant.train"; changing it needs "settings.manage".
"""

from flask import flash, redirect, request, url_for

import roles
from ai_assistant import MODELS, PROVIDERS
from core import BankError

PAGE_RULES = [("/admin/ai-assistant", "assistant.train")]


def register(app, bank, office, h):
    staff_required, office_page = h["staff_required"], h["office_page"]
    if PAGE_RULES[0] not in roles.ABILITY_FOR_PATH:
        roles.ABILITY_FOR_PATH[2:2] = PAGE_RULES

    def ai():
        return app.chatbot.ai

    @app.context_processor
    def ai_globals():
        if not hasattr(app, "chatbot"):
            return {}
        from flask import session
        audience = "staff" if request.path.startswith("/admin") else "customer" if "cid" in session else "public"
        try:
            on = ai().ready(audience)
            engine = ai().engine_name(audience) if on else None
        except Exception:                                # the page must open even if the settings table is busy
            on, engine = False, None
        return {"AI_ON": on, "AI_ENGINE": engine, "AI_MODELS": MODELS, "AI_PROVIDERS": PROVIDERS}

    @app.route("/admin/ai-assistant", methods=["GET", "POST"])
    @staff_required()
    def office_ai():
        me = request.staff
        if request.method == "POST":
            if not roles.can(me, "settings.manage"):
                flash("Your abilities do not allow changing the AI assistant.", "error")
            else:
                try:
                    ai().save_settings(me, request.form)
                    flash("Saved.", "success")
                except BankError as e:
                    flash(str(e), "error")
            return redirect(url_for("office_ai"))
        keys = {p: bool(ai().key(p)) for p in PROVIDERS}
        return office_page("ai_assistant.html", s=ai().settings(), keys=keys, key_set=any(keys.values()),
                           u=ai().usage(30), may_change=roles.can(me, "settings.manage"),
                           chain_customer=ai().chain("customer"), chain_public=ai().chain("public"))
