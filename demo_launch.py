"""
demo_launch.py - demo content for the launch part of version 1.6 (runs once, also on an existing online database).

Made-up data only: three approval rules, one manual entry that waits for two signatures, opening cash for the
Chandigarh and Moscow branches, cash on its way between branches, reward points and an EMI-ready purchase on
Rahul's credit card, a virtual card, and an open payment request from Priya.
"""

from core import now


def seed_launch(bank, office):
    with bank._connect() as conn:
        if conn.execute("SELECT 1 FROM settings WHERE key = 'demo_launch'").fetchone():
            return False
        conn.execute("INSERT INTO settings (key, value) VALUES ('demo_launch', ?)", (now(),))
    admin, ravi, neha = office.get_staff("EMP001"), office.get_staff("EMP003"), office.get_staff("EMP002")
    if admin is None or ravi is None or neha is None or bank.is_empty():
        return False
    rahul, priya, arjun = "PB10000001", "PB10000002", "PB10000003"

    with bank.alerts_paused():
        # ---- approval rules: big manual entries need two checkers, big branch moves the vault manager
        office.save_approval_rule(admin, "manual_entry", "INR", 2_00_000 * 100, "checker", 2)
        office.save_approval_rule(admin, "branch_cash", "INR", 5_00_000 * 100, "vault.manage", 1)
        office.save_approval_rule(admin, "credit_limit", "INR", 3_00_000 * 100, "credit.decide", 1)
        office.manual_entry(ravi, arjun, "CR", 2_40_000 * 100, "Insurance claim paid by the head office")

        # ---- branches: opening cash, and cash on its way from Chandigarh to the head office
        office.fund_branch(admin, "CH", "INR", 12_00_000 * 100)
        if "RU" in office.branches():
            office.fund_branch(admin, "RU", "RUB", 8_00_000 * 100)
        mid = office.request_branch_cash(ravi, "CH", "IN", "INR", 2_00_000 * 100, "Cash van CV-3108, seal 55120")
        office.approve_branch_cash(neha, mid)

        # ---- credit card extras for Rahul: a big purchase (EMI-ready), points, a virtual card
        card = bank.credit_card(rahul)
        if card and card["status"] == "Active":
            bank.cc_purchase(card["id"], 24_999 * 100, "Croma Electronics, Ambala")
            bank.cc_purchase(card["id"], 3_450 * 100, "Hotel Shivalik View, Shimla")
            bank.create_virtual_card(rahul, 5_000 * 100)

        # ---- an open payment request from Priya
        bank.create_pay_request(priya, bank.get_account(priya).number, 1_200 * 100, "Dinner on Friday", 7)
    return True
