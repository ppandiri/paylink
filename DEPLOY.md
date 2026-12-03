# Deploy Paylink demo on Render
1. Create a free Neon database at https://neon.tech/ and copy its PostgreSQL connection URL (keep private).
2. Push the contents of this folder to a GitHub repository, with render.yaml at its root.
3. At https://dashboard.render.com/ select New > Blueprint and connect that repository.
4. Enter DATABASE_URL and a strong unique ADMIN_PASSWORD when prompted. SECRET_KEY is generated automatically.
5. Confirm the free web service plan and deploy. Open the assigned onrender.com URL and sign in. Create a test link and simulate a payment.

Alternatively create a Python Web Service manually, using `pip install -r requirements.txt` and `gunicorn --bind 0.0.0.0:$PORT app:app`. Set all three environment variables manually in that case.

Demo only: no live payments or accounting writes. Single administrator; not production ready. Free services can sleep. Do not enter real customer data.
