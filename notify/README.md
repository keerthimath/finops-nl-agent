# Cost alerts and weekly digest in Teams

Posts unusual costs (daily) and a cost digest (weekly) from a FinOps hub to Teams channels, one channel per team if you
want. The hub's own Data Factory runs it; there's no other service to maintain. Optional: it adds to a deployed hub and
changes nothing in it. You own it: recheck it after every hub upgrade.

## Limitations

- **Channel members see everything posted there.** Row-level security (RLS) can't filter these messages, because it filters
  by who runs the query, and that's always Data Factory. Each team's query is limited to its subscriptions or
  resource groups instead. Use the
  same Microsoft Entra group for the Team as for its RLS entry. Use a private or separate Team: anyone in the Team can read a
  standard channel.
- **With RLS on, Data Factory must be in the allow-all list.** Otherwise its queries return no rows. The daily rules then post
  "Could not check" instead of staying silent. Hub ingestion alone doesn't need this; these queries do.
- **The team list is a copy.** Changing `scripts/teams.yaml` changes RLS and the channels only after you apply RLS and redeploy
  here. Do both, removals first.
- **Teams are split by subscription or by resource group**, whichever column the RLS config uses. Teams that share one see each
  other's costs in it. Resource groups are matched by name, so the same name in two subscriptions counts for both. Subscription
  alerts for a resource group team show only that team's part of the subscription.
- **Costs without a subscription (or resource group)** go to the all-subscriptions channel only. So does the Databricks rule (its data has none).
- **Webhook URLs are secrets.** Anyone who has one can post to the channel (not read it). They're kept in Key Vault. The Teams
  workflow belongs to the person who created it: use a shared owner, so it doesn't stop when they leave.
- **Someone with rights to edit the Data Factory** can read all costs and all webhook URLs, as they can with the hub today.
- **Not supported or not tested:** private networking (not supported), Microsoft Fabric (not tested), many teams at once on a
  small cluster (not tested: every channel's queries start at the same time).

## Set up

1. `python pipeline/build.py` after changing `rules/`.
2. `python pipeline/build.py channels ../scripts/teams.yaml` writes `pipeline/channels.local.json` (real ids, git-ignored).
   Check the printed list: a channel per team, plus `all`.
3. For each channel, create a Teams workflow ("Post to a channel when a webhook request is received"), copy its URL, then:

   ```sh
   az deployment group create -g <hub resource group> -f pipeline/main.bicep -p dataFactoryName=<name> \
     -p @pipeline/channels.local.json -p webhookChannel=<channel id> webhookUrl="$(pbpaste)"
   ```

   Always pass `channels.local.json`. Stop the two triggers first if they're running.
4. Run each pipeline once in Data Factory and check **which channel** each message lands in: a URL stored for the wrong team
   sends one team's costs to another. The team's name is in every title.
5. Start the triggers `notifications_daily` and `notifications_weekly`.

## Remove

- **A team:** remove it from the config, redeploy, then delete its `notifications_*_<channel id>` pipelines and its
  `notifications-webhook-<channel id>` secret. Deployments don't delete them, but the triggers stop using them.
- **Everything:** stop and delete the two triggers, the pipelines in the `notifications` folder and the Key Vault.

## Tests

`python -m unittest discover -s tests` runs the rules on a local Kusto engine (see `tests/test_notify.py`), including that a
team's messages contain no other team's costs.
