# OdooLink Phone Hub

A phone page for the inbox with four actions: → Builder (rental quote), 📋 Log, 📅 activity, 📥 CRM.
It runs as one container on your own server. Do **not** forward its port on your router or
publish it through a public tunnel. Reach it over Tailscale.

## Set up in Dockge

1. Open Dockge (`http://10.0.0.60:5001`) → **+ Compose**.
2. Stack name: `odoolink-hub`.
3. Paste [`compose.yaml`](compose.yaml) into the compose box.
4. In the **.env** box, paste this and fill it in. Keep the single quotes.
   The Odoo, mail and Groq values are the same ones in the desktop app's settings.

   ```
   HUB_PASSWORD='make-up-a-long-password'
   ODOO_URL='https://trsav.odoo.com'
   ODOO_DB=''
   ODOO_USER=''
   ODOO_API_KEY=''
   IMAP_HOST=''
   IMAP_PORT='993'
   IMAP_EMAIL=''
   IMAP_PASSWORD=''
   GROQ_API_KEY=''
   ```

5. **Deploy**. The log should end with `listening on port 8790`.
6. On your phone, with Tailscale on, open `http://10.0.0.60:8790`, sign in,
   then use **Add to Home Screen**.

The password needs at least 12 characters. Changing it signs out every device.

## Optional: https address

In the Proxmox node shell:

```
tailscale serve --bg http://10.0.0.60:8790
```

It prints an `https://…ts.net` address that only your tailnet can open.

## Update

Press **Restart** on the stack. It downloads the latest code from the `main` branch.

## What it can and cannot do

- Mail is read-only (INBOX). It cannot send, move or delete email.
- Odoo: it can read contacts, opportunities, orders and products; create contacts,
  opportunities, rental orders and lines, notes and activities; and set expected revenue.
  It has no delete.
- Row tags (Logged, Quoted, In CRM, Scheduled) and product corrections are saved in `./data`.
  The desktop app does not read them yet.
