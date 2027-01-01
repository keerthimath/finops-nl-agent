# Cost alerts and weekly digest in Teams

Posts unusual costs (daily) and a cost digest (weekly) from a FinOps hub to Teams channels, one channel per team if you
want. One pipeline in the hub's own Data Factory does it all, however many channels there are; there's no other service to maintain. Optional: it adds to a deployed hub and
changes nothing in it. You own it: recheck it after every hub upgrade.

## Prerequisites

- A FinOps hub with Azure Data Explorer, version 12 or later (`Costs_v1_2()` must exist). Tried on version 14.
- Contributor on the hub's resource group, and Storage Blob Data Contributor on its storage account to upload the channel file.
- A Teams channel, and someone allowed to create workflows in it.
- For one channel per team: the RLS config (`scripts/teams.yaml`), even if RLS isn't on yet.

It adds no new resources and no new permissions, only pipeline runs. The cost that matters is the Data Explorer cluster, which
must be running at the scheduled time.

## Limitations

- **Channel members see everything posted there.** Row-level security (RLS) can't filter these messages, because it filters
  by who runs the query, and that's always Data Factory. Each team's query is limited to its subscriptions or
  resource groups instead. Use the
  same Microsoft Entra group for the Team as for its RLS entry. Use a private or separate Team: anyone in the Team can read a
  standard channel.
- **With RLS on, Data Factory must be in the allow-all list.** Otherwise its queries return no rows. The daily rules then post
  "Could not check" instead of staying silent. Hub ingestion alone doesn't need this; these queries do.
- **Whoever can edit the channel file decides which costs each channel gets**, and can read the webhook URLs in it. It's
  `config/notifications.json` in the hub's storage account: keep write access to that account small. A team channel with no scopes,
  or an unknown scope column, gets nothing.
- **The team list is a copy.** Changing `scripts/teams.yaml` changes RLS only after you apply RLS, and the channels only after
  you update the channel file. Do both, removals first.
- **Teams are split by subscription or by resource group**, whichever column the RLS config uses. Teams that share one see each
  other's costs in it. Resource groups are matched by name, so the same name in two subscriptions counts for both. Subscription
  alerts for a resource group team show only that team's part of the subscription.
- **Costs without a subscription (or resource group)** go to the all-subscriptions channel only. So does the Databricks rule (its data has none).
- **Webhook URLs are secrets.** Anyone who has one can post to the channel (not read it). By default they're in a file in the hub's
  storage account, so anyone who can read that account can read them, including people given Storage Blob Data Reader for
  storage-based Power BI reports. If that's too open, use a Key Vault you already have (below). The URL of a shared workflow can
  reach every channel its owner can, so have a service account own it that's only in those teams. The Teams workflow belongs to the
  person who created it: use a shared owner, so it doesn't stop when they leave.
- **Teams accepts a message before posting it.** If a webhook is missing or refuses the message, the all-costs channel gets a
  "Could not deliver" notice (without costs) and the run fails. If the workflow accepts it and then fails, only the workflow's
  own run history shows that.
- **Late data can hide a spike.** A day with no costs at all is reported; a day with only some of them isn't. The rules wait two
  days for that reason (`lagDays`).
- **Someone with rights to edit the Data Factory** can read all costs and all webhook URLs, as they can with the hub today.
- **Not supported or not tested:** private networking (not supported), Microsoft Fabric (not tested), more than three channels in
  one pipeline run (not tested). Channels are queried four at a time (`parallelChannels`).

## Same numbers as the hub dashboard

Costs are defined as in the hub's Data Explorer dashboard: effective cost from `Costs_v1_2`, all charge categories. The tests check
that the digest's totals by day, service and resource group equal that definition. Different on purpose:

- Resource groups are matched by name. The dashboard lists the same name in two subscriptions separately; here they're added up.
- Currencies are never added together: each has its own card.
- The subscription rule looks at usage only, so a yearly purchase isn't a "spike".
- The dashboard has no alerts, and nothing per user.

## Set up

1. `python pipeline/build.py` after changing `rules/`.
2. `python pipeline/build.py channels ../scripts/teams.yaml` writes `pipeline/notifications.local.json` (real ids, git-ignored).
   Check the printed list: a channel per team, plus `all`.
3. Set up Teams, one of two ways:
   - **One workflow for every team** (`teams-workflow.md`): set up once. A new team is then only an entry in the file, with a
     `destination` instead of a webhook URL.
   - **One workflow per channel:** create each from the template "Post to a channel when a webhook request is received" and copy its
     URL. No shared URL or account, but work for every new team.
4. Put each URL in that file, under `webhooks`:

   ```json
   {
     "channels": [
       { "id": "all", "name": "", "allCosts": true, "saveReport": false },
       { "id": "team-a", "name": "Team A", "allCosts": false, "scopeColumn": "SubAccountId",
         "scopes": ["/subscriptions/<id>"], "saveReport": false }
     ],
     "webhooks": { "all": "https://...", "team-a": "https://..." }
   }
   ```

   Upload it to the hub's storage account, then delete your copy:

   ```sh
   az storage blob upload --account-name <hub storage account> -c config -n notifications.json \
     -f pipeline/notifications.local.json --content-type application/json --auth-mode login --overwrite
   ```

5. Deploy. Stop the two triggers first if they're running:

   ```sh
   az deployment group create -g <hub resource group> -f pipeline/main.bicep -p dataFactoryName=<name>
   ```

6. Run the `notifications` pipeline in Data Factory with `schedule` = `weekly` and check **which channel** each message lands in: a URL
   stored for the wrong team sends one team's costs to another. The team's name is in every title.
   Expected with RLS set up: a team's digest total matches what a member of that team sees for the same week.
7. Start the triggers `notifications_daily` and `notifications_weekly`.

## Run it by hand

| Parameter | Value |
|---|---|
| `schedule` | `daily` (alerts) or `weekly` (digest) |
| `channel` | one channel's id, or empty for all of them |
| `date` | the last day to look at, e.g. `2026-10-15`, or empty for two days ago |

**This posts to the real channels.** For a test, set `channel`.

## Add, change or remove a team

No deployment needed. Download `config/notifications.json` to `pipeline/notifications.local.json`, change `scripts/teams.yaml`, run step 2
again (it keeps the URLs, destinations and `saveReport` settings), add the new URL or destination, upload the file and delete your copy. For a small change,
edit the file in the Azure portal. Don't put URLs in `teams.yaml`: it isn't kept secret.

## Keep the webhook URLs in a Key Vault instead (optional)

Use one you already have; this doesn't create one. Leave `webhooks` out of the channel file, and:

- Store each URL as a secret: `notifications-webhook` for `all`, `notifications-webhook-<channel id>` for a team without a `destination`.
- Give the hub's Data Factory identity **Key Vault Secrets User** on those secrets (or Get on secrets, with access policies).
- Add `-p keyVaultUri=https://<vault>.vault.azure.net/` to every deployment. Without it, the URLs are read from storage.

The vault must accept connections from Data Factory's public integration runtime.

## Save the weekly report as a file (optional)

The digest can carry a longer report, which the Teams workflow saves to the channel's Files. Add the steps to the workflow first
(step 3 in `teams-workflow.md`), then set `saveReport` to `true` for that channel in `config/notifications.json`. Without it, messages
don't change. The file holds the same costs as the card, with up to 15 rows per section: whoever can open the channel's Files can read it.

## After a hub upgrade

- Check that both triggers are in the state you want: deploying the hub starts every trigger in its Data Factory.
- Run the pipeline once. A new cost table version doesn't break anything while `Costs_v1_2()` still exists.
- If RLS is on, recheck its policies: these messages don't depend on them, but the dashboard does.

## Remove

- **A team:** see above. Delete its secret too, if you use a Key Vault.
- **Everything:** stop and delete the two triggers, then the `notifications` pipeline and `config/notifications.json` (or the secrets).
- **Coming from the version with one pipeline per rule and team:** it used another file format and other pipelines. Delete
  the `notifications_*` pipelines after deploying this one; deployments don't.

## Tests

`python -m unittest discover -s tests` runs the rules on a local Kusto engine (see `tests/test_notify.py`), including that a
team's messages contain no other team's costs (also with 20 teams), and that the totals equal the dashboard's definition.
