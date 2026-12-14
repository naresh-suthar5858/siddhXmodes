# Software Rental Telegram Bot

## Setup
1. Create a bot with @BotFather, copy the token.
2. Get your numeric Telegram ID from @userinfobot.
3. `cp .env.example .env` and fill BOT_TOKEN and ADMIN_IDS (comma-separated for several admins).
4. `pip install -r requirements.txt`
5. `python bot.py`

## Admin (send /admin to the bot)
Add software, add plans, edit name/days/Stars price/UPI price (INR), enable/disable or delete
plans, generate keys manually, revoke keys, approve/reject manual payments, set UPI ID and payee name.

## Payments
- Telegram Stars: automatic, no provider token needed.
- UPI: the bot generates a QR code with your UPI ID and the plan's exact INR amount locked in.
  The user pays, then sends a screenshot or UTR; admins get Approve/Reject buttons and the key is sent on approval.
  Set your UPI ID + payee name in /admin -> UPI settings, and the INR price per plan when adding/editing a plan.

## Verifying keys from your software
GET http://YOUR_SERVER:8080/verify?key=XXXX-XXXX-XXXX-XXXX&product=1
-> {"valid": true, "product": "...", "expires_at": "...", "seconds_left": 12345}
or {"valid": false, "reason": "expired" | "revoked" | "not_found"}
