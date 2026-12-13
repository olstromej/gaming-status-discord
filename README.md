# Gaming status check

On-demand answers for whether common gaming services are up. `status_check.py` looks up free public status sources and returns a short text reply. It makes no AI calls. Results are cached for about two minutes. A failed lookup is reported as a failed lookup and is never treated as up.

The check runs inside a private Gaming HQ Discord bot. A member @mentions the bot and asks something like "is PSN down?", "is Steam down?", or "what's down?", and the bot answers from this module. The bot's listener is not in this repository.

## Sources

| Service | What is checked |
| --- | --- |
| PSN | PlayStation's official US status JSON: `https://status.playstation.com/data/statuses/region/SCEA.json` |
| Steam | No official status API. Reachability of the store, the community site, the Steam Web API, and the connection-manager directory. |
| Xbox Live | Microsoft's xnotify feed: `https://xnotify.xboxlive.com/servicestatusv6/US/en-US` |
| EA | EA Help server-status data: `https://help.ea.com/_data/server-status/v1/server-statuses` (Battlefield 6, Battlefield 2042, Apex Legends, and the EA app) |
| Rockstar | No lookup. The reply is a link to `https://support.rockstargames.com/servicestatus` only. |

Activision and ARC Raiders are intentionally not covered.

A broad question ("what's down?", "anything down?", "server status") checks PSN, Steam, Xbox, and EA and lists only problems.

## Tests

```bash
pip install -r requirements.txt
pytest
```

The tests use local fixtures and do not contact the network. The listener and abuse-guard integration lives in the private bot and is not tested here.

## History

The original daily webhook checker (`monitor.py` and `.github/workflows/daily_server.yml`) posted a status message to Discord every morning. It ran from August through October 2025 and was retired in December 2026. GitHub had already disabled the workflow for inactivity, and the webhook was deleted. This on-demand module replaces it.
