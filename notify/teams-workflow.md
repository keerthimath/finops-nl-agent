# One Teams workflow for every team

Set this up once. The workflow reads from each message which channel to post to and which folder to save the report in, so a new
team needs no workflow, no webhook URL and no change here. About 15 minutes.

## Before you start

- **Use a service account with a co-owner.** Every team's messages stop if the owner's account is disabled.
- **The webhook URL can reach every channel and site the owner can.** Add the service account only to the teams that get these
  messages; don't use a person's account or an admin's.
- Microsoft doesn't support posting to private channels from a workflow. Use a standard or shared channel. In a standard channel,
  everyone in the Team can read the costs.

## 1. Create the workflow

In the all-costs channel: **Workflows**, **Post to a channel when a webhook request is received**. Copy the URL: it's the `all` webhook.
This channel is also the workflow's default: it gets every message without a destination.

Then open it in make.powerautomate.com (**My flows**, **Edit**).

## 2. Take the channel from the message

In the step that posts the card (inside the loop), choose **Enter custom value** for these fields. **Clear each field completely
first**, then add the value as an expression (**fx**). Text left in front of an expression becomes part of the value.

| Field | Expression |
|---|---|
| Team | `coalesce(triggerBody()?['destination']?['teamId'], '<all-costs team id>')` |
| Channel | `coalesce(triggerBody()?['destination']?['channelId'], '<all-costs channel id>')` |

Both ids are in the channel's link (**...**, **Copy link**): the team id is after `groupId=`, and the channel id is the part that starts
with `19%3A`. Write `%3A` as `:` and `%40` as `@`.

## 3. Save the report (optional)

Below the loop (not inside it), add a **Condition**: `empty(triggerBody()?['report'])` **is equal to** `false`, both as expressions. Daily
alerts have no report, so they stop here. Under **True**, add these in order:

1. **OneDrive for Business: Create file.** Folder path `/`, file name `triggerBody()?['report']?['name']`, file content
   `triggerBody()?['report']?['html']`
2. **OneDrive for Business: Convert file.** File: the **Id** from 1. Target type: `PDF`
3. **SharePoint: Create file.** File content: the **File content** from 2. The other fields:

   | Field | Expression |
   |---|---|
   | Site address | `coalesce(triggerBody()?['destination']?['site'], '<all-costs site address>')` |
   | Folder path | `coalesce(triggerBody()?['destination']?['folder'], '/Shared Documents/<all-costs channel name>')` |
   | File name | `replace(triggerBody()?['report']?['name'], '.html', '.pdf')` |

4. **OneDrive for Business: Delete file.** File: the **Id** from 1

Save. Then run the `notifications` pipeline for the `all` channel and check the message and the file.

## Add a team

1. Add the workflow's owner to the Team, and to the channel if it's a shared one.
2. Copy two links: the channel's (**...**, **Copy link**), and its files' (**Files** or **Shared** tab, **...**, **Open in SharePoint**, then
   the address in the browser).
3. With the channel in `pipeline/notifications.local.json` (see README.md):

   ```sh
   python pipeline/build.py destination <channel id> "<channel link>" "<files link>"
   ```

   It writes this to the file. Check the folder: it must be the one the Files tab shows. A standard channel has its own folder; a
   shared channel has its own site.

   ```json
   "destination": { "teamId": "...", "channelId": "19:...@thread.tacv2",
                    "site": "https://contoso.sharepoint.com/sites/team-a", "folder": "/Shared Documents/Costs" }
   ```

4. Upload the file, run the pipeline with `channel` set to the new team, and check where the message and the file land.

A team with a `destination` needs no entry under `webhooks`. If the destination is incomplete, nothing is sent to the team and the
all-costs channel gets a "Could not deliver" notice.
