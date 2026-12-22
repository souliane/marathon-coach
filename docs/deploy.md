# Deploy on a server behind a Tailscale Funnel

The server needs an x86-64 processor, Docker with the compose plugin, Tailscale with Funnel allowed for the node, python3, sudo, and a checkout of this repo.

```
cp .env.example .env && chmod 600 .env    # set COACH_PASSWORD to a random passphrase of 16 characters or more (letters and digits), and a Claude credential
./deploy/deploy.sh                        # builds, starts on 127.0.0.1:8000 only, then turns on the Funnel (stops first if port 443 already serves another app)
```

The Funnel URL is public, so the password is the only gate. The browser also asks for a user name: anything works.
A client is locked out for up to 10 minutes after 8 different wrong passwords. Update: put the new code over the checkout (keep `data/` and `.env`) and run the script again.
Back up `data/coach.db`. It holds your API keys and health data in plain text, so keep the copies encrypted.

Wrong attempts are counted by the visitor's address, which the app takes from `X-Forwarded-For`. It believes that header only
from the machine itself and from 172.16.0.0/12, the range Docker normally uses. If your proxy reaches the app from another address,
name it in `FORWARDED_ALLOW_IPS` in `.env` (addresses or networks, separated by commas, never `*`); otherwise all visitors count as
one. The proxy must set `X-Forwarded-For` itself or add the visitor's address to it, as the Funnel, nginx and Caddy can.
