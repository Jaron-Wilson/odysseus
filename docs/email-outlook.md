# Outlook / Office 365 email accounts

Odysseus's own email accounts (Settings > Email) use IMAP and SMTP with a
username and password. Microsoft has turned that off (basic authentication)
for Outlook.com, Hotmail, Live and Microsoft 365 in almost every account and
tenant, so adding an Outlook account there fails with errors such as:

- `IMAP: AUTHENTICATE failed`
- `SMTP: 535 5.7.139 Authentication unsuccessful, basic authentication is disabled`

## Use the Outlook mod

Outlook works through the **Outlook mod**
([Jaron-Wilson/odysseus-outlook](https://github.com/Jaron-Wilson/odysseus-outlook)),
which signs in with Microsoft OAuth and uses Microsoft Graph:

- personal Microsoft accounts and work or school (Microsoft 365) accounts,
  several at once, with a default and an `account` argument on every tool;
- mail: list, search, read, attachments, drafts, send, reply, forward, mark,
  move;
- calendar: events in a range, create and change events, free/busy;
- contacts (read only).

Sending, replying, forwarding and calendar changes always wait for your
**Approve** in the chat, like other risky actions.

```mermaid
flowchart TB
    A[Settings > Mods > Install a mod] --> B[Outlook mod]
    B --> C[Your own Entra app registration]
    C --> D[Add account: personal]
    C --> E[Add account: school]
    E -->|school needs admin approval| F[IT grants admin consent]
    D --> G[Assistant tools: mail, calendar, contacts]
    E --> G
```

### Install

1. Settings > Mods > **Install a mod**, URL
   `https://github.com/Jaron-Wilson/odysseus-outlook.git`, **Fetch and review**,
   **Approve and install**. Installing a mod does not restart Odysseus.
2. Follow the mod's `SETUP.md`: register your own app in
   entra.microsoft.com (Supported account types: any organizational directory
   and personal Microsoft accounts), add the redirect URI
   `https://<your Odysseus address>/mods/outlook/oauth/callback` under the
   **Web** platform, create a client secret and add the Microsoft Graph
   delegated permissions `offline_access`, `User.Read`, `Mail.ReadWrite`,
   `Mail.Send`, `Calendars.ReadWrite` and `Contacts.Read`.
3. Open the **Outlook** tab, paste the Application (client) ID and the secret,
   then press **Add account** once per Microsoft account.

The mod only accepts your own app registration: it refuses the client IDs of
Microsoft's apps (Outlook, Office, Teams, Azure CLI and others), since using
another app's identity is impersonation.

### School or work accounts that need an administrator

Some organizations only let an administrator approve new apps. Microsoft then
says **Need admin approval** (`AADSTS65001` or `AADSTS90094`). The mod shows a
note explaining what to ask IT for, with the admin consent link, and does not
retry on its own. Personal accounts are not affected.

The Outlook mailbox does not appear in Odysseus's Email page: the assistant
reaches it through the mod's tools.
