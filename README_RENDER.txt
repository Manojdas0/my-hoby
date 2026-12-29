SUBSCRIPTION BOT 2.0 — RENDER DEPLOYMENT
=======================================

FILES
-----
bot.py            Main bot logic + Flask webhook server
render_app.py     Render/Gunicorn startup entrypoint
requirements.txt  Python dependencies

LOCAL WINDOWS SETUP
-------------------
1. Install Python 3.11 or 3.12 from https://www.python.org/downloads/.
   During setup, enable "Add Python to PATH".
2. Open Command Prompt in the project folder.
3. Create and activate a virtual environment:
      py -3.12 -m venv .venv
      .venv\Scripts\activate
4. Install packages:
      python -m pip install --upgrade pip
      pip install -r requirements.txt
5. Set environment variables in PowerShell (replace values):
      $env:BOT_TOKEN="YOUR_TELEGRAM_BOT_TOKEN"
      $env:MONGO_URI="YOUR_MONGODB_ATLAS_CONNECTION_STRING"
      $env:ADMIN_ID="YOUR_NUMERIC_TELEGRAM_USER_ID"
      $env:UPI_ID="yourupi@bank"
      $env:CONTACT_USERNAME="your_telegram_username"
      $env:PORT="10000"
6. Optional Razorpay automatic payments:
      $env:RAZORPAY_KEY_ID="rzp_live_xxxxx"
      $env:RAZORPAY_KEY_SECRET="YOUR_KEY_SECRET"
      $env:RAZORPAY_WEBHOOK_SECRET="YOUR_WEBHOOK_SECRET"
7. Run:
      python bot.py
8. For local test, run `python bot.py`, then open http://127.0.0.1:10000/
   and confirm status is ok.

MONGODB ATLAS
-------------
- Create a database user and copy the connection string to MONGO_URI.
- Add the Render outbound access policy / IP access appropriate to your Atlas setup.
- The app creates its indexes on startup.
- Keep database credentials private; never commit them to GitHub.

RENDER DEPLOYMENT
-----------------
1. Push bot.py, requirements.txt and this README to a private GitHub repository.
2. In Render, create a Web Service from that repository.
3. Runtime: Python.
4. Build command: pip install -r requirements.txt
5. Start command: gunicorn --workers 1 --threads 8 --bind 0.0.0.0:$PORT render_app:app
6. Add all required environment variables from the list above.
7. Deploy. The root URL should return JSON with status=ok.
8. Keep only ONE running instance of this bot. Multiple instances can cause
   duplicate polling/scheduler jobs. Use a persistent Render Web Service, not
   a sleeping static site.

RAZORPAY WEBHOOK
----------------
Automatic payment mode remains hidden unless all three Razorpay variables are set.
In the Razorpay dashboard, configure a webhook URL:
    https://YOUR-RENDER-SERVICE.onrender.com/razorpay/webhook
Subscribe to the event:
    payment_link.paid
Set the webhook secret to the exact same value as RAZORPAY_WEBHOOK_SECRET.
Use Razorpay test keys and test webhook first. Switch to live keys only after
successful end-to-end testing and merchant account activation.

TELEGRAM CHANNEL SETUP
----------------------
- Add the bot to each managed channel as an administrator.
- Give it permission to invite users and restrict/ban members.
- Forward a message from the channel to the bot admin chat and follow /add.
- Plans use minutes:price. Examples: 60:20, 1440:99, 43200:199.
- Invite links use join requests; the bot approves only users with active records.

IMPORTANT LIMITATIONS / PRODUCTION CHECKS
-----------------------------------------
- Manual UPI mode is not bank-verified. Admin must compare screenshot + UTR
  against the bank/UPI app before approving. A screenshot or UTR alone is not proof.
- Automatic mode requires an activated Razorpay account that supports the
  payment methods you intend to offer. A payment link is not guaranteed to show
  every UPI method for every merchant/account.
- Test channel permissions, join requests, renewal, expiry, bot restarts and
  failed webhook delivery before accepting real payments.
- This is a single-file starter upgrade, not a substitute for a security audit.
  For higher traffic, move the polling worker and web process into separate
  Render services and add a distributed job lock / durable webhook queue.
- Never share BOT_TOKEN, MongoDB URI, Razorpay secrets, webhook secret or UPI
  account credentials in screenshots or chat.
