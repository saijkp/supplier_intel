# IK WhatsApp Web desk (unpacked MV3)

1. Open Chrome extensions, enable Developer mode, Load unpacked, select this folder.
2. Open extension options (or toolbar popup). Enter the API base URL and access token locally; grant access to that origin. The token stays in chrome.storage.local. Do not share the Chrome profile or export its storage.
3. Open WhatsApp Web and log in manually. Use one desk tab. Enable Watching; Sending is OFF by default. Reload the WhatsApp tab after fixing a logged-out/DOM/API error, which stops the desk.
4. Keep EMAIL_SEND_ENABLED=false and CLOSER_DESK_SEND_ENABLED=false during initial inspection. Owner must separately enable the server desk switch and extension Sending before WhatsApp sending works.
5. Inspect ingest and approvals with a controlled customer-first conversation before enabling sends. DOM and language vary: this version accepts numeric header/row titles and day/month/year timestamps only, and fails closed for saved-name-only contacts or unknown timestamps. It never guesses contact phone numbers. Groups are skipped.

Watching opens unread chats, which WhatsApp may mark read; each chat is opened at most once per two minutes. It ingests the last 30 visible messages. Chrome must remain open and WhatsApp loaded. There is no Cloud API, BSP, remote browser or third-party service.

Sending requires a server-reserved eligible item, inbound on the same deal within 30 days, UK Mon-Sat 08:00-20:00, at most 15/hour and 40/day locally and server-side, and a random 20-90 second pause. The header must match the recipient. No ambiguous sends are retried. Reservations lost to a closed tab require owner reconciliation. Reloading does not reissue them.

Selectors are deliberately conservative and require manual validation against the owner's WhatsApp version before enabling sends. Browser beforeunload reports a stopped heartbeat when possible; the server detects missing heartbeats independently. Chrome does not expose native leave-site dialog contents to content scripts.

Tests: `node --test tools/wa-desk-extension/tests`. In restricted Windows environments use `node --test --test-isolation=none tools/wa-desk-extension/tests/safety.test.js`.
